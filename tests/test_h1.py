"""End-to-end H1 HTTP contract with fresh local data. No network access."""
from pathlib import Path
import tempfile
import unittest

import httpx

from h1.server import ORIGIN, create_app


DRAFT = {"name": "관리자 전용 이름", "title": "개발 활동",
         "style": {"layout": "heatmap", "weeks": 13, "limit": 91}}


class H1Preview(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "h1.sqlite3"
        self.c = self.client()
        self.anon = self.client()

    def client(self):
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(self.path)),
                                   base_url=ORIGIN, headers={"Origin": ORIGIN, "X-RepoTiles-H1": "local"})
        self.addAsyncCleanup(client.aclose)
        return client

    async def post(self, route, payload, status=200):
        res = await self.c.post("/api/" + route, json=payload)
        self.assertEqual(res.status_code, status, res.text)
        return res.json()

    async def connect(self):
        await self.post("mock/login", {"account": "hana"})
        await self.post("repositories", {"ids": [101, 102, 101]})

    async def create(self, rid=101):
        return (await self.post(f"repositories/{rid}/widgets", DRAFT))["id"]

    async def widgets(self, rid=101):
        repos = (await self.c.get("/api/state")).json()["repos"]
        return next(r for r in repos if r["id"] == rid)["widgets"]

    async def change(self, wid, action, version, status=200, **extra):
        return await self.post(f"widgets/{wid}/{action}", dict(version=version, **extra), status)

    async def public(self, key, status=200):
        url = "/embed/w/" + key
        for suffix in ("", "/activity.json"):
            res = await self.anon.get(url + suffix)
            self.assertEqual(res.status_code, status)
            self.assertEqual(res.headers["cache-control"], "no-store")
            self.assertNotIn(DRAFT["name"], res.text)
            self.assertNotIn("PixelCrew", res.text)
            self.assertNotIn("moon-garden", res.text)
        if status == 200:
            self.assertEqual(set(res.json()), {"title", "style", "today", "counts"})
            return res.json()

    async def test_two_entry_paths_cannot_log_in_by_themselves(self):
        start = await self.c.get("/embed/start")
        self.assertIn('href="/start" target="_blank" rel="noopener noreferrer"', start.text)
        self.assertNotIn("set-cookie", start.headers)
        for url in ("/", "/start", "/studio", "/notion"):
            res = await self.c.get(url)
            self.assertEqual(res.status_code, 200)
            self.assertIn("frame-ancestors 'none'", res.headers["content-security-policy"])
        await self.post("repositories", {"ids": [101]}, 401)
        await self.connect()
        self.assertEqual((await self.c.get("/embed/start")).text, start.text)
        self.assertNotIn("repos", (await self.anon.get("/api/state")).json())
        self.assertEqual((await self.c.get("/start?return=https://example.org")).status_code, 404)

    async def test_pending_readonly_and_account_isolation(self):
        await self.connect()
        await self.post("repositories", {"ids": [103, 104]}, 403)
        await self.post("mock/approve/104", {})
        await self.post("repositories", {"ids": [104]})
        await self.post("repositories", {"ids": [102]})
        self.assertEqual(len((await self.c.get("/api/state")).json()["repos"]), 3)
        wid = await self.create()
        await self.post("mock/login", {"account": "jun"})
        await self.post("repositories", {"ids": [101]}, 403)
        await self.post("mock/approve/101", {}, 404)
        await self.post("repositories", {"ids": [201]})
        await self.change(wid, "publish", 1, 404, draft=DRAFT)
        await self.post("repositories/101/widgets", DRAFT, 404)
        self.assertEqual((await self.c.get("/api/repositories/101/sample")).status_code, 404)
        self.assertEqual(await self.widgets(201), [])

    async def test_versions_limits_and_replication(self):
        await self.connect()
        a = await self.create()
        self.assertIsNone((await self.widgets())[0]["key"])
        await self.change(a, "publish", 1, draft=DRAFT)
        key = (await self.widgets())[0]["key"]
        self.assertRegex(key, "^[a-f0-9]{32}$")
        before = await self.public(key)
        self.assertEqual(len(before["counts"]), 91)
        after = dict(DRAFT, title="이번 주", style={"layout": "graph", "limit": 30})
        await self.change(a, "save", 2, draft=after)
        self.assertEqual(await self.public(key), before)
        await self.change(a, "publish", 2, 409, draft=after)
        await self.change(a, "publish", 3, draft=after)
        self.assertEqual((await self.public(key))["counts"], before["counts"][:30])
        await self.change(a, "duplicate", 4)
        replica = (await self.widgets())[1]
        self.assertIsNone(replica["key"])
        self.assertEqual(replica["draft"]["title"], after["title"])

    async def test_link_lifecycle_is_independent(self):
        await self.connect()
        a, b, c = await self.create(), await self.create(), await self.create(102)
        for wid in (a, b, c):
            await self.change(wid, "publish", 1, draft=DRAFT)
        first, second = (w["key"] for w in await self.widgets())
        third = (await self.widgets(102))[0]["key"]
        self.assertEqual(len({first, second, third}), 3)
        original = await self.public(first)
        self.assertEqual(original, await self.public(second))
        self.assertNotEqual(original["counts"], (await self.public(third))["counts"])
        await self.change(a, "pause", 2)
        await self.public(first, 404)
        self.assertEqual(original, await self.public(second))
        await self.change(a, "resume", 3)
        self.assertEqual(original, await self.public(first))
        await self.change(a, "rotate", 4)
        await self.public(first, 404)
        new = (await self.widgets())[0]["key"]
        self.assertEqual(original, await self.public(new))
        await self.change(a, "archive", 5)
        await self.public(new, 404)
        await self.change(a, "publish", 6, draft=DRAFT)
        await self.public(new, 404)
        self.assertEqual(original, await self.public(second))

    async def test_bad_values_and_cross_origin_writes_rejected(self):
        res = await self.c.post("/api/mock/login", json={"account": "hana"},
                                headers={"Origin": "https://example.org"})
        self.assertEqual(res.status_code, 403)
        self.assertEqual((await self.c.get("/", headers={"host":"example.org"})).status_code, 400)
        await self.connect()
        for style in ({"limit": 30}, {"limit": 91, "weeks": 26}, {"people": True},
                      {"color": "red"}, {"days": 15}, {"weeks": 12}):
            await self.post("repositories/101/widgets", dict(DRAFT, style=style), 422)
        self.assertEqual(await self.widgets(), [])

    async def test_restart_settings_and_logout(self):
        await self.connect()
        await self.post("repositories/101/defaults", {"theme": "dark"})
        await self.create()
        saved = self.c.cookies
        self.c = self.client()
        self.c.cookies.update(saved)
        repos = (await self.c.get("/api/state")).json()["repos"]
        self.assertEqual([r["defaults"]["theme"] for r in repos], ["dark", "auto"])
        self.assertEqual(repos[0]["widgets"][0]["draft"]["name"], DRAFT["name"])
        await self.post("logout", {})
        await self.post("repositories/101/widgets", DRAFT, 401)
