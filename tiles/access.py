"""Local mock accounts, server-owned sessions and project authorization."""
from dataclasses import dataclass
import hashlib
import hmac
import re
import secrets
import time

from fastapi import HTTPException

from .mock import CATALOG
from .store import database, now, transaction

COOKIE = "__Host-repotiles"
IDLE_SECONDS = 30 * 60
SESSION_SECONDS = 8 * 60 * 60
LIMITS = {"login": 10, "write": 60, "read": 360, "admin": 240, "hook": 120}
MOCK_ROLES = {
    "admin": {101: "admin", 202: "admin"},
    "viewer": {101: "viewer"},
    "studio-admin": {101: "admin"},
    "orbit-admin": {202: "admin"},
    "orbit-viewer": {202: "viewer"},
}


@dataclass(frozen=True)
class Identity:
    id: int
    username: str
    admins: frozenset[int]
    readers: frozenset[int]
    expires: int


def timestamp():
    return int(time.time())


def digest(secret):
    # The input is always an opaque, randomly generated high-entropy code.
    return hashlib.sha256(secret.encode("utf-8")).digest()


def bootstrap(path):
    """Issue mock sign-in codes once. Never expose the provisioning file through HTTP."""
    with database(path) as db, transaction(db, write=True):
        if db.execute("SELECT 1 FROM accounts LIMIT 1").fetchone():
            return
        file = path.with_name("mock-accounts.txt")
        if not file.exists():
            with file.open("x", encoding="utf-8") as f:
                f.write("# RepoTiles · 로컬 모의 계정 전용. 외부 공유 금지.\n")
                f.write("# 계정 이름과 로그인 코드입니다. 권한은 앱의 접근 관리에서 확인하세요.\n\n")
                for name in MOCK_ROLES:
                    f.write(f"{name}\t{secrets.token_urlsafe(24)}\n")
        codes = dict(line.split() for line in file.read_text(encoding="utf-8").splitlines()
                     if line.strip() and not line.startswith("#"))
        if codes.keys() != MOCK_ROLES.keys() or any(not re.fullmatch(r"[\w-]{32}", v) for v in codes.values()):
            raise RuntimeError("로컬 모의 계정 파일을 확인하세요.")
        for name, roles in MOCK_ROLES.items():
            uid = db.execute("INSERT INTO accounts(username,code_digest) VALUES(?,?)",
                             (name, digest(codes[name]))).lastrowid
            db.executemany("INSERT INTO memberships(repo,account,role,active) VALUES(?,?,?,1)",
                           ((repo, uid, role) for repo, role in roles.items()))
        record(db, None, None, "accounts.created", 201)


def record(db, actor, repo, action, status, target=None):
    db.execute("""INSERT INTO audit_log(occurred,actor,repo,action,result,target)
                  VALUES(?,?,?,?,?,?)""", (now(), actor, repo, action, status, target))


def audit(db, request, action, status=200, target=None):
    user = request.state.user
    record(db, user.id if user else None, request.state.repo, action, status, target)


def session_cookie(request):
    token = request.cookies.get(COOKIE, "")
    return token if re.fullmatch(r"[A-Za-z0-9_-]{43}", token) else ""


def csrf(token):
    return hmac.digest(token.encode("ascii"), b"repotiles-local-csrf-v1", "sha256").hex()


def identity(db, token, at):
    if not token:
        return None
    row = db.execute("""
        SELECT a.id,a.username,s.seen,s.expires FROM sessions s JOIN accounts a ON a.id=s.account
        WHERE s.digest=? AND s.revoked IS NULL AND s.expires>? AND s.seen>? AND a.enabled=1
    """, (digest(token), at, at-IDLE_SECONDS)).fetchone()
    if not row:
        return None
    roles = dict(db.execute("SELECT repo,role FROM memberships WHERE account=? AND active=1", (row["id"],)))
    return Identity(row["id"], row["username"], frozenset(r for r in roles if roles[r]=="admin"),
                    frozenset(roles), row["expires"])


def require(db, request, repo=None, *, admin=True):
    """Check the current session and memberships inside the resource transaction."""
    if repo is not None:
        if repo not in CATALOG:
            raise HTTPException(404, "프로젝트를 찾을 수 없습니다.")
        request.state.repo = repo
    user = identity(db, session_cookie(request), timestamp())
    if not user:
        raise HTTPException(401, "로그인이 필요합니다.")
    allowed = user.admins if admin else user.readers
    if (repo is not None and repo not in allowed) or (repo is None and admin and not allowed):
        raise HTTPException(403, "이 작업에 필요한 권한이 없습니다.")
    return user


def _limit(db, bucket, subject, at):
    window = at//60
    count = db.execute("""
        INSERT INTO request_limits VALUES(?,?,?,1)
        ON CONFLICT(bucket,subject) DO UPDATE SET window=excluded.window,
            amount=CASE WHEN request_limits.window=excluded.window THEN request_limits.amount+1 ELSE 1 END
        RETURNING amount
    """, (bucket, subject, window)).fetchone()[0]
    return count - LIMITS[bucket]


