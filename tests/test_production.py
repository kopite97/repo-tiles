"""Offline acceptance against the production modules, also run inside the built image."""
import asyncio
from dataclasses import asdict, replace
from datetime import UTC, datetime
from hashlib import sha256
import hmac
import json
from pathlib import Path
import secrets
import socket
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest
from unittest.mock import patch

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import serialization as ser
from cryptography.hazmat.primitives.asymmetric import rsa
import httpx

from github_pilot import fixture
from github_pilot.contract import Denied, VERSION
from production import collection, receiver, recovery, store, worker
from production.config import Config, Unsafe

TARGET = replace(fixture.TARGET, repo_id=12345678901, installation_id=9876543210)
HOST = "hooks.example.invalid"


def setup_files(root):
    data, auth, keys, backups = (root/n for n in ("data", "authority", "secrets", "backups"))
    for folder in (data, auth, keys, backups):
        folder.mkdir()
    instance = secrets.token_hex(16)
    obj = dict(target=asdict(TARGET), instance=instance, host=HOST, api_version=VERSION)
    (keys/"binding").write_text(json.dumps(obj))
    (keys/"webhook").write_text(secrets.token_hex(32))
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    (keys/"signing_key").write_bytes(key.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8,
                                                      ser.NoEncryption()))
    pub = key.public_key().public_bytes(ser.Encoding.DER, ser.PublicFormat.SubjectPublicKeyInfo)
    policy = dict(instance=instance, spki_sha256=sha256(pub).hexdigest(), installation_metadata_probe=True)
    (keys/"signing_policy").write_text(json.dumps(policy))
    (keys/"backup_key").write_bytes(Fernet.generate_key())
    return Config.load(data, auth, keys)


