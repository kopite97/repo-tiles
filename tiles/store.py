"""SQLite connection lifetimes, schema upgrades and one-time widget migration."""
from contextlib import contextmanager
from datetime import UTC, datetime
import json
from pathlib import Path
import sqlite3

MIGRATIONS = ("001_initial.sql", "002_queue.sql", "003_activity.sql", "004_access.sql")
SCHEMA = len(MIGRATIONS)


def now():
    return datetime.now(UTC).isoformat(timespec="microseconds")


@contextmanager
def database(path, *, existing=False):
    if existing:
        path = Path(path).resolve().as_uri()+"?mode=rw"
    db = sqlite3.connect(path, timeout=5, isolation_level=None, uri=existing)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    try:
        yield db
    finally:
        db.close()


@contextmanager
def transaction(db, *, write=False):
    db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def migrate(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with database(path) as db:
        current = db.execute("PRAGMA user_version").fetchone()[0]
        if current > SCHEMA:
            raise RuntimeError("현재 앱보다 새로운 DB입니다.")
        if 0 < current < SCHEMA:
            from .recovery import snapshot
            snapshot(path, "migration")
        db.execute("PRAGMA journal_mode=WAL")
        with transaction(db, write=True):
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version != current:
                raise RuntimeError("이관 중 DB 버전이 변경되었습니다.")
            for number, filename in enumerate(MIGRATIONS[version:], version + 1):
                script = Path(__file__).with_name(filename).read_text(encoding="utf-8")
                statement = ""
                for line in script.splitlines(keepends=True):
                    statement += line
                    if sqlite3.complete_statement(statement):
                        db.execute(statement)
                        statement = ""
                if statement.strip():
                    raise RuntimeError("완결되지 않은 마이그레이션입니다.")
                db.execute(f"PRAGMA user_version={number}")
            from .rollup import initialize
            initialize(db)


def widgets(db):
    rows = db.execute("""
        SELECT w.id,w.repo AS project,l.key,w.status,w.version,w.config
        FROM widgets w JOIN widget_links l ON w.id=l.widget_id
        JOIN projects p ON p.repo=w.repo
        WHERE p.enabled=1 AND l.revoked IS NULL AND w.status<>'retired' ORDER BY w.rowid
    """)
    return [{**row, "config": json.loads(row["config"])} for row in rows]


def save_widget(db, item):
    args = {**item, "config": json.dumps(item["config"], ensure_ascii=False)}
    db.execute("""
        INSERT INTO widgets(id,repo,status,version,config)
        VALUES (:id,:project,:status,:version,:config)
        ON CONFLICT(id) DO UPDATE SET status=excluded.status,
            version=excluded.version,config=excluded.config
    """, args)
    db.execute("""
        UPDATE widget_links SET revoked=? WHERE widget_id=? AND revoked IS NULL
        AND (key<>? OR ?='retired')
    """, (now(), item["id"], item["key"], item["status"]))
    if item["status"] != "retired":
        db.execute("""
            INSERT INTO widget_links(key,widget_id)
            SELECT :key,:id WHERE NOT EXISTS (
                SELECT 1 FROM widget_links WHERE widget_id=:id AND key=:key AND revoked IS NULL)
        """, args)


def seed_widgets(path, legacy, repo, defaults, validate):
    with database(path) as db, transaction(db, write=True):
        if db.execute("SELECT 1 FROM widgets LIMIT 1").fetchone():
            return
        items = json.loads(legacy.read_text(encoding="utf-8")) if legacy.exists() else defaults()
        if not isinstance(items, list) or not items or len({w["id"] for w in items}) != len(items):
            raise ValueError("기존 위젯 목록을 확인하세요.")
        for item in items:
            config = validate(item["config"]).model_dump()
            save_widget(db, {**item, "project": repo, "config": config})