def guard(path, request):
    url = request.url.path
    write = request.method not in ("GET", "HEAD")
    login = url == "/api/v1/session/login" and request.method == "POST"
    hook = url == "/hooks/github" and request.method == "POST"
    privileged = url == "/assets/frames.html" or any(
        url == root or url.startswith(root+"/") for root in ("/admin", "/api/v1/admin"))
    bucket = "hook" if hook else "login" if login else "write" if write else "admin" if privileged else "read"
    at = timestamp()
    token = "" if hook else session_cookie(request)
    project_path = re.match(r"^/(?:api/v1/)?admin/projects/([0-9]{1,8})(?:/|$)", url)
    repo = int(project_path[1]) if project_path else None
    request.state.repo = repo if repo in CATALOG else None
    request.state.user = None
    request.state.action = "hook" if hook else "session.login" if login else "access.admin" if privileged else "access.widget"
    if not request.client or request.client.host not in ("127.0.0.1", "::1"):
        raise HTTPException(403, "로컬 전용입니다.")
    with database(path) as db, transaction(db, write=True):
        user = identity(db, token, at)
        request.state.user = user
        # This app only accepts loopback traffic. Forwarded client headers are never trusted.
        subject = "local" if login or not user else str(user.id)
        excess = _limit(db, bucket, subject, at)
        if excess == 1:
            audit(db, request, "limit."+bucket, 429)
        # Polling should detect revocation, but must not keep an unattended session alive.
        if user and excess <= 0 and "x-repotiles-background" not in request.headers and not login:
            if not write or request.headers.getlist("x-csrf-token") == [csrf(token)]:
                db.execute("UPDATE sessions SET seen=? WHERE digest=? AND seen<?", (at, digest(token), at))
    if excess > 0:
        request.state.recorded = True
        raise HTTPException(429, "요청이 많습니다. 잠시 후 다시 시도하세요.",
                            headers={"Retry-After":str(60-at%60)})
    if write and not hook:
        expected = f"{request.url.scheme}://{request.headers.get('host')}"
        if request.headers.getlist("origin") != [expected] or request.headers.getlist("x-repotiles") != ["local"]:
            request.state.action = "access.origin"
            raise HTTPException(403, "로컬 앱에서만 요청할 수 있습니다.")
        if not login:
            if not user:
                raise HTTPException(401, "로그인이 필요합니다.")
            fields = request.headers.getlist("x-csrf-token")
            if len(fields)!=1 or not fields[0].isascii() or not hmac.compare_digest(fields[0], csrf(token)):
                request.state.action = "access.csrf"
                raise HTTPException(403, "세션을 새로고침하세요.")
    if privileged:
        if not user:
            raise HTTPException(401, "관리자 로그인이 필요합니다.")
        if not user.admins:
            raise HTTPException(403, "프로젝트 관리자만 접근할 수 있습니다.")
        if request.state.repo and request.state.repo not in user.admins:
            raise HTTPException(403, "이 프로젝트에 접근할 수 없습니다.")


def sign_in(db, request, name, code):
    row = db.execute("SELECT id,code_digest,enabled FROM accounts WHERE username=?", (name,)).fetchone()
    matches = hmac.compare_digest(digest(code), row["code_digest"] if row else bytes(32))
    if not matches or not row or not row["enabled"]:
        raise HTTPException(401, "계정 또는 모의 로그인 코드를 확인하세요.")
    at = timestamp()
    old = session_cookie(request)
    if old:
        db.execute("UPDATE sessions SET revoked=? WHERE digest=? AND revoked IS NULL", (at, digest(old)))
    db.execute("DELETE FROM sessions WHERE expires<=?", (at,))
    token = secrets.token_urlsafe(32)
    db.execute("INSERT INTO sessions VALUES(?,?,?,?,?,NULL)",
               (digest(token), row["id"], at, at, at+SESSION_SECONDS))
    record(db, row["id"], None, "session.login", 200)
    return token


def sign_out(db, request):
    db.execute("UPDATE sessions SET revoked=? WHERE digest=?", (timestamp(), digest(session_cookie(request))))
    audit(db, request, "session.logout")


def describe(user, token):
    if not user:
        return {"user": None, "admin": False}
    return dict(user=user.username, admin=bool(user.admins), csrf=csrf(token),
                expires=user.expires, projects=[dict(repo=repo, name=CATALOG[repo],
                role="admin" if repo in user.admins else "viewer") for repo in sorted(user.readers)])


def members(db, repo):
    return [dict(row) for row in db.execute("""
        SELECT a.username, coalesce(m.version,0) AS version,
               CASE WHEN m.active THEN m.role ELSE 'none' END AS role
        FROM accounts a LEFT JOIN memberships m ON m.account=a.id AND m.repo=?
        WHERE a.enabled=1 ORDER BY a.id
    """, (repo,))]


def update_role(db, request, repo, name, role, version):
    actor = require(db, request, repo)
    account = db.execute("SELECT id FROM accounts WHERE username=? AND enabled=1", (name,)).fetchone()
    if not account:
        raise HTTPException(404, "계정을 찾을 수 없습니다.")
    if actor.id == account["id"]:
        raise HTTPException(409, "자신의 관리자 권한은 변경할 수 없습니다.")
    previous = next(m for m in members(db, repo) if m["username"] == name)
    if previous["version"] != version:
        raise HTTPException(412, "다른 창에서 권한이 변경됐습니다. 다시 확인하세요.")
    if previous["role"] == role:
        raise HTTPException(409, "이미 적용된 권한입니다.")
    db.execute("""
        INSERT INTO memberships(repo,account,role,active) VALUES(?,?,?,?)
        ON CONFLICT(repo,account) DO UPDATE SET role=excluded.role, active=excluded.active,
            version=memberships.version+1
    """, (repo, account["id"], "viewer" if role=="none" else role, role!="none"))
    audit(db, request, "membership."+role, target=name)


def events(db, user, repo, before):
    # Global authentication events are limited to managers of the full demo catalog.
    return [dict(row) for row in db.execute("""
        SELECT e.id,e.occurred,coalesce(a.username,'guest') AS actor,e.repo,e.action,e.result,e.target
        FROM audit_log e LEFT JOIN accounts a ON a.id=e.actor
        WHERE (e.repo=? OR (e.repo IS NULL AND ?)) AND e.id<?
        ORDER BY e.id DESC LIMIT 40
    """, (repo, user.admins==CATALOG.keys(), before))]
