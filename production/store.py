"""Production-only schema, process locks and the independent revocation record."""
from contextlib import closing, contextmanager
from datetime import datetime
import os
from pathlib import Path
import shutil
import time
from zoneinfo import ZoneInfo

import pysqlite3 as sql

from .config import Unsafe, check

SCHEMA = 1
APPLICATION = 1381257265
LOW_DISK = 256 * 1024**2
POLL = 900


def now():
    return int(time.time())


@contextmanager
def write(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def exclusive_file(path, data):
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    if os.name == "posix":
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


@contextmanager
def lock(cfg, role):
    """Both recovery and normal services use the same, separate authority volume."""
    authority(cfg)
    with (cfg.authority/(role+".lock")).open("a+b") as f:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def authority(cfg):
    check((cfg.authority/"identity").read_text("ascii") == cfg.identity
          and not os.path.lexists(cfg.authority/"REVOKED"))


def schema(db, cfg):
    check(db.execute("PRAGMA application_id").fetchone()[0] == APPLICATION
          and db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA)
    state = db.execute("SELECT * FROM state WHERE slot=1").fetchone()
    check(state and state["identity"] == cfg.identity and state["repo"] == cfg.target.repo_id
          and state["installation"] == cfg.target.installation_id and state["timezone"] == "Asia/Seoul")
    return state


def guard(db, cfg, *, held=False):
    authority(cfg)
    check(os.path.lexists(cfg.hold) == held and cfg.db.is_file() and not cfg.db.is_symlink())
    state = schema(db, cfg)
    check(not state["blocked"] and bool(state["active"]) != held)
    return state


@contextmanager
def connect(path):
    check(sql.sqlite_version_info >= (3, 51, 3) and path.is_file() and not path.is_symlink())
    uri = path.resolve().as_uri()+"?mode=rw"
    with closing(sql.connect(uri, uri=True, timeout=1.5, isolation_level=None)) as db:
        db.row_factory = sql.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA synchronous=FULL")
        yield db


@contextmanager
def database(cfg, *, held=False):
    check(os.path.lexists(cfg.hold) == held)
    with connect(cfg.db) as db:
        guard(db, cfg, held=held)
        check(db.execute("PRAGMA journal_mode").fetchone()[0] == "wal")
        yield db


def initialize(cfg):
    check(not any(cfg.data.iterdir()) and not any(cfg.authority.iterdir()))
    exclusive_file(cfg.hold, b"initializing")
    exclusive_file(cfg.authority/"identity", cfg.identity.encode("ascii"))
    cfg.db.touch(mode=0o600, exist_ok=False)
    with connect(cfg.db) as db:
        check(db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal")
        script = Path(__file__).with_name("001.sql").read_text("utf-8")
        db.executescript("BEGIN IMMEDIATE;\n"+script)
        db.execute("INSERT INTO state(slot,identity,repo,installation) VALUES(1,?,?,?)",
                   (cfg.identity, cfg.target.repo_id, cfg.target.installation_id))
        db.commit()
        schema(db, cfg)
        check(db.execute("PRAGMA integrity_check").fetchall()[0][0] == "ok")
    cfg.hold.unlink()


def alert(db, kind, at):
    db.execute("""INSERT INTO alerts VALUES(?,?,1) ON CONFLICT(kind) DO UPDATE
                  SET last_seen=excluded.last_seen,occurrences=occurrences+1""", (kind, at))


def block(db, cfg, at):
    # Fail closed even if the DB transaction subsequently fails or an old backup is restored.
    try:
        exclusive_file(cfg.authority/"REVOKED", str(at).encode("ascii"))
    except FileExistsError:
        pass
    db.execute("UPDATE state SET blocked=1,authorized=NULL")
    db.execute("""UPDATE jobs SET status='cancelled',lease=NULL,until=NULL,finished=?
                  WHERE status NOT IN ('done','cancelled')""", (at,))
    db.execute("DELETE FROM stage")
    db.execute("DELETE FROM tips")
    alert(db, "revoked", at)


def enqueue(db, kind, at, head=None):
    if kind != "push":
        pending = db.execute("""SELECT id FROM jobs WHERE kind=?
                                AND status IN ('queued','running','failed')""", (kind,)).fetchone()
        if pending:
            return pending[0]
    return db.execute("INSERT INTO jobs(kind,head,created,due) VALUES(?,?,?,?)",
                      (kind, head, at, at)).lastrowid


def probe(cfg):
    with database(cfg) as db, write(db):
        guard(db, cfg)
        db.execute("UPDATE state SET probe=?", (now(),))


def status(cfg, at, *, repo=None):
    """No body, name, URL, identifier or exception text leaves the services."""
    with database(cfg) as db:
        db.execute("BEGIN")
        state = guard(db, cfg)
        check(repo is None or (type(repo) is int and repo == state["repo"]))
        queued, failed, oldest, due = db.execute("""
            SELECT count(*) FILTER(WHERE status IN ('queued','running')),
                   count(*) FILTER(WHERE status='failed'),
                   min(created) FILTER(WHERE status IN ('queued','running')),
                   min(due) FILTER(WHERE status='queued') FROM jobs""").fetchone()
        day = datetime.fromtimestamp(at, ZoneInfo(state["timezone"])).date().isoformat()
        low_disk = shutil.disk_usage(cfg.data).free < LOW_DISK
        healthy = state["beat"] is not None and 0 <= at-state["beat"] < 90 and not low_disk
        data = dict(schema=SCHEMA, sqlite=sql.sqlite_version, worker=healthy, last_beat=state["beat"],
                    last_check=state["checked"], version=state["version"], day=day,
                    next_poll=state["next_poll"], next_job=due, retry_at=state["retry_at"],
                    queued=queued, failed=failed, backlog_seconds=at-oldest if oldest is not None else 0,
                    backlog_alert=oldest is not None and at-oldest > 300,
                    last_backup=state["backed_up"], low_disk=low_disk,
                    outstanding=db.execute("SELECT count(*) FROM outstanding WHERE expires>?", (at,)).fetchone()[0],
                    alerts=[dict(row) for row in db.execute("SELECT * FROM alerts ORDER BY kind")])
        if (healthy and state["authorized"] is not None and 0 <= at-state["authorized"] < POLL+90
                and not failed and state["version"]):
            data["unique"] = db.execute("SELECT count(*) FROM commits").fetchone()[0]
            data["reachable"] = state["reachable"]
            data["retained"] = data["unique"] - data["reachable"]
            data["branches"], data["heads"] = db.execute(
                "SELECT count(*),count(DISTINCT head) FROM branches").fetchone()
            data["team"], data["today"], data["unknown"] = db.execute("""
                SELECT coalesce(sum(amount),0),coalesce(sum(amount) FILTER(WHERE day=?),0),
                       coalesce(sum(amount) FILTER(WHERE author=0),0)
                FROM daily""", (day,)).fetchone()
            data["last_job"] = dict(db.execute("""SELECT kind,added,finished FROM jobs WHERE status='done'
                                                  ORDER BY finished DESC,id DESC LIMIT 1""").fetchone())
        return data
