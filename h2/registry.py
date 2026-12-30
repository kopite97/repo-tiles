"""H2 control DB. Each operation after a remote check is one short local transaction."""
from contextlib import contextmanager
from pathlib import Path
import sqlite3

from .github import check

APP_ID = 1381257778
VERSION = 1
MISSING = "연결된 저장소를 찾을 수 없습니다."


def migrate(path, app, *, initialize=False):
    path = Path(path)
    if initialize:
        path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists() and not initialize:
        raise ValueError("먼저 H2 전용 DB 초기화가 필요합니다.")
    if path.is_symlink():
        raise ValueError("H2 DB 경로를 확인하세요.")
    with connection(path, create=initialize) as db:
        identity = (app.app_id, app.origin, app.client_id)
        version = db.execute("PRAGMA user_version").fetchone()[0]
        app_id = db.execute("PRAGMA application_id").fetchone()[0]
        if (initialize and version == 0 and app_id == 0
                and not db.execute("SELECT 1 FROM sqlite_schema").fetchone()):
            # executescript can commit an existing transaction. Put BEGIN inside the script.
            db.executescript("BEGIN EXCLUSIVE;\n" + Path(__file__).with_name("001.sql").read_text("utf8"))
            db.execute("INSERT INTO registry VALUES(1,?,?,?)", identity)
            if app.open_signup:
                db.execute("""CREATE TABLE connection_consent(
                    repo INTEGER PRIMARY KEY CHECK(repo>0), owner INTEGER NOT NULL CHECK(owner>0),
                    installation INTEGER NOT NULL CHECK(installation>0),
                    uid INTEGER NOT NULL REFERENCES accounts(uid), consented INTEGER NOT NULL
                ) STRICT""")
                db.execute("CREATE INDEX consent_by_install ON connection_consent(installation)")
                db.execute("""CREATE TRIGGER retire_consent AFTER UPDATE OF status ON repositories
                    WHEN NEW.status='disconnected' BEGIN
                    DELETE FROM connection_consent WHERE repo=NEW.repo; END""")
                db.execute("""CREATE TRIGGER require_consent BEFORE INSERT ON repositories
                    WHEN NOT EXISTS (SELECT 1 FROM connection_consent WHERE repo=NEW.repo
                        AND installation=NEW.installation AND owner=NEW.owner)
                    BEGIN SELECT RAISE(ABORT,'missing consent'); END""")
            db.commit()
        elif version != VERSION or app_id != APP_ID:
            raise ValueError("H2 전용 DB 또는 스키마 버전을 확인하세요.")
        row = db.execute("SELECT app_id,origin,client_id FROM registry WHERE slot=1").fetchone()
        mode = db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='connection_consent'")
        if bool(mode.fetchone()) != app.open_signup:
            raise ValueError("가입 방식에 맞는 별도 DB가 필요합니다.")
        if not row or tuple(row) != identity or db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("H2 DB의 등록 정보 또는 무결성을 확인하세요.")


@contextmanager
def connection(path, *, create=False, readonly=False):
    if create and readonly:
        raise ValueError("Cannot create a read-only registry")
    uri = Path(path).resolve().as_uri() + ("?mode=ro" if readonly else "?mode=rwc" if create else "?mode=rw")
    db = sqlite3.connect(uri, uri=True, timeout=2, isolation_level=None)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        if not readonly and managed(db):
            # Reserve space for revocation and shutdown after the soft limit.
            page = db.execute("PRAGMA page_size").fetchone()[0]
            db.execute(f"PRAGMA max_page_count={24*MIB//page}")
        yield db
    finally:
        db.close()


@contextmanager
def write(path):
    with connection(path) as db:
        db.execute("BEGIN IMMEDIATE")
        yield db
        db.commit()


MIB = 1024**2
CONTROL_LIMIT = 16 * MIB
HISTORY_LIMIT = 80 * MIB


def managed(db):
    return bool(db.execute("SELECT 1 FROM sqlite_schema WHERE name='h6_launch' AND type='table'").fetchone())


def size(db):
    return db.execute("PRAGMA page_count").fetchone()[0] * db.execute("PRAGMA page_size").fetchone()[0]


def capacity(db):
    check(size(db) < CONTROL_LIMIT, 503, "관리 DB 용량을 확인하고 있습니다.")


