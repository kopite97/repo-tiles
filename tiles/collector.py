"""Resumable initial imports. Reads are always pinned to immutable head SHAs."""
from datetime import date
from pathlib import Path
import sqlite3
from threading import Lock

from .mock import CATALOG, replay, today
from .queue import POLL_SECONDS, timestamp
from .rollup import collected
from .source import MockREST, SourceError
from .store import database, now, transaction

_locks = {repo: Lock() for repo in CATALOG}


class Busy(Exception):
    pass


class Revoked(Exception):
    pass


def check_enabled(db, repo):
    if db.execute("SELECT 1 FROM projects WHERE repo=? AND enabled=0", (repo,)).fetchone():
        raise Revoked


def _begin(db, repo, day, name, default, branch_size, history_size, installation_id):
    with transaction(db, write=True):
        check_enabled(db, repo)
        registered = db.execute("SELECT installation_id FROM projects WHERE repo=?", (repo,)).fetchone()
        if registered and registered[0] != installation_id:
            raise Revoked
        db.execute("""
            INSERT INTO projects(repo,full_name,default_branch,sample_day,installation_id)
            VALUES(?,?,?,?,?)
            ON CONFLICT(repo) DO UPDATE SET full_name=excluded.full_name,
                default_branch=excluded.default_branch
        """, (repo, name, default, day.isoformat(), installation_id))
        open_run = db.execute(
            "SELECT id FROM runs WHERE repo=? AND status<>'complete'", (repo,)
        ).fetchone()
        if open_run:
            db.execute("UPDATE runs SET status='running',error=NULL,updated=? WHERE id=?",
                       (now(), open_run["id"]))
            return open_run["id"]
        return db.execute("""
            INSERT INTO runs(repo,status,phase,branch_size,history_size,started,updated)
            VALUES(?,'running','branches',?,?,?,?)
        """, (repo, branch_size, history_size, now(), now())).lastrowid


def _refs(db, run_id, verifying=False):
    return dict(db.execute("SELECT ref,head FROM branches WHERE run=? AND verifying=?",
                           (run_id, verifying)))


def _branch_page(db, run, rows, cursor, publish, at):
    repo, rid = run["repo"], run["id"]
    checking = run["phase"] == "verify"
    db.executemany("INSERT INTO branches(repo,run,ref,head,verifying) VALUES(?,?,?,?,?)",
                   ((repo, rid, ref, head, checking) for ref, head in rows))
    if cursor:
        db.execute("UPDATE runs SET branch_page=? WHERE id=?", (cursor, rid))
        return
    if checking:
        if _refs(db, rid) == _refs(db, rid, True):
            # This pointer is the sole publication point for new widget data.
            db.execute("""UPDATE projects SET active_run=?,last_success=?,last_check=?,
                          next_poll=? WHERE repo=?""",
                       (rid, now(), at, at+POLL_SECONDS, repo))
            db.execute("UPDATE runs SET phase='done',status='complete' WHERE id=?", (rid,))
            db.execute("DELETE FROM branches WHERE run=? AND verifying=1", (rid,))
            publish(db, repo)
            return
        # New or changed branches while paging. Keep acquired historical objects.
        db.execute("DELETE FROM branches WHERE run=? AND verifying=0", (rid,))
        db.execute("UPDATE branches SET verifying=0 WHERE run=?", (rid,))
    db.execute("""
        INSERT INTO heads(repo,run,sha,next_page)
        SELECT DISTINCT repo,run,head,1 FROM branches WHERE run=?
        ON CONFLICT(repo,run,sha) DO NOTHING
    """, (rid,))
    _advance(db, rid)


def _advance(db, rid):
    waiting = db.execute("SELECT 1 FROM heads WHERE run=? AND next_page IS NOT NULL LIMIT 1",
                         (rid,)).fetchone()
    db.execute("UPDATE runs SET phase=?,branch_page=1 WHERE id=?",
               ("history" if waiting else "verify", rid))


def _save_commit(db, repo, rid, c):
    inserted = db.execute("""
        INSERT INTO commits(repo,sha,author_id,authored_utc,tree_sha,parent_count,is_bot,first_run)
        VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(repo,sha) DO NOTHING
    """, (repo, c.sha, c.author_id, c.authored_utc, c.tree, len(c.parents), c.bot, rid))
    if inserted.rowcount:
        db.executemany("INSERT INTO commit_parents VALUES(?,?,?,?)",
                       ((repo, c.sha, pos, parent) for pos, parent in enumerate(c.parents)))
    else:
        old = db.execute("SELECT tree_sha,authored_utc FROM commits WHERE repo=? AND sha=?",
                         (repo, c.sha)).fetchone()
        parents = db.execute("""
            SELECT parent_sha FROM commit_parents WHERE repo=? AND sha=? ORDER BY position
        """, (repo, c.sha))
        if tuple(old) != (c.tree, c.authored_utc) or tuple(p[0] for p in parents) != c.parents:
            raise SourceError("동일한 SHA에서 서로 다른 커밋 정보가 발견됐습니다.")
    return inserted.rowcount


