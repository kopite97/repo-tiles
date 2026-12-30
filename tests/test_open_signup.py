"""Self-service flows with in-process HTTP, synthetic users and a temporary H5 registry."""
from dataclasses import asdict, replace
import json
import asyncio
from cryptography.fernet import Fernet
from h3 import control, recovery
from production.receiver import Rejected
from pathlib import Path
import re
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx

from github_pilot.contract import Denied
from github_pilot.fixture import fake_sign
from h2 import demo as identities, registry, server
from h2.github import GitHub
from h3 import demo, fixture, hooks
from h3.worker import Worker
from h4.demo import create_demo, MANAGE
from h5 import admin, config, ops, worker


class OpenSignup(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = self.root / "control.sqlite3"
        self.now = 1800000000
        self.clock = lambda: self.now
        self.sim = fixture.Simulator(self.clock)
        self.cfg = config.Settings(
            "a"*32, 5001, self.sim.config.slug, self.sim.config.client_id,
            frozenset(), frozenset({9000}), "admin.example.invalid", "view.example.invalid",
            "hooks.example.invalid", "b"*64, True, (), open_signup=True,
            launch=config.Launch(1, 2100000000, login="public", general=True, discover=True,
                                 register=True, history=True, receive=True, publish=True),
        )
        self.sim.config = replace(self.sim.config, origin=self.cfg.origin,
                                  open_signup=True, allowed=frozenset())
        ops.initialize(self.path, self.cfg)
        self.enterContext(patch.object(config, "CONTROL", self.path))
        with (patch.object(config, "read", return_value=self.cfg),
              patch.object(config, "verify", side_effect=lambda cfg: config.bound(self.db, cfg)),
              patch.object(config, "credential", return_value=self.sim.config.client_secret.encode()),
              patch.object(server, "GitHub", side_effect=lambda app: GitHub(app, self.transport()))):
            self.db = self.enterContext(registry.connection(self.path, readonly=True))
            self.app = admin.build()
        self.a, self.b = await self.client(), await self.client()
        self.receiver = hooks.Receiver(self.path, 5001, b"x"*32, self.cfg.hooks,
                                       clock=self.clock, policy=self.cfg)
        self.filter = lambda req, result: result

    def transport(self):
        return httpx.MockTransport(lambda req: self.filter(req, self.sim(req)))

    async def client(self, app=None, origin=None):
        base = origin or self.cfg.origin
        return await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app or self.app), base_url=base, headers={"Origin":base}
        ))

    def scalar(self, sql):
        return self.db.execute(sql).fetchone()[0]

    async def login(self, client, uid, *, install=True, denied=False):
        start = await client.get("/auth/github")
        params = parse_qs(urlsplit(start.headers["location"]).query)
        code = self.sim.code(uid, params["code_challenge"][0])
        result = await client.get("/auth/callback", params={"state":params["state"][0], "code":code})
        if denied:
            self.assertEqual(result.headers["location"], "/#login-error")
            return
        self.assertEqual(result.headers["location"], "/")
        info = (await client.get("/api/session")).json()
        self.assertEqual(info["user"]["id"], str(uid))
        if install:
            self.assertEqual(info["install"], "https://github.com/apps/"+self.cfg.slug+"/installations/new")
        else:
            self.assertFalse(info["discovery"])
            self.assertNotIn("install", info)
        client.headers["x-csrf-token"] = info["csrf"]

    async def connect(self, client, rid, iid=5201, status=200, **fields):
        data = dict(repository_id=str(rid), installation_id=str(iid), consent=True, history=True)
        reply = await client.post("/api/repositories", json={**data, **fields})
        self.assertEqual(reply.status_code, status, reply.text)
        return reply.json()

    async def test_previously_unknown_id_and_renamed_login(self):
        # Synthetic OAuth identities added after initialization, absent from all pilot lists.
        self.sim.installs.clear()
        with patch.dict(identities.USERS, {56789:"third-account", 86789:"another"}):
            await self.login(self.a, 56789)
            identities.USERS[56789] = "after-rename"
            await self.login(self.a, 56789)
            identities.USERS[86789] = "third-account"
            await self.login(self.b, 86789)
            self.assertEqual(self.scalar("SELECT count(*) FROM accounts"), 2)
            self.assertEqual(self.scalar("SELECT login FROM accounts WHERE uid=56789"), "after-rename")
            self.assertEqual(self.scalar("SELECT count(*) FROM memberships"), 0)

    async def test_github_issuer_only_on_callback_before_exchange(self):
        start = await self.a.get("/auth/github")
        params = parse_qs(urlsplit(start.headers["location"]).query)
        code = self.sim.code(1101, params["code_challenge"][0])
        flow = [("code", code), ("state", params["state"][0])]
        issuer = ("iss", "https://github.com/login/oauth")
        for extra in ([("iss", "")], [("iss", "https://github.com")],
                      [("iss", "https://github.com.invalid/login/oauth")],
                      [issuer, issuer], [issuer, ("unexpected", "1")]):
            rejected = await self.a.get("/auth/callback", params=flow + extra)
            self.assertEqual(rejected.status_code, 403)
            self.assertEqual(rejected.headers["cache-control"], "no-store")
            self.assertEqual(rejected.headers["referrer-policy"], "no-referrer")
        self.assertEqual((await self.a.get("/auth/setup", params=[issuer])).status_code, 403)
        self.assertEqual(self.scalar("SELECT count(*) FROM accounts"), 0)
        result = await self.a.get("/auth/callback", params=flow + [issuer])
        self.assertEqual(result.headers["location"], "/")
        self.assertEqual(self.scalar("SELECT count(*) FROM accounts"), 1)
        self.assertEqual(self.scalar("SELECT count(*) FROM work"), 0)

    async def test_first_login_and_return_do_not_enroll_or_collect(self):
        self.sim.installs.clear()
        self.assertTrue((await self.a.get("/api/session")).json()["open_signup"])
        self.assertEqual((await self.a.get("/api/repositories")).status_code, 401)
        await self.login(self.a, 1101)
        await self.login(self.a, 1101)
        self.assertEqual(self.scalar("SELECT count(*) FROM accounts"), 1)
        self.assertEqual((await self.a.get("/api/github/installations")).json(), [])
        reply = await self.a.get("/auth/setup?setup_action=request")
        self.assertEqual(reply.headers["location"], "/#pending")
        reply = await self.a.get("/auth/setup?installation_id=5201")
        self.assertEqual(reply.headers["location"], "/#setup-error")
        await self.connect(self.a, 101, status=403)
        for table in ("connection_consent", "repositories", "sources", "work", "widgets"):
            self.assertEqual(self.scalar(f"SELECT count(*) FROM {table}"), 0)
        self.assertFalse(self.sim.grants)

    async def test_admin_detail_required_even_if_list_says_admin(self):
        await self.login(self.b, 1102)
        url = "/api/github/installations/5201/repositories"
        def optimistic(req, result):
            if req.url.path == "/user/installations/5201/repositories":
                obj = result.json()
                for r in obj["repositories"]:
                    r["permissions"]["admin"] = True
                return httpx.Response(200, json=obj)
            return result
        self.filter = optimistic
        reply = await self.b.get(url)
        self.assertNotIn("moon-garden", reply.text)
        self.assertEqual([r["id"] for r in reply.json()["items"]], ["102"])
        await self.connect(self.b, 101, status=403)
        await self.connect(self.b, 103, 4101, status=403)
        await self.connect(self.b, 102, 4102, status=403)
        self.sim.revoked.add((1102, 102))
        await self.connect(self.b, 102, status=403)
        self.assertEqual(self.scalar("SELECT count(*) FROM connection_consent"), 0)

    async def test_missing_admin_flag_or_changed_detail_never_grants_access(self):
        await self.login(self.a, 1101)
        for update in (dict(permissions={}), dict(permissions={"admin":1}), dict(id=5555),
                       dict(owner={"id":2202}), dict(visibility="public",private=False)):
            def changed(req, result):
                if req.url.path == "/repos/PixelCrew/moon-garden":
                    return httpx.Response(200, json={**result.json(), **update})
                return result
            self.filter = changed
            rows = await self.a.get("/api/github/installations/5201/repositories")
            self.assertEqual([r["id"] for r in rows.json()["items"]], ["102"])
            await self.connect(self.a, 101, status=403)
        self.assertEqual(self.scalar("SELECT count(*) FROM sources"), 0)

    async def test_installation_filters_and_protected_ids(self):
        await self.login(self.a, 1101)
        self.sim.repos[2201][9000] = "protected"
        url = "/api/github/installations/5201/repositories"
        self.assertNotIn("protected", (await self.a.get(url)).text)
        await self.connect(self.a, 9000, status=403)
        with registry.write(self.path) as db, self.assertRaises(sqlite3.IntegrityError):
            db.execute("INSERT INTO connection_consent VALUES(9000,2201,5201,1101,1)")
        original = self.sim.installs[2201]
        for update in (dict(suspended_at="now"), dict(repository_selection="all"),
                       dict(permissions={"contents":"write"}), dict(app_id=42)):
            self.sim.installs[2201] = dict(original, **update)
            self.assertEqual((await self.a.get(url)).status_code, 403)
            await self.connect(self.a, 101, status=403)

    async def test_paginated_confirmation_and_transient_error(self):
        await self.login(self.a, 1101)
        self.sim.repos[2201].update({i:str(i) for i in range(501, 523)})
        url = "/api/github/installations/5201/repositories"
        first = (await self.a.get(url)).json()
        self.assertTrue(first["more"])
        self.assertEqual(len(first["items"]), 20)
        second = (await self.a.get(url+"?page=2")).json()
        self.assertFalse(second["more"])
        self.assertEqual(len(second["items"]), 4)
        self.filter = lambda r, result: (httpx.Response(429) if r.url.path.startswith("/repos/")
                                         else result)
        self.assertEqual((await self.a.get(url)).status_code, 503)
        await self.connect(self.a, 101, status=503)

    async def test_opt_in_csrf_idempotency_disconnect_and_reconnect(self):
        await self.login(self.a, 1101)
        result = await self.a.get("/auth/setup?installation_id=5201")
        self.assertEqual(result.headers["location"], "/#installed-5201")
        response = await self.a.post("/api/repositories", json=dict(repository_id="101",installation_id="5201"))
        self.assertEqual(response.status_code, 422)
        for invalid in (False, "true", 1, None):
            await self.connect(self.a, 101, status=422, consent=invalid)
        csrf = self.a.headers.pop("x-csrf-token")
        await self.connect(self.a, 101, status=403)
        self.a.headers["x-csrf-token"] = csrf
        self.assertTrue((await self.connect(self.a, 101))["created"])
        self.assertFalse((await self.connect(self.a, 101))["created"])
        self.assertEqual(self.scalar("SELECT count(*) FROM audit WHERE action='consent'"), 1)
        self.assertEqual(self.scalar("SELECT uid FROM connection_consent"), 1101)
        self.assertEqual(self.scalar("SELECT count(*) FROM widgets"), 0)
        self.assertTrue(self.cfg.permits(2201, 5201, 101, db=self.db, generation=1))
        result = await self.a.post("/api/repositories/101/disconnect",json={"version":1})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(self.scalar("SELECT count(*) FROM h6_scope"), 0)
        await self.connect(self.a, 101)
        self.assertFalse(self.cfg.permits(2201, 5201, 101, db=self.db, generation=1))
        self.assertTrue(self.cfg.permits(2201, 5201, 101, db=self.db, generation=3))

    async def test_two_admins_cannot_take_over_or_implicitly_join(self):
        await self.login(self.a, 1101)
        await self.login(self.b, 1102)
        await self.connect(self.a, 102)
        await self.connect(self.b, 201, 4102)
        await self.connect(self.b, 102, status=403)
        base = "/api/repositories/102"
        for url in (base, base+"/audit", base+"/widgets"):
            self.assertEqual((await self.b.get(url)).status_code, 404)
        self.assertEqual([r["id"] for r in (await self.b.get("/api/repositories")).json()["items"]], ["201"])
        result = await self.a.post(base+"/members/invite", json=dict(user_id="1102",version=1))
        self.assertEqual(result.status_code, 200)
        self.assertEqual((await self.b.get(base)).status_code, 403)
        self.assertEqual((await self.b.post(base+"/accept", json=dict(version=2))).status_code, 200)
        self.assertEqual((await self.b.get(base)).status_code, 200)
        demo.signed(self.receiver, "github_app_authorization", dict(action="revoked",sender={"id":1102}))
        self.assertEqual((await self.b.get(base)).status_code, 401)
        self.assertEqual((await self.a.get(base)).status_code, 200)
        self.assertEqual(self.scalar("SELECT status FROM repositories WHERE repo=201"), "held")

    async def test_unconnected_repo_not_collected_and_revocation_stops_reads(self):
        await self.login(self.a, 1101)
        await self.connect(self.a, 101)
        connector = worker.RemoteConnector(
            self.cfg, clock=self.clock, transport=lambda: httpx.MockTransport(self.sim.remote))
        connector.sign = fake_sign
        with self.assertRaises(Denied):
            with connector.open(dict(repo=102, owner=2201, installation=5201, generation=1)):
                self.fail("unexpected token scope")
        self.assertFalse(self.sim.grants)
        w = Worker(self.path, self.root / "sources", connector, clock=self.clock, pages=20)
        self.assertTrue(w.step())
        self.assertEqual({r[0] for r in self.sim.history_reads}, {101})
        self.assertFalse(self.sim.bearers)
        self.assertEqual(demo.signed(self.receiver, "push", self.sim.push(102)), 200)
        demo.signed(self.receiver, "installation_repositories", self.sim.selection(102, False))
        self.assertEqual(self.scalar("SELECT count(*) FROM work WHERE repo=102"), 0)
        self.assertEqual(self.scalar("SELECT status FROM repositories"), "registered")
        self.sim.history_reads.clear()
        self.sim.revoked.add((1101, 101))
        self.now += 900
        self.assertTrue(w.step())
        self.assertEqual(self.scalar("SELECT status FROM repositories"), "held")
        self.assertFalse(self.sim.history_reads)

    async def test_explicit_configuration_and_no_pilot_upgrade(self):
        raw = {**asdict(self.cfg), "allowed":[], "reserved":[9000]}
        path = self.root / "policy.json"
        path.write_text(json.dumps(raw))
        self.assertEqual(config.read(path), self.cfg)
        for extra in (dict(open_signup=1), dict(open_signup=False), dict(allowed=[1101]),
                      dict(targets=[[1,2,3]]), dict(reserved=[]), dict(installation_metadata_probe=False)):
            path.write_text(json.dumps({**raw, **extra}))
            with self.assertRaises(ValueError):
                config.read(path)
        pilot = replace(self.cfg, open_signup=False, launch=None, allowed=frozenset([1101]), targets=((1,2,3),))
        with self.assertRaises(ValueError):
            config.verify(pilot, self.path)
        with self.assertRaises(ValueError):
            registry.migrate(self.path, pilot)
        path = self.root / "pilot.db"
        ops.initialize(path, pilot)
        with self.assertRaises(ValueError):
            config.verify(self.cfg, path)
        with self.assertRaises(ValueError):
            registry.migrate(path, self.cfg)

    async def switch(self, plan):
        new = replace(self.cfg, launch=plan, installation_metadata_probe=plan.history,
                      spki_sha256="b"*64 if plan.history else None)
        ops.transition(self.path, self.cfg, new)
        with self.assertRaises(ValueError):
            config.verify(self.cfg, self.path)
        self.cfg = new
        with (patch.object(config, "read", return_value=new),
              patch.object(config, "verify", side_effect=lambda cfg: config.bound(self.db, cfg)),
              patch.object(config, "credential", return_value=self.sim.config.client_secret.encode()),
              patch.object(server, "GitHub", side_effect=lambda app: GitHub(app, self.transport()))):
            self.app = admin.build()
        self.a, self.b = await self.client(), await self.client()

    def runner(self):
        connector = worker.RemoteConnector(
            self.cfg, clock=self.clock, transport=lambda: httpx.MockTransport(self.sim.remote))
        connector.sign = fake_sign
        return Worker(self.path, self.root/"data", connector, clock=self.clock, pages=20)

    async def test_private_invites_revalidate_id_and_revoke(self):
        plan = config.Launch(2, 2100000000, login="invited", operators=(1101,), general=True,
                             discover=True, register=True, history=True, receive=True, publish=True,
                             persistent=True)
        await self.switch(plan)
        await self.login(self.b, 1102, denied=True)
        self.assertEqual(self.scalar("SELECT count(*) FROM accounts"), 0)
        await self.login(self.a, 1101)
        self.assertTrue((await self.a.get("/api/session")).json()["manage_invites"])
        url = "/api/invitations"
        self.filter = lambda req, result: (httpx.Response(200, json=identities.user(1102))
                                          if req.url.path == "/users/jun" else result)
        self.assertEqual((await self.a.post(url,json={"login":"jun"})).json()["id"], "1102")
        self.assertEqual((await self.a.get(url)).json(), [])
        self.assertEqual((await self.a.post(url,json={"login":"jun","user_id":"1103"})).status_code,409)
        self.assertEqual((await self.a.post(url,json={"login":"jun","user_id":"1102"})).status_code,200)
        await self.login(self.b, 1102)
        self.assertEqual((await self.b.get(url)).status_code,403)
        self.assertEqual((await self.b.post(url,json={"login":"jun"})).status_code,403)
        self.assertEqual((await self.b.post(url+"/revoke",json={"user_id":"1101"})).status_code,403)
        self.assertEqual([x["id"] for x in (await self.b.get("/api/github/installations")).json()],["4102"])
        await self.connect(self.b, 102, status=403)
        await self.connect(self.b, 201, 4102)
        self.assertEqual((await self.a.get("/api/repositories/201/widgets")).status_code,404)
        self.assertEqual(self.scalar("SELECT count(*) FROM h6_collectible"),1)
        self.assertEqual((await self.a.post(url+"/revoke",json={"user_id":"1102"})).status_code,200)
        self.assertEqual((await self.b.get("/api/repositories")).status_code,401)
        await self.login(self.b, 1102, denied=True)
        self.assertEqual(self.scalar("SELECT count(*) FROM h6_collectible"),0)
        self.assertEqual(self.scalar("SELECT count(*) FROM memberships"),0)
        self.assertEqual(self.scalar("SELECT count(*) FROM work WHERE status='queued'"),0)

    async def test_widget_editing_is_owner_only(self):
        plan = config.Launch(2, 2100000000, login="invited", operators=(1101,), general=True,
                             discover=True, register=True, history=True, receive=True, publish=True,
                             persistent=True)
        await self.switch(plan)
        await self.login(self.a, 1101)
        url = "/api/invitations"
        self.filter = lambda req, result: (httpx.Response(200, json=identities.user(1102))
                                          if req.url.path == "/users/jun" else result)
        self.assertEqual((await self.a.post(url,json={"login":"jun","user_id":"1102"})).status_code,200)
        await self.login(self.b, 1102)
        await self.connect(self.b, 201, 4102)
        # Even the invitation operator cannot change another personal account's widgets.
        for owner, outsider, rid in ((self.b, self.a, 201), (self.a, self.b, 103)):
            if rid == 103:
                await self.connect(owner, 103, 4101)
            url_repo = f"/api/repositories/{rid}/widgets"
            self.assertEqual((await outsider.get(url_repo)).status_code, 404)
            command = {"request_id": "a"*32}
            self.assertEqual((await outsider.post(url_repo, json=command)).status_code, 404)
            self.assertEqual((await owner.post(url_repo, json=command)).status_code, 200)
            wid, draft = self.db.execute("SELECT id,draft FROM widgets WHERE repo=?", (rid,)).fetchone()
            base = "/api/widgets/" + wid
            command = {"request_id":"b"*32, "version":1}
            self.assertEqual((await outsider.get(base+"/history")).status_code, 404)
            self.assertEqual((await outsider.patch(base+"/draft", json=dict(command,draft=json.loads(draft)))).status_code, 404)
            for action in ("publish", "pause", "rotate", "archive"):
                self.assertEqual((await outsider.post(base+"/"+action,json=command)).status_code,404)

    async def test_invited_widget_requires_ongoing_consent_and_proof(self):
        from h5 import reader, ipc
        import time
        self.now = int(time.time())
        await self.switch(config.Launch(2,2100000000,login="invited",operators=(1101,),general=True,
                          discover=True,register=True,history=True,receive=True,publish=True,persistent=True))
        await self.login(self.a,1101)
        await self.connect(self.a,103,4101)
        w = self.runner()
        for _ in range(40):
            if not w.step():
                break
        response = await self.a.post("/api/repositories/103/widgets",json={"request_id":"1"*32})
        self.assertEqual(response.status_code,200,response.text)
        wid = self.scalar("SELECT id FROM widgets")
        limit = json.loads(self.scalar("SELECT draft FROM widgets"))["style"]["limit"]
        endpoint = "/api/widgets/"+wid+"/publish"
        result = await self.a.post(endpoint,json={"version":1,"request_id":"2"*32,"confirmed_limit":limit})
        self.assertEqual(result.status_code,200,result.text)
        key = self.scalar("SELECT key FROM addresses").encode()
        self.assertTrue(reader.answer(self.path,key,self.now,self.cfg).startswith(ipc.OK))
        with self.assertRaises(RuntimeError):
            reader.answer(self.path,key,self.now+900,self.cfg)
        with registry.write(self.path) as db:
            db.execute("DELETE FROM h6_publications")
        await self.a.post(endpoint,json={"version":1,"request_id":"2"*32,"confirmed_limit":limit})
        self.assertEqual(reader.answer(self.path,key,self.now,self.cfg),ipc.MISSING)

    async def test_keyless_and_disabled_stages(self):
        with self.assertRaises(ValueError):
            replace(self.cfg, launch=None)
        await self.switch(config.Launch(2, 0))
        self.assertEqual((await self.a.get("/auth/github")).status_code, 403)
        await self.switch(config.Launch(3, 2100000000, login="operators", operators=(1101,)))
        await self.login(self.b, 1102, denied=True)
        self.assertEqual(self.scalar("SELECT count(*) FROM accounts"), 0)
        await self.login(self.a, 1101, install=False)
        await self.switch(config.Launch(4, 2100000000, login="public"))
        await self.login(self.b, 1102, install=False)
        self.assertFalse(self.cfg.collection_enabled)
        self.assertIsNone(self.cfg.spki_sha256)
        self.assertEqual((await self.b.get("/api/github/installations")).status_code, 403)
        self.assertEqual((await self.b.get("/api/repositories")).json()["items"], [])
        await self.connect(self.b, 102, status=403)
        self.assertEqual(ops.status(self.path, self.cfg)["accounts"], 2)
        self.assertFalse(self.sim.grants)
        self.assertFalse(self.runner().step())

    async def test_scoped_install_and_separate_opt_in(self):
        plan = config.Launch(2, 2100000000, login="public", operators=(1101,),
                             scope=((1101,1101,4101,103),), discover=True)
        await self.switch(plan)
        await self.login(self.a, 1101)
        await self.login(self.b, 1102, install=False)
        self.assertEqual([r["id"] for r in (await self.a.get("/api/github/installations")).json()], ["4101"])
        self.assertEqual((await self.a.get("/api/github/installations/5201/repositories")).status_code, 403)
        await self.connect(self.a, 103, 4101, status=403, history=False)
        await self.switch(replace(plan, revision=3, register=True))
        await self.login(self.a, 1101)
        await self.connect(self.a, 103, 4101, status=403)
        await self.connect(self.a, 103, 4101, history=False)
        with registry.write(self.path) as db, self.assertRaises(sqlite3.IntegrityError):
            control.enqueue(db, 103, 1, "full", self.now)
        await self.switch(replace(plan, revision=4, history=True))
        await self.login(self.a, 1101)
        w = self.runner()
        self.assertFalse(w.step())
        self.assertFalse(self.sim.grants)
        url = "/api/repositories/103/history"
        self.assertEqual((await self.a.post(url,json=dict(version=1, consent=False))).status_code, 422)
        self.assertEqual((await self.a.post(url,json=dict(version=1, consent=True))).status_code, 200)
        self.assertTrue(w.step())
        self.assertTrue(self.sim.history_reads)
        self.assertEqual((await self.a.get("/api/repositories/103/widgets")).status_code, 403)
        self.assertEqual((await self.a.get("/studio")).status_code, 403)
        with self.assertRaises(Rejected) as error:
            demo.signed(self.receiver,"ping",dict(zen="hello"))
        self.assertEqual(error.exception.status, 403)

    async def test_real_concurrent_registration_and_limit(self):
        await self.login(self.a, 1101)
        await self.login(self.b, 1102)
        data = dict(repository_id="102", installation_id="5201", consent=True)
        responses = await asyncio.gather(*(c.post("/api/repositories", json=data) for c in (self.a,self.b)))
        self.assertEqual(sorted(r.status_code for r in responses), [200,403])
        winner = self.a if responses[0].status_code == 200 else self.b
        self.assertEqual(self.scalar("SELECT count(*) FROM memberships"), 1)
        self.sim.repos[2201].update({501:"one",502:"two",503:"three"})
        await self.connect(winner, 501)
        await self.connect(winner, 502, status=429)
        other = self.a if winner is self.b else self.b
        await self.connect(other, 502)
        await self.connect(other, 503, status=429)
        self.assertEqual(self.scalar("SELECT count(*) FROM connection_consent"), 3)

    async def test_halt_during_claim_and_restart(self):
        await self.login(self.a, 1101)
        await self.connect(self.a, 101)
        old = self.runner()
        with registry.write(self.path) as db:
            job = control.claim(db, self.now)
            control.enqueue(db, 101, 1, "poll", self.now)
            registry.halt(db, self.now)
        with self.assertRaises(control.Stale):
            old.collect(job)
        self.assertFalse(self.runner().step())
        self.assertFalse(self.sim.grants)
        self.assertEqual(ops.status(self.path,self.cfg)["active_work"], 0)
        self.assertEqual((await self.a.get("/api/session")).json()["login"], "off")
        await self.connect(self.a, 102, status=403)
        await self.switch(replace(self.cfg.launch, revision=2))
        self.assertFalse(old.step())
        self.assertFalse(self.runner().step())
        self.assertEqual(self.scalar("SELECT count(*) FROM work WHERE status='cancelled'"), 2)

    async def test_missing_consent_tamper_and_expiry(self):
        await self.login(self.a, 1101)
        await self.connect(self.a, 101)
        with registry.write(self.path) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE connection_consent SET uid=1102")
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE h6_history SET consented=1")
            db.execute("DELETE FROM connection_consent")
        self.assertFalse(self.runner().step())
        await self.connect(self.a, 102)
        self.now = self.cfg.launch.until
        self.assertFalse(self.runner().step())
        self.assertTrue(ops.status(self.path,self.cfg)["halted"])
        self.assertFalse(self.sim.grants)

    async def test_withdraw_shared_then_last_admin(self):
        await self.login(self.a, 1101)
        await self.login(self.b, 1102)
        await self.connect(self.a, 102)
        base = "/api/repositories/102"
        await self.a.post(base+"/members/invite", json=dict(user_id="1102", version=1))
        await self.b.post(base+"/accept", json=dict(version=2))
        self.assertEqual((await self.a.post("/api/withdraw",json={"confirm":False})).status_code, 422)
        self.assertEqual((await self.a.post("/api/withdraw",json={"confirm":True})).status_code, 200)
        self.assertEqual((await self.a.get(base)).status_code, 401)
        self.assertEqual((await self.b.get(base)).status_code, 200)
        self.assertEqual(self.scalar("SELECT count(*) FROM memberships"), 1)
        self.assertEqual((await self.b.post("/api/withdraw",json={"confirm":True})).status_code, 200)
        self.assertEqual(self.scalar("SELECT status FROM repositories"), "disconnected")
        self.assertEqual(self.scalar("SELECT count(*) FROM h6_history"), 0)
        self.assertFalse(self.runner().step())

    async def test_limits_queries_and_unregistered_burst(self):
        await self.login(self.a, 1101)
        url = "/api/github/installations/5201/repositories"
        for query in ("?page=1&page=2", "?other=1", "?page=01"):
            self.assertEqual((await self.a.get(url+query)).status_code, 403)
        for _ in range(12):
            self.assertEqual((await self.a.get("/api/github/installations")).status_code, 200)
        self.assertEqual((await self.a.get("/api/github/installations")).status_code, 429)
        for _ in range(150):
            self.assertEqual(demo.signed(self.receiver, "push", {"installation":{"id":777}}), 200)
        self.assertEqual(self.scalar("SELECT count(*) FROM receipts"), 0)
        self.assertEqual(self.scalar("SELECT count(*) FROM work"), 0)

    async def test_capacity_trip_and_encrypted_restore(self):
        await self.login(self.a, 1101)
        await self.connect(self.a, 101)
        self.assertTrue(self.runner().step())
        archive, ledger = self.root/"archive", self.root/"ledger"
        key, other = Fernet.generate_key(), Fernet.generate_key()
        with patch.object(recovery,"LIMIT", registry.size(self.db)):
            with self.assertRaises(control.Stale):
                recovery.backup(self.path, self.root/"data", archive, key)
        self.assertFalse(archive.exists())
        recovery.backup(self.path, self.root/"data", archive, key)
        ops.checkpoint(self.path, self.cfg, ledger, other)
        result = ops.audit(self.path, self.cfg, archive, ledger, self.root/"audit", key, other)
        self.assertEqual((result["admins"], result["active_addresses"], result["commits"]), (0,0,104))
        offline = ops.audit(None, self.cfg, archive, ledger, self.root/"offline", key, other, offline=True)
        self.assertFalse(offline["live_authority_verified"])
        self.assertTrue(offline["frozen"])
        with registry.connection(self.root/"offline"/"control.sqlite3",readonly=True) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM h6_history").fetchone()[0], 0)
        self.now += 900
        with patch.object(registry, "HISTORY_LIMIT", 1024):
            self.assertTrue(self.runner().step())
        self.assertTrue(ops.status(self.path,self.cfg)["halted"])

    async def test_pre_transition_backup_against_current_ledger(self):
        await self.login(self.a, 1101)
        await self.connect(self.a, 101)
        archive, ledger = self.root/"old", self.root/"latest"
        key, other = Fernet.generate_key(), Fernet.generate_key()
        recovery.backup(self.path, self.root/"data", archive, key)
        await self.switch(config.Launch(2, 2100000000, login="public"))
        ops.checkpoint(self.path, self.cfg, ledger, other)
        result = ops.audit(self.path, self.cfg, archive, ledger, self.root/"check", key, other)
        self.assertTrue(result["frozen"])
        self.assertEqual(result["admins"], 0)
        self.assertEqual(self.scalar("SELECT count(*) FROM h6_history"), 0)

    async def test_pending_owner_cannot_register(self):
        await self.switch(config.Launch(2, 2100000000, login="operators", operators=(1101,),
                                       scope=((1101,1101,0,103),), discover=True))
        await self.login(self.a, 1101)
        reply = await self.a.get("/auth/setup?installation_id=4101&setup_action=install")
        self.assertEqual(reply.headers["location"], "/#pilot-pending")
        self.assertEqual((await self.a.get("/api/github/installations")).json(), [])
        await self.connect(self.a, 103, 4101, history=False, status=403)

    async def test_loopback_demo(self):
        app, _ = create_demo(self.root/"demo", open_signup=True)
        client = await self.client(app, MANAGE)
        choice = await client.get("/auth/github", follow_redirects=True)
        url = re.search('href="(/demo/return[^"]+)"', choice.text)[1]
        await client.get(url, follow_redirects=True)
        info = (await client.get("/api/session")).json()
        self.assertTrue(info["local"] and info["open_signup"])
        self.assertNotIn("install", info)
        client.headers["x-csrf-token"] = info["csrf"]
        await self.connect(client, 103, 4101)
        for _ in range(10):
            if not app.state.demo.worker.step():
                break
        else:
            self.fail("demo work queue did not drain")
        self.assertEqual((await client.get("/api/repositories/103")).json()["collection"]["total"], 105)