def live(db, app, now):
    if app and app.launch:
        check(now < app.launch.until and db.execute(
            "SELECT 1 FROM h6_live,h5 WHERE document=? AND binding=?",
            (app.launch.document, app.binding)).fetchone(), 403, "현재 운영이 중지되었습니다.")


def halt(db, now, reason="emergency_stop"):
    # Persistent latch. Only a new offline revision can rearm this instance.
    if db.execute("UPDATE h6_launch SET halted=1 WHERE halted=0").rowcount:
        db.execute("DELETE FROM h6_history")
        db.execute("UPDATE work SET status='cancelled',lease=NULL,until=NULL WHERE status!='done'")
        db.execute("DELETE FROM h6_proofs")
        db.execute("UPDATE h3 SET beat=NULL")
        record(db, now, None, reason)


def limits(db, uid, iid):
    capacity(db)
    total, installation, user = db.execute("""SELECT count(*),count(*) FILTER(WHERE installation=?),
        count(*) FILTER(WHERE uid=?) FROM connection_consent""", (iid,uid)).fetchone()
    check(total < 10 and installation < 3 and user < 2, 429, "저장소 연결 한도에 도달했습니다.")


def collection_consent(db, now, uid, rid):
    row = member(db, uid, rid, now)
    check(row["role"] == "admin" and row["status"] == "registered")
    capacity(db)
    check(not db.execute("SELECT 1 FROM h6_history WHERE repo=?", (rid,)).fetchone(), 409)
    record(db, now, uid, "history", rid)
    db.execute("""INSERT INTO h6_history SELECT repo,owner,installation,?,?,storage,last_insert_rowid()
                  FROM repositories JOIN sources USING(repo,generation) WHERE repo=?""",
               (uid, int(now), rid))
    check(db.execute("SELECT 1 FROM h6_collectible WHERE repo=?", (rid,)).fetchone())
    db.execute("UPDATE sources SET next_poll=0 WHERE repo=?", (rid,))


def withdraw(path, now, uid):
    """End all sessions without transferring ownership."""
    with write(path) as db:
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name='h6_invitations'").fetchone():
            db.execute("DELETE FROM h6_invitations WHERE uid=?", (uid,))
        revoke_account(db, now, uid)


def revoke_account(db, now, uid):
    db.execute("INSERT INTO revoked(uid) VALUES(?)", (uid,))
    rows = db.execute("SELECT repo FROM memberships WHERE uid=?", (uid,)).fetchall()
    db.execute("DELETE FROM memberships WHERE uid=? OR invited_by=?", (uid, uid))
    for (rid,) in rows:
        last = not db.execute("SELECT 1 FROM memberships WHERE repo=? AND role='admin'", (rid,)).fetchone()
        if last:
            db.execute("DELETE FROM memberships WHERE repo=?", (rid,))
            db.execute("UPDATE repositories SET status='disconnected' WHERE repo=?", (rid,))
        version = bump(db, rid, fence=last)
        record(db, now, uid, "disconnect" if last else "withdraw", rid, version=version)
    db.execute("UPDATE accounts SET login='' WHERE uid=?", (uid,))
    record(db, now, uid, "withdraw")


def admitted(db, plan, uid):
    if plan.login != "invited":
        return plan.accepts(uid)
    return bool(db.execute("SELECT 1 FROM h6_admitted WHERE uid=?", (uid,)).fetchone())


def invitation(path, app, actor, now, uid, login=None):
    with write(path) as db:
        live(db, app, now)
        check(app.launch.login == "invited" and app.launch.operators == (actor,) and actor != uid)
        if login is None:
            check(db.execute("DELETE FROM h6_invitations WHERE uid=? AND issuer=?", (uid,actor)).rowcount, 404)
            revoke_account(db, now, uid)
            record(db, now, actor, "access_revoke", subject=uid)
        else:
            capacity(db)
            check(db.execute("INSERT OR IGNORE INTO h6_invitations VALUES(?,?,?,?)",
                             (uid,login,int(now),actor)).rowcount, 409, "이미 초대한 계정입니다.")
            record(db, now, actor, "access_grant", subject=uid)


