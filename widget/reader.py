"""Networkless side of the widget. A connection takes no input and returns one series."""
from contextlib import closing
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import shutil
import socket
from zoneinfo import ZoneInfo

from production import store
from production.config import Config, Unsafe, check
from . import DAYS, SOCKET


def available(db, cfg, at):
    state = store.guard(db, cfg)
    check(state["version"] > 0 and state["beat"] is not None and 0 <= at-state["beat"] < 90)
    for field in ("authorized", "checked"):
        check(state[field] is not None and 0 <= at-state[field] < store.POLL + 90)
    check(not db.execute("""SELECT 1 FROM jobs WHERE status='failed'
                            OR (status IN ('running','queued') AND created<?) LIMIT 1""",
                         (at-300,)).fetchone())
    return datetime.fromtimestamp(at, ZoneInfo(state["timezone"])).date()


def snapshot(cfg):
    """Read the live WAL with locking. Never use immutable=1 or the write readiness probe."""
    check(store.sql.sqlite_version_info >= (3, 51, 3))
    check(cfg.db.is_file() and not cfg.db.is_symlink())
    check(shutil.disk_usage(cfg.data).free >= store.LOW_DISK)
    with closing(store.sql.connect(cfg.db.resolve().as_uri()+"?mode=ro", uri=True,
                                   isolation_level=None, timeout=.5)) as db:
        db.row_factory = store.sql.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        check(db.execute("PRAGMA journal_mode").fetchone()[0] == "wal")
        db.execute("BEGIN")
        today = available(db, cfg, store.now())
        start = today - timedelta(days=DAYS-1)
        totals = dict(db.execute("""SELECT day, sum(amount) FROM daily
                                    WHERE day BETWEEN ? AND ? GROUP BY day""",
                                 (start.isoformat(), today.isoformat())))
        counts = [totals.pop((today-timedelta(days=i)).isoformat(), 0) for i in range(DAYS)]
        # Check the latest permission state outside the snapshot before releasing any data.
        db.rollback()
        check(not totals and available(db, cfg, store.now()) == today)
    return dict(today=today.isoformat(), counts=counts)


def serve(cfg, path=Path(SOCKET)):
    # The socket volume is private to these two processes. No files contain the series.
    os.umask(0o077)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        if path.is_socket():
            path.unlink()
        listener.bind(str(path))
        listener.listen(16)
        while True:
            conn, _ = listener.accept()
            with conn:
                conn.settimeout(1)
                try:
                    conn.sendall(json.dumps(snapshot(cfg), separators=(",", ":")).encode()+b"\n")
                except (OSError, Unsafe, store.sql.Error, ValueError, OverflowError, TypeError):
                    # An empty stream means unavailable, never a fallback to stale data.
                    continue


if __name__ == "__main__":
    serve(Config.load())
