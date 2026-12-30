"""Management endpoints only. Do not mount the H1 simulator on this application."""
from pathlib import Path
import sqlite3
import re
import time

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field
from typing import Literal

from . import registry
from .github import App, GitHub, Problem, WEB, check, numeric, valid_login, positive
from .session import Sessions

STATIC = Path(__file__).with_name("web")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Register(Strict):
    installation_id: str
    repository_id: str
    consent: bool = False
    history: bool = False


class Version(Strict):
    version: int = Field(ge=1, lt=2**63)


class Confirmation(Strict):
    confirm: bool


class History(Version):
    consent: bool


class InviteUser(Strict):
    login: str
    user_id: str | None = None


class RevokeUser(Strict):
    user_id: str


class Member(Version):
    user_id: str


class Defaults(Strict):
    theme: Literal["auto", "light", "dark"] = "auto"
    color: Literal["purple", "blue", "mint", "orange"] = "purple"
    days: Literal[7, 14, 30] = 14


class Update(Version):
    defaults: Defaults


def single(req, key):
    values = req.query_params.getlist(key)
    check(len(values) == 1 and 0 < len(values[0]) <= 512 and values[0].isascii(),
          400, "GitHub 복귀 요청을 다시 확인하세요.")
    return values[0]


def dashboard_error(code):
    return RedirectResponse("/#"+code, 303)


def create_app(config: App, path: Path, *, clock=time.time, ingestion=None, widgets=None):
    """HTTPS-only real adapter. The database must already be bound to this GitHub App."""
    if not config.origin.startswith("https://") or not config.reserved:
        raise ValueError("실제 관리 호스트와 기존 운영 저장소 보호 목록이 필요합니다.")
    if config.open_signup and not (config.launch and config.binding and ingestion):
        raise ValueError("공개 가입 운영 정책이 필요합니다.")
    return assemble(GitHub(config), path, clock, local=False, ingestion=ingestion, widgets=widgets)


