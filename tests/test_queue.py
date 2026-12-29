from datetime import date
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import httpx

from tiles import hooks, queue, store, worker
from tiles.activity import activity
from tiles.collector import collect
from tiles.mock import DEMO_REF, MockRepository, replay

DAY = date(2026, 6, 4)
REPO = 202
TEAM = {"people": True, "merges": True, "bots": True}


class QueueTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "queue.sqlite3"
        store.migrate(self.path)
        collect(self.path, REPO, day=DAY)
        self.time = 1_000_000

    def rows(self, sql, *args):
        with store.database(self.path) as db:
            return [tuple(r) for r in db.execute(sql, args)]

    def one(self, sql, *args):
        return self.rows(sql, *args)[0][0]

    def step(self, source=None):
        return worker.run_once(self.path, clock=lambda: self.time, source=source)

    def simulate(self, scenario):
        return hooks.simulate(self.path, REPO, scenario, at=self.time)

    def manual(self):
        with store.database(self.path) as db, store.transaction(db, write=True):
            return queue.enqueue(db, REPO, "manual", self.time)

    def refs(self):
        return dict(self.rows("""SELECT ref,head FROM branches b JOIN projects p
                                 ON b.repo=p.repo AND b.run=p.active_run"""))

    def source(self):
        with store.database(self.path) as db:
            return replay(db, REPO)

    def snapshot(self, path):
        with store.database(path) as db:
            rows = [tuple(r) for r in db.execute("""
                SELECT sha,author_id,authored_utc,tree_sha,parent_count,is_bot
                FROM commits ORDER BY sha
            """)]
            edges = [tuple(r) for r in db.execute("SELECT * FROM commit_parents ORDER BY sha,position")]
            data = activity(db, REPO, TEAM)
            del data["snapshot"]
            return rows, edges, data

    def test_observed_history_matches_full_import_including_force_delete_and_recreation(self):
        full = self.path.with_name("full.sqlite3")
        store.migrate(full)
        upstream = MockRepository(REPO, DAY)
        collect(full, REPO, day=DAY, source=upstream.respond)
        scenarios = ["push", "force", "delete", "create", "push", "bulk"]
        with patch("socket.getaddrinfo", side_effect=AssertionError("DNS")), \
             patch("socket.socket.connect", side_effect=AssertionError("network")):
            for kind, added in zip(scenarios, [3, 1, 0, 0, 3, 2051]):
                self.simulate(kind)
                self.step()
                payload = upstream.advance(kind)
                if kind == "bulk":
                    self.assertEqual(len(payload["commits"]), 2048)
                    self.assertEqual(self.one("SELECT pages FROM jobs ORDER BY id DESC"), 21)
                collect(full, REPO, source=upstream.respond)
                self.assertEqual(self.refs(), upstream.refs)
                self.assertEqual(self.one("SELECT added FROM jobs ORDER BY id DESC"), added)
                self.assertEqual(self.snapshot(self.path), self.snapshot(full), kind)
        self.assertEqual(self.one("PRAGMA integrity_check"), "ok")
        self.assertEqual(self.rows("PRAGMA foreign_key_check"), [])
        self.assertEqual(self.one("SELECT count(*) FROM job_stage"), 0)
        self.assertEqual(self.one("SELECT count(*) FROM commits"), 2061)
        # The real full-rescan button uses the same replayed, persistent upstream.
        collect(self.path, REPO)
        self.assertEqual(self.snapshot(self.path), self.snapshot(full))

    def test_duplicate_delivery_coalesced_heads_and_ignored_tags(self):
        a, b = self.simulate("duplicate")
        self.assertEqual((a["result"], b["result"], a["job"]), ("accepted", "duplicate", b["job"]))
        payload = MockRepository(REPO, DAY).advance("push")
        raw = json.dumps(payload).encode()
        again = hooks.receive(self.path, raw, hooks.signature(raw), "another", "push", at=self.time)
        self.assertEqual(again["job"], a["job"])
        self.assertEqual(self.simulate("tag")[0]["result"], "ignored")
        self.assertEqual(self.one("SELECT count(*) FROM jobs"), 1)
        self.assertEqual(self.one("SELECT count(*) FROM deliveries"), 3)
        self.step()
        self.assertIsNone(self.step())
        self.assertEqual(self.rows("SELECT added,attempts,status FROM jobs"), [(3, 1, "done")])

    def test_reverse_delivery_never_rewinds_latest_and_preserves_detached_tip(self):
        self.simulate("reverse")
        current = self.source()
        self.step()
        self.assertEqual(self.refs(), current.refs)
        self.step()
        self.assertEqual(self.refs(), current.refs)
        self.assertEqual({s for s, in self.rows("SELECT sha FROM commits")}, set(current.objects))
        self.assertEqual(self.rows("SELECT added FROM jobs ORDER BY id"), [(1,), (3,)])
        self.simulate("push")
        self.simulate("delete")
        self.step()
        self.step()
        self.assertNotIn(DEMO_REF, self.refs())
        self.assertEqual(self.one("SELECT count(*) FROM commits"), 10)

    def test_missed_webhook_periodic_and_manual_reconcile(self):
        self.simulate("missed")
        self.assertEqual(self.one("SELECT count(*) FROM deliveries"), 0)
        self.time = self.one("SELECT next_poll FROM projects") - 1
        self.assertIsNone(self.step())
        self.time += 1
        self.step()
        self.assertEqual(self.rows("SELECT kind,added FROM jobs"), [("poll", 3)])
        self.assertEqual(self.one("SELECT next_poll FROM projects"), self.time + 900)
        self.simulate("missed")
        self.assertEqual(self.manual(), self.manual())
        self.step()
        self.assertEqual(self.one("SELECT count(*) FROM commits"), 9)
        self.assertEqual(self.refs(), self.source().refs)
        before = self.one("SELECT active_run FROM projects")
        self.manual()
        src = self.source()
        self.step(src.respond)
        self.assertFalse(any(u.path.endswith("/commits") for u in src.requests))
        self.assertEqual(self.one("SELECT active_run FROM projects"), before)

    def test_known_parent_does_not_hide_a_second_parent_on_later_page(self):
        source = self.source()
        known = source.refs["main"]
        # Force the known parent ahead of an older, previously unobserved chain.
        branch = f"{1:040x}"
        for i in range(2, 122):
            branch = source.add(33, 600, [branch], number=i)
        tip = source.add(11, 0, [known, branch])
        source.refs["main"] = tip
        self.manual()
        self.step(source.respond)
        self.assertEqual(self.rows("SELECT pages,added,status FROM jobs"), [(2, 121, "done")])
        self.assertEqual(self.one("SELECT count(*) FROM commits"), 124)
        self.assertEqual(self.rows("SELECT parent_sha FROM commit_parents WHERE sha=? ORDER BY position", tip),
                         [(known,), (branch,)])

    def test_failed_branch_listing_does_not_remove_missing_refs(self):
        self.simulate("push")
        self.step()
        original = self.refs()
        src = self.source()
        del src.refs["sound-jam"]
        src.refs["other"] = src.refs["main"]
        self.manual()

        def partial(request):
            if request.url.path.endswith("/branches") and request.url.params["page"] == "2":
                return httpx.Response(503, text="private-error-detail")
            return src.respond(request)

        self.step(partial)
        self.assertEqual(self.refs(), original)
        self.assertNotIn("private-error", self.one("SELECT error FROM jobs ORDER BY id DESC"))
        self.time = self.one("SELECT next_run FROM jobs ORDER BY id DESC")
        self.step(src.respond)
        self.assertEqual(self.refs(), src.refs)

    def test_truncated_page_never_publishes_and_retry_completes(self):
        self.simulate("push")
        original = self.refs()
        src = self.source()

        def partial(request):
            response = src.respond(request)
            if request.url.path.endswith("/commits"):
                return httpx.Response(200, json=response.json()[:1])
            return response

        self.step(partial)
        self.assertEqual(self.refs(), original)
        self.assertEqual(self.rows("SELECT status,pages FROM jobs"), [("retry", 0)])
        self.assertEqual(self.one("SELECT count(*) FROM job_stage"), 0)
        self.time = self.one("SELECT next_run FROM jobs")
        self.step()
        self.assertEqual(self.refs(), src.refs)

    def test_retry_after_rate_reset_and_repository_pause(self):
        self.simulate("push")
        self.manual()
        for seconds, reset in [(17, 8), (3, 42)]:
            def limited(request):
                return httpx.Response(429, headers={"Retry-After": str(seconds),
                                                    "X-RateLimit-Reset": str(self.time+reset)})
            self.step(limited)
            deadline = self.time + max(seconds, reset)
            self.assertEqual(self.one("SELECT limited_until FROM projects"), deadline)
            self.time = deadline-1
            self.assertIsNone(self.step())
            self.time = deadline
            # An unrelated queued reconciliation can run after the shared limit expires.
            if self.one("SELECT status FROM jobs WHERE id=2") == "queued":
                self.assertEqual(self.step(), 2)
        self.step()
        self.assertEqual(self.rows("SELECT status,attempts FROM jobs WHERE id=1"), [("done", 3)])
        self.assertEqual(self.one("SELECT count(*) FROM commits"), 6)

    def test_missing_object_on_earlier_page_rechecks_immutable_head(self):
        src = self.source()
        tip = src.refs["main"]
        for _ in range(128):
            tip = src.add(22, 0, [tip])
        src.refs["main"] = tip
        self.manual()

        def hole(request):
            response = src.respond(request)
            if request.url.path.endswith("/commits") and request.url.params["page"] == "1":
                data = response.json()
                del data[29]
                return httpx.Response(200, json=data, headers={"Link": response.headers["Link"]})
            return response

        self.step(hole)
        self.assertEqual(self.rows("SELECT status,pages FROM jobs"), [("retry", 1)])
        self.assertEqual(self.one("SELECT next_page FROM job_targets WHERE sha=?", tip), 1)
        self.assertEqual(self.one("SELECT count(*) FROM commits"), 3)
        self.time = self.one("SELECT next_run FROM jobs")
        self.step(src.respond)
        self.assertEqual(self.rows("SELECT status,added FROM jobs"), [("done", 128)])
        self.assertEqual(self.refs(), src.refs)

    def test_recheck_observes_moving_branch_and_preserves_old_tip(self):
        src = self.source()
        old = src.advance("push")["after"]
        self.manual()

        def moving(request):
            response = src.respond(request)
            if request.url.path.endswith("/commits") and request.url.params["sha"] == old:
                src.advance("force")
            return response

        self.step(moving)
        self.assertEqual(self.refs(), src.refs)
        self.assertEqual(self.rows("SELECT status,added FROM jobs"), [("done", 4)])
        self.assertEqual(self.one("SELECT count(*) FROM commits WHERE sha=?", old), 1)

    def test_repeated_lease_expiry_stops_and_preserves_job(self):
        self.manual()
        with store.database(self.path) as db:
            for i in range(queue.MAX_ATTEMPTS):
                with store.transaction(db, write=True):
                    lease = queue.claim(db, self.time)
                    self.assertEqual(lease["attempts"], i+1)
                self.time += queue.LEASE_SECONDS
            with store.transaction(db, write=True):
                self.assertIsNone(queue.claim(db, self.time))
            self.assertEqual(queue.overview(db, REPO, self.time)["failed"], 1)
            with store.transaction(db, write=True):
                queue.retry(db, lease["id"], self.time)
        self.step()
        self.assertEqual(self.rows("SELECT status,attempts FROM jobs"), [("done", 1)])

    def test_terminal_failure_visible_and_manual_retry(self):
        self.simulate("outage")
        for attempt in range(1, 6):
            self.step()
            status, next_run = self.rows("SELECT status,next_run FROM jobs")[0]
            self.assertGreaterEqual(next_run - self.time, 2**attempt)
            self.assertLessEqual(next_run - self.time, 2**attempt * 1.5)
            self.assertEqual(status, "retry" if attempt < 5 else "failed")
            self.time = next_run
        self.assertIsNone(self.step())
        with store.database(self.path) as db, store.transaction(db, write=True):
            info = queue.overview(db, REPO, self.time)
            self.assertEqual((info["failed"], info["pending"]), (1, 0))
            self.assertIn("503", info["jobs"][0]["error"])
            self.assertNotIn("owner", info["jobs"][0])
            queue.retry(db, 1, self.time)
        self.step()
        self.assertEqual(self.rows("SELECT status,added FROM jobs"), [("done", 3)])

    def test_crash_in_child_process_resumes_pinned_page_after_lease_expiry(self):
        self.simulate("bulk")
        code = """
import os, sys
from pathlib import Path
from tiles import mock, store, worker
path=Path(sys.argv[1])
with store.database(path) as db:
    src=mock.replay(db,202)
def interrupt(req):
    if req.url.path.endswith('/commits') and req.url.params['page']=='2':
        os._exit(47)
    return src.respond(req)
worker.run_once(path,clock=lambda:1_000_000,source=interrupt)
"""
        proc = subprocess.run([sys.executable, "-c", code, str(self.path)],
                              cwd=Path(__file__).resolve().parents[1])
        self.assertEqual(proc.returncode, 47)
        self.assertEqual(self.rows("SELECT status,pages FROM jobs"), [("running", 1)])
        self.assertEqual(self.one("SELECT count(*) FROM job_stage"), 100)
        self.assertEqual(self.one("SELECT count(*) FROM commits"), 3)
        with store.database(self.path) as db:
            old = db.execute("SELECT * FROM jobs").fetchone()
        self.time += queue.LEASE_SECONDS-1
        self.assertIsNone(self.step())
        self.time += 1
        source = self.source()
        self.step(source.respond)
        history = [r.params["page"] for r in source.requests if r.path.endswith("/commits")]
        self.assertEqual(history, list(map(str, range(2, 22))))
        self.assertEqual(self.rows("SELECT status,pages,attempts,added FROM jobs"), [("done", 21, 2, 2051)])
        with store.database(self.path) as db, self.assertRaises(queue.LostLease):
            queue.renew(db, old, self.time)
        self.assertEqual(self.one("PRAGMA integrity_check"), "ok")

    def test_paused_full_import_defers_queue(self):
        collect(self.path, REPO, max_pages=2)
        self.simulate("push")
        self.assertIsNone(self.step())
        self.assertEqual(self.one("SELECT attempts FROM jobs"), 0)
        collect(self.path, REPO)
        self.step()
        self.assertEqual(self.rows("SELECT added,status FROM jobs"), [(0, "done")])
        self.assertEqual(self.one("SELECT count(*) FROM commits"), 6)

    def test_failed_publication_is_atomic_and_does_not_refetch_saved_pages(self):
        self.simulate("push")
        original = self.refs()
        self.rows("""CREATE TRIGGER fail_jobs BEFORE UPDATE ON jobs WHEN NEW.status='done'
                     BEGIN SELECT RAISE(ABORT,'interrupt publication'); END""")
        self.step()
        self.assertEqual(self.refs(), original)
        self.assertEqual(self.one("SELECT count(*) FROM commits"), 3)
        self.assertEqual(self.one("SELECT count(*) FROM job_stage"), 3)
        self.rows("DROP TRIGGER fail_jobs")
        self.time = self.one("SELECT next_run FROM jobs")
        src = self.source()
        self.step(src.respond)
        self.assertFalse(any(u.path.endswith("/commits") for u in src.requests))
        self.assertEqual(self.refs(), src.refs)
        self.assertEqual(self.one("SELECT count(*) FROM commits"), 6)
