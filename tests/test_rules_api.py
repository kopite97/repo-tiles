from session_helper import authenticate
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
import repotiles

from tiles import hooks, paths, worker
from tiles.collector import collect

ROOT = "https://127.0.0.1:8765"
API = "/api/v1/admin/projects/"
WIDGET = "/api/v1/widgets/"
HEADERS = {"origin": ROOT, "X-RepoTiles":"local"}


class RulesAPI(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.enterContext(patch.object(repotiles,"STATE",Path(folder.name)/"widgets.json"))
        self.path = repotiles.db_path()
        collect(self.path,202)
        hooks.simulate(self.path,202,"examples")
        worker.run_once(self.path)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=repotiles.app), base_url=ROOT)
        self.addAsyncCleanup(self.client.aclose)
        await authenticate(self.client, repotiles.db_path())
        self.url=API+"202/rules"

    async def get(self,url):
        r=await self.client.get(url)
        self.assertEqual(r.status_code,200,r.text[:200])
        return r.json()

    async def save(self, command, expected=200):
        response = await self.client.post(self.url,headers=HEADERS,json=command)
        self.assertEqual(response.status_code,expected,response.text[:180])
        return response.json()

    async def test_corrections_and_rollback_are_scoped_and_protected(self):
        info=await self.get(self.url)
        cfg=info["config"]
        unlinked=await self.get(API+"202/classifications?category=unknown&version=2")
        self.assertEqual(unlinked["total"],1)
        change=unlinked["items"][0]
        self.assertIsNone(change["original"])
        cfg["authors"][0].update(alias="새 이름",bot="bot")
        cfg["timezone"]="UTC"
        cfg["exclusions"]=["Docs/Plans/**"]
        cfg["assignments"]=[dict(sha=change["sha"],author=11)]
        cmd=dict(base=info["version"],config=cfg)
        self.assertEqual((await self.client.post(self.url,json=cmd)).status_code,403)
        updated=await self.save(cmd)
        self.assertEqual(updated["active"],3)
        self.assertEqual(updated["counts"]["excluded"],1)
        self.assertGreater(updated["counts"]["bots"],1)
        await self.save(cmd,412)
        items=await self.get(API+"202/classifications?category=corrected&version=3")
        self.assertEqual(items["items"][0]["author"],11)
        self.assertEqual(items["items"][0]["is_bot"],1)
        old=await self.get(self.url+"?version=2")
        self.assertEqual(old["config"]["exclusions"],[])
        restored=await self.save(dict(base=3,restore=2))
        self.assertEqual(restored["counts"],info["counts"])
        self.assertEqual(restored["history"][0]["restored_from"],2)
        other=await self.get(API+"101/rules")
        self.assertEqual(other["config"]["timezone"],"Asia/Seoul")
        self.assertEqual(other["active"],1)
        self.assertNotIn("새 이름",str(other))
        self.assertEqual((await self.client.get(API+"101/rules?version=2")).status_code,404)

    async def test_invalid_config_and_foreign_sha_leave_version_unchanged(self):
        info=await self.get(self.url)
        foreign=await self.get(API+"101/classifications?version=1")
        sha=foreign["items"][0]["sha"]
        for fields in [dict(timezone="../foo"),dict(timezone="Invalid/Zone"),dict(exclusions=["../**"]),
                       dict(exclusions=["a","a"]),dict(assignments=[dict(sha=sha,author=11)]),
                       dict(authors=[]),dict(fake=True)]:
            await self.save(dict(base=2,config=dict(info["config"],**fields)),422)
        self.assertEqual((await self.get(self.url))["latest"],2)
        self.assertIn("Asia/Seoul",await self.get("/api/v1/admin/timezones"))

    async def test_window_api_has_one_scope_and_public_has_no_member_breakdown(self):
        team=WIDGET+"studio-team/activity"
        public=WIDGET+"studio-calendar/activity"
        summary=await self.get(team+"?days=7&heatDays=182")
        self.assertEqual(summary["graph"]["total"],330)
        self.assertEqual(summary["graph"]["counts"],summary["heatmap"]["counts"][-7:])
        merged=await self.get(team+"?days=7&merge=true")
        self.assertEqual(merged["graph"]["total"],390)
        member=next(s["key"] for s in (await self.get(team))["series"] if s["label"]=="mira")
        self.assertEqual((await self.get(team+"?member="+member))["graph"]["total"],236)
        anon=await self.get(public+"?heatDays=182")
        self.assertNotIn("graph",anon)
        self.assertEqual(anon["heatmap"],summary["heatmap"])
        for private in ("series","mira","projectName","author","repo","email","sha","rule_sets"):
            self.assertNotIn(private,str(anon))
        for param in ("member=a","merge=true","bot=true"):
            self.assertEqual((await self.client.get(public+"?"+param)).status_code,403)
        for param in ("days=8","days=7&days=30","end=1999-01-01","member=bot","member=missing"):
            self.assertEqual((await self.client.get(team+"?"+param)).status_code,400)

    async def test_unresolved_restriction_hides_old_data_in_widget_and_preview(self):
        self.url=API+"101/rules"
        info=await self.get(self.url)
        cfg=info["config"]
        cfg["exclusions"]=["Docs/Plans/**"]
        with patch.object(paths.MockChanges,"files",side_effect=paths.Unavailable):
            changed=await self.save(dict(config=cfg,base=1))
        self.assertTrue(changed["blocked"])
        self.assertEqual(changed["status"],"incomplete")
        r=await self.client.get(WIDGET+"studio-team/activity")
        self.assertEqual(r.status_code,503)
        self.assertEqual(r.headers["X-RepoTiles-State"],"blocked")
        self.assertNotIn("counts",r.text)
        previews=(await self.get("/api/v1/admin/widgets"))["projects"]
        self.assertEqual(previews["101"],{"sync":"blocked"})
        self.assertIn("series",previews["202"])
        await self.save(dict(base=2,restore=1))
        self.assertIn("series",await self.get(WIDGET+"studio-team/activity"))
