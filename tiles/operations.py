"""Process-local worker heartbeat, daily snapshots and minimal readiness signals."""
from contextlib import contextmanager
import json
import logging
import sqlite3
from threading import Event, Lock, Thread
import time

from . import recovery, store, worker

MAX_SILENCE = 90
log = logging.getLogger(__name__)


class Runtime:
    def __init__(self, path):
        self.path = path
        self.last_beat = None
        self.stopped = False
        self.daily_at = None
        self.backup_error = False
        self.lock = Lock()

    def pulse(self):
        self.last_beat = time.monotonic()

    def worker_ok(self):
        return not self.stopped and self.last_beat is not None and time.monotonic()-self.last_beat < MAX_SILENCE

    def ready(self):
        if not self.worker_ok() or (self.path.parent/"HOLD").exists():
            return False
        try:
            with recovery.readonly(self.path) as db:
                if db.execute("PRAGMA user_version").fetchone()[0] != store.SCHEMA:
                    return False
                db.execute("SELECT id FROM jobs LIMIT 1").fetchone()
                return bool(db.execute("""SELECT 1 FROM accounts,filter_namespace
                        WHERE length(filter_namespace.secret)=32 LIMIT 1""").fetchone())
        except (sqlite3.Error,OSError):
            return False

    def backup(self, kind, instant=None):
        with self.lock:
            target = recovery.snapshot(self.path, kind, instant=instant)
            # snapshot() verifies both a newly published and an existing daily backup.
            report = json.loads((target/"manifest.json").read_text(encoding="utf-8"))
            if kind == "daily":
                self.daily_at = report["created"]
                self.backup_error = False
            return report["created"]

    def tick(self, instant=None):
        try:
            self.backup("daily",instant)
        except (OSError,sqlite3.Error,ValueError,KeyError,TypeError,recovery.UnsafeRecovery):
            if not self.backup_error:
                log.warning("Local backup failed verification or storage check")
            self.backup_error = True

    def status(self, full):
        state = dict(ready=self.ready(),worker=self.worker_ok(),schema=store.SCHEMA,canBackup=full)
        if full:
            state.update(lastDaily=self.daily_at,backupError=self.backup_error)
        return state


@contextmanager
def running(path):
    runtime = Runtime(path)
    stop = Event()

    def daily():
        while not stop.wait(timeout=60):
            runtime.tick()

    runtime.tick()
    thread = Thread(target=daily, name="repotiles-backup", daemon=True)
    thread.start()
    try:
        with worker.background(path,heartbeat=runtime.pulse):
            yield runtime
    finally:
        runtime.stopped = True
        stop.set()
        thread.join(timeout=5)