class Production(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.cfg = setup_files(self.root)
        self.vault = self.root/"backups"
        self.target = self.enterContext(patch.object(fixture, "TARGET", TARGET))
        self.upstream = fixture.Fixture()
        self.handler = self.respond
        self.scopes = []
        # On Windows the event loop opens its own local socket pair at creation.
        self.runner = self.enterContext(asyncio.Runner())
        self.enterContext(patch("httpx.HTTPTransport", side_effect=lambda **kw: httpx.MockTransport(self.handler)))
        self.enterContext(patch.object(socket.socket, "connect", side_effect=AssertionError))
        self.enterContext(patch.object(socket, "getaddrinfo", side_effect=AssertionError))
        self.enterContext(patch.object(store, "now", self.clock))
        store.initialize(self.cfg)
        self.app = receiver.receiver(self.cfg)
        self.sign = self.cfg.signer()

    def clock(self):
        return self.upstream.now

    def respond(self, req):
        self.assertEqual(req.url.host, "api.github.com")
        self.assertTrue(req.extensions["timeout"]["read"] < worker.LEASE)
        if req.method == "POST":
            grant = json.loads(req.content)
            self.scopes.append(grant)
            if "repository_ids" not in grant:
                self.assertEqual(grant, {"permissions":{"metadata":"read"}})
                # Adapt only this metadata probe to the narrower offline pilot fixture.
                req = httpx.Request("POST", req.url, headers=req.headers,
                                    json=dict(grant, repository_ids=[TARGET.repo_id]))
            else:
                self.assertEqual(grant, {"repository_ids":[TARGET.repo_id], "permissions":fixture.READ})
        res = self.upstream(req)
        if req.url.path == "/app":
            return httpx.Response(200, json=dict(res.json(), permissions=fixture.READ))
        if req.url.path.endswith("/installation"):
            return httpx.Response(200, json=dict(res.json(), target_type="Organization"))
        return res

    def step(self, **options):
        return worker.step(self.cfg, self.sign, clock=self.clock, **options)

    def rows(self, sql, cfg=None):
        with store.connect((cfg or self.cfg).db) as db:
            return [tuple(row) for row in db.execute(sql)]

    def status(self, cfg=None):
        return store.status(cfg or self.cfg, self.clock())

    def send(self, raw, name="delivery", event="push", *, method="POST", path="/hooks/github",
             host=HOST, key=None, more=(), remove=None, content_type="application/json"):
        if not isinstance(raw, bytes):
            raw = json.dumps(raw).encode()
        key = self.cfg.hook_key() if key is None else key
        headers = [("Content-Type",content_type), ("X-GitHub-Event",event), ("X-GitHub-Delivery",name),
                   ("X-Hub-Signature-256","sha256="+hmac.digest(key, raw, "sha256").hex()), *more]
        async def request():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                         base_url="https://"+host) as client:
                res = await client.request(method, path, content=raw, headers=[h for h in headers if h[0]!=remove])
                self.assertEqual(res.content, b"")
                return res.status_code
        return self.runner.run(request())

    def test_empty_boot_is_explicit_and_bound(self):
        self.assertFalse(self.status()["worker"])
        self.assertFalse(self.rows("SELECT * FROM jobs"))
        self.assertFalse(self.rows("SELECT * FROM commits"))
        tables = {r[0] for r in self.rows("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertFalse(tables & {"accounts", "memberships", "widgets", "sessions", "mock_events", "widget_links"})
        with self.assertRaises(Unsafe):
            store.initialize(self.cfg)
        with self.assertRaises(Unsafe):
            store.status(self.cfg, self.clock(), repo=TARGET.repo_id+1)
        with self.assertRaises(Unsafe):
            store.probe(replace(self.cfg, target=replace(TARGET, repo_id=TARGET.repo_id+1)))
        with self.assertRaises(Denied):
            replace(TARGET, repo_id=True)
        with self.assertRaises(Unsafe):
            replace(self.cfg, target=replace(TARGET, visibility="public"))
        with store.lock(self.cfg, "worker"), self.assertRaises(OSError), store.lock(self.cfg, "worker"):
            self.fail()
        self.cfg.hold.touch()
        with self.assertRaises(Unsafe):
            receiver.receiver(self.cfg)
        self.cfg.hold.unlink()
        self.cfg.db.unlink()
        self.assertEqual(self.send(self.upstream.push()), 503)
        with self.assertRaises(Unsafe):
            self.step()
        self.assertFalse(self.cfg.db.exists())

    def test_missing_key_invalid_key_and_opt_in(self):
        keys = self.cfg.secrets
        (keys/"webhook").write_bytes(b"")
        with self.assertRaises(Unsafe):
            receiver.receiver(self.cfg)
        policy = json.loads((keys/"signing_policy").read_text())
        for changes in (dict(instance="0"*32), dict(spki_sha256="0"*64), dict(installation_metadata_probe=False)):
            (keys/"signing_policy").write_text(json.dumps(dict(policy, **changes)))
            with self.assertRaises(Unsafe):
                self.cfg.signer()
        (keys/"binding").unlink()
        with self.assertRaises(FileNotFoundError):
            Config.load(self.cfg.data, self.cfg.authority, keys)
        self.assertFalse(self.upstream.events)

    def test_paths_headers_and_events(self):
        raw = self.upstream.push()
        for path in ("/api/", "/admin", "/login", "/health/ready", "/embed/x", "/docs",
                     "/hooks/github/", "/hooks/%67ithub", "/hooks/github?test"):
            self.assertEqual(self.send(raw, path=path), 404)
        self.assertEqual(self.send(raw, method="GET"), 405)
        self.assertEqual(self.send(raw, host="other.invalid"), 404)
        self.assertEqual(self.send(raw, content_type="text/plain"), 415)
        for header in ("X-GitHub-Delivery", "X-GitHub-Event", "X-Hub-Signature-256", "Content-Type"):
            self.assertEqual(self.send(raw, remove=header), 400)
            self.assertEqual(self.send(raw, more=[(header,"duplicate")]), 400)
        self.assertEqual(self.send(b"not-json", key=b"wrong"), 401)
        self.assertEqual(self.send(b'{"installation":1,"installation":2}'), 400)
        self.assertEqual(self.send(raw, event="ping"), 400)
        for field in ("installation","repository"):
            body = json.loads(raw)
            body[field]["id"] += 1
            self.assertEqual(self.send(body), 403)
        self.assertEqual(self.send({"zen":"test"}, "ping", "ping"), 200)
        self.assertEqual(self.send(dict(json.loads(raw), ref="refs/tags/test"), "tag"), 200)
        self.assertFalse(self.rows("SELECT * FROM jobs"))
        self.assertFalse(self.upstream.events)

    def test_restart_redelivery_transaction_and_conflict(self):
        raw = self.upstream.push()
        with store.connect(self.cfg.db) as db:
            db.execute("CREATE TRIGGER fault BEFORE INSERT ON jobs BEGIN SELECT RAISE(ABORT,'disk'); END")
            self.assertEqual(self.send(raw), 503)
            self.assertFalse(self.rows("SELECT * FROM deliveries"))
            db.execute("DROP TRIGGER fault")
        self.assertEqual(self.send(raw), 202)
        self.app = receiver.receiver(Config.load(self.cfg.data, self.cfg.authority, self.cfg.secrets))
        self.assertEqual(self.send(raw), 200)
        self.assertEqual(self.send(raw+b" "), 409)
        self.assertEqual(self.send(raw, event="ping"), 409)
        self.assertEqual(self.rows("SELECT occurrences FROM alerts WHERE kind='http_409'"), [(2,)])
        self.assertEqual(self.rows("SELECT job FROM deliveries"), [(1,)])
        self.assertEqual(self.rows("SELECT count(*) FROM jobs"), [(1,)])
        self.assertTrue(self.step())
        self.assertTrue(self.step())
        self.assertEqual(self.send(raw,"another"), 202)
        self.assertTrue(self.step())
        self.assertEqual(self.rows("SELECT added FROM jobs WHERE kind='push'"), [(0,), (0,)])

    def test_full_repeat_and_midnight(self):
        self.assertTrue(self.step())
        self.assertEqual([x.get("repository_ids") for x in self.scopes], [None, [TARGET.repo_id], None])
        self.assertFalse(self.upstream.tokens)
        self.assertEqual((self.status()["unique"], self.status()["team"]), (108,104))
        self.assertEqual(self.rows("SELECT day,sum(amount) FROM daily GROUP BY day"),
                         [("2026-06-03",103), ("2026-06-04",1)])
        self.assertTrue(self.step(full=True))
        self.assertEqual(self.rows("SELECT added FROM jobs"), [(108,),(0,)])
        self.assertEqual(self.status()["version"], 1)
        stamp = int(datetime(2026,6,3,14,59,59,tzinfo=UTC).timestamp())
        for n, total in enumerate((103,1)):
            self.upstream.now = stamp+n
            self.assertTrue(self.step(startup=True))
            self.assertEqual(self.status()["today"], total)
        self.upstream.now += 90
        self.assertFalse(self.status()["worker"])
        self.assertNotIn("team", self.status())
        raw = self.cfg.db.read_bytes()
        for word in (b"fixture-raw", b"fixture-private", b"offline-", b"Bearer", b"sender", b"PRIVATE KEY"):
            self.assertNotIn(word, raw)

    def test_unscoped_selection_denied_before_history(self):
        def extra(req):
            res = self.respond(req)
            if req.url.path == "/installation/repositories":
                return httpx.Response(200, json={"total_count":2, "repositories":[{"id":TARGET.repo_id},{"id":12}]})
            return res
        self.handler = extra
        with self.assertRaises(Denied):
            self.step()
        self.assertEqual(self.scopes, [{"permissions":{"metadata":"read"}}])
        self.assertFalse(self.upstream.tokens)
        with self.assertRaises(Unsafe):
            self.step()

    def test_reverse_force_delete_and_missed_poll(self):
        self.step()
        before = self.upstream.push()
        self.send(self.upstream.push(force=True),"second")
        self.send(before,"first")
        self.assertTrue(self.step())
        self.assertTrue(self.step())
        self.assertEqual(self.status()["unique"], 110)
        self.send(self.upstream.push(delete=True),"delete")
        self.assertTrue(self.step())
        self.assertEqual((self.status()["unique"],self.status()["branches"]), (110,2))
        self.assertEqual((self.status()["reachable"], self.status()["retained"]), (107,3))
        self.upstream.push()
        self.upstream.now += store.POLL
        self.assertTrue(self.step())
        self.assertEqual(self.status()["unique"], 111)
        self.assertEqual(self.send(b"x"*(2*1024*1024+1),"too-big"), 413)
        self.assertEqual(self.status()["next_poll"], self.clock()+60)
        self.upstream.now += 60
        self.assertTrue(self.step())
        self.assertEqual(self.status()["alerts"][0]["kind"], "http_413")

    def test_large_push_and_verified_cursor_resume(self):
        self.step()
        for _ in range(2050):
            self.upstream.push()
        self.send(dict(json.loads(self.upstream.push()), commits=[{}]*2048))
        def outage(req):
            if req.url.params.get("per_page") == "97" and req.url.params.get("page") == "3":
                return httpx.Response(403, headers={"Retry-After":"6","X-RateLimit-Remaining":"0",
                                                    "X-RateLimit-Reset":str(self.clock()+17)})
            return self.respond(req)
        self.handler = outage
        self.assertFalse(self.step())
        self.assertNotIn("team", self.status())
        self.assertEqual(self.rows("SELECT count(*) FROM commits"), [(108,)])
        self.assertEqual(self.status()["retry_at"], self.clock()+17)
        self.handler = self.respond
        self.upstream.events.clear()
        self.upstream.now += 16
        self.assertFalse(self.step())
        self.assertFalse(self.upstream.events)
        self.upstream.now += 1
        self.assertTrue(self.step())
        pages = [p for _,url,p in self.upstream.events if url.endswith("/commits")]
        self.assertEqual((pages[0]["per_page"],pages[0]["page"]), ("97","3"))
        self.assertEqual(self.status()["unique"], 108+2051)
        self.assertFalse(self.upstream.tokens)

    def test_reference_disagreement_and_missing_parent(self):
        def disagree(req):
            res = self.respond(req)
            if req.url.params.get("per_page") == "97":
                items = res.json()
                items[0]["parents"] = []
                return httpx.Response(200, json=items, headers={"Link":res.headers["Link"]})
            return res
        self.handler = disagree
        self.assertFalse(self.step())
        self.assertEqual(self.status()["version"], 0)
        self.assertFalse(self.rows("SELECT * FROM daily"))
        self.assertTrue(self.rows("SELECT * FROM stage"))
        self.handler = self.respond
        self.upstream.now += 10
        self.assertTrue(self.step())
        self.upstream.push()
        self.upstream.push()
        def truncate(req):
            res = self.respond(req)
            if req.url.path.endswith("/commits"):
                return httpx.Response(200, json=res.json()[:1])
            return res
        self.handler = truncate
        self.assertFalse(self.step(startup=True))
        self.assertEqual(self.status()["version"], 1)

    def test_revoke_in_flight_and_no_reactivation(self):
        self.step()
        self.send(self.upstream.push())
        removed = {"installation":{"id":TARGET.installation_id}, "action":"removed",
                   "repositories_removed":[{"id":123}]}
        self.assertEqual(self.send(removed,"unrelated","installation_repositories"),403)
        removed["repositories_removed"].append({"id":TARGET.repo_id})
        def revoke(req):
            res = self.respond(req)
            if req.url.path.endswith("/commits"):
                self.assertEqual(self.send(removed,"remove","installation_repositories"), 200)
            return res
        self.handler = revoke
        with self.assertRaises(Unsafe):
            self.step()
        self.assertFalse(self.upstream.tokens)
        self.assertEqual(self.rows("SELECT status FROM jobs ORDER BY id"), [("done",),("cancelled",)])
        self.assertEqual(self.rows("SELECT count(*) FROM commits"), [(108,)])
        self.assertFalse(self.rows("SELECT * FROM stage"))
        self.assertEqual(self.send(removed,"remove","installation_repositories"), 200)
        with self.assertRaises(Unsafe):
            self.status()
        self.assertGreaterEqual(self.send(dict(removed,action="unsuspend"),"back","installation"), 400)

    def test_release_failure_pauses_publication(self):
        def stale(req):
            if req.method == "DELETE" and len(self.scopes)==3 and len(self.upstream.tokens)==1:
                return httpx.Response(503)
            return self.respond(req)
        self.handler = stale
        self.assertFalse(self.step())
        self.assertEqual(self.status()["outstanding"], 1)
        self.assertEqual(self.status()["version"], 0)
        self.assertEqual(self.rows("SELECT count(*) FROM outstanding"), [(1,)])

    def test_renew_token_once_and_recheck_grants(self):
        denied = False
        def expire(req):
            nonlocal denied
            if req.url.path.endswith("/branches") and not denied:
                denied = True
                return httpx.Response(401)
            return self.respond(req)
        self.handler = expire
        self.assertTrue(self.step())
        self.assertEqual([g.get("repository_ids") for g in self.scopes],
                         [None, [TARGET.repo_id], None, [TARGET.repo_id], None])
        self.assertFalse(self.upstream.tokens)
        self.assertEqual(self.status()["outstanding"], 0)

    def test_no_scope_expansion_on_renewal(self):
        def changed(req):
            if req.url.path.endswith("/branches"):
                return httpx.Response(401)
            res = self.respond(req)
            if req.url.path.endswith("/installation") and self.scopes:
                return httpx.Response(200, json=dict(res.json(), permissions={"contents":"write"}))
            return res
        self.handler = changed
        with self.assertRaises(Denied):
            self.step()
        self.assertFalse(self.upstream.tokens)
        self.assertEqual(len(self.scopes),2)
        self.assertTrue((self.cfg.authority/"REVOKED").exists())

    def test_moving_paginated_branches_and_independent_heads(self):
        self.upstream.refs.update({f"feature-{i}":self.upstream.refs["main"] for i in range(101)})
        moved = False
        def update(req):
            nonlocal moved
            result = self.respond(req)
            if req.url.path.endswith("/commits") and not moved:
                moved = True
                self.upstream.push(force=True)
            return result
        self.handler = update
        self.assertTrue(self.step())
        report = self.status()
        self.assertEqual((report["branches"], report["unique"], report["retained"]), (104,109,1))
        self.assertEqual(self.rows("SELECT count(*) FROM tips"),[(0,)])
        self.assertEqual(self.rows("SELECT count(*) FROM seen"),[(0,)])

    def test_streamed_oversize_and_rate_limit_before_more_reads(self):
        async def stream():
            yield b"x"*receiver.MAX_BODY
            yield b"!"
        async def request():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app)) as client:
                return await client.post("https://"+HOST+"/hooks/github",content=stream(),headers={
                    "Content-Type":"application/json","X-GitHub-Event":"push",
                    "X-GitHub-Delivery":"stream","X-Hub-Signature-256":"invalid"})
        self.assertEqual(self.runner.run(request()).status_code,413)
        self.assertFalse(self.rows("SELECT * FROM deliveries"))
        def low(req):
            res = self.respond(req)
            if req.url.path.endswith("/branches"):
                res.headers["X-RateLimit-Remaining"] = "2"
                res.headers["X-RateLimit-Reset"] = str(self.clock()+370)
            return res
        self.handler = low
        self.assertFalse(self.step())
        self.assertFalse(any(url.endswith("/commits") for _,url,_ in self.upstream.events))
        self.assertFalse(self.upstream.tokens)
        self.assertEqual(self.status()["retry_at"],self.clock()+370)

    def test_lost_lease_and_worker_restart(self):
        def expire(req):
            if req.url.params.get("page")=="2" and req.url.path.endswith("/commits"):
                self.upstream.now += worker.LEASE+1
            return self.respond(req)
        self.handler = expire
        with self.assertRaises(Unsafe):
            self.step()
        self.assertFalse(self.upstream.tokens)
        self.assertEqual(self.rows("SELECT count(*) FROM stage"), [(100,)])
        self.assertEqual(self.status()["version"],0)
        self.handler = self.respond
        self.upstream.events.clear()
        self.assertTrue(self.step(startup=True))
        self.assertEqual(next(p["page"] for _,url,p in self.upstream.events
                              if url.endswith("/commits")), "2")
        self.assertEqual(self.status()["unique"],108)

    def test_heartbeat_during_network_read_and_graceful_stop(self):
        stopping = Event()
        def interrupt(req):
            if req.url.params.get("page")=="2" and req.url.path.endswith("/commits"):
                # Advance past the original lease while the worker is inside a network request.
                for _ in range(2):
                    self.upstream.now += 18
                    deadline = time.monotonic()+3
                    while self.status()["last_beat"] != self.clock():
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(.01)
                stopping.set()
            return self.respond(req)
        self.handler = interrupt
        with patch.object(worker,"HEARTBEAT", .05):
            self.assertFalse(self.step(stopping=stopping))
        self.assertFalse(self.upstream.tokens)
        self.assertEqual(self.rows("SELECT status,attempts FROM jobs"),[("queued",0)])
        self.assertEqual(self.rows("SELECT count(*) FROM stage"),[(100,)])
        self.handler = self.respond
        self.assertTrue(self.step(startup=True))

    def test_missing_tip_rechecks_access_and_limits_attempts(self):
        self.assertTrue(self.step())
        self.send(self.upstream.push())
        def missing(req):
            if req.url.path.endswith("/commits"):
                return httpx.Response(404)
            return self.respond(req)
        self.handler = missing
        for _ in range(5):
            self.assertFalse(self.step())
            self.upstream.now += 60
        self.assertEqual(self.status()["failed"],1)
        self.assertNotIn("today", self.status())
        self.assertFalse(self.upstream.tokens)
        self.upstream.events.clear()
        self.assertFalse(self.step())
        self.assertFalse(self.upstream.events)
        self.handler = self.respond
        worker.resume(self.cfg)
        self.assertTrue(self.step())
        self.assertEqual(self.status()["unique"],109)

    def test_low_disk_halts_and_stale_snapshot_stays_held(self):
        with patch.object(store,"LOW_DISK",2**62):
            self.assertFalse(self.step())
            self.assertTrue(self.status()["low_disk"])
            self.assertFalse(self.upstream.events)
        self.assertTrue(self.step())
        name = recovery.snapshot(self.cfg,self.vault)["snapshot"]
        out = self.restored()
        recovery.restore(out,self.vault,name)
        def suspended(req):
            res = self.respond(req)
            if req.url.path.endswith("/installation"):
                return httpx.Response(200, json=dict(res.json(),suspended_at="now"))
            return res
        self.handler = suspended
        with self.assertRaises(Denied):
            recovery.recover(out,self.clock)
        self.assertTrue(out.hold.exists())
        self.assertTrue((out.authority/"REVOKED").exists())

    def test_recover_partial_job_already_published_by_full_scan(self):
        self.step()
        self.send(self.upstream.push())
        def limited(req):
            if req.url.params.get("per_page")=="97":
                return httpx.Response(429, headers={"Retry-After":"20"})
            return self.respond(req)
        self.handler = limited
        self.assertFalse(self.step())
        self.assertEqual(self.rows("SELECT count(*) FROM stage"),[(1,)])
        name = recovery.snapshot(self.cfg,self.vault,self.clock)["snapshot"]
        out = self.restored()
        recovery.restore(out,self.vault,name)
        self.handler = self.respond
        self.upstream.now += 21
        self.assertTrue(recovery.recover(out,self.clock)["verified"])
        self.assertEqual(self.rows("SELECT added FROM jobs WHERE kind='push'",out),[(0,)])
        self.assertEqual(self.rows("SELECT count(*) FROM commits",out), [(109,)])

    def restored(self, name="restore"):
        out = self.root/name
        out.mkdir()
        return replace(self.cfg, data=out)

    def test_encrypted_recovery_active_lease_and_repeat(self):
        self.step()
        raw = self.upstream.push()
        self.send(raw, "queued")
        with store.database(self.cfg) as db, store.write(db):
            worker.claim(db,self.clock())
        snap = recovery.snapshot(self.cfg, self.vault, self.clock)
        name = snap["snapshot"]
        blob = (self.vault/name).read_bytes()
        self.assertNotIn(b"SQLite format",blob)
        self.assertEqual(sha256(blob).hexdigest(),snap["sha256"])
        self.assertTrue(recovery.verify(self.cfg,self.vault,name)["integrity"])
        dest = self.restored()
        self.assertTrue(recovery.restore(dest,self.vault,name)["held"])
        with self.assertRaises(Unsafe):
            receiver.receiver(dest)
        with self.assertRaises(Unsafe):
            recovery.restore(dest,self.vault,name)
        with store.lock(self.cfg, "worker"), self.assertRaises(OSError):
            recovery.recover(dest,self.clock)
        self.upstream.push()
        self.assertTrue(recovery.recover(dest,self.clock)["verified"])
        self.assertEqual(self.rows("SELECT count(*) FROM commits",dest), [(110,)])
        self.assertEqual(self.rows("SELECT status FROM jobs WHERE kind='push'",dest), [("done",)])
        self.assertEqual(self.rows("SELECT count(*) FROM commits"), [(108,)])
        self.cfg = dest
        self.app = receiver.receiver(dest)
        self.assertEqual(self.send(raw,"queued"),200)
        self.assertEqual(self.rows("SELECT count(*) FROM deliveries"),[(1,)])
        self.assertFalse(self.upstream.tokens)

    def test_quarantine_damage_incompatible_and_revoked(self):
        self.step()
        name = recovery.snapshot(self.cfg,self.vault)["snapshot"]
        out = self.restored()
        recovery.restore(out,self.vault,name)
        with store.connect(out.db) as db:
            db.execute("UPDATE daily SET amount=amount+1")
        with self.assertRaises(collection.Mismatch):
            recovery.recover(out,self.clock)
        self.assertTrue(out.hold.exists())
        with store.connect(out.db) as db:
            db.execute("PRAGMA user_version=9")
        with self.assertRaises(Unsafe):
            recovery.recover(out,self.clock)
        valid = self.restored("valid")
        recovery.restore(valid,self.vault,name)
        path = self.vault/name
        path.write_bytes(path.read_bytes()[:30])
        bad = self.restored("bad")
        with self.assertRaises(InvalidToken):
            recovery.restore(bad,self.vault,name)
        self.assertTrue(bad.hold.exists())
        self.send({"installation":{"id":TARGET.installation_id},"action":"suspend"},"stop","installation")
        self.upstream.events.clear()
        with self.assertRaises(Unsafe):
            recovery.recover(valid,self.clock)
        self.assertTrue(valid.hold.exists())
        self.assertFalse(self.upstream.events)


if __name__ == "__main__":
    unittest.main()
