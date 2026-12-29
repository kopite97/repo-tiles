"""Immutable, project-scoped classification and daily activity snapshots."""
from datetime import datetime
import json
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import mock, paths
from .store import database, now, transaction


class Conflict(Exception):
    pass


class Incomplete(Exception):
    pass


def project(db, repo):
    p = db.execute("SELECT * FROM projects WHERE repo=? AND enabled=1", (repo,)).fetchone()
    if not p or not p["active_run"]:
        raise LookupError("초기 수집이 완료된 프로젝트가 없습니다.")
    return p


def latest(db, repo):
    return db.execute("SELECT * FROM rule_sets WHERE repo=? ORDER BY version DESC LIMIT 1",
                      (repo,)).fetchone()


def rule(db, repo, version):
    row = db.execute("SELECT * FROM rule_sets WHERE repo=? AND version=?", (repo, version)).fetchone()
    if not row:
        raise LookupError("해당 프로젝트의 집계 버전이 없습니다.")
    return row


def accounts(db, p):
    return {uid: bool(bot) for uid, bot in db.execute("""
        SELECT author_id,max(is_bot) FROM commits WHERE repo=? AND first_run<=?
        AND author_id IS NOT NULL GROUP BY author_id ORDER BY author_id
    """, (p["repo"], p["active_run"]))}


def settings(db, p, version=None, *, demo=True):
    repo = p["repo"]
    zone, exclusions, authors, assignments = p["timezone"], [], {}, []
    if version:
        row = rule(db, repo, version)
        zone, exclusions = row["timezone"], json.loads(row["exclusions"])
        authors = {r["id"]:dict(r) for r in db.execute("""
            SELECT author_id AS id,alias,bot FROM authors
            WHERE repo=? AND version=? AND author_id<>0 ORDER BY author_id
        """, (repo, version))}
        assignments = [dict(r) for r in db.execute("""
            SELECT sha,author_id AS author FROM author_map
            WHERE repo=? AND version=? ORDER BY sha
        """, (repo, version))]
    for number, uid in enumerate(accounts(db, p), 1):
        if uid not in authors:
            alias = f"작성자 {number}"
            if demo:
                alias = mock.AUTHORS[uid][1] if uid in mock.AUTHORS else (
                    "build-bot" if uid == 99 else alias)
            authors[uid] = dict(id=uid, alias=alias, bot="auto")
    return dict(timezone=zone, exclusions=exclusions, authors=sorted(authors.values(), key=lambda a:a["id"]),
                assignments=assignments)


def validate(db, p, config):
    try:
        ZoneInfo(config["timezone"])
    except (ValueError, ZoneInfoNotFoundError):
        raise ValueError("지원하는 IANA 시간대를 선택하세요.") from None
    patterns = config["exclusions"]
    if len(patterns) > 32 or len(set(patterns)) != len(patterns) or not all(map(paths.valid_pattern, patterns)):
        raise ValueError("중복 없이 저장소 상대 경로를 입력하세요. *, **, ?를 사용할 수 있습니다.")
    authors = config["authors"]
    ids = set(accounts(db, p))
    if len(authors) != len(ids) or {a["id"] for a in authors} != ids:
        raise ValueError("이 프로젝트에 수집된 작성자만 지정할 수 있습니다.")
    for a in authors:
        if (not 1 <= len(a["alias"]) <= 32 or not a["alias"].isprintable()
                or a["bot"] not in ("human", "bot", "auto")):
            raise ValueError("별칭과 봇 판정을 확인하세요.")
    changes = config["assignments"]
    if len({a["sha"] for a in changes}) != len(changes):
        raise ValueError("같은 커밋은 한 번만 지정하세요.")
    for entry in changes:
        if entry["author"] not in ids | {0} or not db.execute("""
            SELECT 1 FROM commits WHERE repo=? AND sha=? AND first_run<=?
        """, (p["repo"], entry["sha"], p["active_run"])).fetchone():
            raise ValueError("해당 프로젝트에서 확인한 커밋과 작성자만 연결할 수 있습니다.")
    config["authors"].sort(key=lambda a:a["id"])
    changes.sort(key=lambda a:a["sha"])


def _start(db, p, config, cause, restored=None, *, demo=True):
    repo = p["repo"]
    last = latest(db, repo)
    version = last["version"]+1 if last else 1
    old = settings(db, p, p["active_version"], demo=demo)
    # Do not serve a former alias, bot or path scope during a restrictive edit.
    restricted = any(old[k] != config[k] for k in ("authors", "assignments", "exclusions"))
    db.execute("""
        INSERT INTO rule_sets(repo,version,run,timezone,exclusions,status,cause,restored_from,restricted,created)
        VALUES(?,?,?,?,?,'building',?,?,?,?)
    """, (repo, version, p["active_run"], config["timezone"], json.dumps(config["exclusions"]),
          cause, restored, restricted, now()))
    db.execute("INSERT INTO authors VALUES(?,?,0,'미확인','auto')", (repo, version))
    db.executemany("INSERT INTO authors VALUES(?,?,?,?,?)",
                   ((repo, version, a["id"], a["alias"], a["bot"]) for a in config["authors"]))
    db.executemany("INSERT INTO author_map VALUES(?,?,?,?)",
                   ((repo, version, item["sha"], item["author"]) for item in config["assignments"]))
    return version


