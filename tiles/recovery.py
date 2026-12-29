"""Local SQLite snapshots and isolated recovery. No function replaces the live database."""
from contextlib import closing, contextmanager
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import tempfile
import time
from zoneinfo import ZoneInfo

from . import access, queue, store


class UnsafeRecovery(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise UnsafeRecovery(message)


def vault(path):
    # Use a dedicated sibling directory/volume, never a web asset or release file.
    parent = Path(path).parent
    return (parent.parent if parent.name == ".local" else parent) / ".repotiles-backups"


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


@contextmanager
def readonly(path, *, immutable=False):
    path = Path(path).resolve(strict=True)
    url = path.as_uri() + ("?mode=ro&immutable=1" if immutable else "?mode=ro")
    with closing(sqlite3.connect(url, uri=True, isolation_level=None, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        yield db


def copy_database(source, destination):
    """Backup API includes committed WAL pages. No attempt to copy sidecar files."""
    require(not destination.exists(), "기존 파일에 백업할 수 없습니다.")
    deadline = time.monotonic() + 30

    def progress(status, remaining, total):
        if time.monotonic() > deadline:
            raise UnsafeRecovery("백업 제한 시간을 초과했습니다.")

    with readonly(source) as src, store.database(destination) as dst:
        src.backup(dst, pages=256, sleep=.05, progress=progress)
        dst.execute("PRAGMA journal_mode=DELETE")
        if dst.execute("PRAGMA user_version").fetchone()[0] >= 4:
            dst.execute("PRAGMA secure_delete=ON")
            dst.execute("DELETE FROM sessions")


def validate(db):
    """Verify application invariants in addition to SQLite's structural checks."""
    require(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "DB 무결성 오류")
    require(not db.execute("PRAGMA foreign_key_check").fetchone(), "외래 키 오류")
    schema = db.execute("PRAGMA user_version").fetchone()[0]
    require(1 <= schema <= store.SCHEMA, "지원하지 않는 스키마입니다.")
    require(not db.execute("""
        SELECT 1 FROM widgets w WHERE
        (SELECT count(*) FROM widget_links l WHERE l.widget_id=w.id AND l.revoked IS NULL)
            <> (w.status<>'retired') LIMIT 1""").fetchone(), "공유 주소 상태 오류")
    if schema >= 4:
        require(db.execute("SELECT count(*) FROM filter_namespace WHERE length(secret)=32").fetchone()[0] == 1,
                "접근 정보가 올바르지 않습니다.")
    counts = {}
    if schema >= 3:
        require(not db.execute("""
            SELECT 1 FROM projects p WHERE p.enabled AND p.active_run IS NOT NULL
            AND p.active_version IS NULL AND EXISTS(
                SELECT 1 FROM rule_sets s WHERE s.repo=p.repo AND s.status='ready')
        """).fetchone(), "활성 집계 연결이 누락됐습니다.")
        for p in db.execute("SELECT * FROM projects WHERE active_version IS NOT NULL"):
            scope = p["repo"], p["active_version"]
            current = db.execute("""
                SELECT s.run FROM rule_sets s JOIN runs r ON s.run=r.id AND s.repo=r.repo
                WHERE s.repo=? AND s.version=? AND s.status='ready' AND r.status='complete'
            """, scope).fetchone()
            require(current is not None, "완료된 활성 집계가 없습니다.")
            run = current[0]
            total = db.execute("SELECT count(*) FROM commits WHERE repo=? AND first_run<=?",
                               (p["repo"],run)).fetchone()[0]
            actual, invalid = db.execute("""
                SELECT count(*),count(*) FILTER(WHERE c.first_run>? OR x.verdict='pending')
                FROM classifications x JOIN commits c ON x.repo=c.repo AND x.sha=c.sha
                WHERE x.repo=? AND x.version=?""", (run,*scope)).fetchone()
            require(actual == total and not invalid, "수집 이력과 판정 건수가 일치하지 않습니다.")
            expected = dict((tuple(row[:4]),row[4]) for row in db.execute("""
                SELECT day,author_id,is_merge,is_bot,count(*) FROM classifications
                WHERE repo=? AND version=? AND verdict='include' GROUP BY 1,2,3,4""", scope))
            daily = dict((tuple(row[:4]),row[4]) for row in db.execute("""
                SELECT day,author_id,is_merge,is_bot,amount FROM daily_activity
                WHERE repo=? AND version=?""", scope))
            require(expected == daily, "일별 집계와 판정 내역이 일치하지 않습니다.")
            counts[str(p["repo"])] = dict(version=scope[1], commits=total, included=sum(daily.values()))
    def count(table):
        return db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    return dict(schema=schema, commits=count("commits"), widgets=count("widgets"), totals=counts,
                revoked=db.execute("SELECT count(*) FROM widget_links WHERE revoked IS NOT NULL").fetchone()[0])


def daily_id(instant=None):
    stamp = (instant or datetime.now(UTC)).astimezone(ZoneInfo("Asia/Seoul"))
    return "daily-" + stamp.date().isoformat()


def snapshot(path, kind="manual", *, instant=None):
    """Publish the manifest and data together, leaving the previous backups untouched."""
    require(kind in ("daily","manual","migration","rollback"), "백업 종류 오류")
    instant = instant or datetime.now(UTC)
    root = vault(path)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    name = daily_id(instant) if kind == "daily" else (
        kind + "-" + instant.strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(4))
    target = root / name
    if target.exists() and kind == "daily":
        verify(target)
        return target
    require(not target.exists(), "같은 백업이 이미 있습니다.")
    with tempfile.TemporaryDirectory(dir=root, prefix=".writing-") as tmp:
        pending = Path(tmp) / "snapshot"
        pending.mkdir(mode=0o700)
        copy = pending / "data.sqlite3"
        copy_database(path, copy)
        with readonly(copy, immutable=True) as db:
            summary = validate(db)
        manifest = dict(format=1, kind=kind, created=instant.astimezone(UTC).isoformat(),
                        bytes=copy.stat().st_size, sha256=digest(copy), **summary)
        (pending/"manifest.json").write_text(json.dumps(manifest, indent=2)+"\n",encoding="utf-8")
        verify(pending)
        for file in pending.iterdir():
            with file.open("rb+") as f:
                os.fsync(f.fileno())
        pending.rename(target)
    return target


def verify(folder):
    folder = Path(folder)
    data = folder/"data.sqlite3"
    meta = json.loads((folder/"manifest.json").read_text(encoding="utf-8"))
    require(isinstance(meta,dict) and meta.get("kind") in ("daily","manual","migration","rollback")
            and isinstance(meta.get("created"),str) and meta.get("format") == 1 and data.stat().st_size == meta.get("bytes")
            and digest(data)==meta.get("sha256"), "백업 파일과 검증값이 다릅니다.")
    try:
        created = datetime.fromisoformat(meta["created"])
    except ValueError:
        raise UnsafeRecovery("백업 시각이 올바르지 않습니다.") from None
    require(created.tzinfo is not None, "백업 시각에 시간대가 없습니다.")
    require(not any(Path(str(data)+s).exists() for s in ("-wal","-shm","-journal")),
            "백업에 예상하지 않은 보조 파일이 있습니다.")
    with readonly(data, immutable=True) as db:
        summary = validate(db)
        require(all(meta.get(k)==v for k,v in summary.items()), "백업 요약과 DB가 다릅니다.")
        if summary["schema"] >= 4:
            require(not db.execute("SELECT 1 FROM sessions LIMIT 1").fetchone(), "세션이 남아 있습니다.")
    return meta


def _isolate(db, schema):
    """An old snapshot on its own cannot establish current access rights."""
    if schema >= 4:
        db.execute("DELETE FROM sessions")
        db.execute("UPDATE accounts SET enabled=0")
        db.execute("UPDATE memberships SET active=0,version=version+1")
        access.record(db,None,None,"recovery.isolated",200)
    db.execute("UPDATE widget_links SET revoked=? WHERE revoked IS NULL", (store.now(),))
    db.execute("UPDATE widgets SET status='retired',version=version+1 WHERE status<>'retired'")
    if schema >= 2:
        for repo, in db.execute("SELECT repo FROM projects").fetchall():
            queue.revoke(db,repo,queue.timestamp())


def _apply_current(db):
    """Only the latest trusted, offline copy supplies permissions and mock upstream edits."""
    for table in ("filter_namespace", "audit_log", "mock_events", "rule_sets"):
        require(not db.execute(f"SELECT * FROM main.{table} EXCEPT SELECT * FROM recent.{table} LIMIT 1").fetchone(),
                "현재 DB와 백업의 이력이 다릅니다.")
    require(not db.execute("""
        SELECT repo,installation_id,sample_day FROM recent.projects
        EXCEPT SELECT repo,installation_id,sample_day FROM main.projects""").fetchone()
        and not db.execute("""
        SELECT repo,installation_id,sample_day FROM main.projects
        EXCEPT SELECT repo,installation_id,sample_day FROM recent.projects""").fetchone(),
        "프로젝트 구성이 바뀌었습니다. 최신 백업을 확인하세요.")
    require(not db.execute("""
        SELECT 1 FROM recent.rule_sets r WHERE NOT EXISTS (
          SELECT 1 FROM main.rule_sets s WHERE s.repo=r.repo AND s.version=r.version)
          AND (r.cause<>'collection' OR r.status<>'ready')""").fetchone(),
        "백업 이후 집계 기준이 바뀌었습니다. 해당 변경 이후 백업이 필요합니다.")
    require(not db.execute("""
        SELECT key,widget_id FROM main.widget_links WHERE revoked IS NOT NULL
        EXCEPT SELECT key,widget_id FROM recent.widget_links WHERE revoked IS NOT NULL""").fetchone(),
        "기존에 철회된 주소와 최신 기록이 일치하지 않습니다.")
    require(not db.execute("""
        SELECT repo FROM main.projects WHERE enabled=0
        EXCEPT SELECT repo FROM recent.projects WHERE enabled=0""").fetchone(),
        "설치 철회 기록이 일치하지 않습니다.")
    db.execute("DELETE FROM sessions")
    db.execute("DELETE FROM memberships")
    db.execute("""INSERT INTO accounts SELECT * FROM recent.accounts WHERE 1
                  ON CONFLICT(id) DO UPDATE SET username=excluded.username,
                  code_digest=excluded.code_digest,enabled=excluded.enabled""")
    db.execute("UPDATE accounts SET enabled=0 WHERE id NOT IN (SELECT id FROM recent.accounts)")
    db.execute("INSERT INTO memberships SELECT * FROM recent.memberships")
    db.execute("DELETE FROM widget_links")
    db.execute("DELETE FROM widgets")
    db.execute("INSERT INTO widgets SELECT * FROM recent.widgets")
    db.execute("INSERT INTO widget_links SELECT * FROM recent.widget_links")
    db.execute("INSERT INTO audit_log SELECT * FROM recent.audit_log WHERE id NOT IN (SELECT id FROM main.audit_log)")
    db.execute("DELETE FROM request_limits")
    db.execute("INSERT INTO request_limits SELECT * FROM recent.request_limits")
    db.execute("INSERT INTO mock_events SELECT * FROM recent.mock_events WHERE seq NOT IN (SELECT seq FROM main.mock_events)")
    now = queue.timestamp()
    for repo,enabled,limited in db.execute("SELECT repo,enabled,limited_until FROM recent.projects").fetchall():
        if not enabled:
            queue.revoke(db,repo,now)
            continue
        db.execute("UPDATE projects SET limited_until=max(limited_until,?) WHERE repo=?",(limited,repo))
        # The restored copy has no live owners. Keep completed pages and resume in the sandbox.
        db.execute("""UPDATE jobs SET status='queued',owner=NULL,lease_until=NULL,next_run=?
                      WHERE status='running' AND repo=?""",(now,repo))
        for row in db.execute("""
            SELECT d.*,j.ref,j.head FROM recent.deliveries d LEFT JOIN recent.jobs j ON j.id=d.job_id
            WHERE d.repo=? AND d.delivery_id NOT IN (SELECT delivery_id FROM main.deliveries)
        """,(repo,)).fetchall():
            job = None
            if row["job_id"] is not None:
                job = queue.enqueue(db,repo,"push",now,row["ref"],row["head"])
            db.execute("INSERT INTO deliveries VALUES(?,?,?,?,?,?)",
                       (row["delivery_id"],repo,row["received"],row["event"],row["action"],job))
        queue.enqueue(db,repo,"manual",now)
    access.record(db,None,None,"recovery.restore",200)


def _catch_up(path, recent):
    from . import worker
    # Never wait out rate limits, drop failed jobs, or resume a paused full import implicitly.
    with store.database(path) as db:
        budget = db.execute("SELECT count(*) FROM jobs").fetchone()[0] + 4
    for _ in range(budget):
        if worker.run_once(path) is None:
            break
    with store.database(path) as db, store.transaction(db,write=True):
        db.execute("ATTACH DATABASE ? AS recent",(str(recent),))
        require(not db.execute("""SELECT 1 FROM main.jobs j JOIN main.projects p ON p.repo=j.repo
                 WHERE p.enabled AND j.status NOT IN ('done','cancelled')""").fetchone(),
                "미완료 작업이 있어 복구를 확정할 수 없습니다.")
        require(not db.execute("""SELECT 1 FROM main.runs r JOIN main.projects p ON r.repo=p.repo
                 WHERE p.enabled AND r.status<>'complete'""").fetchone(),
                "완료되지 않은 수집이 있습니다.")
        require(not db.execute("""
            SELECT c.repo,c.sha FROM recent.commits c JOIN recent.projects p ON c.repo=p.repo
            WHERE p.enabled AND c.first_run<=p.active_run
            EXCEPT SELECT repo,sha FROM main.commits""").fetchone(), "대조 후에도 누락된 이력이 있습니다.")
        require(not db.execute("""
            SELECT 1 FROM main.projects p LEFT JOIN main.rule_sets r
            ON r.repo=p.repo AND r.version=p.active_version
            WHERE p.enabled AND (r.status IS NOT 'ready' OR r.run IS NOT p.active_run OR
            r.version IS NOT (SELECT max(version) FROM main.rule_sets WHERE repo=p.repo))
        """).fetchone(), "집계를 확인하지 못했습니다.")
        for table in ("memberships","accounts","widgets","widget_links"):
            for a,b in (("main","recent"),("recent","main")):
                require(not db.execute(f"SELECT * FROM {a}.{table} EXCEPT SELECT * FROM {b}.{table} LIMIT 1").fetchone(),
                        "최신 권한 및 공유 정보 확인에 실패했습니다.")
        require(not db.execute("SELECT 1 FROM sessions").fetchone(),"이전 세션이 남았습니다.")
        access.record(db,None,None,"recovery.checked",200)


def restore(folder, destination, *, authority=None):
    """Create a new isolated result. Never start a listener or modify the source."""
    folder,destination = Path(folder),Path(destination)
    require(not destination.exists(), "복원은 새 디렉터리에서만 가능합니다.")
    meta = verify(folder)
    require(authority is None or meta["schema"] == store.SCHEMA == 4,
            "최신 권한 대조에는 호환되는 버전 4 백업이 필요합니다.")
    destination.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent,prefix=".restoring-") as tmp:
        out = Path(tmp)/"result"
        out.mkdir(mode=0o700)
        (out/"HOLD").write_text("Isolated recovery only. Do not serve.\n",encoding="utf-8")
        path = out/"repotiles.sqlite3"
        shutil.copyfile(folder/"data.sqlite3",path)
        require(digest(path)==meta["sha256"],"복사 중 백업 파일이 변경됐습니다.")
        if authority is None:
            with store.database(path) as db, store.transaction(db,write=True):
                _isolate(db,meta["schema"])
        else:
            recent = Path(tmp)/"latest.sqlite3"
            copy_database(Path(authority),recent)
            with readonly(recent,immutable=True) as db:
                require(validate(db)["schema"]==meta["schema"],"최신 DB 스키마가 호환되지 않습니다.")
            with store.database(path) as db, store.transaction(db,write=True):
                db.execute("ATTACH DATABASE ? AS recent",(str(recent),))
                _apply_current(db)
            _catch_up(path,recent)
        with readonly(path) as db:
            summary = validate(db)
        report = dict(state="verified" if authority else "quarantined", created=store.now(), **summary)
        (out/"report.json").write_text(json.dumps(report,indent=2)+"\n",encoding="utf-8")
        out.rename(destination)
    return report