def assemble(gh, path, clock, *, local, ingestion=None, widgets=None):
    cfg = gh.app
    if local != (cfg.origin in ("http://127.0.0.1:8773","http://127.0.0.1:8774","http://127.0.0.1:8775")):
        raise ValueError("관리 호스트가 실행 환경과 일치하지 않습니다.")
    registry.migrate(path, cfg, initialize=local)
    if ingestion:
        ingestion.initialize(path,cfg)
    if widgets and not ingestion:
        raise ValueError("위젯에는 수집 상태 확인이 필요합니다.")
    sessions = Sessions(not local, clock, ingestion.checkpoint if ingestion else None,
                        open_signup=cfg.open_signup, local_prefix="h4_local_" if widgets else "h3_local_" if ingestion else "h2_local_")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False,
                  lifespan=ingestion.lifespan if ingestion else None)
    app.state.sessions = sessions
    launch = cfg.launch
    rates = {}

    invited = bool(launch and launch.login == "invited")

    def enabled(uid=None):
        with registry.connection(path, readonly=True) as db:
            registry.live(db, cfg, clock())
            if uid is not None:
                check(registry.admitted(db, launch, uid))

    def allow(uid, feature, owner=None, iid=None, rid=None):
        if launch:
            enabled()
            check(getattr(launch, feature) and launch.selected(uid, owner, iid, rid),
                  403, "현재 이 계정에 허용되지 않은 기능입니다.")

    def limit(group, uid=None):
        # One admin event loop. Fixed windows and bounded entries for authenticated IDs only.
        if not cfg.open_signup:
            return
        bucket = int(clock()) // 60
        if rates.get("minute") != bucket:
            rates.clear()
            rates["minute"] = bucket
        key = (group, uid)
        rates[key] = rates.get(key, 0) + 1
        ceiling = (120 if uid is None else 12) if group != "read" else (600 if uid is None else 90)
        check(rates[key] <= ceiling, 429, "요청이 많습니다. 1분 후 다시 시도하세요.")

    @app.middleware("http")
    async def boundary(req: Request, call_next):
        req.state.action = None
        req.state.actor = req.state.repo = None
        if req.headers.getlist("host") != [cfg.origin.split("//")[1]]:
            return JSONResponse({"detail": "잘못된 호스트입니다."}, status_code=400)
        if cfg.open_signup and not local:
            route = req.url.path
            query = req.query_params
            allowed = {"/auth/setup": {"installation_id", "setup_action", "state"},
                       "/auth/callback": {"state", "code", "iss", "error", "error_description", "error_uri"}}
            if re.fullmatch(r"/api/github/installations/[1-9][0-9]{0,18}/repositories", route):
                allowed[route] = {"page"}
            if (req.scope["raw_path"] != route.encode() or set(query) - allowed.get(route, set())
                    or len(query.multi_items()) != len(query)
                    or ("iss" in query and query["iss"] != WEB + "/login/oauth")
                    or ("page" in query and not re.fullmatch("[1-9][0-9]{0,2}", query["page"]))
                    or len(req.scope["query_string"]) > 2048):
                return JSONResponse({"detail":"잘못된 요청입니다."}, status_code=403,
                                    headers={"Cache-Control":"no-store", "Referrer-Policy":"no-referrer"})
            if req.method not in ("GET", "HEAD"):
                length = req.headers.get("content-length", "")
                if not re.fullmatch(r"[0-9]{1,6}", length) or int(length) > 32768:
                    return JSONResponse({"detail":"요청 크기를 확인하세요."}, status_code=413)
            if route.startswith(("/api/", "/auth/")) and route not in ("/api/logout","/api/withdraw"):
                try:
                    group = ("login" if route.startswith("/auth/") else
                             "discover" if route.startswith("/api/github/") else
                             "write" if req.method != "GET" else "read")
                    limit(group)
                    current = sessions.get(req, optional=True)
                    if current:
                        limit(group, current.uid)
                except Problem as exc:
                    return JSONResponse({"detail":exc.message}, status_code=exc.status,
                                        headers={"Cache-Control":"no-store"})
        if req.method not in ("GET", "HEAD"):
            if (req.headers.getlist("origin") != [cfg.origin]
                    or req.headers.getlist("content-type") != ["application/json"]):
                return JSONResponse({"detail": "요청 출처 또는 형식을 확인하세요."}, status_code=403)
        response = await call_next(req)
        response.headers.update({
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'self'; object-src 'none'; base-uri 'none'; "
                                       "frame-ancestors 'none'; form-action 'self'",
        })
        if widgets:
            widgets.headers(req,response)
        return response

    def failed(req, status):
        if req.state.action and (not cfg.open_signup or req.state.actor):
            with registry.write(path) as db:
                if cfg.open_signup and registry.size(db) >= registry.CONTROL_LIMIT:
                    return
                registry.record(db, clock(), req.state.actor, req.state.action,
                                req.state.repo, result=status)

    @app.exception_handler(Problem)
    async def rejected(req, exc):
        failed(req, exc.status)
        if req.url.path in ("/auth/callback", "/auth/setup"):
            return dashboard_error("setup-error" if req.url.path.endswith("setup") else "login-error")
        return JSONResponse({"detail": exc.message}, status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    async def invalid(req, exc):
        return JSONResponse({"detail": "입력 항목을 확인하세요."}, status_code=422)

    @app.exception_handler(sqlite3.Error)
    async def unavailable(req, exc):
        return JSONResponse({"detail": "관리 DB를 사용할 수 없습니다."}, status_code=503)

    @app.get("/auth/github")
    async def login(request: Request):
        if launch:
            enabled()
            check(launch.login != "off")
        response = RedirectResponse("/", 303)
        state, verifier = sessions.start(request, response)
        response.headers["location"] = gh.authorize(state, verifier)
        return response

    @app.get("/auth/callback")
    async def callback(request: Request):
        if launch:
            enabled()
            check(launch.login != "off")
        request.state.action = "login"
        verifier = sessions.consume(request, single(request, "state"))
        check("error" not in request.query_params)
        code = single(request, "code")
        issued = clock()
        token, ttl = await gh.exchange(code, verifier)
        uid, login = await gh.identity(token)
        limit("login", uid)
        if launch:
            enabled(uid)
        request.state.actor = uid
        response = RedirectResponse("/", 303)
        sessions.issue(request, response, uid, login, token, issued+ttl)
        registry.account(path, clock(), uid, login, cfg)
        return response

    async def authenticate(request):
        session = sessions.get(request)
        if launch:
            enabled(session.uid)
        request.state.actor = session.uid
        try:
            uid, _ = await gh.identity(session.token)
            check(uid == session.uid, 401, "사용자 인증이 변경되었습니다.")
        except Problem as err:
            if err.status in (401, 403):
                sessions.end(request)
            raise
        sessions.active(request, session)
        if launch:
            enabled(session.uid)
        return session

    if invited:
        async def owner(request):
            s = await authenticate(request)
            check(launch.operators == (s.uid,))
            return s

        @app.get("/api/invitations")
        async def invited_users(request: Request):
            await owner(request)
            with registry.connection(path, readonly=True) as db:
                return [{"id": str(uid), "login": login, "joined": bool(joined)}
                        for uid,login,joined in db.execute("""
                    SELECT i.uid,coalesce(nullif(a.login,''),i.login),length(a.login)
                    FROM h6_invitations i LEFT JOIN accounts a USING(uid)
                    WHERE i.issuer=? ORDER BY granted DESC,i.uid""", launch.operators)]

        @app.post("/api/invitations")
        async def invite_user(request: Request, cmd: InviteUser):
            s = await owner(request)
            check(valid_login(cmd.login), 422, "GitHub 사용자명을 확인하세요.")
            limit("write", s.uid)
            profile = await gh.get(s.token, "/users/" + cmd.login)
            uid, login = profile.get("id"), profile.get("login")
            check(positive(uid) and valid_login(login) and profile.get("type") == "User"
                  and login.lower() == cmd.login.lower() and uid != s.uid, 422, "다른 개인 계정을 선택하세요.")
            sessions.active(request, s)
            if cmd.user_id is not None:
                check(numeric(cmd.user_id) == uid, 409, "계정이 변경됐습니다. 다시 확인하세요.")
                registry.invitation(path, cfg, s.uid, clock(), uid, login)
            return {"id": str(uid), "login": login}

        @app.post("/api/invitations/revoke")
        async def revoke_invitation(request: Request, cmd: RevokeUser):
            s = await owner(request)
            registry.invitation(path, cfg, s.uid, clock(), numeric(cmd.user_id))
            return {"ok": True}

    @app.get("/auth/setup")
    async def setup(request: Request):
        # This redirect can only navigate. It is never proof of control of a repository.
        request.state.action = "setup"
        session = await authenticate(request)
        allow(session.uid, "discover")
        check(request.query_params.get("setup_action") in (None, "install", "update", "request"), 400)
        if request.query_params.get("setup_action") == "request":
            return dashboard_error("pending")
        iid = numeric(single(request, "installation_id"))
        if cfg.targets and any(i == 0 for _, i, _ in cfg.targets):
            if iid in await gh.installations(session.token, pending=True):
                sessions.active(request, session)
                return dashboard_error("pilot-pending")
        if launch and any(user == session.uid and not install
                          for user, _, install, _ in launch.scope):
            pending = await gh.installations(session.token)
            check(iid in pending and launch.selected(session.uid, pending[iid].owner, 0))
            sessions.active(request, session)
            return dashboard_error("pilot-pending")
        allow(session.uid, "discover", iid=iid)
        returned = await gh.installations(session.token)
        check(iid in returned)
        allow(session.uid, "discover", returned[iid].owner, iid)
        sessions.active(request, session)
        return RedirectResponse("/#installed-"+str(iid), 303)

    @app.get("/api/session")
    async def info(request: Request):
        details = {"local": local, "user": None, "ingestion": bool(ingestion)}
        if cfg.open_signup:
            details["open_signup"] = True
        if launch:
            details.update(login=launch.login, discovery=False, registration=False,
                           ingestion=False, history_control=True)
            try:
                enabled()
            except Problem:
                details["login"] = "off"
                return details
        if widgets and not launch:
            details["public_origin"] = widgets.origin
        if sessions.get(request, optional=True):
            session = await authenticate(request)
            details.update(user={"id": str(session.uid), "login": session.login}, csrf=session.csrf)
            if launch:
                if invited:
                    details.update(manage_invites=launch.operators == (session.uid,), persistent=launch.persistent)
                selected = launch.selected(session.uid)
                details.update(discovery=selected and launch.discover,
                               registration=selected and launch.register,
                               ingestion=selected and launch.history)
                if selected and launch.discover and launch.publish and widgets:
                    details["public_origin"] = widgets.origin
            if not local and (not launch or details["discovery"]):
                details["install"] = WEB+"/apps/"+cfg.slug+"/installations/new"
        return details

    @app.post("/api/logout")
    async def logout(request: Request):
        s = sessions.get(request)
        sessions.end(request)
        with registry.write(path) as db:
            registry.record(db, clock(), s.uid, "logout")
        response = JSONResponse({"ok": True})
        sessions.set(response, sessions.cookie, "", 0)
        sessions.set(response, sessions.flow_cookie, "", 0)
        return response

    if cfg.open_signup and ingestion:
        @app.post("/api/withdraw")
        async def withdraw(request: Request, cmd: Confirmation):
            s = sessions.get(request)
            check(not invited or launch.operators != (s.uid,), 403)
            check(cmd.confirm, 422)
            registry.withdraw(path, clock(), s.uid)
            sessions.end(request)
            response = JSONResponse({"ok": True})
            sessions.set(response, sessions.cookie, "", 0)
            return response

    async def scope(session, iid):
        allow(session.uid, "discover", iid=iid)
        installs = await gh.installations(session.token)
        check(iid in installs)
        allow(session.uid, "discover", installs[iid].owner, iid)
        rows = await gh.repositories(session.token, installs[iid])
        if launch:
            check(all(launch.selected(session.uid, installs[iid].owner, iid, rid) for rid in rows))
        return rows

    @app.get("/api/github/installations")
    async def installations(request: Request):
        s = await authenticate(request)
        allow(s.uid, "discover")
        items = await gh.installations(s.token)
        sessions.active(request, s)
        allow(s.uid, "discover")
        return [{"id": str(row.id), "owner": row.login, "type": row.kind} for row in items.values()
                if not launch or launch.selected(s.uid, row.owner, row.id)]

    @app.get("/api/github/installations/{iid}/repositories")
    async def candidates(iid: str, request: Request, page: int = 1):
        s = await authenticate(request)
        check(1 <= page <= 500, 422)
        rows = await scope(s, numeric(iid))
        items = rows.values()
        if cfg.open_signup:
            # Bound detail calls per page. Never expose names based on a list hint.
            items = []
            for rid in sorted(rows)[(page-1)*20:page*20]:
                try:
                    detail = await gh.verify(s.token, rows[rid])
                except Problem as err:
                    if err.status != 403:
                        raise
                    continue
                if detail.admin is True:
                    items.append(detail)
        sessions.active(request, s)
        allow(s.uid, "discover", iid=numeric(iid))
        result = [{"id": str(row.id), "name": registry.name(row), "visibility": row.visibility,
                   "admin_hint": row.admin} for row in items]
        if cfg.open_signup:
            return {"items": result, "more": len(rows) > page*20}
        return result

    @app.post("/api/repositories")
    async def connect(cmd: Register, request: Request):
        request.state.action = "register"
        s = await authenticate(request)
        if cfg.open_signup:
            check(cmd.consent, 422, "선택한 저장소의 연결과 수집에 동의해 주세요.")
        iid, rid = numeric(cmd.installation_id), numeric(cmd.repository_id)
        allow(s.uid, "register", iid=iid, rid=rid)
        if cmd.history:
            allow(s.uid, "history", iid=iid, rid=rid)
        if not cfg.open_signup:
            request.state.repo = rid
        rows = await scope(s, iid)
        check(rid in rows)
        proof = await gh.verify(s.token, rows[rid])
        check(proof.admin is True)
        sessions.active(request, s)
        return registry.register(path, clock(), s.uid, proof, Defaults().model_dump_json(),
                                 consent=cfg.open_signup and cmd.consent, history=cmd.history, app=cfg)

    async def proved(request, s, row, installations, cache):
        iid, rid = row["installation"], row["repo"]
        if launch:
            allow(s.uid, "discover", row["owner"], iid, rid)
        if iid in installations and iid not in cache:
            cache[iid] = await gh.repositories(s.token, installations[iid])
        candidate = cache.get(iid, {}).get(rid)
        try:
            proof = await gh.verify(s.token, candidate) if candidate else None
        except Problem as exc:
            # An inaccessible repository must not block unrelated repositories.
            # A transient API failure, on the other hand, is not a revocation.
            if exc.status != 403:
                raise
            proof = None
        sessions.active(request, s)
        if launch:
            enabled()
        if proof and proof.admin and registry.same_source(row, proof):
            return proof
        registry.revoke_membership(path, clock(), s.uid, row)
        return None

    def describe(s, row, proof):
        with registry.connection(path) as db:
            db.execute("BEGIN")
            result = registry.describe(db, clock(), s.uid, row, proof)
            if result["role"] == "admin":
                if widgets:
                    result.update(widgets.counts(db, proof.id))
                if launch:
                    result["collecting"] = bool(db.execute(
                        "SELECT 1 FROM h6_collectible WHERE repo=?", (proof.id,)).fetchone())
                if ingestion and (not launch or result["collecting"]):
                    result["collection"] = ingestion.status(db,proof.id,int(clock()))
                result["defaults"] = Defaults.model_validate_json(
                    db.execute("SELECT defaults FROM repositories WHERE repo=?", (proof.id,)).fetchone()[0])
            return result

    @app.get("/api/repositories")
    async def catalog(request: Request):
        s = await authenticate(request)
        rows = registry.registered(path, s.uid, clock())
        if launch:
            if not launch.discover:
                rows = []
            rows = [r for r in rows if launch.selected(s.uid, r["owner"], r["installation"], r["repo"])]
        installs = await gh.installations(s.token) if rows else {}
        cache, result = {}, []
        for row in rows:
            proof = await proved(request, s, row, installs, cache)
            if proof:
                result.append((row, proof))
        sessions.active(request, s)
        return {"items": [describe(s, row, proof) for row, proof in result],
                "unavailable": len(rows)-len(result)}

    async def guard(request, rid, *, admin=False):
        s = await authenticate(request)
        request.state.repo = repo_id = numeric(rid)
        row = registry.registered(path, s.uid, clock(), repo_id)
        allow(s.uid, "discover", row["owner"], row["installation"], repo_id)
        if admin:
            check(row["role"] == "admin")
        proof = await proved(request, s, row, await gh.installations(s.token), {})
        check(proof)
        return s, row, proof

    @app.get("/api/repositories/{rid}")
    async def detail(rid: str, request: Request):
        s, row, proof = await guard(request, rid, admin=True)
        result = describe(s, row, proof)
        check(result["role"] == "admin")
        return result

    @app.get("/api/repositories/{rid}/audit")
    async def audit(rid: str, request: Request):
        s, row, proof = await guard(request, rid, admin=True)
        with registry.connection(path) as db:
            db.execute("BEGIN")
            current = registry.member(db, s.uid, row["repo"], clock())
            check(current["role"] == "admin" and registry.same_source(current, proof))
            # Preserve historical audit entries for recovery, but never expose
            # an earlier registration's managers to the next registrant.
            rows = db.execute("""SELECT occurred,actor,action,subject,version,result FROM audit
                                 WHERE repo=? AND id >= (
                                    SELECT max(id) FROM audit
                                    WHERE repo=? AND action='register' AND result=200
                                 ) ORDER BY id DESC LIMIT 50""", (proof.id, proof.id))
            return [dict(r, actor=str(r["actor"]) if r["actor"] else None,
                         subject=str(r["subject"]) if r["subject"] else None)
                    for r in rows]

    async def modify(request, rid, action, cmd):
        request.state.action = action
        s, row, proof = await guard(request, rid, admin=action not in ("accept", "restore"))
        subject = numeric(cmd.user_id) if isinstance(cmd, Member) else None
        check(not invited or action not in ("invite","accept","remove"))
        if launch and action in ("invite", "accept", "restore"):
            allow(subject or s.uid, "register", row["owner"], row["installation"], row["repo"])
        if action == "history":
            check(cmd.consent, 422)
            allow(s.uid, "history", row["owner"], row["installation"], row["repo"])
        if action == "invite" and not cfg.open_signup:
            check(subject in cfg.allowed, 422, "시범 계정 목록을 확인하세요.")
        defaults = None
        if action == "defaults":
            check(cmd.defaults.model_fields_set, 422, "변경할 기본값을 선택하세요.")
            defaults = cmd.defaults.model_dump_json(exclude_unset=True)
        return registry.mutate(path, clock(), s.uid, row, proof, cmd.version, action, subject, defaults, cfg)

    if launch:
        @app.post("/api/repositories/{rid}/history")
        async def history(rid: str, cmd: History, request: Request):
            return await modify(request, rid, "history", cmd)

    @app.patch("/api/repositories/{rid}/defaults")
    async def defaults(rid: str, cmd: Update, request: Request):
        return await modify(request, rid, "defaults", cmd)

    @app.post("/api/repositories/{rid}/members/{action}")
    async def membership(rid: str, action: Literal["invite", "remove"], cmd: Member, request: Request):
        return await modify(request, rid, action, cmd)

    if widgets:
        widgets.bind(app,path,clock,guard,sessions,authenticate, cfg)

    @app.post("/api/repositories/{rid}/{action}")
    async def update(rid: str, action: Literal["accept", "restore", "disconnect"],
                     cmd: Version, request: Request):
        return await modify(request, rid, action, cmd)

    @app.get("/")
    @app.get("/start")
    async def dashboard():
        return FileResponse(STATIC/"index.html")

    @app.get("/assets/{file}")
    async def asset(file: str):
        check(file in ("app.js", "style.css", "tiles.svg"), 404, "파일을 찾을 수 없습니다.")
        return FileResponse(STATIC/file)

    if local and ingestion:
        ingestion.bind_demo(app,guard)
    return app
