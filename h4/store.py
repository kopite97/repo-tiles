"""Widget lifecycle in the registration database. Never open a source database here."""

from hashlib import sha256
import json
from pathlib import Path
import secrets

from h2 import registry
from h2.github import check
from h3 import control
from .model import Draft, Style, payload

MISSING = "위젯을 찾을 수 없습니다."
CONFLICT = "다른 탭에서 변경했습니다. 최신 버전을 다시 불러오세요."
NOT_READY = "수집 검산 또는 권한 확인이 끝난 뒤 다시 시도하세요."


def initialize(path):
    with registry.connection(path) as db:
        control.active(db)
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='h4'").fetchone():
            db.executescript(
                "BEGIN EXCLUSIVE;\n" + Path(__file__).with_name("001.sql").read_text("utf8")
            )
            db.commit()
        control.require(db.execute("SELECT 1 FROM h4 WHERE version=1").fetchone())


def current(db, uid, proof, now):
    control.active(db)
    row = registry.member(db, uid, proof.id, now)
    check(
        row["role"] == "admin"
        and row["status"] == "registered"
        and proof.admin
        and registry.same_source(row, proof)
    )
    storage = db.execute(
        "SELECT storage FROM sources WHERE repo=? AND generation=?", (proof.id, row["generation"])
    ).fetchone()
    check(storage, 409, CONFLICT)
    return dict(row, storage=storage[0])


def defaults(db, repo):
    extra = db.execute(
        "SELECT style FROM widget_defaults WHERE storage=?", (repo["storage"],)
    ).fetchone()
    return Style.model_validate(
        {**(json.loads(extra[0]) if extra else {}), **json.loads(repo["defaults"])}
    )


def describe(db, repo):
    rows = db.execute(
        """SELECT w.*,a.key,p.document FROM widgets w
        LEFT JOIN publications p ON p.widget=w.id AND p.revision=w.published
        LEFT JOIN addresses a ON w.id=a.widget AND a.retired=0
        WHERE w.storage=? AND w.repo=? ORDER BY w.rowid""",
        (repo["storage"], repo["repo"]),
    )
    widgets = []
    for w in rows:
        widgets.append(
            dict(
                id=w["id"],
                draft=json.loads(w["draft"]),
                version=w["version"],
                key=w["key"],
                paused=bool(w["paused"]),
                archived=bool(w["archived"]),
                revision=w["published"],
                published=json.loads(w["document"]) if w["document"] else None,
            )
        )
    return {"version": repo["version"], "defaults": defaults(db, repo), "widgets": widgets}


def history(db, wid):
    return [
        {"revision": r["revision"], "created": r["created"], "draft": json.loads(r["document"])}
        for r in db.execute("SELECT * FROM publications WHERE widget=? ORDER BY revision DESC", (wid,))
    ]


def issue(db, wid):
    db.execute("UPDATE addresses SET retired=1 WHERE widget=? AND retired=0", (wid,))
    db.execute("INSERT INTO addresses(key,widget) VALUES(?,?)", (secrets.token_hex(16), wid))


def create(db, repo, draft):
    wid = secrets.token_hex(16)
    db.execute(
        "INSERT INTO widgets(id,repo,storage,generation,draft) VALUES(?,?,?,?,?)",
        (wid, repo["repo"], repo["storage"], repo["generation"], draft.model_dump_json()),
    )
    return dict(id=wid, version=1)


def stats_for(db, repo, now, *, preview=False):
    try:
        stats = control.snapshot(db, repo, now)
    except (ValueError, AttributeError, TypeError):
        stats = {"state": "failed"}
    check(stats["state"] == "ready" or (preview and stats["state"] == "empty"), 503, NOT_READY)
    counts = stats["counts"]
    check(len(counts) == 365 and all(type(n) is int and 0 <= n < 2**53 for n in counts), 503, NOT_READY)
    return stats