def record(db, now, uid, action, repo=None, subject=None, version=None, result=200):
    db.execute("""INSERT INTO audit(occurred,actor,action,repo,subject,version,result)
                  VALUES(?,?,?,?,?,?,?)""", (int(now), uid, action, repo, subject, version, result))


def account(path, now, uid, login, app=None):
    with write(path) as db:
        live(db, app, now)
        if app and app.launch:
            capacity(db)
            check(admitted(db, app.launch, uid))
        db.execute("""INSERT INTO accounts VALUES(?,?) ON CONFLICT(uid)
                      DO UPDATE SET login=excluded.login""", (uid, login))
        record(db, now, uid, "login")


def name(repo):
    return repo.installation.login+"/"+repo.name


def same_source(row, repo):
    inst = repo.installation
    return (row["repo"] == repo.id and row["owner"] == inst.owner and row["kind"] == inst.kind
            and row["installation"] == inst.id and row["visibility"] == repo.visibility)


def register(path, now, uid, repo, defaults, *, consent=False, history=False, app=None):
    check(repo.admin is True)
    inst = repo.installation
    with write(path) as db:
        live(db, app, now)
        if managed(db):
            check(app and app.launch and app.launch.register and consent is True
                  and admitted(db, app.launch, uid)
                  and app.launch.selected(uid, inst.owner, inst.id, repo.id))
        row = db.execute("SELECT * FROM repositories WHERE repo=?", (repo.id,)).fetchone()
        if row and row["status"] != "disconnected":
            existing = db.execute("SELECT role FROM memberships WHERE uid=? AND repo=?",
                                  (uid, repo.id)).fetchone()
            check(same_source(row, repo) and row["status"] == "registered"
                  and existing and existing["role"] == "admin",
                  403, "기존 연결은 관리자의 초대 또는 권한 재확인이 필요합니다.")
            return {"id": str(repo.id), "created": False, "version": row["version"]}
        if consent:
            limits(db, uid, inst.id)
        version = row["version"] + 1 if row else 1
        generation = row["generation"] + 1 if row else 1
        if row:
            db.execute("DELETE FROM repositories WHERE repo=?", (repo.id,))
        if consent is True:
            db.execute("INSERT INTO connection_consent VALUES(?,?,?,?,?)",
                       (repo.id, inst.owner, inst.id, uid, int(now)))
        db.execute("INSERT INTO repositories VALUES(?,?,?,?,?,?,'registered',?,?,?)",
                   (repo.id, inst.id, inst.owner, inst.kind, name(repo), repo.visibility,
                    generation, version, defaults))
        db.execute("INSERT INTO memberships(repo,uid,role) VALUES(?,?,'admin')", (repo.id, uid))
        record(db, now, uid, "register", repo.id, version=version)
        if consent is True:
            record(db, now, uid, "consent", repo.id, version=version)
            if history and managed(db):
                collection_consent(db, now, uid, repo.id)
        return {"id": str(repo.id), "created": True, "version": version}


QUERY = """SELECT r.*,m.role,m.invited_by,m.expires FROM repositories r
           JOIN memberships m ON r.repo=m.repo WHERE m.uid=? AND r.status!='disconnected'
           AND (m.expires IS NULL OR m.expires>?)"""


def member(db, uid, rid, now):
    row = db.execute(QUERY+" AND r.repo=?", (uid, now, rid)).fetchone()
    check(row, 404, MISSING)
    return row


def registered(path, uid, now, rid=None):
    with connection(path) as db:
        if rid is None:
            return db.execute(QUERY+" ORDER BY r.repo", (uid, now)).fetchall()
        return member(db, uid, rid, now)


def bump(db, rid, *, fence=False):
    return db.execute("""UPDATE repositories SET version=version+1,generation=generation+?
                         WHERE repo=? RETURNING version""", (int(fence), rid)).fetchone()[0]


def cancel_invitations(db, rid, uid):
    db.execute("DELETE FROM memberships WHERE repo=? AND invited_by=?", (rid, uid))


