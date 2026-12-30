"""Run H4 end to end without sockets or credentials."""

import asyncio
import re
import secrets
import sqlite3
import tempfile
import unittest
from pathlib import Path

import httpx
from cryptography.fernet import Fernet

from h2 import registry
from h3 import control, recovery
from h3.demo import signed
from h4 import store
from h4.demo import create_demo, MANAGE, PUBLIC


def request_id():
    return secrets.token_hex(16)


def draft(days=30, title="개발 일지"):
    return {
        "name": "관리자 전용 이름",
        "title": title,
        "style": {"layout": "graph" if days == 30 else "both", "limit": days},
    }


class Widgets(unittest.IsolatedAsyncioTestCase):
    def client(self, app, origin):
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=origin, headers={"Origin": origin}
        )
        self.addAsyncCleanup(client.aclose)
        return client

    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.now = 1800000000
        self.clock = lambda: self.now
        self.app, self.public = create_demo(self.root, clock=self.clock)
        self.local = self.app.state.demo
        self.a = self.client(self.app, MANAGE)
        self.b = self.client(self.app, MANAGE)
        self.reader = self.client(self.public, PUBLIC)
        await self.login(self.a, 1101)
        for rid in (101, 102):
            response = await self.a.post(
                "/api/repositories", json={"repository_id": str(rid), "installation_id": "5201"}
            )
            self.assertEqual(response.status_code, 200, response.text)
        await self.drain()

    async def drain(self):
        while await asyncio.to_thread(self.local.worker.step):
            pass

    async def login(self, c, uid):
        choices = (await c.get("/auth/github", follow_redirects=True)).text
        choice = next(x for x in re.findall('href="(/demo/return[^"]+)"', choices) if f"uid={uid}" in x)
        await c.get(choice, follow_redirects=True)
        s = (await c.get("/api/session")).json()
        self.assertEqual(s["public_origin"], PUBLIC)
        c.headers["x-csrf-token"] = s["csrf"]

    async def write(self, path, body=None, status=200, *, client=None, reqid=None, patch=False):
        c = client or self.a
        send = c.patch if patch else c.post
        res = await send("/api/" + path, json={"request_id": reqid or request_id(), **(body or {})})
        self.assertEqual(res.status_code, status, res.text)
        return res.json()

    async def listing(self, rid=101):
        result = await self.a.get(f"/api/repositories/{rid}/widgets")
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()

    async def item(self, wid, rid=101):
        return next(w for w in (await self.listing(rid))["widgets"] if w["id"] == wid)

    async def action(self, wid, action, version, status=200, **fields):
        return await self.write(
            f"widgets/{wid}/{action}", dict(version=version, **fields), status, patch=action == "draft"
        )

    async def publish(self, rid=101, limit=30):
        wid = (await self.write(f"repositories/{rid}/widgets", {"draft": draft(limit)}))["id"]
        await self.action(wid, "publish", 1, confirmed_limit=limit)
        return await self.item(wid, rid)

    async def endpoints(self, w, status):
        for suffix in ("", "/activity.json"):
            for method in ("GET", "HEAD"):
                res = await self.reader.request(method, "/embed/w/" + w["key"] + suffix)
                self.assertEqual(res.status_code, status)
                self.assertEqual(res.headers.get("cache-control"), "no-store")
                if method == "HEAD":
                    self.assertEqual(res.content, b"")
                if status != 200:
                    self.assertNotIn("counts", res.text)

    async def feed(self, w):
        result = await self.reader.get("/embed/w/" + w["key"] + "/activity.json")
        self.assertEqual(result.status_code, 200)
        return result.json()

    async def test_two_repositories_three_widgets_order_privacy_and_push(self):
        widgets = [await self.publish(), await self.publish(101, 365), await self.publish(102, 91)]
        self.assertEqual(len({w["key"] for w in widgets}), 3)
        for w, rid, days in zip(widgets, (101, 101, 102), (30, 365, 91)):
            self.assertRegex(w["key"], r"^[a-f0-9]{32}$")
            feed = await self.feed(w)
            self.assertEqual(set(feed), {"title", "style", "counts", "today", "version"})
            with registry.connection(self.local.path) as db:
                raw = control.snapshot(db, rid, self.now)["counts"]
            self.assertEqual(feed["counts"], raw[::-1][:days])
            self.assertEqual(len(feed["counts"]), days)
            for private in ("PixelCrew", "moon-garden", "관리자 전용", "hana", w["id"], w["key"]):
                self.assertNotIn(private, str(feed))
        before = [await self.feed(w) for w in widgets]
        signed(self.local.receiver, "push", self.local.sim.push(101))
        await self.drain()
        after = [await self.feed(w) for w in widgets]
        for i in (0, 1):
            self.assertEqual(after[i]["counts"][0], before[i]["counts"][0] + 1)
            self.assertEqual(after[i]["counts"][1:], before[i]["counts"][1:])
        self.assertEqual(after[2], before[2])

    async def test_private_drafts_defaults_and_duplicate(self):
        w = await self.publish()
        wid = w["id"]
        style = dict(
            layout="graph", theme="dark", days=7, transparent=True, color="mint", personal=False
        )
        await self.write(
            "repositories/101/widget-defaults",
            {"version": (await self.listing())["version"], "style": style},
            patch=True,
        )
        fresh = await self.write("repositories/101/widgets")
        copy = await self.action(wid, "duplicate", 2)
        for item in (fresh, copy):
            row = await self.item(item["id"])
            self.assertIsNone(row["key"])
            self.assertIsNone(row["published"])
        fresh = (await self.item(fresh["id"]))["draft"]["style"]
        self.assertFalse(fresh["personal"])
        self.assertEqual(fresh["limit"], 30)
        self.assertEqual(fresh["color"], "mint")
        self.assertEqual((await self.listing(102))["defaults"]["color"], "purple")
        self.assertEqual((await self.feed(w))["style"]["color"], "purple")
        detail = (await self.a.get("/api/repositories/101")).json()
        self.assertEqual((detail["widget_count"], detail["published_count"]), (3, 1))
        await self.action(wid, "pause", 2)
        self.assertEqual((await self.a.get("/api/repositories/101")).json()["published_count"], 0)

    async def test_changed_draft_cannot_be_published_by_an_older_confirmation(self):
        w = await self.publish()
        original = await self.feed(w)
        wid = w["id"]
        saved = await self.action(wid, "draft", 2, draft=draft(30, "검토한 제목"))
        await self.action(wid, "draft", saved["version"], draft=draft(30, "다른 제목"))
        await self.action(wid, "publish", saved["version"], 409, confirmed_limit=30)
        self.assertEqual(await self.feed(w), original)

    async def test_malformed_aggregate_blocks_publication_and_preview_only_for_its_repository(self):
        broken, normal = await self.publish(), await self.publish(102)
        day = (await self.feed(broken))["today"]
        for totals in ("[]", '{"%s":-1}' % day, '{"%s":"private"}' % day):
            with registry.write(self.local.path) as db:
                db.execute("UPDATE sources SET totals=? WHERE repo=101", (totals,))
            await self.endpoints(broken, 503)
            await self.action(broken["id"], "publish", 2, 503)
            self.assertEqual(
                (await self.a.post("/api/repositories/101/preview", json=draft())).status_code, 503
            )
            await self.endpoints(normal, 200)

    async def test_expansion_confirmation_immutable_revision_and_shrink(self):
        w = await self.publish()
        wid = w["id"]
        old = await self.feed(w)
        await self.action(wid, "draft", 2, draft=draft(365, "다른 공개 제목"))
        self.assertEqual(await self.feed(w), old)
        await self.action(wid, "publish", 3, 422)
        await self.action(wid, "publish", 3, 422, confirmed_limit=91)
        await self.action(wid, "publish", 3, confirmed_limit=365)
        self.assertEqual(len((await self.feed(w))["counts"]), 365)
        self.assertEqual((await self.item(wid))["key"], w["key"])
        versions = (await self.a.get(f"/api/widgets/{wid}/history")).json()
        self.assertEqual([v["revision"] for v in versions], [4, 2])
        await self.action(wid, "revert", 4, revision=2)
        self.assertEqual((await self.feed(w))["title"], "다른 공개 제목")
        await self.action(wid, "publish", 5)
        shrunk = await self.feed(w)
        self.assertEqual(len(shrunk["counts"]), 30)
        self.assertEqual(shrunk["title"], old["title"])
        self.assertEqual(shrunk["version"], 6)
        with registry.connection(self.local.path) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE publications SET created=0")

    async def test_pause_resume_rotation_archive_restore_and_republish(self):
        a, b = await self.publish(), await self.publish()
        wid = a["id"]
        await self.endpoints(a, 200)
        await self.action(wid, "pause", 2)
        await self.endpoints(a, 404)
        await self.action(wid, "publish", 3)
        await self.endpoints(a, 404)
        await self.action(wid, "resume", 4)
        await self.endpoints(a, 200)
        await self.action(wid, "rotate", 5)
        updated = await self.item(wid)
        await self.endpoints(a, 404)
        await self.endpoints(updated, 200)
        await self.action(wid, "archive", 6)
        await self.endpoints(updated, 404)
        await self.action(wid, "publish", 7, 409, confirmed_limit=30)
        await self.action(wid, "restore", 7)
        restored = await self.item(wid)
        self.assertFalse(restored["archived"])
        self.assertIsNone(restored["key"])
        await self.action(wid, "publish", 8, confirmed_limit=30)
        new = await self.item(wid)
        self.assertNotIn(new["key"], [a["key"], updated["key"]])
        await self.endpoints(new, 200)
        await self.endpoints(b, 200)
        with registry.connection(self.local.path) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE addresses SET retired=0 WHERE key=?", (updated["key"],))

    async def test_proof_session_csrf_and_separate_hosts(self):
        a = await self.publish()
        wid = a["id"]
        await self.login(self.b, 1102)
        for path in ("repositories/101/widgets", f"widgets/{wid}/history"):
            self.assertEqual((await self.b.get("/api/" + path)).status_code, 404)
        await self.write(f"widgets/{wid}/rotate", {"version": 2}, 404, client=self.b)
        path = f"/api/widgets/{wid}/pause"
        for headers in ({"x-csrf-token": "wrong"}, {"origin": PUBLIC}):
            self.assertEqual(
                (
                    await self.a.post(
                        path, json={"version": 2, "request_id": request_id()}, headers=headers
                    )
                ).status_code,
                403,
            )
        self.assertEqual((await self.reader.get("/api/repositories")).status_code, 404)
        self.assertEqual((await self.reader.get("/studio")).status_code, 404)
        self.assertEqual((await self.reader.get("/preview")).status_code, 404)
        self.assertEqual((await self.a.get("/embed/w/" + a["key"])).status_code, 404)
        address = "/embed/w/" + a["key"]
        self.assertEqual((await self.reader.post(address, json={})).status_code, 404)
        self.assertEqual((await self.reader.get(address + "?days=365")).status_code, 404)
        self.assertEqual(
            (await self.reader.get(address, headers={"host": "unexpected.invalid"})).status_code, 404
        )
        await self.endpoints(a, 200)

    async def test_optimistic_lock_idempotent_replays_and_disconnect_confirmation(self):
        w = await self.publish()
        path = f"widgets/{w['id']}/rotate"
        old = (await self.listing())["version"]
        req = request_id()
        first, second = await asyncio.gather(
            *(self.write(path, {"version": 2}, reqid=req) for _ in range(2))
        )
        self.assertEqual(first, second)
        self.assertEqual((await self.item(w["id"]))["version"], 3)
        self.assertEqual(
            (await self.a.post("/api/repositories/101/disconnect", json={"version": old})).status_code,
            409,
        )
        await self.write(path, {"version": 3}, 409, reqid=req)
        await self.write(path, {"version": 2}, 409)
        await self.endpoints(w, 404)
        await self.endpoints(await self.item(w["id"]), 200)

    async def test_hold_restore_does_not_autopublish_or_revive_disconnected_address(self):
        w, other = await self.publish(), await self.publish(102)
        for remove in (True, False):
            signed(
                self.local.receiver, "installation_repositories", self.local.sim.selection(101, remove)
            )
            await self.endpoints(w, 404)
        await self.endpoints(other, 200)
        item = next(
            r for r in (await self.a.get("/api/repositories")).json()["items"] if r["id"] == "101"
        )
        self.assertEqual(
            (
                await self.a.post("/api/repositories/101/restore", json={"version": item["version"]})
            ).status_code,
            200,
        )
        await self.drain()
        await self.endpoints(w, 404)
        held = await self.item(w["id"])
        self.assertTrue(held["paused"])
        await self.action(w["id"], "resume", held["version"])
        await self.endpoints(w, 200)
        current = await self.listing()
        self.assertEqual(
            (
                await self.a.post(
                    "/api/repositories/101/disconnect", json={"version": current["version"]}
                )
            ).status_code,
            200,
        )
        await self.endpoints(w, 404)
        await self.a.post("/api/repositories", json={"installation_id": "5201", "repository_id": "101"})
        await self.drain()
        self.assertEqual((await self.listing())["widgets"], [])
        await self.endpoints(w, 404)
        await self.endpoints(other, 200)

    async def test_stale_failed_or_unready_is_not_public_and_preview_is_private(self):
        w = await self.publish()
        route = "/api/repositories/101/preview"
        self.assertEqual((await self.reader.post(route, json={})).status_code, 404)
        res = await self.a.post(route, json=draft())
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["counts"], (await self.feed(w))["counts"])
        for invalid in (
            {"style": {"limit": 30, "layout": "both"}},
            {"style": {"weeks": 52, "limit": 182}},
            {"style": {"limit": 31}},
            {"role": "admin"},
            {"name": "  "},
        ):
            self.assertEqual((await self.a.post(route, json={**draft(), **invalid})).status_code, 422)
        self.now += 91
        await self.endpoints(w, 503)
        self.assertEqual((await self.a.post(route, json=draft())).status_code, 503)
        await self.action(w["id"], "publish", 2, 503)
        await self.action(w["id"], "pause", 2)
        await self.endpoints(w, 404)
        await self.action(w["id"], "resume", 3, 503)
        await self.drain()
        await self.action(w["id"], "resume", 3)
        await self.endpoints(w, 200)

    async def test_empty_repository_allows_draft_but_blocks_publication_until_first_commit(self):
        await self.login(self.b, 1102)
        res = await self.b.post(
            "/api/repositories", json={"installation_id": "4102", "repository_id": "201"}
        )
        self.assertEqual(res.status_code, 200)
        await self.drain()
        w = await self.write("repositories/201/widgets", {"draft": draft()}, client=self.b)
        route = f"widgets/{w['id']}/publish"
        args = {"version": 1, "confirmed_limit": 30}
        await self.write(route, args, 503, client=self.b)
        signed(self.local.receiver, "push", self.local.sim.push(201))
        await self.drain()
        await self.write(route, args, client=self.b)

    async def test_restored_backup_is_not_a_publication_source(self):
        w = await self.publish()
        archive = self.root / "snapshot.fernet"
        key = Fernet.generate_key()
        recovery.backup(self.local.path, self.root / "data", archive, key)
        await self.action(w["id"], "rotate", 2)
        dest = self.root / "isolated"
        recovery.restore(archive, dest, key)
        self.assertIsNone(store.lookup(dest / "control.sqlite3", w["key"], self.now))
        await self.endpoints(w, 404)
