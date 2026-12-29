"""Backups, fail-closed restore, and mock release checks never change an active workspace."""
from datetime import datetime, UTC, timedelta
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import ops
import repotiles
from tiles import access, hooks, operations, queue, recovery, rollup, store, worker
from tiles.collector import collect


class Recovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root/".local"/"repotiles.sqlite3"
        store.migrate(self.path)
        collect(self.path,202)
        access.bootstrap(self.path)
        with store.database(self.path) as db:
            team = repotiles.widget(repotiles.Settings(),"old","active",202)
            store.save_widget(db,team)
            db.execute("INSERT INTO sessions VALUES(?,1,1,1,9999999999,NULL)",(access.digest("old-session"),))
        self.vault = recovery.vault(self.path)

    def test_online_backup_sees_only_committed_wal_and_removes_sessions(self):
        with store.database(self.path) as writer:
            writer.execute("PRAGMA wal_autocheckpoint=0")
            access.record(writer,None,202,"committed",200)
            writer.execute("BEGIN IMMEDIATE")
            access.record(writer,None,202,"incomplete",200)
            folder = recovery.snapshot(self.path)
            writer.rollback()
            self.assertEqual(writer.execute("SELECT count(*) FROM sessions").fetchone()[0],1)
        self.assertEqual({p.name for p in folder.iterdir()},{"data.sqlite3","manifest.json"})
        self.assertEqual(recovery.verify(folder)["totals"]["202"]["commits"],3)
        with recovery.readonly(folder/"data.sqlite3",immutable=True) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM sessions").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT action FROM audit_log ORDER BY id DESC").fetchone()[0],"committed")
        self.assertNotIn("old-session", (folder/"manifest.json").read_text())

    def test_one_daily_snapshot_per_seoul_date_and_restart(self):
        a = datetime(2026,12,2,14,59,tzinfo=UTC)
        runtime = operations.Runtime(self.path)
        runtime.tick(a)
        operations.Runtime(self.path).tick(a+timedelta(seconds=30))
        runtime.tick(a+timedelta(minutes=1))
        self.assertEqual(sorted(p.name for p in self.vault.iterdir()),["daily-2026-12-02","daily-2026-12-03"])
        self.assertEqual(runtime.daily_at,(a+timedelta(minutes=1)).isoformat())
        with patch.object(recovery,"snapshot",side_effect=OSError("disk")), self.assertLogs("tiles.operations"):
            runtime.tick()
        self.assertTrue(runtime.backup_error)
        runtime.tick(a+timedelta(minutes=2))
        self.assertFalse(runtime.backup_error)

    def test_pre_migration_backup_is_mandatory_and_schema_preserved(self):
        old = self.root/"old.sqlite3"
        with store.database(old) as db:
            db.executescript(Path(store.__file__).with_name("001_initial.sql").read_text(encoding="utf8"))
            db.execute("PRAGMA user_version=1")
        with patch.object(recovery,"copy_database",side_effect=OSError("storage unavailable")):
            with self.assertRaises(OSError):
                store.migrate(old)
        with recovery.readonly(old) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0],1)
        self.assertFalse(list(self.vault.iterdir()))
        store.migrate(old)
        store.migrate(old)
        archives = list(self.vault.glob("migration-*"))
        self.assertEqual(len(archives),1)
        self.assertEqual(recovery.verify(archives[0])["schema"],1)
        isolated = recovery.restore(archives[0],self.root/"legacy")
        self.assertEqual((isolated["state"],isolated["schema"]),("quarantined",1))
        with self.assertRaises(recovery.UnsafeRecovery):
            recovery.restore(archives[0],self.root/"refused",authority=self.path)

    def test_tampering_is_detected_before_a_restore_appears(self):
        folder = recovery.snapshot(self.path)
        target = self.root/"candidate"
        db = folder/"data.sqlite3"
        data = db.read_bytes()
        db.write_bytes(data[:-1]+bytes([data[-1]^1]))
        with self.assertRaises(recovery.UnsafeRecovery):
            recovery.restore(folder,target,authority=self.path)
        self.assertFalse(target.exists())
        self.assertTrue(self.path.exists())
        self.assertFalse(list(self.root.glob(".restoring-*")))

    def test_matching_file_hash_does_not_hide_wrong_daily_totals(self):
        folder = recovery.snapshot(self.path)
        data = folder/"data.sqlite3"
        with store.database(data) as db:
            db.execute("UPDATE daily_activity SET amount=amount+1")
        manifest = folder/"manifest.json"
        meta = json.loads(manifest.read_text())
        meta.update(sha256=recovery.digest(data),bytes=data.stat().st_size)
        manifest.write_text(json.dumps(meta))
        with self.assertRaisesRegex(recovery.UnsafeRecovery,"일별 집계"):
            recovery.verify(folder)

    def test_bad_link_registry_and_foreign_key_are_not_published(self):
        with store.database(self.path) as db:
            db.execute("UPDATE widget_links SET revoked='invalid'")
            with self.assertRaisesRegex(recovery.UnsafeRecovery,"공유 주소"):
                recovery.snapshot(self.path)
            db.execute("UPDATE widget_links SET revoked=NULL")
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("UPDATE memberships SET account=900 WHERE account=1")
            with self.assertRaisesRegex(recovery.UnsafeRecovery,"외래 키"):
                recovery.snapshot(self.path)
        self.assertFalse(list(self.vault.iterdir()))

    def test_absent_authority_quarantines_everything_and_prevents_boot(self):
        folder = recovery.snapshot(self.path)
        out = self.root/"recovery"
        report = recovery.restore(folder,out)
        self.assertEqual(report["state"],"quarantined")
        restored = out/self.path.name
        with recovery.readonly(restored) as db:
            for query in ("sessions","accounts WHERE enabled","memberships WHERE active",
                          "projects WHERE enabled","widget_links WHERE revoked IS NULL"):
                self.assertFalse(db.execute("SELECT 1 FROM "+query).fetchone())
        with patch.object(repotiles,"STATE",out/"widgets.json"):
            with self.assertRaises(sqlite3.OperationalError):
                repotiles.db_path()
        with self.assertRaises(recovery.UnsafeRecovery):
            recovery.restore(folder,self.path.parent)
        with recovery.readonly(self.path) as db:
            self.assertEqual(store.widgets(db)[0]["key"],"old")

    def test_current_permissions_and_reconciliation_supersede_backup(self):
        folder = recovery.snapshot(self.path)
        with store.database(self.path) as db, store.transaction(db,write=True):
            item = store.widgets(db)[0]
            item.update(key="new",version=2)
            item["config"]["people"]=False
            store.save_widget(db,item)
            db.execute("UPDATE memberships SET active=0,version=version+1 WHERE repo=202 AND role='viewer'")
            access.record(db,1,202,"membership.none",200,"orbit-viewer")
        hooks.simulate(self.path,202,"push")
        hooks.simulate(self.path,202,"missed")
        out = self.root/"restored"
        result = recovery.restore(folder,out,authority=self.path)
        self.assertEqual((result["commits"],result["revoked"]),(9,1))
        with recovery.readonly(out/self.path.name) as db:
            self.assertIsNotNone(db.execute("SELECT revoked FROM widget_links WHERE key='old'").fetchone()[0])
            self.assertEqual(store.widgets(db),[item])
            self.assertFalse(db.execute("SELECT 1 FROM memberships WHERE repo=202 AND role='viewer' AND active").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM sessions").fetchone())
            self.assertEqual(db.execute("SELECT count(*) FROM deliveries").fetchone()[0],1)
            self.assertTrue(db.execute("SELECT 1 FROM audit_log WHERE action='membership.none'").fetchone())
        with recovery.readonly(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM commits").fetchone()[0],3)

    def test_unrelated_or_stale_authority_and_changed_rules_are_refused(self):
        old = recovery.snapshot(self.path)
        with store.database(self.path) as db:
            access.record(db,1,None,"session.logout",200)
        later = recovery.snapshot(self.path)
        target = self.root/"out"
        with self.assertRaises(recovery.UnsafeRecovery):
            recovery.restore(later,target,authority=old/"data.sqlite3")
        with store.database(self.path) as db:
            cfg = rollup.settings(db,rollup.project(db,202),1)
        cfg["exclusions"]=["Docs/**"]
        rollup.rebuild(self.path,202,1,config=cfg)
        with self.assertRaisesRegex(recovery.UnsafeRecovery,"집계 기준"):
            recovery.restore(old,target,authority=self.path)
        with store.database(self.path) as db:
            db.execute("UPDATE filter_namespace SET secret=randomblob(32)")
        with self.assertRaisesRegex(recovery.UnsafeRecovery,"이력"):
            recovery.restore(old,target,authority=self.path)
        self.assertFalse(target.exists())

    def test_open_lease_resumes_but_failed_job_blocks_reconciliation(self):
        hooks.simulate(self.path,202,"push")
        with store.database(self.path) as db, store.transaction(db,write=True):
            queue.claim(db,queue.timestamp())
        snap = recovery.snapshot(self.path)
        report = recovery.restore(snap,self.root/"resumed",authority=self.path)
        self.assertEqual(report["commits"],6)
        with store.database(self.path) as db:
            db.execute("UPDATE jobs SET status='failed',owner=NULL,lease_until=NULL WHERE status='running'")
        snap = recovery.snapshot(self.path)
        with self.assertRaisesRegex(recovery.UnsafeRecovery,"미완료 작업"):
            recovery.restore(snap,self.root/"denied",authority=self.path)
        self.assertFalse((self.root/"denied").exists())

    def test_release_is_allowlisted(self):
        with patch.object(ops,"RELEASES",self.root/"packages"):
            data = ops.package()
            archive = ops.RELEASES/data["bundle"]
            self.assertEqual(data["sha256"],recovery.digest(archive))
            with ZipFile(archive) as files:
                self.assertIn("web/projects.js",files.namelist())
                self.assertIn("tiles/004_access.sql",files.namelist())
                for name in files.namelist():
                    self.assertNotRegex(name,r"\.local/|backups/|^tests/|\.sqlite|Handoff|mock-accounts|^\.env|\.pyc|\.zip")

    def test_missing_database_is_not_reseeded_from_legacy_widgets(self):
        root = self.root/"lost"
        root.mkdir()
        (root/"mock-accounts.txt").write_text("# provisioned\n")
        (root/"widgets.json").write_text("[]")
        path = root/"repotiles.sqlite3"
        with self.assertRaises(sqlite3.OperationalError):
            worker.run_once(path)
        with patch.object(repotiles,"STATE",root/"widgets.json"):
            with self.assertRaises(sqlite3.OperationalError):
                repotiles.db_path()
        self.assertFalse(path.exists())