def revoke_membership(path, now, uid, original):
    """Only suspend this user. Lost user access does not prove the installation was removed."""
    rid = original["repo"]
    if original["role"] != "admin":
        return
    with write(path) as db:
        current = member(db, uid, rid, now)
        if current["version"] != original["version"] or current["role"] != "admin":
            return
        db.execute("UPDATE memberships SET role='suspended' WHERE uid=? AND repo=?", (uid, rid))
        cancel_invitations(db, rid, uid)
        held = not db.execute("SELECT 1 FROM memberships WHERE repo=? AND role='admin'", (rid,)).fetchone()
        if held:
            db.execute("UPDATE repositories SET status='held' WHERE repo=?", (rid,))
        version = bump(db, rid, fence=held)
        record(db, now, uid, "hold" if held else "suspend", rid, version=version)


def describe(db, now, uid, original, proof):
    rid = original["repo"]
    current = member(db, uid, rid, now)
    check(proof.admin and same_source(current, proof))
    result = dict(id=str(rid), installation_id=str(current["installation"]), name=name(proof),
                  visibility=current["visibility"], role=current["role"], status=current["status"],
                  version=current["version"], generation=current["generation"])
    if current["role"] != "admin":
        return result
    result["members"] = [
        dict(id=str(entry["uid"]), login=entry["login"], role=entry["role"])
        for entry in db.execute("""SELECT uid,login,role FROM memberships JOIN accounts USING(uid)
                                   WHERE repo=? AND (expires IS NULL OR expires>?) ORDER BY uid""",
                                (rid, now))]
    return result


def mutate(path, now, uid, original, proof, version, action, subject=None, defaults=None, app=None):
    rid = original["repo"]
    with write(path) as db:
        live(db, app, now)
        current = member(db, uid, rid, now)
        check(current["version"] == version == original["version"], 409,
              "저장소 정보가 변경되었습니다. 새로고침 후 다시 시도하세요.")
        check(proof.admin and same_source(current, proof))
        db.execute("DELETE FROM memberships WHERE repo=? AND expires<=?", (rid, now))
        role = current["role"]
        if action == "accept":
            check(role == "invited" and current["status"] == "registered"
                  and member(db, current["invited_by"], rid, now)["role"] == "admin")
            db.execute("""UPDATE memberships SET role='admin', invited_by=NULL, expires=NULL
                          WHERE uid=? AND repo=?""", (uid, rid))
        elif action == "restore":
            check(role == "suspended")
            db.execute("UPDATE memberships SET role='admin' WHERE uid=? AND repo=?", (uid, rid))
            db.execute("UPDATE repositories SET status='registered' WHERE repo=?", (rid,))
        else:
            check(current["status"] == "registered" and role == "admin")
            if action == "history":
                check(app and app.launch and app.launch.history)
                collection_consent(db, now, uid, rid)
            elif action == "invite":
                check(subject != uid and db.execute("SELECT 1 FROM accounts WHERE uid=? AND length(login)>0", (subject,)).fetchone(),
                      422, "한 번 이상 로그인한 다른 사용자의 숫자 ID를 확인하세요.")
                check(db.execute("INSERT OR IGNORE INTO memberships VALUES(?,?,'invited',?,?)",
                                 (rid, subject, uid, int(now)+86400*7)).rowcount, 409,
                      "이미 등록되었거나 초대된 사용자입니다.")
            elif action == "remove":
                target = member(db, subject, rid, now)
                if target["role"] == "admin":
                    other = db.execute("""SELECT 1 FROM memberships WHERE repo=? AND uid<>?
                                          AND role='admin'""", (rid, subject)).fetchone()
                    check(other, 409, "마지막 관리자입니다. 다른 관리자가 초대를 수락한 뒤 인계하세요.")
                cancel_invitations(db, rid, subject)
                db.execute("DELETE FROM memberships WHERE repo=? AND uid=?", (rid, subject))
            elif action == "disconnect":
                db.execute("DELETE FROM memberships WHERE repo=?", (rid,))
                db.execute("UPDATE repositories SET status='disconnected' WHERE repo=?", (rid,))
            elif action == "defaults":
                db.execute("UPDATE repositories SET defaults=json_patch(defaults,?) WHERE repo=?",
                           (defaults, rid))
            else:
                check(False, 404, MISSING)
        db.execute("UPDATE repositories SET full_name=? WHERE repo=?", (name(proof), rid))
        version = bump(db, rid, fence=action == "disconnect" or
                       (action == "restore" and current["status"] == "held"))
        record(db, now, uid, action, rid, subject, version)
        return {"id": str(rid), "version": version}
