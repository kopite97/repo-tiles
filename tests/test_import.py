from datetime import date
from pathlib import Path
import json
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import httpx

from tiles import store
from tiles.activity import activity, reports
from tiles.collector import Busy, collect
from tiles.mock import PRIMARY, MockRepository
from tiles.source import SourceError

DAY = date(2026, 6, 4)
TEAM = {"people": True, "merges": True, "bots": True}


class CollectTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)/"test.sqlite3"
        store.migrate(self.path)

    def rows(self, sql, *args):
        with store.database(self.path) as db:
            return [tuple(r) for r in db.execute(sql, args)]

    def run_import(self, source, **kw):
        return collect(self.path, source.repo, source=source.respond, day=DAY, **kw)

    def test_all_remote_heads_and_no_network(self):
        repo = MockRepository(PRIMARY, DAY)
        with patch("socket.getaddrinfo", side_effect=AssertionError("DNS")), \
             patch("socket.socket.connect", side_effect=AssertionError("network")):
            run = self.run_import(repo)
        self.assertEqual(run["status"], "complete")
        self.assertEqual(run["received"], 3939)
        self.assertEqual(run["history_pages"], 42)
        self.assertEqual(run["pages"], 46)
        self.assertEqual(self.rows("SELECT count(*) FROM heads"), [(3,)])
        self.assertEqual(self.rows("SELECT count(*) FROM branches"), [(4,)])
        rows = self.rows("SELECT sha FROM commits WHERE repo=?", PRIMARY)
        self.assertEqual({r[0] for r in rows}, set(repo.objects))
        self.assertEqual(len(rows), 1315)
        self.assertEqual(len(rows)-len(repo.history(repo.refs["main"])), 3)
        self.assertEqual(dict(self.rows("SELECT ref,head FROM branches")), repo.refs)
        self.assertEqual(self.rows("PRAGMA foreign_key_check"), [])
        self.assertEqual(self.rows("PRAGMA integrity_check"), [("ok",)])
        self.assertEqual(self.rows("PRAGMA journal_mode"), [("wal",)])
        self.assertEqual(self.rows("PRAGMA user_version"), [(4,)])
        for url in repo.requests:
            if url.path.endswith("/commits"):
                self.assertIn(url.params["sha"], repo.refs.values())
                self.assertEqual(url.params["per_page"], "100")
                self.assertNotIn("since", url.params)
        with store.database(self.path) as db:
            preview = activity(db, PRIMARY, TEAM)
            group = [s for s in preview["series"] if s["key"] != "bot"]
            self.assertEqual(sum(sum(s["counts"][:7]) for s in group), 330)
            self.assertEqual(sum(sum(s["merges"][:7]) for s in group), 60)
            self.assertEqual(sum(sum(s["counts"][:182]) for s in group), 658)

    def test_restart_in_a_separate_process_starts_at_next_page(self):
        code = """
from datetime import date
from pathlib import Path
import sys
from tiles.collector import collect
collect(Path(sys.argv[1]),101,day=date(2026,6,4),max_pages=3)
"""
        subprocess.run([sys.executable, "-c", code, str(self.path)], check=True,
                       cwd=Path(__file__).resolve().parents[1])
        self.assertEqual(self.rows("SELECT count(*) FROM commits"), [(100,)])
        self.assertEqual(self.rows("SELECT status,pages FROM runs"), [("paused", 3)])
        with store.database(self.path) as db:
            with self.assertRaises(LookupError):
                activity(db, PRIMARY, TEAM)
        repo = MockRepository(PRIMARY, DAY)
        self.run_import(repo)
        self.assertEqual(repo.requests[1].params["page"], "2")
        self.assertEqual(self.rows("SELECT status,pages FROM runs"), [("complete",46)])
        self.assertEqual(self.rows("SELECT count(*) FROM commits"), [(1315,)])

    def test_branch_pagination_and_verification_resume(self):
        repo = MockRepository(202, DAY)
        for i in range(103):
            repo.refs[f"misc/{i}"] = repo.refs["main"]
        first = self.run_import(repo, branch_size=100, max_pages=1)
        self.assertEqual(first["phase"], "branches")
        repo.requests.clear()
        second = self.run_import(repo, max_pages=4)
        self.assertEqual(repo.requests[1].params["page"], "2")
        self.assertEqual(repo.requests[1].params["per_page"], "100")
        self.assertEqual(second["phase"], "verify")
        self.assertEqual(second["branch_page"], 2)
        final = self.run_import(repo)
        self.assertEqual(final["id"], first["id"])
        self.assertEqual(self.rows("SELECT count(*) FROM branches"), [(105,)])
        self.assertEqual(self.rows("SELECT count(*) FROM heads"), [(2,)])

    def test_sha_scoped_by_repo_and_rename_is_idempotent(self):
        primary = MockRepository(PRIMARY, DAY)
        secondary = MockRepository(202, DAY)
        self.run_import(primary)
        self.run_import(secondary)
        root = min(primary.objects)
        self.assertEqual(self.rows("SELECT repo FROM commits WHERE sha=? ORDER BY repo", root),
                         [(101,), (202,)])
        before = self.rows("SELECT count(*) FROM commit_parents")
        secondary.full_name = "other/Orbit-renamed"
        self.run_import(secondary)
        self.assertEqual(self.rows("SELECT repo,full_name FROM projects ORDER BY repo"),
                         [(101,"demo/Studio"),(202,"other/Orbit-renamed")])
        self.assertEqual(self.rows("SELECT count(*) FROM commit_parents"), before)
        with store.database(self.path) as db:
            first, second = reports(db)
            self.assertEqual((first["published"],second["published"],second["added"]), (1315,3,0))

    def test_head_changes_during_pagination_are_reconciled(self):
        repo = MockRepository(202, DAY)
        initial = repo.refs["main"]
        self.run_import(repo, max_pages=1)
        repo.refs["main"] = repo.add(22, 0, [initial])
        extra = repo.add(11, 0, [initial])
        repo.refs["작업/새 브랜치"] = extra
        del repo.refs["sound-jam"]
        self.run_import(repo)
        history = [url.params["sha"] for url in repo.requests if url.path.endswith("/commits")]
        self.assertEqual(history[0],initial)
        self.assertIn(extra,history)
        self.assertIn(repo.refs["main"],history)
        self.assertEqual(self.rows("SELECT count(*) FROM commits"),[(5,)])
        self.assertEqual(dict(self.rows("SELECT ref,head FROM branches")),repo.refs)

    def test_failed_history_keeps_old_snapshot_and_retry_is_atomic(self):
        repo = MockRepository(202,DAY)
        first = self.run_import(repo)
        new = repo.add(11,0,[repo.refs["main"]])
        repo.refs["main"] = new
        # One branch page, three pages from sound-jam, then the first new main page.
        self.run_import(repo, history_size=1, max_pages=5)
        self.assertEqual(self.rows("SELECT next_page FROM heads WHERE sha=?",new),[(2,)])
        def fail(request):
            if request.url.path.endswith("/commits"):
                return httpx.Response(503, text="do-not-store-response")
            return repo.respond(request)
        with self.assertRaises(SourceError):
            collect(self.path, 202, source=fail)
        with store.database(self.path) as db:
            report = reports(db)[1]
            self.assertEqual(report["status"], "failed")
            self.assertEqual(report["activeRun"], first["id"])
            self.assertEqual((report["total"],report["published"]),(4,3))
            self.assertNotIn("do-not-store",report["error"])
            self.assertEqual(sum(s["counts"][0] for s in activity(db,202,TEAM)["series"]),0)
        self.run_import(repo)
        with store.database(self.path) as db:
            self.assertEqual(reports(db)[1]["published"],4)
            self.assertEqual(sum(s["counts"][0] for s in activity(db,202,TEAM)["series"]),1)

    def test_mid_page_database_failure_rolls_back_objects_edges_and_cursor(self):
        repo = MockRepository(202, DAY)
        self.run_import(repo, max_pages=1)
        with store.database(self.path) as db:
            db.execute("""
                CREATE TRIGGER simulate_interruption BEFORE INSERT ON commits
                WHEN (SELECT count(*) FROM commits)=1 BEGIN SELECT RAISE(ABORT,'stop'); END
            """)
        with self.assertRaises(SourceError):
            self.run_import(repo)
        self.assertEqual(self.rows("SELECT count(*) FROM commits"),[(0,)])
        self.assertEqual(self.rows("SELECT count(*) FROM commit_parents"),[(0,)])
        self.assertEqual(self.rows("SELECT pages,history_pages FROM runs"),[(1,0)])
        self.assertEqual(self.rows("SELECT DISTINCT next_page FROM heads"),[(1,)])
        with store.database(self.path) as db:
            db.execute("DROP TRIGGER simulate_interruption")
        self.run_import(repo)
        self.assertEqual(self.rows("SELECT count(*) FROM commits"),[(3,)])

    def test_truncated_history_never_published(self):
        repo = MockRepository(202, DAY)
        def truncated(request):
            result = repo.respond(request)
            if request.url.path.endswith("/commits"):
                return httpx.Response(200,json=result.json()[:1])
            return result
        with self.assertRaises(SourceError):
            collect(self.path, 202,source=truncated,day=DAY)
        self.assertEqual(self.rows("SELECT active_run FROM projects"),[(None,)])
        self.assertEqual(self.rows("SELECT count(*) FROM commits"),[(0,)])
        self.run_import(repo)

    def test_metadata_allowlist_and_unlinked_author(self):
        repo = MockRepository(202,DAY)
        item = repo.objects[repo.refs["main"]]
        item.update(author=None,committer={"id":88})
        item["commit"]["author"]["email"]="private-test@example.invalid"
        item["commit"]["message"]="synthetic-secret"
        item["commit"]["committer"]={"date":"2010-01-01T00:00:00Z"}
        self.run_import(repo)
        self.assertEqual(self.rows("SELECT author_id,authored_utc FROM commits WHERE sha=?",item["sha"]),
                         [(None,"2026-05-29T15:30:00+00:00")])
        with store.database(self.path) as db:
            projection=activity(db,202,TEAM)
            unknown=next(r for r in projection["series"] if r["key"]=="unknown")
            self.assertEqual(unknown["counts"][5],1)
            dump=" ".join(db.iterdump())+json.dumps(projection)
            for private in ("private-test", "synthetic-secret", "2010-01-01"):
                self.assertNotIn(private,dump)

    def test_empty_repository_and_busy_guard(self):
        repo=MockRepository(202,DAY)
        repo.refs.clear()
        def overlap(request):
            with self.assertRaises(Busy):
                self.run_import(repo)
            return repo.respond(request)
        result=collect(self.path,202,source=overlap,day=DAY)
        self.assertEqual((result["status"],result["received"]),("complete",0))
        with store.database(self.path) as db:
            self.assertEqual(sum(activity(db,202,TEAM)["series"][0]["counts"]),0)
