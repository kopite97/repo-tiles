"""Only ASGITransport and MockTransport. No external accounts or keys required."""
import asyncio
from dataclasses import replace
from pathlib import Path
import re
import sqlite3
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit

import httpx

from h2 import registry, server
from h2.demo import CONFIG, ORIGIN, Simulator, create_demo
from h2.github import GitHub, Problem, challenge


class Network(Simulator):
    def __init__(self, clock):
        super().__init__(clock)
        self.filter = None
        self.requests = []

    def __call__(self, req):
        self.requests.append(req)
        normal = super().__call__(req)
        if self.filter:
            return self.filter(req, normal)
        return normal


class Management(unittest.IsolatedAsyncioTestCase):
    def client(self, app=None, origin=ORIGIN):
        c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app or self.app),
                              base_url=origin, headers={"Origin": origin})
        self.addAsyncCleanup(c.aclose)
        return c

    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)/"control.sqlite3"
        self.now = 1800000000
        self.clock = lambda: self.now
        self.sim = Network(self.clock)
        self.app = create_demo(self.path, simulator=self.sim, clock=self.clock)
        self.a, self.b = self.client(), self.client()

    async def auth_url(self, c, uid=1101):
        response = await c.get("/auth/github", follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        links = re.findall('href="(/demo/return[^"]+)"', response.text)
        choice = next(x for x in links if "uid="+str(uid) in x)
        return (await c.get(choice)).headers["location"]

    async def login(self, c, uid=1101):
        result = await c.get(await self.auth_url(c, uid))
        self.assertEqual(result.headers["location"], "/")
        session = (await c.get("/api/session")).json()
        self.assertEqual(session["user"]["id"], str(uid))
        self.assertNotIn("token", session)
        c.headers["x-csrf-token"] = session["csrf"]

    async def register(self, c, rid=102, iid=5201, status=200):
        r = await c.post("/api/repositories",
                         json={"installation_id": str(iid), "repository_id": str(rid)})
        self.assertEqual(r.status_code, status, r.text)
        return r.json()

    async def modify(self, c, action, version, status=200, rid=102, **kwargs):
        method = c.patch if action == "defaults" else c.post
        r = await method(f"/api/repositories/{rid}/{action}", json=dict(version=version, **kwargs))
        self.assertEqual(r.status_code, status, r.text)
        return r.json()

    async def test_state_pkce_replay_browser_binding_and_login_expiry(self):
        url = await self.auth_url(self.a)
        for wrong in (url+"&state=wrong", url):
            self.assertEqual((await self.b.get(wrong)).headers["location"], "/#login-error")
        self.assertEqual((await self.a.get(url)).headers["location"], "/")
        self.assertEqual((await self.a.get(url)).headers["location"], "/#login-error")
        self.assertIsNone((await self.b.get("/api/session")).json()["user"])
        late = await self.auth_url(self.b)
        self.now += 601
        self.assertEqual((await self.b.get(late)).headers["location"], "/#login-error")
        fresh = await self.auth_url(self.b)
        wrong_state = fresh.replace("state=", "state=changed")
        self.assertEqual((await self.b.get(wrong_state)).headers["location"], "/#login-error")
        self.assertEqual(sum(r.method == "POST" for r in self.sim.requests), 1)
        bad_code = (await self.auth_url(self.b)).replace("code=", "code=changed")
        self.assertEqual((await self.b.get(bad_code)).headers["location"], "/#login-error")
        self.assertEqual(sum(r.method == "POST" for r in self.sim.requests), 2)
        self.assertIsNone((await self.b.get("/api/session")).json()["user"])

    async def test_production_flow_contract_without_real_github(self):
        cfg = replace(CONFIG, origin="https://console.example.test")
        db = self.path.parent/"real-contract.sqlite3"
        registry.migrate(db, cfg, initialize=True)
        actual = server.create_app(cfg, db)
        self.assertFalse(any("demo" in r.path for r in actual.routes))
        with self.assertRaises(ValueError):
            server.create_app(CONFIG, self.path)
        issued = []
        def auth(req):
            if req.method == "POST":
                fields = parse_qs(req.content.decode())
                self.assertEqual(fields["redirect_uri"], [cfg.callback])
                self.assertEqual(challenge(fields["code_verifier"][0]), issued[0])
                return httpx.Response(200, json=dict(access_token="synthetic-user-token",
                    refresh_token="synthetic-refresh-token", token_type="bearer", expires_in=28800))
            return httpx.Response(200, json={"id":1101, "type":"User", "login":"hana"})
        app = server.assemble(GitHub(cfg, httpx.MockTransport(auth)), db, self.clock, local=False)
        c = self.client(app, cfg.origin)
        start = await c.get("/auth/github")
        location = urlsplit(start.headers["location"])
        self.assertEqual((location.netloc, location.path), ("github.com", "/login/oauth/authorize"))
        params = parse_qs(location.query)
        issued.extend(params["code_challenge"])
        self.assertEqual(params["code_challenge_method"], ["S256"])
        self.assertEqual(params["redirect_uri"], [cfg.callback])
        r = await c.get("/auth/callback", params={"code":"dummy","state":params["state"][0]})
        self.assertEqual(r.headers["location"], "/")
        cookies = r.headers["set-cookie"].lower()
        for key in ("__host-", "secure", "httponly", "samesite=lax", "path=/"):
            self.assertIn(key, cookies)
        view = await c.get("/api/session")
        self.assertIn("frame-ancestors 'none'", view.headers["content-security-policy"])
        for secret in ("synthetic-user-token", "synthetic-refresh-token", cfg.client_secret):
            self.assertNotIn(secret, cookies+view.text)
            self.assertNotIn(secret.encode(), db.read_bytes())

    async def test_csrf_origin_logout_idle_and_absolute_expiration(self):
        await self.login(self.a)
        route = "/api/repositories"
        data = dict(installation_id="5201", repository_id="102")
        for headers in ({"origin":"https://other.example"}, {"x-csrf-token":"wrong"}):
            self.assertEqual((await self.a.post(route, json=data, headers=headers)).status_code, 403)
        self.assertEqual((await self.a.get(route, headers={"host":"local.example"})).status_code, 400)
        self.assertEqual((await self.a.get(route)).json()["items"], [])
        self.now += 1801
        self.assertEqual((await self.a.get(route)).status_code, 401)
        await self.login(self.a)
        old = self.a.cookies.get(self.app.state.sessions.cookie)
        self.assertEqual((await self.a.post("/api/logout", json={})).status_code, 200)
        self.b.cookies.set(self.app.state.sessions.cookie, old)
        self.assertEqual((await self.b.get(route)).status_code, 401)
        await self.login(self.a)
        for _ in range(28):
            self.now += 1000
            self.assertIsNotNone((await self.a.get("/api/session")).json()["user"])
        self.now += 800
        self.assertIsNone((await self.a.get("/api/session")).json()["user"])

    async def test_setup_never_registers_and_personal_organization_scope(self):
        await self.login(self.a)
        setup = "/auth/setup?installation_id="
        for query in ("4102", "999", "4101&installation_id=5201", "-1"):
            self.assertEqual((await self.a.get(setup+query)).headers["location"], "/#setup-error")
        self.assertEqual((await self.a.get(setup+"5201")).headers["location"], "/#installed-5201")
        self.assertEqual((await self.a.get("/api/repositories")).json()["items"], [])
        await self.register(self.a, 103, 4101)
        await self.register(self.a, 101)
        await self.register(self.a, 102)
        self.assertFalse((await self.register(self.a))["created"])
        await self.register(self.a, 103, 5201, 403)
        await self.register(self.a, 201, 4102, 403)
        self.assertEqual(len((await self.a.get("/api/repositories")).json()["items"]), 3)
        self.assertTrue(all(r.method=="GET" or r.url.path=="/login/oauth/access_token"
                            for r in self.sim.requests))

    async def test_explicit_admin_and_identity_required(self):
        await self.login(self.a)
        def tamper(key, value):
            def callback(req, normal):
                if req.url.path.startswith("/repos/"):
                    return httpx.Response(200, json={**normal.json(), key:value})
                return normal
            return callback
        for key, bad in (("permissions", {}), ("permissions", {"admin":1}), ("id", 101),
                         ("owner", {"id":2202}), ("visibility","private"), ("full_name","other/name")):
            self.sim.filter = tamper(key, bad)
            await self.register(self.a, status=403)
        self.sim.filter = None
        for key, bad in (("permissions",{"metadata":"read","contents":"write"}), ("app_id",888),
                         ("app_slug","unknown"), ("suspended_at","now"), ("repository_selection","all")):
            saved = self.sim.installs[2201][key]
            self.sim.installs[2201][key] = bad
            await self.register(self.a, status=403)
            self.sim.installs[2201][key] = saved
        self.assertEqual((await self.a.get("/api/repositories")).json()["items"], [])

    async def test_membership_invitation_handoff_and_removal(self):
        await self.login(self.a)
        await self.login(self.b, 1102)
        await self.register(self.a)
        await self.register(self.b, status=403)
        await self.modify(self.b, "disconnect", 1, 404)
        await self.modify(self.a, "members/remove", 1, 409, user_id="1101")
        await self.modify(self.a, "members/invite", 1, user_id="1102")
        self.assertEqual((await self.b.get("/api/repositories/102")).status_code, 403)
        self.assertEqual((await self.b.get("/api/repositories/102/audit")).status_code, 403)
        invite = (await self.b.get("/api/repositories")).json()["items"][0]
        self.assertEqual(invite["role"], "invited")
        self.assertNotIn("members", invite)
        await self.modify(self.b, "defaults", 2, 403, defaults={"days":7})
        await self.modify(self.b, "accept", 2)
        await self.modify(self.a, "members/remove", 3, user_id="1101")
        self.assertEqual((await self.a.get("/api/repositories/102")).status_code, 404)
        await self.modify(self.b, "members/remove", 4, 409, user_id="1102")
        events = (await self.b.get("/api/repositories/102/audit")).json()
        self.assertTrue({"register","invite","accept","remove"}.issubset({r["action"] for r in events}))
        self.assertTrue(any(r["result"] == 409 for r in events))

    async def test_read_only_user_cannot_accept_and_invites_expire(self):
        await self.login(self.a)
        await self.login(self.b,1102)
        for rid in (101, 102):
            await self.register(self.a,rid)
            await self.modify(self.a, "members/invite", 1, rid=rid, user_id="1102")
        await self.modify(self.b, "accept", 2, 403, rid=101)
        await self.register(self.b, 101, status=403)
        self.now += 8*86400
        await self.login(self.b,1102)
        await self.modify(self.b, "accept", 2, 404)
        self.assertEqual((await self.b.get("/api/repositories")).json()["items"], [])

    async def test_permission_loss_suspends_only_affected_source(self):
        await self.login(self.a)
        await self.register(self.a)
        await self.register(self.a, 101)
        self.sim.revoked.add((1101,102))
        await self.modify(self.a, "defaults", 1, 403, defaults={"days":7})
        view = (await self.a.get("/api/repositories")).json()
        self.assertEqual(view["unavailable"], 1)
        self.assertEqual([r["id"] for r in view["items"]], ["101"])
        self.sim.revoked.clear()
        await self.modify(self.a, "disconnect", 2, 403)
        await self.modify(self.a, "restore", 2)
        info = (await self.a.get("/api/repositories/102")).json()
        self.assertEqual((info["version"],info["generation"],info["defaults"]["days"]), (3,3,14))
        await self.modify(self.a, "disconnect", 3)
        await self.register(self.a)
        fresh = (await self.a.get("/api/repositories/102")).json()
        self.assertEqual(fresh["generation"],5)
        await self.modify(self.a,"disconnect",3,409)

    async def test_concurrent_change_invalidates_previous_version(self):
        await self.login(self.a)
        await self.register(self.a)
        route = "/api/repositories/102/defaults"
        responses = await asyncio.gather(*(self.a.patch(route, json=dict(version=1, defaults={"days":d}))
                                           for d in (7, 30)))
        self.assertEqual(sorted(r.status_code for r in responses), [200,409])
        self.assertEqual((await self.a.get("/api/repositories/102")).json()["version"],2)

    async def test_defaults_are_partial_validated_and_repository_scoped(self):
        await self.login(self.a)
        await self.register(self.a, 101)
        await self.register(self.a, 102)
        await self.modify(self.a, "defaults", 1, defaults={"theme":"dark","color":"mint"})
        for values in ({}, {"theme":"invalid"}, {"days":90}, {"role":"admin"}):
            await self.modify(self.a, "defaults", 2, 422, defaults=values)
        await self.modify(self.a, "defaults", 2, defaults={"days":7})
        view = (await self.a.get("/api/repositories")).json()["items"]
        self.assertEqual([r["defaults"] for r in view], [
            {"theme":"auto","color":"purple","days":14},
            {"theme":"dark","color":"mint","days":7}])

    async def test_suspended_inviter_cannot_leave_an_open_invitation(self):
        await self.login(self.a)
        await self.login(self.b, 1102)
        await self.register(self.a)
        await self.modify(self.a, "members/invite", 1, user_id="1102")
        self.sim.revoked.add((1101,102))
        self.assertEqual((await self.a.get("/api/repositories/102")).status_code, 403)
        await self.modify(self.b, "accept", 2, 404)
        self.sim.revoked.clear()
        visible = (await self.a.get("/api/repositories")).json()["items"][0]
        self.assertEqual((visible["role"],visible["status"]), ("suspended","held"))
        await self.modify(self.a, "restore", 3)
        self.assertEqual((await self.b.get("/api/repositories")).json()["items"], [])

    async def test_reconnect_hides_old_members_history_and_defaults(self):
        await self.login(self.a)
        await self.login(self.b, 1102)
        await self.register(self.a)
        await self.modify(self.a, "defaults", 1, defaults={"color":"mint"})
        await self.modify(self.a, "members/invite", 2, user_id="1102")
        await self.modify(self.a, "disconnect", 3)
        await self.register(self.b)
        view = (await self.b.get("/api/repositories/102")).json()
        self.assertEqual(view["defaults"]["color"], "purple")
        self.assertEqual([m["id"] for m in view["members"]], ["1102"])
        events = (await self.b.get("/api/repositories/102/audit")).json()
        self.assertEqual([(e["action"],e["actor"]) for e in events], [("register","1102")])
        self.assertEqual((await self.a.get("/api/repositories/102/audit")).status_code, 404)
        with registry.connection(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM audit WHERE repo=102").fetchone()[0], 5)

    async def test_access_denied_rate_limit_and_legacy_repository_exclusion(self):
        self.sim.repos[2201][9000] = "protected"
        await self.login(self.a)
        rows = (await self.a.get("/api/github/installations/5201/repositories")).json()
        self.assertEqual([r["id"] for r in rows], ["101", "102"])
        await self.register(self.a, 9000, status=403)
        await self.register(self.a, 101)
        await self.register(self.a, 102)
        def fail_one(status):
            return lambda req, normal: (httpx.Response(status)
                if req.url.path=="/repos/PixelCrew/tile-engine" else normal)
        self.sim.filter = fail_one(429)
        await self.modify(self.a, "disconnect", 1, 503)
        self.sim.filter = fail_one(302)
        await self.modify(self.a, "disconnect", 1, 502)
        self.sim.filter = None
        self.assertEqual((await self.a.get("/api/repositories/102")).json()["version"],1)
        self.sim.filter = fail_one(404)
        view = (await self.a.get("/api/repositories")).json()
        self.assertEqual([r["id"] for r in view["items"]], ["101"])
        self.assertEqual(view["unavailable"], 1)
        self.sim.filter = None
        self.assertEqual((await self.a.get("/api/repositories/102")).status_code, 403)

    async def test_identity_allowlist_and_expiring_tokens_required(self):
        for target, fields in (("/user", {"id":99999}), ("/login/oauth/access_token", {"expires_in":None})):
            self.sim.filter = lambda req, normal: (httpx.Response(200,json={**normal.json(),**fields})
                if req.url.path==target else normal)
            response = await self.a.get(await self.auth_url(self.a))
            self.assertEqual(response.headers["location"], "/#login-error")
            self.assertIsNone((await self.a.get("/api/session")).json()["user"])
        self.sim.filter = None
        await self.login(self.a)
        self.sim.filter = lambda req, normal: (httpx.Response(200,json={**normal.json(),"id":1102})
            if req.url.path=="/user" else normal)
        self.assertEqual((await self.a.get("/api/repositories")).status_code, 401)
        self.sim.filter = None
        self.assertIsNone((await self.a.get("/api/session")).json()["user"])

    async def test_unknown_list_hint_and_membership_whitelist(self):
        await self.login(self.a)
        def omit_hints(req, normal):
            if req.url.path.endswith("/repositories"):
                response = normal.json()
                for item in response["repositories"]:
                    item.pop("permissions")
                return httpx.Response(200,json=response)
            return normal
        self.sim.filter = omit_hints
        rows = (await self.a.get("/api/github/installations/5201/repositories")).json()
        self.assertTrue(all(row["admin_hint"] is None for row in rows))
        await self.register(self.a)
        for uid in ("1101","99999","1102","0"):
            await self.modify(self.a,"members/invite",1,422,user_id=uid)
        response = await self.a.post("/api/repositories", json={
            "installation_id":"5201","repository_id":"101","user_id":"1102","role":"admin"})
        self.assertEqual(response.status_code,422)
        self.assertEqual((await self.a.get("/api/repositories/102")).json()["version"],1)

    async def test_pages_are_fetched_locally_and_mismatch_fails_closed(self):
        calls = []
        def respond(req):
            calls.append(req.url)
            page = int(req.url.params["page"])
            rows = [{"id":i} for i in range(1,101)] if page == 1 else [{"id":101}]
            if len(calls) > 3:
                rows = [{"id":1}]
            return httpx.Response(200, json={"total_count":101,"repositories":rows},
                                  headers={"link":'<https://example.invalid/foo>; rel="next"'})
        gh = GitHub(CONFIG,httpx.MockTransport(respond))
        result = await gh.pages("test", "/user/installations/100/repositories", "repositories")
        self.assertEqual(len(result),101)
        self.assertEqual(len(calls),2)
        self.assertTrue(all(u.host=="api.github.com" for u in calls))
        with self.assertRaises(Problem):
            await gh.pages("test", "/user/installations/100/repositories", "repositories")

    async def test_foreign_db_refused_and_restart_drops_sessions(self):
        await self.login(self.a)
        await self.register(self.a)
        other = self.path.parent/"h1.sqlite3"
        with registry.connection(other,create=True) as db:
            db.execute("CREATE TABLE fake(id INTEGER PRIMARY KEY)")
        with self.assertRaises(ValueError):
            create_demo(other)
        with self.assertRaises(ValueError):
            registry.migrate(self.path,replace(CONFIG,app_id=5010))
        restart = self.client(create_demo(self.path))
        restart.cookies.update(self.a.cookies)
        self.assertEqual((await restart.get("/api/repositories")).status_code,401)
        with registry.connection(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM repositories").fetchone()[0],1)
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("DELETE FROM audit")