def _history_page(db, run, head, rows, cursor):
    repo, rid = run["repo"], run["id"]
    for commit in rows:
        _save_commit(db, repo, rid, commit)
    if cursor is None:
        missing = db.execute("""
            SELECT 1 FROM commit_parents p
            WHERE p.repo=? AND NOT EXISTS (
                SELECT 1 FROM commits c WHERE c.repo=p.repo AND c.sha=p.parent_sha
            ) LIMIT 1
        """, (repo,)).fetchone()
        if missing:
            raise SourceError("부모 커밋이 누락되어 마지막 페이지를 확정하지 않았습니다.")
    db.execute("UPDATE heads SET next_page=?,received=received+? WHERE run=? AND sha=?",
               (cursor, len(rows), rid, head))
    db.execute("UPDATE runs SET history_pages=history_pages+1,received=received+? WHERE id=?",
               (len(rows), rid))
    _advance(db, rid)


def _step(db, source, name, run, prepare, clock):
    check_enabled(db, run["repo"])
    rid = run["id"]
    head = None
    publish = collected
    if run["phase"] == "history":
        head, page = db.execute("""
            SELECT sha,next_page FROM heads
            WHERE run=? AND next_page IS NOT NULL ORDER BY sha LIMIT 1
        """, (rid,)).fetchone()
        rows, cursor = source.commits(name, head, page, run["history_size"])
    else:
        rows, cursor = source.branches(name, run["branch_page"], run["branch_size"])
        if prepare and run["phase"] == "verify" and cursor is None:
            if _refs(db, rid) == {**_refs(db, rid, True), **dict(rows)}:
                publish = prepare(db, run)

    # No transport call holds a write lock. Changes and next cursor commit together.
    with transaction(db, write=True):
        check_enabled(db, run["repo"])
        changed = db.execute("""
            UPDATE runs SET pages=pages+1,updated=? WHERE id=? AND pages=? AND status='running'
        """, (now(), rid, run["pages"]))
        if not changed.rowcount:
            raise Busy
        if head:
            _history_page(db, run, head, rows, cursor)
        else:
            _branch_page(db, run, rows, cursor, publish, clock())


def collect_from(db, repo, client, *, installation_id, day, prepare=None, max_pages=None,
                 branch_size=100, history_size=100, clock=timestamp):
    """Caller owns the connection, source and exclusive run. Verify before publishing."""
    check_enabled(db, repo)
    name, default = client.metadata(repo)
    rid = _begin(db, repo, day, name, default, branch_size, history_size, installation_id)
    try:
        steps = 0
        while True:
            run = db.execute("SELECT * FROM runs WHERE id=?", (rid,)).fetchone()
            if run["status"] == "complete":
                return dict(run)
            if max_pages is not None and steps >= max_pages:
                db.execute("UPDATE runs SET status='paused',updated=? WHERE id=?", (now(), rid))
                return dict(run, status="paused")
            _step(db, client, name, run, prepare, clock)
            steps += 1
    except (SourceError, sqlite3.IntegrityError) as error:
        message = str(error) if isinstance(error, SourceError) else "페이지 데이터가 중복되거나 올바르지 않습니다."
        db.execute("UPDATE runs SET status='failed',error=?,updated=? WHERE id=?",
                   (message, now(), rid))
        if isinstance(error, SourceError):
            raise
        raise SourceError(message) from None


def collect(path: Path, repo: int, *, source=None, max_pages=None,
            branch_size=2, history_size=100, day=None):
    """Run one import or resume its saved page, with an optional demonstration pause."""
    if repo not in CATALOG:
        raise ValueError("등록된 모의 프로젝트만 지원합니다.")
    if not _locks[repo].acquire(blocking=False):
        raise Busy
    try:
        with database(path) as db:
            check_enabled(db, repo)
            existing = db.execute("SELECT sample_day FROM projects WHERE repo=?", (repo,)).fetchone()
            day = date.fromisoformat(existing[0]) if existing else day or today()
            responder = source or replay(db, repo, day).respond
            with MockREST(responder) as client:
                return collect_from(db, repo, client, installation_id=8000+repo, day=day,
                                    max_pages=max_pages, branch_size=branch_size, history_size=history_size)
    finally:
        _locks[repo].release()
