"""H1 loopback simulator. No credentials, GitHub client, webhook or remote writes."""
from pathlib import Path
import re
import secrets
import time
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import Field

from .store import (USERS, Draft, Strict, Style, activity, permission,
                    setup, summary, transaction)

HERE = Path(__file__).parent
ROOT = HERE.parent
ORIGIN = "http://127.0.0.1:8772"
COOKIE = "repotiles_h1"
FILES = {
    **{f"/app/{name}": HERE / "web" / name for name in
       ["app.css", "app.js", "icons.js", "studio.js", "frame.css", "frame.js", "notion.js"]},
    "/embed/assets/tiles.svg": ROOT / "web/tiles.svg",
    "/embed/assets/echarts.js": ROOT / "node_modules/echarts/dist/echarts.min.js",
    "/embed/assets/model.js": ROOT / "web/model.js",
    "/embed/assets/charts.js": ROOT / "web/charts.js",
    "/embed/assets/embed.css": ROOT / "widget/embed.css",
    "/embed/assets/embed.js": HERE / "web/frame.js",
}


class Login(Strict):
    account: Literal["hana", "jun"]


class Connect(Strict):
    ids: list[int] = Field(min_length=1, max_length=20)


class Change(Strict):
    version: int = Field(ge=1)
    draft: Draft | None = None


def require(condition, status=404, message="대상을 찾을 수 없습니다."):
    if not condition:
        raise HTTPException(status, message)


def issue_link(db, wid):
    db.execute("UPDATE links SET retired=1 WHERE widget=?", (wid,))
    db.execute("INSERT INTO links(key,widget) VALUES(?,?)", (secrets.token_hex(16), wid))


