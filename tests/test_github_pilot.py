import json
from pathlib import Path
import unittest
from unittest.mock import patch

import httpx

from github_pilot.api import Denied
from github_pilot.fixture import BASE, TARGET, Fixture, fake_sign
from github_pilot.pilot import Pilot
from tiles import hooks, queue, rollup, store
from tiles.source import SourceError


class PilotTests(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture()
        self.handler = self.fixture
        self.pilot = self.enterContext(Pilot(
            TARGET, lambda: httpx.MockTransport(self.handler), fake_sign,
            clock=lambda: self.fixture.now, sleep=lambda _: None, webhook_key=self.fixture.webhook_key))
        self.path = self.pilot.path
        self.addCleanup(self.assertFalse, self.fixture.tokens)

    def rows(self, sql):
        with store.database(self.path, existing=True) as db:
            return [tuple(row) for row in db.execute(sql)]

    def send(self, raw, delivery, event="push"):
        return self.pilot.deliver(raw, hooks.signature(raw, self.fixture.webhook_key), delivery, event)

    def test_private_workspace_no_demo_seed_or_raw_fields(self):
        with patch("tiles.mock.replay", side_effect=AssertionError), \
             patch("tiles.paths.MockChanges", side_effect=AssertionError), \
             patch("tiles.access.bootstrap", side_effect=AssertionError), \
             patch("tiles.store.seed_widgets", side_effect=AssertionError):
            self.pilot.connect()
            self.assertFalse(self.path.exists())
            result = self.pilot.collect()
            self.assertEqual(result, dict(status="verified", branches=3, heads=2, unique=108,
                                          team=104, unknown=1, added=108, released=True))
            self.assertEqual(self.pilot.collect()["added"], 0)
        self.assertEqual(self.rows("SELECT repo,installation_id FROM projects"), [(7100,6100)])
        self.assertEqual(self.rows("SELECT app,owner FROM pilot_target"), [(4100,5100)])
        for table in ("accounts","memberships","sessions","mock_events","widgets","widget_links"):
            self.assertEqual(self.rows("SELECT count(*) FROM "+table), [(0,)])
        self.assertEqual(self.rows("""SELECT day,sum(amount) FROM daily_activity
            WHERE version=1 AND is_bot=0 AND is_merge=0 GROUP BY day ORDER BY day"""),
                         [("2026-06-03",103),("2026-06-04",1)])
        with store.database(self.path, existing=True) as db:
            dump = "\n".join(db.iterdump())
        for marker in ("fixture-private", "fixture-raw", "offline-", "Bearer ", "mira", "junho",
                       "build-bot", "example.invalid", "studio-team", "demo/"):
            self.assertNotIn(marker, dump)
        self.assertEqual([p.name for p in self.path.parent.iterdir()], ["pilot.sqlite3"])
        self.assertNotIn(Path(".local").resolve(), self.path.parents)

    def test_cleanup_on_exception(self):
        with self.assertRaisesRegex(RuntimeError, "stop"):
            with Pilot(TARGET, lambda: httpx.MockTransport(self.fixture), fake_sign,
                       clock=lambda: self.fixture.now) as temp:
                temp.collect(max_pages=1)
                folder = temp.path.parent
                raise RuntimeError("stop")
        self.assertFalse(folder.exists())

    def test_rate_limit_resume_and_state_survives_reopen(self):
        def limit(req):
            if req.url.path == BASE+"/commits" and req.url.params["page"] == "2":
                return httpx.Response(403, headers={"X-RateLimit-Remaining":"0",
                                      "X-RateLimit-Reset":str(self.fixture.now+41), "Retry-After":"8"})
            return self.fixture(req)
        self.handler = limit
        with self.assertRaises(SourceError) as exc:
            self.pilot.collect()
        self.assertEqual(exc.exception.retry_after, 41)
        self.assertFalse(self.fixture.tokens)
        self.assertEqual(self.rows("SELECT active_run FROM projects"), [(None,)])
        self.assertEqual(self.rows("SELECT count(*) FROM commits"), [(100,)])
        self.assertEqual(self.rows("SELECT next_page FROM heads ORDER BY sha LIMIT 1"), [(2,)])
        self.handler = self.fixture
        self.fixture.events.clear()
        self.fixture.now += 40
        with self.assertRaises(SourceError):
            self.pilot.collect()
        self.assertFalse(self.fixture.events)
        self.fixture.now += 1
        self.assertEqual(self.pilot.collect()["unique"], 108)
        pages = [params["page"] for _,p,params in self.fixture.events if p.endswith("/commits")]
        self.assertEqual(pages[0], "2")

    def test_worker_backoff_and_poll_after_failure(self):
        self.pilot.collect()
        self.send(self.fixture.push(), "one")
        self.handler = lambda req: (httpx.Response(429,headers={"Retry-After":"9"})
                                    if req.url.path.endswith("/branches") else self.fixture(req))
        with self.assertRaises(SourceError):
            self.pilot.work_once()
        self.assertEqual(self.rows("SELECT status,next_run FROM jobs"), [("retry",self.fixture.now+9)])
        self.handler = self.fixture
        self.fixture.now += 9
        self.pilot.work_once()
        self.assertEqual(self.pilot.summary()["unique"], 109)

    def test_insufficient_budget_and_missing_parent_never_publish(self):
        def too_low(req):
            result = self.fixture(req)
            result.headers["X-RateLimit-Remaining"] = "1"
            return result
        self.handler = too_low
        with self.assertRaises(SourceError):
            self.pilot.collect()
        self.assertFalse(any(p.get("per_page")=="97" for _,_,p in self.fixture.events))
        self.assertEqual(self.rows("SELECT active_version FROM projects"), [(None,)])
        self.fixture.now += 60
        self.handler = self.fixture
        self.pilot.collect()
        self.fixture.push()
        def truncate(req):
            result = self.fixture(req)
            if req.url.path.endswith("/commits") and req.url.params["page"] == "1":
                return httpx.Response(200, json=result.json()[:1])
            return result
        self.handler = truncate
        with self.assertRaises(SourceError):
            self.pilot.collect()
        self.assertEqual(self.pilot.summary()["unique"], 108)

    def test_reference_disagreement_rejects_new_snapshot(self):
        self.pilot.collect()
        self.fixture.push()
        def change(req):
            response = self.fixture(req)
            if req.url.params.get("per_page") == "97":
                rows = response.json()
                rows[0]["sha"] = "f"*40
                return httpx.Response(200, headers={"Link":response.headers["Link"]}, json=rows)
            return response
        self.handler = change
        with self.assertRaises(SourceError):
            self.pilot.collect()
        self.assertEqual(self.pilot.summary()["unique"], 108)
        self.assertEqual(self.rows("SELECT active_run,active_version FROM projects"), [(1,1)])
        self.handler = self.fixture
        self.assertEqual(self.pilot.collect()["unique"], 109)

    def test_rollup_corruption_is_rolled_back(self):
        real = rollup.collected
        def corrupt(db, repo, **kw):
            real(db, repo, **kw)
            db.execute("UPDATE daily_activity SET amount=amount+1")
        with patch.object(rollup, "collected", corrupt), self.assertRaises(SourceError):
            self.pilot.collect()
        self.assertEqual(self.rows("SELECT active_run,active_version FROM projects"), [(None,None)])
        self.assertFalse(self.rows("SELECT * FROM daily_activity"))
        self.assertEqual(self.pilot.collect()["team"], 104)

    def test_same_sha_with_changed_attribution_does_not_publish(self):
        def edited(req):
            response = self.fixture(req)
            if req.url.params.get("per_page") == "97" and req.url.params["page"] == "1":
                rows = response.json()
                rows[0]["author"] = {"id": 777, "type":"User"}
                return httpx.Response(200, json=rows, headers={"Link":response.headers["Link"]})
            return response
        self.handler = edited
        with self.assertRaises(SourceError):
            self.pilot.collect()
        self.assertEqual(self.rows("SELECT active_run FROM projects"), [(None,)])
        self.assertFalse(self.rows("SELECT * FROM daily_activity"))

    def test_moving_paged_branches_preserve_original_tip(self):
        self.fixture.refs.update({f"branch-{i}":self.fixture.refs["main"] for i in range(101)})
        self.pilot.collect(max_pages=3)
        self.fixture.push(force=True)
        first = self.pilot.collect()
        self.assertEqual((first["branches"], first["unique"]), (104,109))
        self.assertEqual(self.pilot.collect()["added"], 0)
        self.assertTrue(any(p.endswith("/branches") and params["page"]=="2"
                            for _,p,params in self.fixture.events))

    def test_signed_ping_wrong_scope_and_duplicate_delivery(self):
        self.pilot.collect()
        raw = self.fixture.push()
        self.assertEqual(self.send(b"{}", "ping", "ping")["result"], "pong")
        for bad in (b"", b"wrong", self.fixture.webhook_key+b"1"):
            with self.assertRaises(hooks.Rejected):
                self.pilot.deliver(raw, hooks.signature(raw,bad), "bad")
        for field in ("installation", "repository"):
            other = json.loads(raw)
            other[field]["id"] += 1
            with self.assertRaises(hooks.Rejected):
                self.send(json.dumps(other).encode(), "foreign")
        self.assertFalse(self.rows("SELECT * FROM jobs"))
        self.assertFalse(self.rows("SELECT * FROM deliveries"))
        self.assertEqual(self.send(raw, "same")["result"], "accepted")
        self.assertEqual(self.send(raw, "same")["result"], "duplicate")
        self.assertEqual(self.rows("SELECT count(*) FROM jobs"), [(1,)])
        self.pilot.work_once()
        self.assertEqual(self.pilot.summary()["unique"], 109)

    def test_reverse_delivery_force_delete_and_missing_push(self):
        self.pilot.collect()
        earlier = self.fixture.push()
        later = self.fixture.push(force=True)
        self.send(later, "later")
        self.send(earlier, "earlier")
        self.pilot.work_once()
        self.pilot.work_once()
        self.assertEqual(self.pilot.summary()["unique"], 110)
        self.send(self.fixture.push(delete=True), "delete")
        self.pilot.work_once()
        self.assertEqual(self.pilot.summary()["branches"], 2)
        self.assertEqual(self.pilot.summary()["unique"], 110)
        self.fixture.push()
        self.fixture.now += queue.POLL_SECONDS
        self.pilot.work_once()
        self.assertEqual(self.pilot.summary()["unique"], 111)
        self.assertEqual(self.pilot.collect()["added"], 0)

    def test_removal_cancels_only_matching_installation_and_blocks_restart(self):
        self.pilot.collect()
        raw = self.fixture.push()
        self.send(raw, "push")
        removal = {"installation":{"id":TARGET.installation_id}, "action":"removed",
                   "repositories_removed":[{"id":999}]}
        with self.assertRaises(hooks.Rejected):
            self.send(json.dumps(removal).encode(), "other", "installation_repositories")
        removal["repositories_removed"].append({"id":TARGET.repo_id})
        self.send(json.dumps(removal).encode(), "remove", "installation_repositories")
        self.assertEqual(self.rows("SELECT status FROM jobs"), [("cancelled",)])
        self.fixture.events.clear()
        for op in (self.pilot.work_once, self.pilot.collect, self.pilot.connect, self.pilot.summary):
            with self.assertRaises(Denied):
                op()
        self.assertFalse(self.fixture.events)

    def test_suspension_during_collection_stops_publication_and_future_reads(self):
        def suspended(req):
            result = self.fixture(req)
            if req.url.path == BASE+"/installation" and self.fixture.tokens:
                return httpx.Response(200, json={**result.json(), "suspended_at":"now"})
            return result
        self.handler = suspended
        with self.assertRaises(Denied):
            self.pilot.collect()
        self.assertEqual(self.rows("SELECT active_run,enabled FROM projects"), [(None,0)])
        self.assertFalse(self.fixture.tokens)
        self.handler = self.fixture
        with self.assertRaises(Denied):
            self.pilot.collect()

    def test_revoke_while_incremental_worker_has_the_lease(self):
        self.pilot.collect()
        self.send(self.fixture.push(), "active")
        before = self.rows("SELECT active_run,active_version FROM projects")

        def stop(req):
            result = self.fixture(req)
            if req.url.path == BASE+"/commits":
                raw = json.dumps({"installation":{"id":TARGET.installation_id},
                                  "action":"deleted"}).encode()
                self.send(raw, "revoke", "installation")
            return result
        self.handler = stop
        with self.assertRaises(Denied):
            self.pilot.work_once()
        self.assertEqual(self.rows("SELECT active_run,active_version FROM projects"), before)
        self.assertEqual(self.rows("SELECT status FROM jobs"), [("cancelled",)])
        self.assertFalse(self.rows("SELECT * FROM job_stage"))
        self.assertFalse(self.fixture.tokens)
