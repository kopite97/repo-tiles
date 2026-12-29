from datetime import date
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from tiles import hooks, mock, paths, review, rollup, store, worker
from tiles.activity import activity, windows
from tiles.collector import collect

DAY = date(2026,6,4)
CFG = dict(people=True, bots=True, merges=True, days=7, heatDays=182)


class RollupTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "activity.sqlite3"
        store.migrate(self.path)
        collect(self.path, 202, day=DAY)

    def one(self, sql, *args):
        with store.database(self.path) as db:
            return db.execute(sql, args).fetchone()[0]

    def info(self, version=None):
        with store.database(self.path) as db:
            return review.summary(db, 202, version)

    def data(self):
        with store.database(self.path) as db, store.transaction(db):
            return activity(db, 202, CFG)

    def apply(self, cfg, **kw):
        return rollup.rebuild(self.path, 202, self.info()["version"], config=cfg, **kw)

    def sample(self):
        hooks.simulate(self.path, 202, "examples")
        worker.run_once(self.path)
        with store.database(self.path) as db:
            return {case:sha for sha, case in mock.replay(db, 202).examples.items()}

    def test_local_dates_use_author_instant_not_sender_or_committer(self):
        src = mock.MockRepository(202, DAY)
        for sha, at in [(src.refs["main"], "14:59:00"), (src.refs["sound-jam"], "15:00:00")]:
            item = src.objects[sha]
            item["commit"]["author"]["date"] = "2026-06-03T"+at+"Z"
            item["commit"]["committer"] = {"date":"2000-05-01T10:30:00Z"}
            item["committer"] = {"id":11}
            item["sender"] = {"id":99}
        alternate = self.path.with_name("utc.sqlite3")
        store.migrate(alternate)
        collect(alternate, 202, day=DAY, source=src.respond)
        with store.database(alternate) as db:
            daily = activity(db, 202, CFG)
            cfg = review.summary(db, 202, 1)["config"]
            self.assertEqual(windows(daily, CFG, {})["graph"]["counts"][-2:], [1,1])
            self.assertEqual(windows(daily, CFG, {"member":"b"})["graph"]["counts"][-2:], [1,0])
            self.assertEqual(windows(daily, CFG, {"member":"c"})["graph"]["counts"][-2:], [0,1])
        cfg["timezone"]="UTC"
        rollup.rebuild(alternate, 202, 1, config=cfg)
        with store.database(alternate) as db:
            daily=activity(db,202,CFG)
            self.assertEqual(windows(daily, CFG, {})["graph"]["counts"][-2:], [2,0])
            self.assertEqual(daily["timezone"],"UTC")
            self.assertEqual(db.execute("SELECT count(*) FROM classifications WHERE version=1").fetchone()[0],3)

    def test_examples_correct_only_one_sha_bot_override_and_restore(self):
        cases = self.sample()
        info = self.info()
        self.assertEqual(info["filePages"], 0)
        self.assertNotIn(99, [a["id"] for a in self.info(1)["config"]["authors"]])
        self.assertEqual(info["counts"],dict(total=11, included=10, empty=1, excluded=0,
                                             pending=0, unknown=1, merges=1, bots=1, ordinary=8))
        before = self.data()
        self.assertEqual(windows(before,CFG,{"member":"unknown"})["graph"]["total"], 1)
        cfg = info["config"]
        cfg["assignments"] = [dict(sha=cases["unknown"], author=11)]
        cfg["exclusions"] = ["Docs/Plans/**"]
        for author in cfg["authors"]:
            if author["id"] in (11,22):
                author["alias"] = "같은 별칭"
            if author["id"] == 99:
                author["bot"] = "human"
        version = self.apply(cfg)
        updated = self.info()
        self.assertEqual(updated["counts"]["unknown"], 0)
        self.assertEqual(updated["counts"]["excluded"], 1)
        self.assertEqual(updated["counts"]["bots"], 0)
        self.assertEqual(updated["counts"]["empty"], 1)
        self.assertEqual(self.one("SELECT author_id FROM commits WHERE sha=?",cases["unknown"]),None)
        self.assertEqual(self.one("SELECT author_id FROM classifications WHERE sha=? AND version=?",
                                  cases["unknown"],version),11)
        data = self.data()
        self.assertEqual(len([s for s in data["series"] if s["label"]=="같은 별칭"]),2)
        self.assertEqual(windows(data, CFG, {})["graph"]["total"],7)
        self.assertEqual(windows(data, CFG, {"merge":"true"})["graph"]["total"],8)
        self.assertEqual(self.info(2)["config"]["assignments"],[])
        rollup.rebuild(self.path,202,version,restore=2)
        self.assertEqual(self.info()["history"][0]["restored_from"], 2)
        self.assertEqual(self.data()["series"],before["series"])
        with self.assertRaises(rollup.Conflict):
            rollup.rebuild(self.path,202,version,config=cfg)

    def test_revert_and_empty_commit_have_different_tree_evidence(self):
        src=mock.MockRepository(202,DAY)
        main=src.refs["main"]
        edit=src.add(11,0,[main])
        revert=src.add(11,0,[edit])
        empty=src.add(11,0,[revert])
        src.objects[revert]["commit"]["message"]="Revert synthetic private detail"
        for sha in (revert,empty):
            src.objects[sha]["commit"]["tree"]=src.objects[main]["commit"]["tree"]
        src.refs["main"]=empty
        collect(self.path,202,source=src.respond)
        with store.database(self.path) as db:
            result=dict(db.execute("SELECT sha,verdict FROM classifications WHERE version=2"))
            self.assertEqual([result[sha] for sha in (edit,revert,empty)],["include","include","empty"])
            self.assertNotIn("synthetic private detail"," ".join(db.iterdump()))

    def test_named_timezone_observes_daylight_saving(self):
        src=mock.MockRepository(202,DAY)
        winter=src.add(11,0,[src.refs["main"]])
        summer=src.add(11,0,[winter])
        src.refs["main"]=summer
        for sha,instant in [(winter,"2026-01-15T07:30:00Z"),(summer,"2026-06-01T07:30:00Z")]:
            src.objects[sha]["commit"]["author"]["date"]=instant
        collect(self.path,202,source=src.respond)
        cfg=self.info()["config"]
        cfg["timezone"]="America/Los_Angeles"
        version=self.apply(cfg)
        self.assertEqual(self.one("SELECT day FROM classifications WHERE version=? AND sha=?",version,winter),"2026-01-14")
        self.assertEqual(self.one("SELECT day FROM classifications WHERE version=? AND sha=?",version,summer),"2026-06-01")

    def test_all_day_windows_members_filters_and_totals_agree(self):
        self.sample()
        data = self.data()
        users = [s["key"] for s in data["series"] if s["key"]!="bot"]
        for merge in ("true","false"):
            for bot in ("true","false"):
                for days,heat in ((7,91),(14,182),(30,365)):
                    q = dict(merge=merge,bot=bot,days=str(days),heatDays=str(heat))
                    answer = windows(data, CFG, q)
                    for key in ("graph","heatmap"):
                        values = answer[key]["counts"]
                        self.assertEqual(sum(values),answer[key]["total"])
                        self.assertEqual(sum(v>0 for v in values),answer[key]["activeDays"])
                    self.assertEqual(answer["heatmap"]["counts"][-days:],answer["graph"]["counts"])
                    members = [windows(data,CFG,dict(q,member=key))["graph"]["total"] for key in users]
                    self.assertEqual(sum(members)+(bot=="true"),answer["graph"]["total"])
        oldest=windows(data,CFG,dict(days="30",heatDays="365",end="2025-06-05"))
        self.assertEqual(len(oldest["graph"]["counts"]),30)
        self.assertEqual(oldest["graph"]["to"],"2025-06-05")

    def test_missing_file_evidence_keeps_active_version_and_blocks_restricted_data(self):
        class Uncertain(paths.MockChanges):
            def files(self, sha, page):
                return paths.FilePage((paths.Change("Docs/Plans/a"),), complete=False)
        previous = self.data()
        cfg = self.info()["config"]
        cfg["exclusions"] = ["Docs/Plans/**"]
        self.apply(cfg, source=Uncertain())
        info = self.info()
        self.assertEqual((info["active"],info["status"],info["counts"]["pending"]),(1,"incomplete",3))
        self.assertEqual(self.one("SELECT count(*) FROM daily_activity WHERE version=2"),0)
        with self.assertRaises(rollup.Incomplete):
            self.data()
        rollup.rebuild(self.path,202,2,restore=1)
        self.assertEqual(self.data()["series"],previous["series"])

    def test_write_interruption_preserves_prior_snapshot_and_explicit_delay(self):
        cfg = self.info()["config"]
        cfg["timezone"]="UTC"
        before = self.data()
        with store.database(self.path) as db:
            db.execute("""CREATE TRIGGER fail_aggregate BEFORE INSERT ON daily_activity
                          WHEN NEW.version=2 BEGIN SELECT RAISE(ABORT,'stop'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.apply(cfg)
        self.assertEqual(self.info()["status"],"failed")
        after = self.data()
        self.assertEqual(after["sync"],"failed")
        self.assertEqual(after["series"],before["series"])
        self.assertEqual(after["timezone"],"Asia/Seoul")
        self.assertEqual(self.one("SELECT count(*) FROM classifications WHERE version=2"),0)
        self.apply(cfg)
        self.assertEqual(self.data()["timezone"],"UTC")

    def test_reader_sees_one_version_and_startup_recovers_unfinished_work(self):
        old = self.data()
        cfg = self.info()["config"]
        cfg["timezone"]="America/Los_Angeles"
        with store.database(self.path) as db, store.transaction(db,write=True):
            rollup._start(db,rollup.project(db,202),cfg,"manual")
        with store.database(self.path) as reader, store.transaction(reader):
            data = activity(reader,202,CFG)
            self.assertEqual(data["sync"],"building")
            self.assertEqual(data["series"],old["series"])
            store.migrate(self.path)
            self.assertEqual(activity(reader,202,CFG),data)
        current = self.data()
        self.assertEqual(current["timezone"],"America/Los_Angeles")
        self.assertEqual(current["sync"],"complete")
        self.assertNotEqual(current["snapshot"],old["snapshot"])

    def test_incremental_and_full_paths_reuse_only_complete_records(self):
        cfg=self.info()["config"]
        cfg["exclusions"]=["Docs/Plans/**"]
        self.apply(cfg)
        self.assertEqual(self.info()["filePages"],3)
        self.sample()
        after = self.info()
        self.assertEqual(after["filePages"],6)
        self.assertEqual(after["treeReads"],6)
        self.assertEqual(self.one("SELECT reason FROM classifications WHERE version=3 AND verdict='excluded'"),
                         "tree_paths")
        self.assertEqual(after["counts"]["excluded"],1)
        before = self.data()
        collect(self.path,202)
        self.assertEqual(self.info()["filePages"],0)
        self.assertEqual(self.data()["series"],before["series"])
        self.apply(self.info()["config"])
        self.assertEqual(self.data()["series"],before["series"])
        self.assertEqual(self.info()["filePages"],9)
        with store.database(self.path) as db:
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0],"ok")

    def test_new_unresolved_commit_never_creates_a_false_zero(self):
        cfg=self.info()["config"]
        cfg["exclusions"]=["Docs/Plans/**"]
        self.apply(cfg)
        old=self.data()
        hooks.simulate(self.path,202,"push")
        with patch.object(paths.MockChanges,"files",side_effect=paths.Unavailable):
            worker.run_once(self.path)
        after=self.data()
        self.assertEqual(after["series"],old["series"])
        self.assertEqual(after["snapshot"],old["snapshot"])
        self.assertEqual(after["sync"],"incomplete")
        self.assertEqual(self.info()["counts"]["pending"],3)
        self.apply(self.info()["config"])
        self.assertEqual(self.data()["sync"],"complete")
        self.assertNotEqual(self.data()["series"],old["series"])
