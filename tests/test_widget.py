"""End-to-end tests with the production collector, a fake upstream and no network."""
from datetime import UTC, date, datetime, timedelta
import unittest
from unittest.mock import patch

import httpx

from production import store
from widget import public, reader
if __package__:
    from . import test_production as pilot
else:
    import test_production as pilot


class Widget(unittest.TestCase):
    def setUp(self):
        self.prod = pilot.Production()
        self.addCleanup(self.prod.doCleanups)
        self.prod.setUp()
        self.cfg = self.prod.cfg
        self.assertTrue(self.prod.step())
        self.source_calls = 0

        async def series():
            self.source_calls += 1
            return reader.snapshot(self.cfg)

        self.app = public.application("widget.example.invalid", series)

    def request(self, path="/embed/team/activity.json", method="GET", **kwargs):
        async def serve():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                         base_url="https://widget.example.invalid") as client:
                return await client.request(method, path, **kwargs)
        return self.prod.runner.run(serve())

    def denied(self):
        response = self.request()
        self.assertEqual((response.status_code, response.content), (503, b""))
        self.assertEqual(response.headers["cache-control"], "no-store")

    def test_whitelisted_files_only(self):
        for path in public.FILES:
            response = self.request(path.decode())
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.content)
            self.assertNotIn("set-cookie", response.headers)
            self.assertEqual(response.headers["referrer-policy"], "no-referrer")
        html = self.request("/embed/team")
        self.assertIn("frame-ancestors 'self' https:", html.headers["content-security-policy"])
        for word in ("/admin", "/login", "panel", "settings", "people", "simulate", "app.js"):
            self.assertNotIn(word, html.text)
        for path in ("/", "/admin", "/login", "/api/", "/hooks/github", "/health/ready",
                     "/embed/assets/app.js", "/embed/assets/%2e%2e/config.py", "/embed/team/",
                     "/embed/team?member=123", "/embed/team/activity.json?repo=7100"):
            self.assertEqual(self.request(path).status_code, 404, path)
        for verb in ("POST", "PATCH", "DELETE", "PUT", "OPTIONS", "TRACE"):
            self.assertEqual(self.request(method=verb).status_code, 404)
        self.assertEqual(self.request(headers={"host": self.cfg.host}).status_code, 404)
        self.assertEqual(self.request(content=b"input").status_code, 404)
        self.assertEqual(self.source_calls, 0)

    def test_only_daily_team_totals_and_no_writes(self):
        before = self.prod.rows("SELECT * FROM state")
        original = store.sql.connect
        def observe(path, **kw):
            self.assertTrue(path.endswith("?mode=ro") and kw["uri"])
            return original(path, **kw)
        with patch.object(store.sql, "connect", side_effect=observe) as opened:
            response = self.request()
            self.assertEqual(opened.call_count, 1)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertNotIn("access-control-allow-origin", response.headers)
        self.assertNotIn("set-cookie", response.headers)
        data = response.json()
        self.assertEqual(set(data), {"today", "counts"})
        self.assertEqual(len(data["counts"]), 365)
        self.assertEqual(sum(data["counts"]), 104)
        self.assertEqual(self.prod.rows("SELECT * FROM state"), before)
        head = self.request(method="HEAD")
        self.assertEqual((head.status_code, head.content), (200, b""))
        self.assertEqual(head.headers["content-length"], response.headers["content-length"])

    def test_incremental_refresh_and_actual_revocation_event(self):
        before = self.request().json()
        self.assertEqual(self.prod.send(self.prod.upstream.push()), 202)
        self.assertTrue(self.prod.step())
        after = self.request().json()
        self.assertGreater(sum(after["counts"]), sum(before["counts"]))
        removed = {"installation": {"id": self.cfg.target.installation_id}, "action": "removed",
                   "repositories_removed": [{"id": self.cfg.target.repo_id}]}
        self.assertEqual(self.prod.send(removed, "remove", "installation_repositories"), 200)
        self.denied()

    def test_kst_midnight_and_no_future_or_older_days(self):
        stamp = int(datetime(2026, 6, 3, 14, 59, 59, tzinfo=UTC).timestamp())
        for n, expected in enumerate(([103, 0], [1, 103])):
            self.prod.upstream.now = stamp+n
            self.assertTrue(self.prod.step(startup=True))
            counts = self.request().json()["counts"]
            self.assertEqual(counts[:2], expected)
        with store.connect(self.cfg.db) as db:
            for i in (364, 365):
                day = date(2026, 6, 4)-timedelta(days=i)
                db.execute("INSERT INTO daily VALUES (?,0,?)", (day.isoformat(), i))
        counts = self.request().json()["counts"]
        self.assertEqual((counts[-1], sum(counts)), (364, 468))

    def test_stale_unavailable_misbound_or_inactive(self):
        for field in ("authorized=NULL", "authorized=authorized-990", "checked=NULL", "active=0",
                      "blocked=1", "beat=beat-90", "beat=beat+3", "version=0", "identity='another'"):
            with self.subTest(field=field), store.connect(self.cfg.db) as db:
                db.execute("UPDATE state SET "+field)
                self.denied()
                db.execute("""UPDATE state SET authorized=?,checked=?,beat=?,active=1,
                              blocked=0,version=1,identity=?""", (self.prod.clock(),)*3+(self.cfg.identity,))
        for flag in (self.cfg.hold, self.cfg.authority/"REVOKED"):
            flag.touch()
            self.denied()
            flag.unlink()
        self.cfg.db.unlink()
        self.denied()
        self.assertFalse(self.cfg.db.exists())

    def test_failed_or_overdue_queue(self):
        with store.connect(self.cfg.db) as db:
            job = store.enqueue(db, "poll", self.prod.clock()-301)
            self.denied()
            db.execute("UPDATE jobs SET status='failed' WHERE id=?", (job,))
            self.denied()

    def test_revocation_during_snapshot(self):
        original = reader.available
        def revoke(db, cfg, at):
            result = original(db, cfg, at)
            self.assertEqual(db.execute("PRAGMA query_only").fetchone()[0], 1)
            (cfg.authority/"REVOKED").touch()
            return result
        with patch.object(reader, "available", side_effect=revoke):
            with self.assertRaises(reader.Unsafe):
                reader.snapshot(self.cfg)

    def test_public_boundary_rejects_unexpected_values(self):
        valid = self.request().json()
        for malformed in (dict(valid, author=1), dict(valid, counts=[0]), dict(valid, today="invalid"),
                          dict(valid, counts=[True]*365), dict(valid, counts=["private"]*365),
                          dict(valid, counts=[-1]*365), None):
            async def series():
                return malformed
            self.app = public.application("widget.example.invalid", series)
            self.denied()
