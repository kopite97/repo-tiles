from session_helper import authenticate
import asyncio
from datetime import date
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

import repotiles
from tiles import hooks, queue, store, worker
from tiles.collector import collect
from tiles.mock import MockRepository, replay

BASE = "https://127.0.0.1:8765"
ADMIN = {"origin": BASE, "x-repotiles": "local"}
PROJECT = "/api/v1/admin/projects/202"
DAY = date(2026, 6, 4)


class WebhookAPI(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "repotiles.sqlite3"
        store.migrate(self.path)
        collect(self.path, 202, day=DAY)
        self.enterContext(patch.object(repotiles, "STATE", self.path.with_name("widgets.json")))
        self.enterContext(patch.object(repotiles, "_ready_path", self.path))
        with store.database(self.path) as db:
            store.save_widget(db, repotiles.widget(repotiles.Settings(), "local-test", "active", 202))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=repotiles.app), base_url=BASE)
        self.addAsyncCleanup(self.client.aclose)
        await authenticate(self.client, repotiles.db_path())
        self.sample = MockRepository(202, DAY).advance("push")
        self.sample.update(message="not-retained", sender={"email": "private@example.invalid"})

    def rows(self, sql):
        with store.database(self.path) as db:
            return [tuple(r) for r in db.execute(sql)]

    async def send(self, sample=None, *, delivery="delivery-1", event="push", signature=None):
        sample = self.sample if sample is None else sample
        raw = sample if isinstance(sample, bytes) else json.dumps(sample, ensure_ascii=False).encode()
        headers = {"X-Hub-Signature-256": hooks.signature(raw) if signature is None else signature,
                   "X-GitHub-Delivery": delivery, "X-GitHub-Event": event}
        return await self.client.post("/hooks/github", content=raw, headers=headers)

    async def test_raw_byte_auth_and_concurrent_redelivery(self):
        self.sample["ref"] = "refs/heads/테스트/브랜치"
        raw = json.dumps(self.sample, ensure_ascii=False).encode()
        for bad in ["", "sha1=notvalid", hooks.signature(raw+b"\n")]:
            self.assertEqual((await self.send(raw, signature=bad)).status_code, 401)
        self.assertEqual(self.rows("SELECT count(*) FROM deliveries"), [(0,)])
        responses = await asyncio.gather(*(self.send(raw) for _ in range(6)))
        self.assertTrue(all(r.status_code == 202 for r in responses))
        self.assertEqual(sorted(r.json()["result"] for r in responses), ["accepted"]+["duplicate"]*5)
        self.assertEqual(self.rows("SELECT status,ref,head FROM jobs"),
                         [("queued", "테스트/브랜치", self.sample["after"])])
        self.assertEqual(self.rows("SELECT job_id FROM deliveries"), [(1,)])
        with store.database(self.path) as db:
            dump = " ".join(db.iterdump())
            for private in ["not-retained", "private@example.invalid", hooks.signature(raw)]:
                self.assertNotIn(private, dump)

    async def test_invalid_scope_no_writes_and_admin_boundary(self):
        for changes, status in [({"repository": {"id": 101}}, 403),
                                ({"installation": {"id": 8101}}, 403),
                                ({"ref": "refs/pull/1/merge"}, 400), ({"ref": "refs/heads/"}, 400),
                                ({"ref": "refs/heads/../tmp"}, 400), ({"after": "bad"}, 400),
                                ({"deleted": True}, 400), ({"repository": {"id": True}}, 400)]:
            self.assertEqual((await self.send(dict(self.sample, **changes))).status_code, status)
        self.assertEqual((await self.send(event="issues")).status_code, 400)
        self.assertEqual((await self.send(delivery="")).status_code, 400)
        self.assertEqual((await self.send(b"{broken")).status_code, 400)
        self.assertEqual((await self.send(b"X"*(hooks.MAX_BYTES+1))).status_code, 413)
        self.assertEqual((await self.client.post(PROJECT+"/simulate", json={"scenario":"push"})).status_code, 403)
        self.assertEqual((await self.client.post(PROJECT+"/simulate", headers=ADMIN,
                                                   json={"scenario":"push","url":"external"})).status_code, 422)
        self.assertEqual(self.rows("SELECT count(*) FROM deliveries"), [(0,)])
        self.assertEqual(self.rows("SELECT count(*) FROM jobs"), [(0,)])

    async def test_delivery_storage_failure_rolls_back_job_and_returns_non_success(self):
        self.rows("""CREATE TRIGGER reject_delivery BEFORE INSERT ON deliveries
                     BEGIN SELECT RAISE(ABORT,'local failure'); END""")
        failed = await self.send()
        self.assertEqual(failed.status_code, 503)
        self.assertNotIn("local failure", failed.text)
        self.assertEqual(self.rows("SELECT count(*) FROM jobs"), [(0,)])
        self.assertEqual(self.rows("SELECT count(*) FROM deliveries"), [(0,)])
        self.rows("DROP TRIGGER reject_delivery")
        self.assertEqual((await self.send()).status_code, 202)

    async def test_access_revocation_blocks_queued_work_reader_and_admin(self):
        await self.send()
        body = {"installation": {"id": 8202}, "action":"removed", "repositories_removed":[{"id": 202}]}
        response = await self.send(body, event="installation_repositories", delivery="remove")
        self.assertEqual(response.json()["result"], "revoked")
        self.assertEqual(self.rows("SELECT status FROM jobs"), [("cancelled",)])
        self.assertIsNone(worker.run_once(self.path))
        self.assertEqual((await self.send(delivery="later")).status_code, 403)
        for endpoint in ["/embed/local-test", "/embed/local-test/graph", "/view/local-test",
                         "/api/v1/widgets/local-test/activity"]:
            self.assertEqual((await self.client.get(endpoint)).status_code, 404)
        self.assertEqual((await self.client.get("/api/v1/home")).json(), {"key": None})
        admin = (await self.client.get("/api/v1/admin/widgets")).json()
        self.assertEqual(admin, {"items": [], "projects": {}})
        self.assertEqual((await self.client.post(PROJECT+"/sync", json={}, headers=ADMIN)).status_code, 403)
        self.assertEqual((await self.client.post("/api/v1/admin/widgets", headers=ADMIN,
                                                  json={"action":"create", "project":202})).status_code, 409)
        project = (await self.client.get("/api/v1/admin/projects")).json()[1]
        self.assertEqual(project["status"], "revoked")
        self.assertNotIn("branches", project)

    async def test_revoke_while_reading_fences_worker(self):
        hooks.simulate(self.path, 202, "push")
        raw = json.dumps({"installation": {"id":8202}, "action":"deleted"}).encode()
        with store.database(self.path) as db:
            src = replay(db, 202)

        def block(request):
            if request.url.path.endswith("/commits"):
                hooks.receive(self.path, raw, hooks.signature(raw), "revoked", "installation")
            return src.respond(request)

        worker.run_once(self.path, source=block)
        self.assertEqual(self.rows("SELECT status,owner FROM jobs"), [("cancelled", None)])
        self.assertEqual(self.rows("SELECT count(*) FROM commits"), [(3,)])
        self.assertEqual(self.rows("SELECT count(*) FROM job_stage"), [(0,)])

    async def test_background_worker_widget_refresh_poll_and_protected_scenario(self):
        async def send_local(kind):
            return await self.client.post(PROJECT+"/simulate", headers=ADMIN, json={"scenario":kind})

        async def wait_for(job):
            for _ in range(100):
                info=(await self.client.get("/api/v1/admin/projects")).json()[1]["queue"]
                if any(j["id"]==job and j["status"]=="done" for j in info["jobs"]):
                    return info
                await asyncio.sleep(0.05)
            self.fail("Local worker failed to finish the mock job")

        route = "/api/v1/widgets/local-test/activity"
        before = (await self.client.get(route)).json()
        async with repotiles.app.router.lifespan_context(repotiles.app):
            self.assertEqual((await send_local("invalid")).status_code, 401)
            self.assertEqual(self.rows("SELECT count(*) FROM mock_events"), [(0,)])
            response = await send_local("duplicate")
            self.assertEqual(response.status_code, 202)
            jobs = response.json()["deliveries"]
            self.assertEqual([j["job"] for j in jobs], [1,1])
            info = await wait_for(1)
            self.assertEqual((info["pending"],info["jobs"][0]["added"]), (0,3))
            after = (await self.client.get(route)).json()
            self.assertNotEqual(before["snapshot"], after["snapshot"])
            self.assertEqual(sum(s["counts"][0] for s in after["series"]), 3)
            await send_local("missed")
            result = await self.client.post(PROJECT+"/sync", headers=ADMIN, json={})
            self.assertEqual(result.status_code, 202)
            info = await wait_for(result.json()["job"])
            self.assertEqual(info["jobs"][0]["kind"], "manual")
            self.assertEqual(self.rows("SELECT count(*) FROM commits"), [(9,)])
            self.assertEqual((await self.client.post("/api/v1/admin/jobs/1/retry", headers=ADMIN)).status_code, 409)


class MigrationTests(unittest.TestCase):
    def test_version_one_is_upgraded_in_place_once(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "old.sqlite3"
            with store.database(path) as db:
                schema = Path(store.__file__).with_name("001_initial.sql").read_text(encoding="utf8")
                db.executescript(schema)
                db.execute("PRAGMA user_version=1")
                db.execute("""INSERT INTO projects(repo,full_name,default_branch,sample_day)
                              VALUES(202,'demo/Orbit','main','2026-06-04')""")
                item = repotiles.widget(repotiles.Settings(), "preserved", "active", 202)
                store.save_widget(db, item)
            store.migrate(path)
            store.migrate(path)
            with store.database(path) as db:
                self.assertEqual(store.widgets(db), [item])
                self.assertEqual(queue.project(db, 202)["installation_id"], 8202)
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
