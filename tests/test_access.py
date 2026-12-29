"""End-to-end authorization checks using only temporary SQLite files and synthetic identities."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

import repotiles
from session_helper import LOCAL, ORIGIN, authenticate, codes
from tiles import access, store
from tiles.collector import collect


SESSION = "/api/v1/session"
ADMIN = "/api/v1/admin"
WIDGETS = ADMIN + "/widgets"
PROJECTS = ADMIN + "/projects"
ACCESS = PROJECTS + "/101/access"
PUBLIC = "/api/v1/widgets/studio-calendar/activity"
TEAM = "/api/v1/widgets/studio-team/activity"


def links(key):
    return (f"/embed/{key}", f"/embed/{key}/graph", f"/embed/{key}/heatmap",
            f"/view/{key}", f"/?widget={key}", f"/api/v1/widgets/{key}/activity")


class LocalAccess(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        state = patch.object(repotiles, "STATE", Path(work.name)/"widgets.json")
        state.start()
        self.addCleanup(state.stop)
        self.path = repotiles.db_path()
        self.guest = await self.client()

    async def client(self, name=None):
        c = httpx.AsyncClient(transport=httpx.ASGITransport(app=repotiles.app),
                              base_url=ORIGIN, headers=LOCAL)
        self.addAsyncCleanup(c.aclose)
        if name:
            await authenticate(c, self.path, name)
        return c

    async def get_status(self, client, paths, expected):
        for path in paths:
            r = await client.get(path)
            self.assertEqual(r.status_code, expected, path)
            self.assertEqual(r.headers["cache-control"], "no-store")
            if expected >= 400:
                for private in ("demo/", "mira", "studio-team", "series", "counts", "관리자 화면"):
                    self.assertNotIn(private, r.text, path)

    async def change(self, client, item, action, expected=200, **kwargs):
        req = dict(id=item["id"], version=item["version"], action=action, **kwargs)
        response = await client.post(WIDGETS, json=req)
        self.assertEqual(response.status_code, expected, action)
        return response.json()

    async def test_guest_and_viewer_matrix(self):
        self.assertEqual((await self.guest.get(SESSION)).json(), {"user":None,"admin":False})
        self.assertEqual((await self.guest.get("/api/v1/home")).json(), {"key":"studio-calendar"})
        await self.get_status(self.guest, links("studio-team"), 401)
        gate = await self.guest.get("/embed/studio-team")
        self.assertIn('target="_top"', gate.text)
        viewer = await self.client("viewer")
        self.assertEqual((await viewer.get("/api/v1/home")).json(), {"key":"studio-team"})
        await self.get_status(viewer, links("studio-team"), 200)
        restricted = ["/admin", "/admin/projects", "/admin/projects/101/rules", "/admin/access",
                      "/assets/frames.html", WIDGETS, PROJECTS, ACCESS, ADMIN+"/timezones",
                      PROJECTS+"/101/rules", PROJECTS+"/101/classifications?version=1"]
        for client, expected in ((self.guest,401), (viewer,403)):
            await self.get_status(client, restricted, expected)
            for route in (WIDGETS, ACCESS, PROJECTS+"/101/sync", PROJECTS+"/101/rules",
                          PROJECTS+"/101/simulate", ADMIN+"/jobs/1/retry"):
                r = await client.post(route, json={})
                self.assertEqual(r.status_code, expected, route)
        await self.get_status(self.guest, ["/.local/mock-accounts.txt", "/assets/index.html",
                                            "/assets/access.html", "/assets/login.html"], 404)
        await self.get_status(await self.client("orbit-viewer"), links("studio-team"), 403)

    async def test_public_projection_and_html_never_expand_with_identity(self):
        admin = await self.client("admin")
        viewer = await self.client("viewer")
        anon = (await self.guest.get(PUBLIC)).json()
        self.assertEqual(set(anon), {"version","config","today","timezone","snapshot","sync","series"})
        self.assertEqual(set(anon["config"]), {"title","theme","color","background","days",
                                               "heatDays","graph","heatmap","audience"})
        self.assertEqual(len(anon["series"]), 1)
        self.assertEqual(set(anon["series"][0]), {"key","counts"})
        self.assertEqual(anon["series"][0]["key"], "all")
        self.assertTrue(all(type(c) is int for c in anon["series"][0]["counts"]))
        for route in (PUBLIC, PUBLIC+"?heatDays=91", "/embed/studio-calendar",
                      "/embed/studio-calendar/heatmap", "/view/studio-calendar"):
            response = await self.guest.get(route)
            self.assertEqual(response.status_code, 200)
            for other in (admin, viewer):
                self.assertEqual((await other.get(route)).content, response.content)
            for value in ("mira", "junho", "sori", "Studio", "studio-team", "demo/", "projectName",
                          "branches", "author", "csrf", "/admin", "커밋 작성자", "봇 포함", "머지 포함"):
                self.assertNotIn(value, response.text, route)
        for query in ("?member=all","?member=mira","?bot=false","?merge=true"):
            await self.get_status(admin,[PUBLIC+query],403)
        for query in ("?days=7&days=14","?color=pink","?days=0","?end=3000-01-01"):
            await self.get_status(self.guest,[PUBLIC+query],400)

    async def test_cross_project_scoping_by_resource_and_not_claimed_repo(self):
        collect(self.path, 202)
        other = await self.client("orbit-admin")
        owner = await self.client("studio-admin")
        draft = (await other.post(WIDGETS,json={"action":"create","project":202})).json()
        item = await self.change(other,draft,"publish",config=draft["config"])
        await self.get_status(owner, links(item["key"]), 403)
        await self.get_status(await self.client("orbit-viewer"),links(item["key"]),200)
        await self.get_status(other,links("studio-team"),403)
        await self.get_status(owner,[PROJECTS+"/202/access",PROJECTS+"/202/rules",
                                      "/admin/projects/202/rules",PROJECTS+"/202/classifications?version=1"],403)
        self.assertEqual([p["repo"] for p in (await owner.get(PROJECTS)).json()], [101])
        data = (await owner.get(WIDGETS)).json()
        self.assertEqual(list(data["projects"]),["101"])
        self.assertEqual({w["project"] for w in data["items"]},{101})
        await self.change(owner,item,"rotate",403,project=101)
        await self.change(owner,data["items"][0],"save",403,project=202,config=item["config"])
        job = (await other.post(PROJECTS+"/202/sync",json={"mode":"reconcile"})).json()["job"]
        for route, body in ((PROJECTS+"/202/sync",{}), (PROJECTS+"/202/access",{}),
                            (PROJECTS+"/202/rules",{"base":1,"restore":1}),
                            (PROJECTS+"/202/simulate",{"scenario":"push"}),
                            (ADMIN+f"/jobs/{job}/retry",{}),(WIDGETS,{"action":"create","project":202})):
            self.assertEqual((await owner.post(route,json=body)).status_code,403,route)
        self.assertEqual((await other.get(WIDGETS)).json()["items"],[item])
        events = (await owner.get(ACCESS)).json()["events"]
        self.assertTrue(events)
        self.assertTrue(all(e["repo"]==101 for e in events))
        self.assertNotIn("Orbit", (await owner.get(ACCESS)).text)

    async def test_membership_changes_take_effect_on_existing_session(self):
        admin = await self.client("admin")
        viewer = await self.client("viewer")
        before = (await admin.get(ACCESS)).json()["members"]
        user = next(m for m in before if m["username"]=="viewer")
        self.assertEqual((await admin.post(ACCESS,json=dict(user,role="owner"))).status_code,422)
        self.assertEqual((await admin.post(ACCESS,json=dict(user,username="admin",role="none"))).status_code,409)
        for role,status in (("admin",200),("viewer",403),("none",403)):
            res = await admin.post(ACCESS,json=dict(user,role=role))
            self.assertEqual(res.status_code,200)
            stale = await admin.post(ACCESS,json=dict(user,role=role))
            self.assertEqual(stale.status_code,412)
            user = next(m for m in res.json()["members"] if m["username"]=="viewer")
            self.assertEqual(user["role"],role)
            await self.get_status(viewer,["/admin",WIDGETS,ACCESS],status)
            await self.get_status(viewer,links("studio-team"),403 if role=="none" else 200)
        await self.get_status(viewer,[PUBLIC],200)
        self.assertEqual((await viewer.get(SESSION)).json()["projects"],[])
        events = (await admin.get(ACCESS)).json()["events"]
        changes = [(e["action"],e["actor"],e["target"]) for e in events
                   if e["action"].startswith("membership.") and e["result"]==200]
        self.assertEqual(changes,[("membership."+r,"admin","viewer") for r in ("none","viewer","admin")])

    async def test_publish_requires_independent_link_and_confirmation(self):
        admin = await self.client("admin")
        team, public = (await admin.get(WIDGETS)).json()["items"]
        await self.change(admin,team,"save",409,config=public["config"],confirmPublic=True)
        await self.change(admin,public,"save",409,config=team["config"])
        draft = await self.change(admin,public,"duplicate")
        self.assertEqual((draft["status"],draft["config"]["audience"]),("draft","team"))
        self.assertNotEqual(draft["id"],public["id"])
        self.assertNotEqual(draft["key"],public["key"])
        await self.get_status(self.guest,links(draft["key"]),404)
        await self.change(admin,draft,"publish",409,config=public["config"])
        cfg = dict(public["config"],graph=True)
        for flag in ("people","merges","bots"):
            await self.change(admin,draft,"publish",422,config={**cfg,flag:True},confirmPublic=True)
        published = await self.change(admin,draft,"publish",config=cfg,confirmPublic=True)
        await self.get_status(self.guest,links(published["key"]),200)
        rotated = await self.change(admin,published,"rotate")
        for c in (admin,self.guest):
            await self.get_status(c,links(published["key"]),404)
        paused = await self.change(admin,rotated,"pause")
        await self.get_status(self.guest,links(rotated["key"]),404)
        await self.change(admin,paused,"retire")
        await self.get_status(self.guest,links(rotated["key"]),404)

    async def test_last_managed_link_can_be_revoked_without_affecting_other_projects(self):
        manager = await self.client("orbit-admin")
        viewer = await self.client("orbit-viewer")
        self.assertEqual((await manager.post(PROJECTS+"/202/sync",json={})).status_code,200)
        draft = (await manager.post(WIDGETS,json={"action":"create","project":202})).json()
        item = await self.change(manager,draft,"publish",config=draft["config"])
        await self.get_status(viewer,links(item["key"]),200)
        result = await self.change(manager,item,"retire")
        self.assertEqual(result,{"id":item["id"],"status":"retired"})
        await self.get_status(viewer,links(item["key"]),404)
        self.assertFalse((await manager.get(WIDGETS)).json()["items"])
        await self.get_status(self.guest,[PUBLIC],200)
        events = (await manager.get(PROJECTS+"/202/access")).json()["events"]
        self.assertTrue(any(e["action"]=="collection.sync" and e["target"] for e in events))
        self.assertTrue(any(e["action"]=="widget.retire" and e["target"]==item["id"] for e in events))

    async def test_old_and_cross_widget_filter_keys_cannot_restore_hidden_people(self):
        admin = await self.client("admin")
        viewer = await self.client("viewer")
        team = (await admin.get(WIDGETS)).json()["items"][0]
        token = (await viewer.get(TEAM)).json()["series"][0]["key"]
        self.assertRegex(token,r"^[a-f0-9]{20}$")
        await self.get_status(viewer,[TEAM+"?member="+token],200)
        draft = await self.change(admin,team,"duplicate")
        await self.change(admin,draft,"publish",config=draft["config"])
        other = f"/api/v1/widgets/{draft['key']}/activity"
        await self.get_status(viewer,[other+"?member="+token, TEAM+"?member=mira"],400)
        await self.change(admin,team,"save",config=dict(team["config"],people=False,merges=False))
        for p in links(team["key"]):
            response = await viewer.get(p)
            self.assertEqual(response.status_code,200)
            for hidden in ("mira","junho",token,"커밋 작성자","머지 포함","봇 포함"):
                self.assertNotIn(hidden,response.text)
        await self.get_status(viewer,[TEAM+"?member="+token,TEAM+"?merge=true"],403)
        await self.get_status(viewer,[other],200)

    async def test_login_requires_local_origin_and_individual_credentials(self):
        good = {"username":"admin","code":codes(self.path)["admin"]}
        url = SESSION+"/login"
        for hdrs in ({"origin":"https://example.invalid"}, {"origin":"null"}, {"x-repotiles":""}):
            response = await self.guest.post(url,headers=hdrs,json=good)
            self.assertEqual(response.status_code,403)
            self.assertNotIn("set-cookie",response.headers)
        for body,expected in ((dict(good,role="admin"),422), (dict(good,username="viewer"),401),
                              (dict(good,username="anonymous"),401), ({"username":"admin"},422)):
            response = await self.guest.post(url,json=body)
            self.assertEqual(response.status_code,expected)
            self.assertNotIn(good["code"],response.text)
            self.assertNotIn("set-cookie",response.headers)
        response = await self.guest.post(url,json=good)
        self.assertEqual(response.status_code,200)
        session = response.json()
        cookie = response.headers["set-cookie"].lower()
        for flag in ("secure","httponly","samesite=strict","path=/","max-age=28800"):
            self.assertIn(flag,cookie)
        self.assertNotIn("domain=",cookie)
        self.assertEqual(session,(await self.guest.get(SESSION)).json())
        self.assertNotIn(good["code"],response.text)
        self.assertNotIn(self.guest.cookies[access.COOKIE],response.text)
        self.assertEqual(response.headers["cache-control"],"no-store")

    async def test_csrf_replacement_logout_and_disabled_account(self):
        admin = await self.client("admin")
        old_csrf = admin.headers["x-csrf-token"]
        token = admin.cookies[access.COOKIE]
        for hdrs in ({"x-csrf-token":""},{"x-csrf-token":"untrusted"},{"origin":"https://localhost:8765"}):
            r = await admin.post(WIDGETS,headers=hdrs,json={"action":"create"})
            self.assertEqual(r.status_code,403)
        self.assertEqual(len((await admin.get(WIDGETS)).json()["items"]),2)
        replacement = await authenticate(admin,self.path,"admin")
        self.assertNotEqual(replacement["csrf"],old_csrf)
        new_token = admin.cookies[access.COOKIE]
        self.assertNotEqual(token,new_token)
        self.guest.cookies.set(access.COOKIE,token)
        await self.get_status(self.guest,[TEAM,WIDGETS],401)
        wrong = await admin.post(SESSION+"/logout",headers={"x-csrf-token":old_csrf})
        self.assertEqual(wrong.status_code,403)
        await self.get_status(admin,[WIDGETS],200)
        self.assertEqual((await admin.post(SESSION+"/logout")).status_code,200)
        self.assertNotIn(access.COOKIE,admin.cookies)
        self.guest.cookies.set(access.COOKIE,new_token)
        await self.get_status(self.guest,[WIDGETS,TEAM],401)
        viewer = await self.client("viewer")
        with store.database(self.path) as db:
            db.execute("UPDATE accounts SET enabled=0 WHERE username='viewer'")
        await self.get_status(viewer,[TEAM],401)

    async def test_background_refresh_cannot_extend_idle_or_absolute_expiry(self):
        initial = 1800000000
        with patch.object(access,"timestamp",return_value=initial) as clock:
            viewer = await self.client("viewer")
            admin = await self.client("admin")
            clock.return_value += access.IDLE_SECONDS-1
            r = await viewer.get(TEAM,headers={"X-RepoTiles-Background":"1"})
            self.assertEqual(r.status_code,200)
            await self.get_status(admin,[WIDGETS],200)
            clock.return_value += 1
            await self.get_status(viewer,[TEAM],401)
            while clock.return_value < initial+access.SESSION_SECONDS:
                await self.get_status(admin,[WIDGETS],200)
                clock.return_value += access.IDLE_SECONDS//2
            await self.get_status(admin,[WIDGETS],401)
            self.assertIsNone((await admin.get(SESSION)).json()["user"])

    async def test_limits_by_operation_and_identity_and_window(self):
        with patch.object(access,"timestamp",return_value=1800000000) as clock:
            admin = await self.client("admin")
            viewer = await self.client("viewer")
            with patch.dict(access.LIMITS,read=1,admin=1,write=1,login=2,hook=1):
                for client in (self.guest,viewer,admin):
                    await self.get_status(client,[PUBLIC],200)
                    r = await client.get(PUBLIC,headers={"x-forwarded-for":"203.0.113.19"})
                    self.assertEqual(r.status_code,429)
                    self.assertEqual(r.headers["retry-after"],"60")
                await self.get_status(admin,[WIDGETS],200)
                await self.get_status(admin,[WIDGETS],429)
                for index in range(2):
                    bad = await self.guest.post("/hooks/github",content=b"{}")
                    self.assertEqual(bad.status_code==429,bool(index))
                    write = await admin.post(WIDGETS,json={"action":"create"})
                    self.assertEqual(write.status_code,429 if index else 200)
                    login = await self.guest.post(SESSION+"/login",json={"username":"x","code":"x"})
                    self.assertEqual(login.status_code,429)
                clock.return_value += 60
                await self.get_status(self.guest,[PUBLIC],200)
                await self.get_status(admin,[WIDGETS],200)
            events = (await admin.get(ACCESS)).json()["events"]
            self.assertEqual({e["action"] for e in events if e["result"]==429},
                             {"limit."+bucket for bucket in access.LIMITS})
            self.assertEqual(sum(e["action"]=="limit.login" for e in events),1)

    async def test_audit_scopes_pagination_redaction_and_immutability(self):
        admin = await self.client("admin")
        viewer = await self.client("viewer")
        target = (await admin.get(WIDGETS)).json()["items"][0]
        await self.change(admin,target,"save",config=dict(target["config"],title="UnloggedTitle"))
        await viewer.get(ACCESS+"?search=UnloggedQuery")
        await self.guest.post(SESSION+"/login",json={"username":"UnloggedActor","code":"UnloggedCode"})
        await self.guest.get("/view/UnloggedURL")
        await admin.post(WIDGETS,json={"action":"create"},headers={"x-csrf-token":"UnloggedHeader"})
        await viewer.post(SESSION+"/logout")
        report = (await admin.get(ACCESS)).json()
        events = report["events"]
        logged = {(e["actor"],e["action"],e["result"]) for e in events}
        self.assertTrue({("admin","widget.save",200),("guest","session.login",401),
                         ("viewer","access.admin",403),("viewer","session.logout",200),
                         ("admin","access.csrf",403)}.issubset(logged))
        self.assertEqual(next(e["target"] for e in events if e["action"]=="widget.save"),target["id"])
        earlier = (await admin.get(ACCESS+"?before="+str(events[1]["id"]))).json()["events"]
        self.assertEqual(earlier,events[2:])
        for marker in ("Unlogged", *codes(self.path).values(), admin.cookies[access.COOKIE],
                       admin.headers["x-csrf-token"],target["key"],"mira"):
            self.assertNotIn(marker,str(report))
        with store.database(self.path) as db:
            for sql in ("UPDATE audit_log SET result=200","DELETE FROM audit_log"):
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute(sql)
            stored = db.execute("SELECT digest FROM sessions WHERE revoked IS NULL").fetchone()[0]
            self.assertEqual(stored,access.digest(admin.cookies[access.COOKIE]))
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0],4)
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

    async def test_frame_and_cache_policies_also_apply_to_error_pages(self):
        for url in ("/login","/admin","/admin/access","/view/studio-team",
                    "/embed/studio-team","/embed/studio-calendar","/embed/expired"):
            r = await self.guest.get(url)
            allowed = "'self'" if url.startswith("/embed/") else "'none'"
            self.assertIn("frame-ancestors "+allowed,r.headers["content-security-policy"])
            self.assertEqual(r.headers["cache-control"],"no-store")
            self.assertEqual(r.headers["referrer-policy"],"no-referrer")
            self.assertEqual(r.headers["x-content-type-options"],"nosniff")