def create_app(path=None):
    path = path or ROOT / ".local/h1/preview.sqlite3"
    setup(path)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)

    @app.middleware("http")
    async def boundary(request: Request, call_next):
        url, headers = request.url.path, request.headers
        if headers.getlist("host") != ["127.0.0.1:8772"]:
            return Response(status_code=400)
        if request.scope["query_string"] or request.scope["raw_path"] != url.encode():
            return Response(status_code=404)
        if request.method not in ("GET", "HEAD"):
            if (headers.get("origin") != ORIGIN or headers.get("x-repotiles-h1") != "local"
                    or headers.get("content-type") != "application/json"):
                return Response(status_code=403)
        result = await call_next(request)
        frame = "'self'" if url.startswith("/embed/") or url in ("/preview", "/sample") else "'none'"
        result.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self' 'unsafe-inline'; object-src 'none'; "
            f"frame-ancestors {frame}; base-uri 'none'; form-action 'self'")
        result.headers["Referrer-Policy"] = "no-referrer"
        result.headers["Cache-Control"] = "no-store"
        result.headers["X-Content-Type-Options"] = "nosniff"
        return result

    @app.exception_handler(RequestValidationError)
    async def bad_input(request, error):
        return JSONResponse({"detail": "이름과 공개 기간 등 입력값을 확인해 주세요."}, status_code=422)

    def current(db, req):
        row = db.execute("SELECT account FROM sessions WHERE token=? AND expires>?",
                         (req.cookies.get(COOKIE), time.time())).fetchone()
        return row[0] if row else None

    def signed(req: Request):
        with transaction(path) as db:
            account = current(db, req)
            require(account, 401, "가상 계정을 다시 선택해 주세요.")
            yield db, account

    def owned(db, account, repo):
        require(permission(db, account, repo) == "admin" and db.execute(
            "SELECT 1 FROM repos WHERE id=? AND account=?", (repo, account)).fetchone())

    @app.get("/api/state")
    def state(request: Request):
        with transaction(path) as db:
            account = current(db, request)
            return dict(users=USERS, account=account, **(summary(db, account) if account else {}))

    @app.post("/api/mock/login")
    def login(cmd: Login, request: Request, response: Response):
        token = secrets.token_urlsafe(32)
        with transaction(path) as db:
            db.execute("DELETE FROM sessions WHERE expires<=? OR token=?",
                       (time.time(), request.cookies.get(COOKIE)))
            db.execute("INSERT INTO sessions VALUES(?,?,?)", (token, cmd.account, int(time.time())+28800))
        response.set_cookie(COOKIE, token, max_age=28800, httponly=True, samesite="strict", path="/api")
        return {"account": cmd.account}

    @app.post("/api/logout")
    def logout(request: Request, response: Response):
        with transaction(path) as db:
            db.execute("DELETE FROM sessions WHERE token=?", (request.cookies.get(COOKIE),))
        response.delete_cookie(COOKIE, path="/api")
        return {"ok": True}

    @app.post("/api/mock/approve/{repo}")
    def approve(repo: int, session=Depends(signed)):
        db, account = session
        require(permission(db, account, repo) == "pending")
        db.execute("INSERT INTO approvals VALUES(?,?)", (account, repo))
        return {"ok": True}

    @app.post("/api/repositories")
    def connect(cmd: Connect, session=Depends(signed)):
        db, account = session
        if any(permission(db, account, rid) != "admin" for rid in cmd.ids):
            raise HTTPException(403, "관리 권한이 있는 저장소만 연결할 수 있습니다.")
        ids = list(dict.fromkeys(cmd.ids))
        for rid in ids:
            db.execute("INSERT OR IGNORE INTO repos VALUES(?,?,?)",
                       (rid, account, Style().model_dump_json()))
            owned(db, account, rid)
        return {"ids": ids}

    @app.get("/api/repositories/{repo}/sample")
    def repo_sample(repo: int, session=Depends(signed)):
        owned(*session, repo)
        return activity(repo)

    @app.post("/api/repositories/{repo}/defaults")
    def defaults(repo: int, style: Style, session=Depends(signed)):
        owned(*session, repo)
        session[0].execute("UPDATE repos SET defaults=? WHERE id=?", (style.model_dump_json(), repo))
        return {"ok": True}

    @app.post("/api/repositories/{repo}/widgets")
    def new_widget(repo: int, draft: Draft, session=Depends(signed)):
        owned(*session, repo)
        wid = session[0].execute("INSERT INTO widgets(repo,draft) VALUES(?,?)",
                                 (repo, draft.model_dump_json())).lastrowid
        return {"id": wid}

    @app.post("/api/widgets/{wid}/{action}")
    def change(wid: int, action: str, cmd: Change, session=Depends(signed)):
        db, account = session
        require(0 < wid < 2**63)
        w = db.execute("SELECT * FROM widgets WHERE id=?", (wid,)).fetchone()
        require(w)
        owned(db, account, w["repo"])
        require(w["version"] == cmd.version, 409, "다른 탭에서 변경했습니다. 새로고침 후 다시 시도하세요.")
        require((action in ("save", "publish")) == (cmd.draft is not None), 422)
        if action == "duplicate":
            copy = Draft.model_validate_json(w["draft"])
            copy.name = copy.name[:43] + " 복사본"
            new_id = db.execute("INSERT INTO widgets(repo,draft) VALUES(?,?)",
                                (w["repo"], copy.model_dump_json())).lastrowid
            return {"id": new_id}
        if action in ("save", "publish"):
            raw = cmd.draft.model_dump_json()
            db.execute("UPDATE widgets SET draft=? WHERE id=?", (raw, wid))
            if action == "publish":
                if not w["published"]:
                    issue_link(db, wid)
                db.execute("UPDATE widgets SET published=? WHERE id=?", (raw, wid))
        elif action in ("pause", "resume", "rotate", "archive") and w["published"]:
            if action == "rotate":
                issue_link(db, wid)
            elif action == "archive":
                db.execute("UPDATE links SET retired=1 WHERE widget=?", (wid,))
                db.execute("UPDATE widgets SET published=NULL,paused=0 WHERE id=?", (wid,))
            else:
                db.execute("UPDATE widgets SET paused=? WHERE id=?", (int(action == "pause"), wid))
        else:
            raise HTTPException(404, "해당 작업을 할 수 없습니다.")
        db.execute("UPDATE widgets SET version=version+1 WHERE id=?", (wid,))
        return {"id": wid}

    @app.api_route("/embed/w/{key}", methods=["GET", "HEAD"])
    @app.api_route("/embed/w/{key}/activity.json", methods=["GET", "HEAD"])
    def published(key: str, request: Request):
        require(re.fullmatch("[0-9a-f]{32}", key))
        with transaction(path) as db:
            row = db.execute("""SELECT repo,published FROM widgets w JOIN links l ON w.id=l.widget
                                WHERE l.key=? AND NOT l.retired AND NOT w.paused AND w.published IS NOT NULL""",
                             (key,)).fetchone()
            if not row:
                if request.url.path.endswith(".json"):
                    raise HTTPException(404, "사용할 수 없는 주소입니다.")
                return FileResponse(HERE / "web/unavailable.html", status_code=404)
            if request.url.path.endswith(".json"):
                cfg = Draft.model_validate_json(row["published"])
                values = activity(row["repo"])
                return dict(title=cfg.title, style=cfg.style, today=values["today"],
                            counts=values["counts"][:cfg.style.limit])
        return FileResponse(ROOT / "widget/index.html")

    @app.get("/sample/activity.json")
    def sample():
        return dict(title="", style=Style(theme="light"), **activity(101))

    @app.api_route("/{route:path}", methods=["GET", "HEAD"])
    def page(route: str):
        if route in ("", "start", "studio"):
            return FileResponse(HERE / "web/index.html")
        if route in ("preview", "sample"):
            return FileResponse(ROOT / "widget/index.html")
        if route == "embed/start":
            return FileResponse(HERE / "web/start.html")
        if route == "notion":
            return FileResponse(HERE / "web/notion.html")
        require("/"+route in FILES)
        return FileResponse(FILES["/"+route])

    return app
