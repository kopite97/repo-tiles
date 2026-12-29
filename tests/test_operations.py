"""Minimal probes and authorization for operational actions."""
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import httpx

import repotiles
from session_helper import authenticate, ORIGIN, LOCAL
from tiles import operations, recovery, store

BASE = "/api/v1/admin/operations"


class Operations(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(repotiles,"STATE",root/"widgets.json"))
        self.path = repotiles.db_path()
        self.guest = await self.client()

    async def client(self,name=None):
        client = httpx.AsyncClient(base_url=ORIGIN,headers=LOCAL,transport=httpx.ASGITransport(app=repotiles.app))
        self.addAsyncCleanup(client.aclose)
        if name:
            await authenticate(client,self.path,name)
        return client

    async def test_minimal_probes_distinguish_readiness_from_liveness(self):
        state = operations.Runtime(self.path)
        with patch.object(repotiles.app.state,"runtime",state,create=True):
            async def probes(ready):
                live = await self.guest.get("/health/live")
                self.assertEqual((live.status_code,live.json()),(200,{"status":"live"}))
                r = await self.guest.get("/health/ready")
                self.assertEqual(r.status_code,200 if ready else 503)
                self.assertEqual(r.json(),{"status":"ready" if ready else "unavailable"})
                self.assertEqual(r.headers["cache-control"],"no-store")
            await probes(False)
            state.pulse()
            await probes(True)
            state.last_beat -= operations.MAX_SILENCE+1
            await probes(False)
            state.pulse()
            state.path = self.path.with_name("gone.sqlite3")
            await probes(False)
            self.assertFalse(state.path.exists())
            state.path = self.path
            (self.path.parent/"HOLD").touch()
            await probes(False)
            self.assertEqual((await self.guest.get("/embed/studio-calendar")).status_code,503)

    async def test_background_daily_backup_and_admin_authorization(self):
        viewer = await self.client("viewer")
        manager = await self.client("studio-admin")
        full = await self.client("admin")
        async with repotiles.app.router.lifespan_context(repotiles.app):
            runtime = repotiles.app.state.runtime
            for _ in range(100):
                if runtime.ready():
                    break
                await asyncio.sleep(.025)
            self.assertTrue(runtime.ready())
            root = recovery.vault(self.path)
            self.assertEqual(len(list(root.glob("daily-*"))),1)
            for c,status in ((self.guest,401),(viewer,403),(manager,403)):
                r = await c.post(BASE+"/backup")
                self.assertEqual(r.status_code,status)
                self.assertFalse(list(root.glob("manual-*")))
            self.assertEqual((await self.guest.get(BASE)).status_code,401)
            self.assertEqual((await viewer.get(BASE)).status_code,403)
            state = (await manager.get(BASE)).json()
            self.assertEqual(state,dict(ready=True,worker=True,schema=4,canBackup=False))
            full_state = (await full.get(BASE)).json()
            self.assertFalse(full_state["backupError"])
            self.assertTrue(full_state["lastDaily"])
            self.assertTrue(full_state["canBackup"])
            csrf = await full.post(BASE+"/backup",headers={"x-csrf-token":"wrong"})
            self.assertEqual(csrf.status_code,403)
            r = await full.post(BASE+"/backup")
            self.assertEqual(r.status_code,200)
            self.assertEqual(set(r.json()),{"created"})
            snapshot, = root.glob("manual-*")
            self.assertEqual(recovery.verify(snapshot)["created"],r.json()["created"])
            self.assertEqual((await full.get(f"/.repotiles-backups/{snapshot.name}/data.sqlite3")).status_code,404)
            with patch.object(runtime,"backup",side_effect=OSError("private directory")):
                error = await full.post(BASE+"/backup")
                self.assertEqual(error.status_code,503)
                self.assertNotIn("private directory",error.text)
            with store.database(self.path) as db:
                recorded = [tuple(row) for row in db.execute("""
                    SELECT a.username,e.result FROM audit_log e JOIN accounts a ON e.actor=a.id
                    WHERE e.action='backup.manual' ORDER BY e.id""")]
                self.assertEqual(recorded,[("studio-admin",403),("admin",200),("admin",503)])
            primary = (await manager.get("/api/v1/admin/projects")).json()[0]
            self.assertEqual((primary["unclassified"],primary["unmapped"]),(0,0))
        self.assertFalse(runtime.ready())
        self.assertEqual((await self.guest.get("/health/ready")).status_code,503)
