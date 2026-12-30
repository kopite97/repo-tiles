"""H3 acceptance uses only in-memory HTTP transports and disposable SQLite files."""

from datetime import datetime
import hmac
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from cryptography.fernet import Fernet, InvalidToken
import httpx

from h2 import registry, server
from h2.github import GitHub, Installation
from h3 import control, worker, demo, fixture, hooks, recovery


class Sandbox(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = self.root / "control.sqlite3"
        self.data = self.root / "data"
        self.now = 1800000000
        self.clock = lambda: self.now
        self.sim = fixture.Simulator(self.clock)
        self.cfg = self.sim.config
        registry.migrate(self.path, self.cfg, initialize=True)
        control.initialize(self.path, self.cfg)
        registry.account(self.path, self.now, 1101, "hana")
        registry.account(self.path, self.now, 1102, "jun")
        self.receiver = hooks.Receiver(
            self.path, self.cfg.app_id, b"t" * 32, "hooks.example.invalid", clock=self.clock
        )
        self.worker = self.restart()

    def restart(self, pages=20):
        return worker.Worker(self.path, self.data, self.sim.connector(), clock=self.clock, pages=pages)

    def register(self, *repos):
        for rid in repos:
            owner = self.sim.owners[rid]
            ins = self.sim.installs[owner]
            uid = 1102 if owner == 1102 else 1101
            it = Installation(ins["id"], owner, ins["account"]["login"], ins["account"]["type"])
            proof = GitHub(self.cfg)._repo(self.sim.repo(uid, owner, rid), it)
            registry.register(self.path, self.now, uid, proof, server.Defaults().model_dump_json())

    def fire(self, event, body, delivery=None):
        return demo.signed(self.receiver, event, body, delivery)

    def drain(self):
        for _ in range(80):
            if not self.worker.step():
                return
        self.fail("Worker did not reach idle")

    def one(self, sql, *args):
        with registry.connection(self.path) as db:
            return db.execute(sql, args).fetchone()[0]

    def snap(self, rid):
        with registry.connection(self.path) as db:
            return control.snapshot(db, rid, self.now)

    def file(self, rid):
        return worker.location(self.data, self.one("SELECT storage FROM sources WHERE repo=?", rid))

    def expected(self, rid):
        # Recount independently from the mock GitHub objects, including orphan history.
        graph = self.sim.graphs[rid].objects
        days = [0] * 365
        today = datetime.fromtimestamp(self.now, control.ZONE).date()
        for row in graph.values():
            parents = row["parents"]
            if len(parents) > 1 or (row["author"] or {}).get("type") == "Bot":
                continue
            before = (
                graph[parents[0]["sha"]]["commit"]["tree"]["sha"]
                if parents
                else "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
            )
            if row["commit"]["tree"]["sha"] == before:
                continue
            dt = datetime.fromisoformat(row["commit"]["author"]["date"])
            age = (today - dt.astimezone(control.ZONE).date()).days
            if 0 <= age <= 364:
                days[364 - age] += 1
        self.assertEqual(self.snap(rid)["counts"], days)
        return sum(days)


class History(Sandbox):
    def test_shared_shas_same_branches_separate_data_and_empty_repository(self):
        self.register(101, 102, 103, 201)
        self.drain()
        self.assertEqual([self.expected(r) for r in (101, 102, 103, 201)], [104, 105, 105, 0])
        self.assertEqual(self.snap(201)["state"], "empty")
        self.assertEqual(len(set(self.file(r) for r in (101, 102, 103, 201))), 4)
        self.assertEqual(len(list(self.data.glob("*.sqlite3"))), 4)
        common = self.sim.graphs[101].refs["release"]
        for rid in (101, 102, 103):
            with registry.connection(self.file(rid)) as db:
                self.assertEqual(
                    db.execute("SELECT repo FROM commits WHERE sha=?", (common,)).fetchone()[0], rid
                )
            self.assertNotIn(b"fixture-raw", self.file(rid).read_bytes())
        self.assertFalse(self.sim.bearers)
        for iid, body in self.sim.grants:
            if "contents" in body["permissions"]:
                self.assertEqual(len(body["repository_ids"]), 1)
                self.assertEqual(self.sim.owners[body["repository_ids"][0]] + 3000, iid)
            else:
                self.assertEqual(body, {"permissions": {"metadata": "read"}})
        self.fire("push", self.sim.push(201))
        self.drain()
        self.assertEqual(self.expected(201), 1)
        self.assertEqual(self.snap(201)["state"], "ready")

    def test_push_during_initial_read_redelivery_and_force_push(self):
        self.register(101, 102)
        self.worker = self.restart(1)
        self.worker.step()
        self.assertEqual(self.snap(101)["state"], "collecting")
        first = self.sim.push(101)
        self.assertEqual(self.fire("push", first, b"a"), 202)
        self.assertEqual(self.fire("push", first, b"a"), 200)
        forced = self.sim.push(101, force=True)
        self.assertEqual(self.fire("push", forced, b"a"), 409)
        self.assertEqual(self.fire("push", forced, b"b"), 202)
        self.assertEqual(self.one("SELECT count(*) FROM work WHERE kind='push'"), 2)
        self.assertEqual(self.one("SELECT conflicts FROM receipts WHERE delivery='a'"), 1)
        self.worker.step()
        self.assertTrue(self.file(102).exists())  # Other source gets a turn before A completes.
        self.drain()
        self.assertEqual(self.expected(101), 106)
        self.assertEqual(self.expected(102), 105)
        self.assertEqual(self.fire("push", first, b"a"), 200)
        self.assertFalse(self.worker.step())

    def test_polling_recovers_missed_push_rename_and_blocks_transfers(self):
        self.register(101, 102)
        self.drain()
        self.sim.push(101)
        self.sim.repos[2201][101] = "renamed"
        self.now += 899
        self.assertFalse(self.worker.step())
        self.now += 1
        self.drain()
        self.expected(101)
        self.assertEqual(
            self.one("SELECT full_name FROM repositories WHERE repo=101"), "PixelCrew/renamed"
        )
        self.sim.repos[2201].pop(101)
        self.now += 900
        self.drain()
        self.assertEqual(self.snap(101), {"state": "held"})
        self.expected(102)

    def test_unconfirmed_token_release_waits_only_for_its_repository(self):
        self.register(101, 102)

        def lost_release(req, normal):
            if req.method == "DELETE" and self.sim.grants[-1][1].get("repository_ids") == [101]:
                return httpx.Response(503)
            return normal

        self.sim.filter = lost_release
        self.drain()
        self.assertNotIn("counts", self.snap(101))
        self.sim.filter = None
        self.now += 3
        self.drain()
        self.assertEqual(self.one("SELECT failure FROM sources WHERE repo=101"), "release")
        self.assertEqual(self.one("SELECT count(*) FROM cooldown"), 0)
        self.fire("push", self.sim.push(102))
        self.drain()
        self.assertEqual(self.expected(102), 106)
        self.assertNotIn("counts", self.snap(101))
        self.now += 3600
        self.drain()
        self.expected(101)

    def test_installation_cooldown_and_restart_resumes_saved_page(self):
        self.register(101, 102, 103)

        def limited(req, normal):
            if req.url.path.endswith("moon-garden/commits") and req.url.params["page"] == "2":
                return httpx.Response(429, headers={"Retry-After": "60"})
            return normal

        self.sim.filter = limited
        self.drain()
        self.assertEqual(
            [self.snap(r)["state"] for r in (101, 102, 103)], ["limited", "limited", "ready"]
        )
        self.assertFalse(self.file(102).exists())
        self.sim.filter = None
        self.sim.history_reads.clear()
        self.worker = self.restart()
        self.now += 59
        self.drain()
        self.assertEqual(self.snap(101)["state"], "limited")
        self.now += 1
        self.drain()
        calls = [
            q["page"]
            for rid, path, q in self.sim.history_reads
            if rid == 101 and path.endswith("/commits")
        ]
        self.assertEqual(calls[0], "2")
        self.expected(101)
        self.expected(102)

    def test_mismatch_never_publishes_and_other_repositories_continue(self):
        self.register(101, 102)

        def inconsistent(req, normal):
            if req.url.path.endswith("moon-garden/commits") and req.url.params["per_page"] == "97":
                rows = normal.json()
                rows[0]["commit"]["tree"]["sha"] = "a" * 40
                return httpx.Response(200, json=rows, headers={"content-type": "application/json"})
            return normal

        self.sim.filter = inconsistent
        for _ in range(5):
            self.drain()
            self.now += 35
        self.assertEqual(self.snap(101)["state"], "failed")
        self.assertNotIn("counts", self.snap(101))
        self.expected(102)
        self.sim.filter = None
        self.assertEqual(self.worker.retry(101), 1)
        self.drain()
        self.expected(101)

    def test_expired_lease_and_crash_after_local_commit(self):
        self.register(101)
        with registry.write(self.path) as db:
            old = control.claim(db, self.now)
            self.assertIsNone(control.claim(db, self.now))
        self.now += 91
        with self.assertRaises(control.Stale):
            self.worker.pulse(old)
        with patch("h3.control.finish", side_effect=RuntimeError("simulated interruption")):
            with self.assertRaises(RuntimeError):
                self.worker.step()
        self.assertNotIn("counts", self.snap(101))
        self.now += 91
        self.worker = self.restart()
        self.drain()
        self.assertEqual(self.expected(101), 104)
        self.assertEqual(self.snap(101)["version"], 1)
        self.assertEqual(self.one("SELECT count(*) FROM work WHERE status='done'"), 1)

    def test_restart_requires_fresh_check_then_two_polls_and_korean_midnight(self):
        self.register(101, 102)
        self.drain()
        self.worker = self.restart()
        self.worker.step()
        self.assertNotIn("counts", self.snap(102))
        self.drain()
        midnight = (
            datetime.fromtimestamp(self.now, control.ZONE)
            .replace(hour=0, minute=0, second=0, microsecond=0)
            .timestamp()
        )
        for at in (midnight - 1, midnight):
            self.sim.push(102, at=at)
            self.now += 900
            self.drain()
            self.expected(101)
            self.expected(102)
        self.assertEqual(self.one("SELECT count(*) FROM work WHERE kind='poll' AND status='done'"), 6)

    def test_no_counts_on_stale_worker_lag_or_old_permission_check(self):
        self.register(101)
        self.drain()
        self.now += 91
        self.assertEqual(self.snap(101)["state"], "offline")
        self.worker.step()
        self.fire("push", self.sim.push(101))
        self.now += 301
        with registry.write(self.path) as db:
            control.schedule(db, self.now, False)
        self.assertEqual(self.snap(101)["state"], "delayed")
        self.drain()
        self.now += 991
        with registry.write(self.path) as db:
            control.schedule(db, self.now, False)
        self.assertEqual(self.snap(101)["state"], "stale")
        self.assertNotIn("counts", self.snap(101))


class Permissions(Sandbox):
    def test_scope_change_in_push_immediately_holds_only_target(self):
        self.register(101, 102)
        self.drain()
        event = self.sim.push(101)
        event["repository"]["visibility"] = "public"
        self.assertEqual(self.fire("push", event), 200)
        self.assertEqual(self.snap(101)["state"], "held")
        self.assertFalse(self.worker.step())
        self.expected(102)

    def test_removal_mid_read_cancels_inflight_and_waiting_push(self):
        self.register(101, 102, 103)
        self.fire("push", self.sim.push(101))

        def interrupt(req, normal):
            if req.url.path.endswith("moon-garden/commits"):
                self.sim.filter = None
                self.fire("installation_repositories", self.sim.selection(101, True))
            return normal

        self.sim.filter = interrupt
        self.drain()
        self.assertEqual(self.snap(101), {"state": "held"})
        self.assertEqual(self.one("SELECT count(*) FROM work WHERE repo=101 AND status='cancelled'"), 2)
        self.assertEqual(self.one("SELECT generation FROM repositories WHERE repo=101"), 2)
        self.expected(102)
        self.expected(103)
        self.assertFalse(self.sim.bearers)
        self.fire("installation_repositories", self.sim.selection(101, False))
        self.assertFalse(self.worker.step())
        self.assertEqual(self.snap(101), {"state": "held"})

    def test_install_suspend_ambiguous_selection_and_unknown_registration(self):
        self.register(101, 102, 103)
        self.drain()
        self.fire("push", self.sim.push(201))
        self.assertFalse(self.file(101) == self.file(102))
        self.assertEqual(self.one("SELECT count(*) FROM work WHERE repo=201"), 0)
        payload = dict(
            action="added",
            installation={"id": 5201},
            repository_selection="selected",
            repositories_added=[{"id": 777}],
            repositories_removed=[],
        )
        self.fire("installation_repositories", payload)
        self.expected(101)
        self.expected(102)
        self.fire("installation_repositories", dict(payload, action="removed", repositories_added=[]))
        self.assertEqual([self.snap(i)["state"] for i in (101, 102, 103)], ["held", "held", "ready"])
        self.fire("installation", dict(action="suspend", installation={"id": 4101}))
        self.fire("installation", dict(action="unsuspend", installation={"id": 4101}))
        self.assertEqual(self.snap(103)["state"], "held")

    def test_revocation_after_source_commit_beats_publication(self):
        self.register(102)
        original = self.worker.collect

        def racing(job):
            result = original(job)
            self.fire("installation", dict(action="deleted", installation={"id": 5201}))
            return result

        with patch.object(self.worker, "collect", racing):
            self.worker.step()
        self.assertEqual(self.snap(102), {"state": "held"})
        self.assertIsNone(self.one("SELECT totals FROM sources WHERE repo=102"))

    def test_selection_paginated_and_history_token_overgrant(self):
        self.register(101, 103)
        self.sim.repos[2201] = {**{i: "other-" + str(i) for i in range(500, 600)}, 101: "moon-garden"}

        def excessive(req, normal):
            if req.method == "POST" and json.loads(req.content).get("repository_ids") == [101]:
                return httpx.Response(
                    201, json=dict(**normal.json(), repositories=[{"id": 101}, {"id": 102}])
                )
            return normal

        self.sim.filter = excessive
        self.drain()
        self.assertTrue(any(b.get("repository_ids") == [101] for _, b in self.sim.grants))
        self.assertFalse(any(rid == 101 for rid, _, _ in self.sim.history_reads))
        self.assertEqual(self.snap(101)["state"], "held")
        self.assertFalse(self.sim.bearers)
        self.expected(103)

    def test_changed_installation_permissions_hold_only_that_installation(self):
        self.register(101, 102, 103)
        self.sim.installs[2201]["permissions"]["contents"] = "write"
        self.drain()
        self.assertEqual([self.snap(r)["state"] for r in (101, 102, 103)], ["held", "held", "ready"])
        self.assertFalse(any(iid == 5201 for iid, _ in self.sim.grants))
        self.assertEqual(self.one("SELECT count(*) FROM memberships WHERE role='suspended'"), 2)

    def test_same_manager_in_two_repos_and_another_manager_survives_revocation(self):
        self.register(101, 102, 103)
        with registry.write(self.path) as db:
            db.execute("INSERT INTO memberships(repo,uid,role) VALUES(102,1102,'admin')")
        self.drain()
        self.fire(
            "member",
            dict(
                action="removed", installation={"id": 5201}, repository={"id": 101}, member={"id": 1101}
            ),
        )
        self.assertEqual(self.snap(101)["state"], "held")
        self.expected(102)
        self.expected(103)
        self.fire("github_app_authorization", dict(action="revoked", sender={"id": 1101}))
        self.assertEqual(self.snap(103)["state"], "held")
        self.expected(102)
        self.assertEqual(self.one("SELECT uid FROM memberships WHERE role='admin'"), 1102)


class Archive(Sandbox):
    def test_qualified_backup_quarantined_restore_and_tampering(self):
        self.register(101, 102, 103, 201)
        self.drain()
        self.fire("push", self.sim.push(102))
        key = Fernet.generate_key()
        file = self.root / "history.fernet"
        recovery.backup(self.path, self.data, file, key)
        self.assertNotIn(b"SQLite format", file.read_bytes())
        self.assertNotIn(b"moon-garden", file.read_bytes())
        self.fire("installation", dict(action="deleted", installation={"id": 5201}))
        dest = self.root / "audit"
        totals = recovery.restore(file, dest, key)
        self.assertEqual(totals, {101: 104, 102: 105, 103: 105, 201: 0})
        self.assertEqual(self.snap(102), {"state": "held"})
        with self.assertRaises(FileExistsError):
            recovery.restore(file, dest, key)
        with self.assertRaises(ValueError):
            registry.migrate(dest / "control.sqlite3", self.cfg)
        with registry.connection(dest / "control.sqlite3") as db:
            self.assertEqual(control.snapshot(db, 102, self.now), {"state": "held"})
            with self.assertRaises(control.Stale):
                control.claim(db, self.now)
        with self.assertRaises(InvalidToken):
            recovery.restore(file, self.root / "invalid", Fernet.generate_key())
        file.write_bytes(file.read_bytes()[:-15])
        with self.assertRaises(InvalidToken):
            recovery.restore(file, self.root / "invalid", key)
        self.assertFalse((self.root / "invalid").exists())

    def test_no_snapshot_during_claim_or_after_db_substitution(self):
        self.register(101, 102)
        self.drain()
        self.fire("push", self.sim.push(102))
        with registry.write(self.path) as db:
            control.claim(db, self.now)
        file = self.root / "bad.fernet"
        with self.assertRaises(control.Stale):
            recovery.backup(self.path, self.data, file, Fernet.generate_key())
        self.now += 91
        self.drain()
        self.file(101).write_bytes(self.file(102).read_bytes())
        with self.assertRaises(worker.SourceError):
            recovery.backup(self.path, self.data, file, Fernet.generate_key())
        self.assertFalse(file.exists())


class Routes(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.clock = lambda: 1800000000
        self.app = demo.create_demo(self.root, clock=self.clock)
        self.local = self.app.state.demo
        origin = self.local.sim.config.origin
        self.c = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url=origin, headers={"origin": origin}
        )
        self.h = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.local.receiver),
            base_url="https://h3.example.invalid",
        )
        self.addAsyncCleanup(self.c.aclose)
        self.addAsyncCleanup(self.h.aclose)

    async def login(self, *, before_return=None):
        html = (await self.c.get("/auth/github", follow_redirects=True)).text
        choice = next(x for x in re.findall('href="(/demo/return[^"]+)"', html) if "uid=1101" in x)
        location = (await self.c.get(choice)).headers["location"]
        if before_return:
            before_return()
        response = await self.c.get(location)
        if before_return:
            self.assertEqual(response.headers["location"], "/#login-error")
            return
        self.assertEqual(response.headers["location"], "/")
        session = (await self.c.get("/api/session")).json()
        self.assertTrue(session["ingestion"])
        self.assertIn("h3_local_session", self.c.cookies)
        self.assertNotIn("h2_local_session", self.c.cookies)
        self.c.headers["x-csrf-token"] = session["csrf"]

    async def register(self):
        await self.login()
        result = await self.c.post(
            "/api/repositories", json={"installation_id": "5201", "repository_id": "102"}
        )
        self.assertEqual(result.status_code, 200)
        while self.local.worker.step():
            pass

    async def test_authorization_revocation_closes_live_and_pending_logins(self):
        def revoke():
            demo.signed(
                self.local.receiver,
                "github_app_authorization",
                {"action": "revoked", "sender": {"id": 1101}},
            )

        await self.register()
        revoke()
        self.assertEqual((await self.c.get("/api/repositories")).status_code, 401)
        await self.login(before_return=revoke)
        await self.login()
        view = (await self.c.get("/api/repositories")).json()["items"][0]
        self.assertEqual(view["role"], "suspended")
        self.assertNotIn("collection", view)

    async def test_webhook_boundary_signatures_and_no_receiver_on_management(self):
        await self.register()
        path = "/hooks/github"
        raw = json.dumps(self.local.sim.push(102)).encode()

        def headers(data):
            return {
                "content-type": "application/json",
                "X-GitHub-Event": "push",
                "X-GitHub-Delivery": "wire",
                "X-Hub-Signature-256": "sha256="
                + hmac.digest(self.local.receiver.key, data, "sha256").hex(),
            }

        async def send(url, body, h):
            return (await self.h.post(url, content=body, headers=h)).status_code

        valid = headers(raw)
        self.assertEqual(await send(path, raw + b" ", valid), 401)
        self.assertEqual(await send(path + "?x=1", raw, valid), 404)
        self.assertEqual(await send(path, raw, dict(valid, host="other.invalid")), 404)
        self.assertEqual(await send(path, raw, list(valid.items()) + [("X-GitHub-Event", "ping")]), 400)
        self.assertEqual(
            await send(path, raw, {**valid, "content-length": str(hooks.MAX_BODY + 1)}), 413
        )
        invalid = b'{"installation":{"id":1,"id":2}}'
        self.assertEqual(await send(path, invalid, headers(invalid)), 400)
        other = json.dumps({"installation": {"id": 5201, "app_id": 77}}).encode()
        self.assertEqual(await send(path, other, headers(other)), 403)
        self.assertEqual(await send(path, raw, valid), 202)
        self.assertEqual(await send(path, raw, valid), 200)
        self.assertEqual((await self.c.post(path, content=raw, headers=valid)).status_code, 404)
        self.assertNotIn(raw, self.local.path.read_bytes())

    async def test_dashboard_push_explicit_restore_and_reconnect(self):
        await self.register()
        detail = "/api/repositories/102"
        mock = "/api/demo/repositories/102/"
        view = (await self.c.get(detail)).json()
        self.assertEqual(view["collection"]["total"], 105)
        self.assertEqual(len(view["collection"]["recent"]), 14)
        self.assertEqual((await self.c.post(mock + "push", json={})).status_code, 200)
        self.local.worker.step()
        self.assertEqual((await self.c.get(detail)).json()["collection"]["total"], 106)
        self.assertEqual((await self.c.post(mock + "cycle", json={})).status_code, 200)
        self.assertEqual((await self.c.get(detail)).status_code, 403)
        self.assertEqual((await self.c.post(mock + "push", json={})).status_code, 403)
        row = (await self.c.get("/api/repositories")).json()["items"][0]
        self.assertEqual(row["role"], "suspended")
        self.assertEqual(
            (await self.c.post(detail + "/restore", json={"version": row["version"]})).status_code, 200
        )
        self.assertNotIn("total", (await self.c.get(detail)).json()["collection"])
        restored = demo.create_demo(self.root, clock=self.clock).state.demo
        while restored.worker.step():
            pass
        current = (await self.c.get(detail)).json()
        self.assertEqual(current["collection"]["total"], 106)
        self.assertEqual(
            (
                await self.c.post(detail + "/disconnect", json={"version": current["version"]})
            ).status_code,
            200,
        )
        self.assertEqual((await self.c.get(detail)).status_code, 404)
        await self.register()
        self.assertEqual(len(list((self.root / "data").glob("*.sqlite3"))), 2)
