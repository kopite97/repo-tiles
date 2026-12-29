from session_helper import authenticate
import tempfile
import unittest
import json
from pathlib import Path
from unittest.mock import patch

import httpx
import repotiles


class LocalAPI(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        override = patch.object(repotiles, "STATE", Path(temp.name) / "widgets.json")
        override.start()
        self.addCleanup(override.stop)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=repotiles.app),
                                       base_url="https://127.0.0.1:8765",
                                       headers={"origin": "https://127.0.0.1:8765", "x-repotiles": "local"})
        self.addAsyncCleanup(self.client.aclose)
        await authenticate(self.client, repotiles.db_path())
        self.path = "/api/v1/admin/widgets"
        self.team, self.public = (await self.client.get(self.path)).json()["items"]

    async def command(self, item, action, status=200, **changes):
        body = dict(action=action, id=item["id"], version=item["version"])
        if action in ("save", "publish"):
            body["config"] = dict(item["config"], **changes)
        r = await self.client.post(self.path, json=body)
        self.assertEqual(r.status_code, status, r.text)
        return r.json()

    async def available(self, item, status):
        for path in ("/embed/{}", "/embed/{}/graph", "/embed/{}/heatmap",
                     "/view/{}", "/api/v1/widgets/{}/activity"):
            r = await self.client.get(path.format(item["key"]))
            self.assertEqual(r.status_code, status, path)

    async def test_link_lifecycle(self):
        await self.available(self.team, 200)
        other = await self.command(self.team,"duplicate")
        self.assertNotEqual(other["key"],self.team["key"])
        await self.available(other,404)
        published = await self.command(other,"publish")
        await self.available(published,200)
        paused = await self.command(published,"pause")
        await self.available(paused,404)
        resumed = await self.command(paused,"resume")
        await self.available(resumed,200)
        rotated = await self.command(resumed,"rotate")
        await self.available(resumed,404)
        await self.available(rotated,200)
        await self.command(rotated,"retire")
        await self.available(rotated,404)
        await self.available(self.team,200)

    async def test_saving_and_concurrent_edits(self):
        updated = await self.command(self.team,"save",days=14)
        self.assertEqual(updated["key"],self.team["key"])
        await self.command(self.team,"save",412,days=30)
        items = (await self.client.get(self.path)).json()["items"]
        self.assertEqual(items[0]["config"]["days"],14)
        self.assertEqual(items[1],self.public)

    async def test_filtered_data(self):
        route="/api/v1/widgets/{}/activity"
        public=(await self.client.get(route.format(self.public["key"]))).json()
        team=(await self.client.get(route.format(self.team["key"]))).json()
        self.assertEqual(len(public["series"]),1)
        row=public["series"][0]
        self.assertEqual(set(row),{"key","counts"})
        self.assertEqual(row["counts"],[sum(day) for day in zip(*(s["counts"] for s in team["series"]))])
        self.assertEqual((await self.client.get("/embed/studio-calendar/graph")).status_code,404)
        self.assertEqual((await self.client.get(route.format(self.public["key"])+"?author=a")).status_code,400)
        await self.command(self.team,"save",people=False,merges=False)
        changed=(await self.client.get(route.format(self.team["key"]))).json()
        self.assertEqual(changed["series"], public["series"])

    async def test_validation(self):
        for updates in [dict(days=60),dict(graph=False,heatmap=False),dict(audience="public"),dict(title="  ")]:
            await self.command(self.team,"save",422,**updates)
        blocked=await self.client.post(self.path,headers={"origin":"https://invalid.example"},json={"action":"create"})
        self.assertEqual(blocked.status_code,403)
        created=(await self.client.post(self.path,json={"action":"create"})).json()
        self.assertEqual(created["status"],"draft")
        await self.available(created,404)

    async def test_isolation(self):
        for p in ["/.local/widgets.json", "/.local/repotiles.sqlite3", "/tiles/001_initial.sql",
                  "/RepoTiles-Handoff/START-HERE.md","/repotiles.py"]:
            self.assertEqual((await self.client.get(p)).status_code,404)
        for p,policy in [("/admin","'none'"),("/embed/studio-team","'self'"),("/view/studio-team","'none'")]:
            r=await self.client.get(p)
            self.assertIn("frame-ancestors "+policy,r.headers["content-security-policy"])
            self.assertEqual(r.headers["cache-control"],"no-store")

    async def test_mock_registration_pause_resume_and_separate_widget(self):
        path = "/api/v1/admin/projects"
        self.assertEqual((await self.client.get(path)).json()[1]["status"], "new")
        self.assertEqual((await self.client.post(path+"/404/sync",json={})).status_code,404)
        self.assertEqual((await self.client.post(path+"/202/sync",json={"url":"not-allowed"})).status_code,422)
        paused = (await self.client.post(path+"/202/sync",json={"mode":"pause"})).json()[1]
        self.assertEqual((paused["status"],paused["published"]),("paused",0))
        command={"action":"create","project":202}
        self.assertEqual((await self.client.post(self.path,json=command)).status_code,409)
        done = (await self.client.post(path+"/202/sync",json={})).json()[1]
        self.assertEqual((done["status"],done["published"],done["run"]),("complete",3,paused["run"]))
        other = (await self.client.post(self.path,json=command)).json()
        await self.command(other,"publish")
        route="/api/v1/widgets/{}/activity"
        data=(await self.client.get(route.format(other["key"]))).json()
        original=(await self.client.get(route.format(self.team["key"]))).json()
        self.assertEqual(sum(sum(s["counts"]) for s in data["series"]),2)
        self.assertEqual(sum(sum(s["counts"][:7]) for s in original["series"]),330)
        self.assertEqual(data["projectName"],"Orbit")
        self.assertNotIn("project",data)

    async def test_legacy_migration_one_time_and_revoked_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            old=Path(tmp)/"widgets.json"
            item={k:v for k,v in self.team.items() if k!="project"}
            item.update(id="existing",key="old-link",version=37)
            item["config"]["days"]=30
            payload=json.dumps([item])
            old.write_text(payload,encoding="utf-8")
            with patch.object(repotiles,"STATE",old):
                await authenticate(self.client, repotiles.db_path())
                imported=(await self.client.get(self.path)).json()["items"]
                self.assertEqual(imported,[dict(item,project=101)])
                rotated=await self.command(imported[0],"rotate")
                with patch.object(repotiles,"_ready_path",None):
                    after=(await self.client.get(self.path)).json()["items"]
                self.assertEqual(after,[rotated])
                self.assertEqual(old.read_text(encoding="utf-8"),payload)
                self.assertEqual((await self.client.get("/embed/old-link")).status_code,404)
                with repotiles.store.database(repotiles.db_path()) as db:
                    revoked=db.execute("SELECT revoked FROM widget_links WHERE key='old-link'").fetchone()
                    self.assertIsNotNone(revoked[0])