def apply(db, repo, w, action, cmd, now):
    if action == "create":
        return create(db, repo, cmd.draft or Draft(name="팀 커밋 활동", style=defaults(db, repo)))
    if action == "defaults":
        check(repo["version"] == cmd.version, 409, CONFLICT)
        db.execute(
            """INSERT INTO widget_defaults VALUES(?,?) ON CONFLICT(storage)
                      DO UPDATE SET style=excluded.style""",
            (repo["storage"], cmd.style.model_dump_json()),
        )
        db.execute(
            "UPDATE repositories SET defaults=? WHERE repo=?",
            (cmd.style.model_dump_json(include={"theme", "color", "days"}), repo["repo"]),
        )
        return dict(version=repo["version"] + 1)
    check(w and w["storage"] == repo["storage"] and w["repo"] == repo["repo"], 404, MISSING)
    check(w["version"] == cmd.version, 409, CONFLICT)
    wid = w["id"]
    check(bool(w["archived"]) == (action == "restore"), 409, "보관 상태를 확인하세요.")
    if action != "draft":
        check(
            (cmd.revision is not None) == (action == "revert")
            and (cmd.confirmed_limit is None or action == "publish"),
            422,
            "요청 항목을 확인하세요.",
        )
    if action == "duplicate":
        draft = Draft.model_validate_json(w["draft"])
        draft.name = draft.name[:43] + " 복사본"
        return create(db, repo, draft)
    if action in ("publish", "resume", "rotate"):
        stats_for(db, repo["repo"], now)
    if action == "draft":
        db.execute("UPDATE widgets SET draft=? WHERE id=?", (cmd.draft.model_dump_json(), wid))
    elif action == "publish":
        current = Draft.model_validate_json(w["draft"])
        if w["published"] is not None:
            old = db.execute(
                "SELECT document FROM publications WHERE widget=? AND revision=?", (wid, w["published"])
            ).fetchone()
            limit = Draft.model_validate_json(old[0]).style.limit
        else:
            limit = 0
        if current.style.limit > limit or cmd.confirmed_limit is not None:
            check(cmd.confirmed_limit == current.style.limit, 422, "공개할 일수를 확인하세요.")
        revision = w["version"] + 1
        db.execute("INSERT INTO publications VALUES(?,?,?,?)", (wid, revision, now, w["draft"]))
        if not w["published"]:
            issue(db, wid)
        db.execute(
            "UPDATE widgets SET published=?,generation=? WHERE id=?",
            (revision, repo["generation"], wid),
        )
    elif action == "revert":
        previous = db.execute(
            "SELECT document FROM publications WHERE widget=? AND revision=?", (wid, cmd.revision)
        ).fetchone()
        check(previous, 404, MISSING)
        db.execute("UPDATE widgets SET draft=? WHERE id=?", (previous[0], wid))
    elif action == "archive":
        db.execute("UPDATE addresses SET retired=1 WHERE widget=? AND retired=0", (wid,))
        db.execute("UPDATE widgets SET archived=1,paused=0,published=NULL WHERE id=?", (wid,))
    elif action == "restore":
        db.execute("UPDATE widgets SET archived=0,generation=? WHERE id=?", (repo["generation"], wid))
    else:
        check(w["published"], 409, "먼저 위젯을 게시하세요.")
        if action == "rotate":
            issue(db, wid)
        elif action in ("pause", "resume"):
            check(bool(w["paused"]) == (action == "resume"), 409, CONFLICT)
            db.execute(
                "UPDATE widgets SET paused=?,generation=? WHERE id=?",
                (int(action == "pause"), repo["generation"], wid),
            )
        else:
            check(False, 404, MISSING)
    db.execute("UPDATE widgets SET version=version+1 WHERE id=?", (wid,))
    return {"id": wid, "version": w["version"] + 1}


def mutate(db, repo, uid, wid, action, cmd, now):
    fingerprint = sha256(
        json.dumps([repo["storage"], wid, action, cmd.model_dump()], sort_keys=True).encode()
    ).hexdigest()
    previous = db.execute(
        "SELECT * FROM widget_requests WHERE uid=? AND request_id=?", (uid, cmd.request_id)
    ).fetchone()
    if previous:
        check(previous["fingerprint"] == fingerprint, 409, "이미 다른 요청에 사용한 ID입니다.")
        return json.loads(previous["result"])
    w = db.execute("SELECT * FROM widgets WHERE id=?", (wid,)).fetchone() if wid else None
    result = apply(db, repo, w, action, cmd, now)
    # Disconnect confirmation must be invalidated if even one affected address changed.
    version = registry.bump(db, repo["repo"])
    registry.record(db, now, uid, "widget_" + action, repo["repo"], version=version)
    db.execute(
        "INSERT INTO widget_requests VALUES(?,?,?,?)",
        (uid, cmd.request_id, fingerprint, json.dumps(result)),
    )
    return result


def lookup(path, key, now, *, authorize=None):
    """Only the management side needs this DB. Return the exact whitelist to the public adapter."""
    with registry.connection(path, readonly=True) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        if db.execute("PRAGMA application_id").fetchone()[0] != registry.APP_ID:
            return None
        row = db.execute(
            """SELECT w.repo,w.id,w.generation,r.owner,r.installation,p.document,p.revision FROM addresses a
            JOIN widgets w ON w.id=a.widget
            JOIN publications p ON p.widget=w.id AND p.revision=w.published
            JOIN repositories r ON r.repo=w.repo AND r.generation=w.generation
            JOIN sources s ON s.repo=r.repo AND s.storage=w.storage AND s.generation=r.generation
            JOIN h3 ON h3.frozen=0 WHERE a.key=? AND a.retired=0 AND w.archived=0 AND w.paused=0
            AND r.status='registered'
            AND EXISTS(SELECT 1 FROM memberships m WHERE m.repo=w.repo AND m.role='admin')""",
            (key,),
        ).fetchone()
        if not row:
            return None
        draft = Draft.model_validate_json(row["document"])
        if authorize and not authorize(db, row, draft.style.limit):
            return None
        stats = stats_for(db, row["repo"], now)
        return payload(draft, stats, row["revision"])