def _build(db, p, version, source=None, *, reuse=False, demo=True):
    repo, run = p["repo"], p["active_run"]
    config = settings(db, p, version, demo=demo)
    zone = ZoneInfo(config["timezone"])
    patterns = config["exclusions"]
    authors = {a["id"]: a["bot"] for a in config["authors"]}
    mapping = {a["sha"]: a["author"] for a in config["assignments"]}
    defaults = accounts(db, p)
    if source is None and patterns:
        source = paths.MockChanges(mock.replay(db, repo))
    previous = p["active_version"] if reuse else None
    output = []
    for c in db.execute("""
        SELECT c.*,parent.tree_sha AS first_tree FROM commits c
        LEFT JOIN commit_parents edge ON edge.repo=c.repo AND edge.sha=c.sha AND edge.position=0
        LEFT JOIN commits parent ON parent.repo=c.repo AND parent.sha=edge.parent_sha
        WHERE c.repo=? AND c.first_run<=? AND NOT EXISTS (
          SELECT 1 FROM classifications x WHERE x.repo=c.repo AND x.version=? AND x.sha=c.sha)
    """, (repo, run, previous)):
        author = mapping.get(c["sha"], c["author_id"] or 0)
        override = authors.get(author, "auto")
        detected = c["is_bot"] if author == (c["author_id"] or 0) else defaults.get(author, False)
        bot = detected if override == "auto" else override == "bot"
        day = datetime.fromisoformat(c["authored_utc"]).astimezone(zone).date().isoformat()
        verdict, reason = paths.classify(c, patterns, source)
        output.append((repo, version, c["sha"], day, author, c["parent_count"] >= 2, bot, verdict, reason))
    return (output, previous, source.file_pages if source is not None else 0,
            source.tree_reads if source is not None else 0)


def _finish(db, p, version, result):
    repo = p["repo"]
    live = project(db, repo)
    last = latest(db, repo)
    if (live["active_run"] != p["active_run"] or last["version"] != version
            or last["status"] != "building"):
        raise Conflict
    output, previous, pages, trees = result
    if previous:
        db.execute("""INSERT INTO classifications
                      SELECT repo,?,sha,day,author_id,is_merge,is_bot,verdict,reason FROM classifications
                      WHERE repo=? AND version=?""", (version, repo, previous))
    db.executemany("INSERT INTO classifications VALUES(?,?,?,?,?,?,?,?,?)", output)
    total, included, missing = db.execute("""
        SELECT count(*),count(*) FILTER(WHERE verdict='include'),count(*) FILTER(WHERE verdict='pending')
        FROM classifications WHERE repo=? AND version=?
    """, (repo, version)).fetchone()
    expected = db.execute("SELECT count(*) FROM commits WHERE repo=? AND first_run<=?",
                          (repo, p["active_run"])).fetchone()[0]
    if expected != total:
        raise RuntimeError("판정 수가 수집 건수와 다릅니다.")
    if not missing:
        db.execute("""
            INSERT INTO daily_activity
            SELECT repo,version,day,author_id,is_merge,is_bot,count(*) FROM classifications
            WHERE repo=? AND version=? AND verdict='include' GROUP BY day,author_id,is_merge,is_bot
        """, (repo, version))
        amount = db.execute("SELECT coalesce(sum(amount),0) FROM daily_activity WHERE repo=? AND version=?",
                            (repo, version)).fetchone()[0]
        if amount != included:
            raise RuntimeError("일별 합계 검증이 실패했습니다.")
        db.execute("UPDATE projects SET active_version=?,timezone=? WHERE repo=?",
                   (version, last["timezone"], repo))
    db.execute("""UPDATE rule_sets SET status=?,finished=?,file_pages=?,tree_reads=?
                  WHERE repo=? AND version=?""",
               ("incomplete" if missing else "ready", now(), pages, trees, repo, version))


def collected(db, repo, *, demo=True):
    """Part of the same atomic publication as the full or incremental collection."""
    p = project(db, repo)
    last = latest(db, repo)
    config = settings(db, p, last["version"] if last else None, demo=demo)
    if not demo and config["exclusions"]:
        raise Incomplete("경로 규칙이 설정된 프로젝트는 메타데이터만으로 집계할 수 없습니다.")
    version = _start(db, p, config, "collection" if last else "initial", demo=demo)
    reuse = bool(last and last["version"] == p["active_version"])
    _finish(db, p, version, _build(db, p, version, reuse=reuse, demo=demo))


def initialize(db):
    for repo, in db.execute("SELECT repo FROM projects WHERE active_run IS NOT NULL AND enabled=1").fetchall():
        last = latest(db, repo)
        if not last:
            collected(db, repo)
        elif last["status"] == "building":
            p = project(db, repo)
            _finish(db, p, last["version"], _build(db, p, last["version"]))


def rebuild(path, repo, base, *, config=None, restore=None, source=None):
    """Commit the intent first, then prepare a new snapshot while readers use the prior one."""
    from .collector import Busy, _locks
    if repo not in _locks:
        raise LookupError("등록되지 않은 프로젝트입니다.")
    if not _locks[repo].acquire(blocking=False):
        raise Busy
    try:
        with database(path) as db:
            with transaction(db, write=True):
                p = project(db, repo)
                if base != latest(db, repo)["version"]:
                    raise Conflict
                if restore is not None:
                    config = settings(db, p, restore)
                validate(db, p, config)
                version = _start(db, p, config, "restore" if restore else "manual", restore)
            try:
                with transaction(db):
                    result = _build(db, p, version, source)
                with transaction(db, write=True):
                    _finish(db, p, version, result)
            except Exception:
                db.execute("""UPDATE rule_sets SET status='failed',finished=?
                              WHERE repo=? AND version=? AND status='building'""", (now(), repo, version))
                raise
            return version
    finally:
        _locks[repo].release()
