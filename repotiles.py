"""Loopback-only UI prototype. All activity and roles are simulated."""
from contextlib import asynccontextmanager
from threading import Lock
from pathlib import Path
from functools import lru_cache
import re
import hmac
import secrets
import sqlite3
from typing import Literal
from zoneinfo import available_timezones

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.concurrency import run_in_threadpool

from tiles import access, hooks, operations, queue, recovery, review, rollup, store, worker
from tiles.activity import activity as series_for, reports, windows
from tiles.collector import Busy, Revoked, collect
from tiles.mock import CATALOG, PRIMARY
from tiles.source import SourceError

ROOT = Path(__file__).resolve().parent
STATE = ROOT / ".local" / "widgets.json"  # Read once on first migration
_boot_guard = Lock()
_ready_path = None
ASSETS = ROOT / "web"


@asynccontextmanager
async def lifespan(app):
    with operations.running(db_path()) as runtime:
        app.state.runtime = runtime
        try:
            yield
        finally:
            app.state.runtime = None


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    title: str = Field(default="팀 개발 활동", min_length=1, max_length=48)
    theme: Literal["dark", "light", "auto"] = "dark"
    color: Literal["purple", "blue", "mint", "orange"] = "purple"
    background: Literal["solid", "clear"] = "solid"
    days: Literal[7, 14, 30] = 7
    heatDays: Literal[91, 182, 365] = 182
    graph: bool = True
    heatmap: bool = True
    people: bool = True
    merges: bool = True
    bots: bool = False
    audience: Literal["team", "public"] = "team"

    @model_validator(mode="after")
    def check_scope(self):
        if not self.graph and not self.heatmap:
            raise ValueError("최소 한 가지 차트가 필요합니다.")
        if self.audience == "public" and (self.people or self.merges or self.bots):
            raise ValueError("공개 위젯에는 팀 합계만 허용됩니다.")
        return self


def widget(config, key=None, status="draft", project=PRIMARY):
    return dict(id=secrets.token_hex(8), key=key or secrets.token_urlsafe(12),
                project=project, status=status, version=1, config=config.model_dump())


def defaults():
    return [widget(Settings(), "studio-team", "active"),
            widget(Settings(title="개발 활동 캘린더", graph=False, audience="public",
                            people=False, merges=False), "studio-calendar", "active")]


def db_path():
    global _ready_path
    path = STATE.with_name("repotiles.sqlite3")
    with _boot_guard:
        if (path.parent/"HOLD").exists() or (path.parent/"manifest.json").exists():
            raise sqlite3.OperationalError("격리된 복원본입니다.")
        if path == _ready_path:
            if not path.is_file():
                raise sqlite3.OperationalError("사용 중인 DB를 찾지 못했습니다.")
            return path
        # Never bootstrap legacy widget links again after loss of a provisioned instance.
        if path.with_name("mock-accounts.txt").exists():
            if not path.is_file():
                raise sqlite3.OperationalError("기존 DB를 찾지 못했습니다. 격리 복원이 필요합니다.")
            with recovery.readonly(path) as prior:
                if prior.execute("PRAGMA user_version").fetchone()[0] < 4:
                    raise sqlite3.OperationalError("접근 기록이 없는 DB로 자동 복귀할 수 없습니다.")
        store.migrate(path)
        with store.database(path) as db:
            ready = db.execute("SELECT 1 FROM projects WHERE repo=? AND active_run IS NOT NULL",
                               (PRIMARY,)).fetchone()
        if not ready:
            collect(path, PRIMARY)
        store.seed_widgets(path, STATE, PRIMARY, defaults, Settings.model_validate)
        access.bootstrap(path)
        _ready_path = path
        return path


def resolve(db, request, key, part="both"):
    for item in store.widgets(db):
        if item["key"] != key or item["status"] != "active":
            continue
        request.state.repo = item["project"]
        config = Settings.model_validate(item["config"]).model_dump()
        item["config"] = config
        if part != "both" and not config.get(part):
            break
        if config["audience"] == "team":
            access.require(db, request, item["project"], admin=False)
        return item
    raise HTTPException(404, "이 위젯을 열 수 없습니다.")


def denied(request, status):
    if not request.url.path.startswith(("/api/", "/hooks/")):
        if status in (401,403):
            return FileResponse(ASSETS / ("required.html" if status == 401 else "forbidden.html"),
                                status_code=status)
        if status == 404:
            return FileResponse(ASSETS / "unavailable.html", status_code=404)


def record_response(path, request, status):
    if getattr(request.state, "recorded", False):
        return
    if request.method in ("GET", "HEAD") and status not in (401,403,404):
        return
    if request.url.path == "/hooks/github" and status < 400:
        return  # Authenticated deliveries already have a durable record.
    with store.database(path) as db:
        access.audit(db, request, request.state.action, status, getattr(request.state,"target",None))


@app.middleware("http")
async def local_only(request: Request, call_next):
    url = request.url.path
    static = request.method in ("GET","HEAD") and (
        url in ("/echarts.js","/health/live","/health/ready") or
        (url.startswith("/assets/") and url != "/assets/frames.html"))
    if static:
        response = await call_next(request)
    else:
        try:
            path = await run_in_threadpool(db_path)
            try:
                await run_in_threadpool(access.guard, path, request)
                response = await call_next(request)
            except HTTPException as error:
                response = JSONResponse({"detail":error.detail}, status_code=error.status_code,
                                        headers=error.headers)
            await run_in_threadpool(record_response, path, request, response.status_code)
            response = denied(request, response.status_code) or response
        except sqlite3.Error:
            response = await storage_failure(request, None)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    frames = "'self'" if url.startswith("/embed/") else "'none'"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        f"img-src 'self' data:; frame-ancestors {frames}; base-uri 'none'; object-src 'none'; form-action 'self'"
    )
    return response


@app.exception_handler(RequestValidationError)
async def invalid_input(request, exc):
    return JSONResponse({"detail":"입력값과 허용된 항목을 확인하세요."}, status_code=422)


@app.get("/health/live")
async def live():
    return {"status":"live"}


@app.get("/health/ready")
def readiness():
    runtime = getattr(app.state,"runtime",None)
    if runtime and runtime.ready():
        return {"status":"ready"}
    return JSONResponse({"status":"unavailable"}, status_code=503)


def operator(request):
    path = db_path()
    with store.database(path) as db, store.transaction(db):
        user = access.require(db, request)
    runtime = getattr(app.state,"runtime",None)
    if not runtime or runtime.path != path:
        raise HTTPException(503, "로컬 실행 상태를 확인할 수 없습니다.")
    return runtime, user.admins == CATALOG.keys()


@app.get("/api/v1/admin/operations")
def operation_status(request: Request):
    runtime, full = operator(request)
    return runtime.status(full)


@app.post("/api/v1/admin/operations/backup")
def manual_backup(request: Request):
    request.state.action = "backup.manual"
    runtime, full = operator(request)
    if not full:
        raise HTTPException(403,"모든 프로젝트의 관리 권한이 필요합니다.")
    try:
        saved = runtime.backup("manual")
    except (recovery.UnsafeRecovery,OSError,ValueError,sqlite3.Error):
        raise HTTPException(503,"백업 저장 또는 검증에 실패했습니다.") from None
    return {"created":saved}


class SignIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    username: str = Field(min_length=1, max_length=48)
    code: str = Field(min_length=1, max_length=128)


@app.get("/api/v1/session")
def session(request: Request):
    return access.describe(request.state.user, access.session_cookie(request))


@app.post("/api/v1/session/login")
def login(request: Request, command: SignIn):
    request.state.action = "session.login"
    with store.database(db_path()) as db, store.transaction(db, write=True):
        token = access.sign_in(db, request, command.username, command.code)
        user = access.identity(db, token, access.timestamp())
    response = JSONResponse(access.describe(user, token))
    response.set_cookie(access.COOKIE, token, max_age=access.SESSION_SECONDS, secure=True,
                        httponly=True, samesite="strict", path="/")
    request.state.recorded = True
    return response


@app.post("/api/v1/session/logout")
def logout(request: Request):
    with store.database(db_path()) as db, store.transaction(db, write=True):
        access.sign_out(db, request)
    request.state.recorded = True
    response = JSONResponse({"user":None})
    response.delete_cookie(access.COOKIE, secure=True, httponly=True, samesite="strict", path="/")
    return response


class Membership(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    username: str = Field(min_length=1, max_length=48)
    role: Literal["admin","viewer","none"]
    version: int = Field(ge=0)


@app.get("/api/v1/admin/projects/{repo}/access")
def access_panel(request: Request, repo: int, before: int = Query(2**63-1, gt=0, lt=2**63)):
    with store.database(db_path()) as db, store.transaction(db):
        user = access.require(db, request, repo)
        return dict(members=access.members(db, repo), events=access.events(db, user, repo, before))


@app.post("/api/v1/admin/projects/{repo}/access")
def set_access(request: Request, repo: int, command: Membership):
    request.state.action = "membership.change"
    with store.database(db_path()) as db, store.transaction(db, write=True):
        access.update_role(db, request, repo, command.username, command.role, command.version)
        members = access.members(db, repo)
    request.state.recorded = True
    return {"members":members}


@app.exception_handler(hooks.Rejected)
async def rejected(request, exc):
    return JSONResponse({"detail": str(exc)}, status_code=exc.status)


@app.exception_handler(sqlite3.Error)
async def storage_failure(request, exc):
    return JSONResponse({"detail": "저장하지 못했습니다. 잠시 후 다시 시도하세요."}, status_code=503)


@app.post("/hooks/github", status_code=202)
async def webhook(request: Request):
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > hooks.MAX_BYTES:
            raise HTTPException(413, "모의 이벤트 크기를 초과했습니다.")
        raw.extend(chunk)
    fields = ("x-hub-signature-256", "x-github-delivery", "x-github-event")
    if any(len(request.headers.getlist(field)) > 1 for field in fields):
        raise HTTPException(400, "중복 헤더는 허용하지 않습니다.")
    result = await run_in_threadpool(hooks.receive, db_path(), bytes(raw),
                                     *(request.headers.get(field, "") for field in fields))
    worker.wake.set()
    return result


def first_widget(db, request):
    user = access.identity(db, access.session_cookie(request), access.timestamp())
    visible = [w for w in store.widgets(db) if w["status"] == "active"]
    if user:
        for w in visible:
            if w["config"]["audience"] == "team" and w["project"] in user.readers:
                return w["key"]
    return next((w["key"] for w in visible if w["config"]["audience"] == "public"), None)


@app.get("/api/v1/home")
def home(request: Request):
    with store.database(db_path()) as db, store.transaction(db):
        return {"key":first_widget(db, request)}


@app.get("/api/v1/admin/projects")
def projects(request: Request):
    with store.database(db_path()) as db, store.transaction(db):
        user = access.require(db, request)
        items = [p for p in reports(db) if p["repo"] in user.admins]
        for item in items:
            if item.get("activeRun"):
                item["queue"] = queue.overview(db, item["repo"], queue.timestamp())
                latest = rollup.latest(db, item["repo"])
                if latest:
                    item["unclassified"],item["unmapped"] = db.execute("""
                        SELECT count(*) FILTER(WHERE verdict='pending'), count(*) FILTER(WHERE author_id=0)
                        FROM classifications WHERE repo=? AND version=?
                    """, (item["repo"],latest["version"])).fetchone()
        return items


class ImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["run", "pause", "reconcile"] | None = None


@app.post("/api/v1/admin/projects/{repo}/sync")
def sync(request: Request, repo: int, command: ImportRequest):
    request.state.action = "collection."+ (command.mode or "sync")
    if repo not in CATALOG:
        raise HTTPException(404, "등록된 모의 프로젝트만 지원합니다.")
    path = db_path()
    with store.database(path) as db, store.transaction(db, write=True):
        access.require(db, request, repo)
        p = db.execute("SELECT * FROM projects WHERE repo=?", (repo,)).fetchone()
        if p and not p["enabled"]:
            raise HTTPException(403, "수집 권한이 철회되었습니다.")
        ready = p and p["active_run"]
        pending = db.execute("SELECT 1 FROM runs WHERE repo=? AND status<>'complete'", (repo,)).fetchone()
        if command.mode == "reconcile" or (command.mode is None and ready and not pending):
            if not ready:
                raise HTTPException(409, "먼저 초기 수집을 완료하세요.")
            job = queue.enqueue(db, repo, "manual", queue.timestamp())
            access.audit(db, request, "collection.reconcile", 202, str(job))
            request.state.recorded = True
        else:
            if p and p["limited_until"] > queue.timestamp():
                raise HTTPException(429, "호출 제한이 풀린 뒤 전체 수집을 시작하세요.")
            job = None
    if job is not None:
        worker.wake.set()
        return JSONResponse({"job": job}, status_code=202)
    try:
        steps = (3 if repo == PRIMARY else 2) if command.mode == "pause" else None
        run = collect(path, repo, max_pages=steps)
        request.state.target = str(run["id"])
    except Busy:
        raise HTTPException(409, "이 프로젝트는 이미 수집 중입니다.") from None
    except Revoked:
        raise HTTPException(403, "수집 권한이 철회되었습니다.") from None
    except SourceError as error:
        raise HTTPException(502, str(error)) from None
    worker.wake.set()
    return projects(request)


class Scenario(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scenario: Literal["push", "duplicate", "reverse", "missed", "bulk", "create", "force",
                      "delete", "tag", "invalid", "rate", "outage", "examples"]


@app.post("/api/v1/admin/projects/{repo}/simulate", status_code=202)
def simulate(request: Request, repo: int, command: Scenario):
    request.state.action = "simulate."+command.scenario
    with store.database(db_path()) as db:
        access.require(db, request, repo)
    try:
        results = hooks.simulate(db_path(), repo, command.scenario)
    except LookupError as error:
        raise HTTPException(404, str(error)) from None
    except ValueError as error:
        raise HTTPException(409, str(error)) from None
    worker.wake.set()
    return {"deliveries": results}


@app.post("/api/v1/admin/jobs/{job_id}/retry", status_code=202)
def retry(request: Request, job_id: int):
    request.state.action = "job.retry"
    with store.database(db_path()) as db, store.transaction(db, write=True):
        job = db.execute("SELECT repo FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not job:
            raise HTTPException(404, "찾을 수 없는 작업입니다.")
        access.require(db, request, job["repo"])
        try:
            queue.retry(db, job_id, queue.timestamp())
        except (ValueError, LookupError) as error:
            raise HTTPException(409, str(error)) from None
        access.audit(db, request, "job.retry", 202, str(job_id))
        request.state.recorded = True
    worker.wake.set()
    return {"job": job_id}


class RuleInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class Author(RuleInput):
    id: int = Field(gt=0, lt=2**63)
    alias: str = Field(min_length=1, max_length=32)
    bot: Literal["auto", "human", "bot"]


class Attribution(RuleInput):
    sha: str = Field(pattern="^[0-9a-f]{40}$")
    author: int = Field(ge=0, lt=2**63)


class Rules(RuleInput):
    timezone: str = Field(min_length=1, max_length=100)
    exclusions: list[str] = Field(max_length=32)
    authors: list[Author]
    assignments: list[Attribution]


class Rebuild(RuleInput):
    base: int = Field(gt=0, lt=2**63)
    restore: int | None = Field(default=None, gt=0, lt=2**63)
    config: Rules | None = None

    @model_validator(mode="after")
    def one_source(self):
        if (self.restore is None) == (self.config is None):
            raise ValueError("집계 설정 또는 복원 버전 하나를 지정하세요.")
        return self


@app.get("/api/v1/admin/timezones")
def timezones():
    return sorted(available_timezones())


@app.get("/api/v1/admin/projects/{repo}/rules")
def rules(request: Request, repo: int, version: int | None = Query(None, gt=0, lt=2**63)):
    with store.database(db_path()) as db, store.transaction(db):
        access.require(db, request, repo)
        try:
            return review.summary(db, repo, version)
        except LookupError as error:
            raise HTTPException(404, str(error)) from None


@app.get("/api/v1/admin/projects/{repo}/classifications")
def classifications(request: Request, repo: int, version: int = Query(gt=0, lt=2**63), category: str = "all",
                    search: str = Query("", pattern="^[a-fA-F0-9]{0,40}$"),
                    page: int = Query(1, gt=0, le=10000000)):
    with store.database(db_path()) as db, store.transaction(db):
        access.require(db, request, repo)
        try:
            return review.decisions(db, repo, version, category, search, page)
        except LookupError as error:
            raise HTTPException(404, str(error)) from None
        except ValueError:
            raise HTTPException(400, "판정 필터가 올바르지 않습니다.") from None


@app.post("/api/v1/admin/projects/{repo}/rules")
def rebuild(request: Request, repo: int, command: Rebuild):
    request.state.action = "rules.restore" if command.restore else "rules.save"
    with store.database(db_path()) as db:
        access.require(db, request, repo)
    try:
        version = rollup.rebuild(db_path(), repo, command.base, restore=command.restore,
                                 config=command.config.model_dump() if command.config else None)
        request.state.target = str(version)
        return rules(request, repo, version)
    except Busy:
        raise HTTPException(409, "다른 수집이나 집계가 진행 중입니다.") from None
    except rollup.Conflict:
        raise HTTPException(412, "집계 버전이 바뀌었습니다. 새로고침 후 다시 확인하세요.") from None
    except LookupError as error:
        raise HTTPException(404, str(error)) from None
    except ValueError as error:
        raise HTTPException(422, str(error)) from None


@app.get("/api/v1/admin/widgets")
def dashboard(request: Request):
    with store.database(db_path()) as db, store.transaction(db):
        user = access.require(db, request)
        available = db.execute("SELECT repo FROM projects WHERE enabled=1 AND active_run IS NOT NULL")
        previews = {}
        for repo, in available:
            if repo not in user.admins:
                continue
            try:
                previews[repo] = series_for(db, repo, dict(people=True, merges=True, bots=True))
            except rollup.Incomplete:
                previews[repo] = {"sync":"blocked"}
        return dict(items=[w for w in store.widgets(db) if w["project"] in user.admins], projects=previews)


def presentation(db, data, config, key):
    if config["audience"] == "public":
        # Construct a fresh response with the same shape for every viewer, including admins.
        design = {field:config[field] for field in (
            "title","theme","color","background","days","heatDays","graph","heatmap","audience")}
        return dict(config=design, today=data["today"], timezone=data["timezone"],
                    snapshot=data["snapshot"], sync=data["sync"],
                    series=[{"key":"all","counts":data["series"][0]["counts"]}])
    secret = db.execute("SELECT secret FROM filter_namespace WHERE id=1").fetchone()[0]
    scope = hmac.digest(secret, key.encode(), "sha256")
    for row in data["series"]:
        if row["key"] not in ("all", "bot"):
            row["key"] = hmac.digest(scope, row["key"].encode(), "sha256").hex()[:20]
    return dict(config=config, **data)


@app.get("/api/v1/widgets/{key}/activity")
def activity(key: str, request: Request):
    with store.database(db_path()) as db, store.transaction(db):
        item = resolve(db, request, key)
        config = item["config"]
        try:
            data = presentation(db, series_for(db, item["project"], config), config, key)
            query = request.query_params
            if len(query.multi_items()) != len(query):
                raise ValueError
            if query:
                return windows(data, config, query)
            return dict(version=item["version"], **data)
        except rollup.Incomplete:
            raise HTTPException(503, "집계 확인 중입니다. 완료 후 다시 조회하세요.",
                                headers={"X-RepoTiles-State":"blocked"}) from None
        except PermissionError:
            raise HTTPException(403, "허용되지 않은 필터입니다.") from None
        except ValueError:
            raise HTTPException(400, "지원하지 않는 조회 옵션입니다.") from None


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["create", "save", "publish", "duplicate", "rotate", "pause", "resume", "retire"]
    id: str | None = None
    version: int | None = None
    config: Settings | None = None
    project: int | None = None
    confirmPublic: bool = False


@app.post("/api/v1/admin/widgets")
def change(request: Request, command: Change):
    request.state.action = "widget."+command.action
    with store.database(db_path()) as db, store.transaction(db, write=True):
        result = _change(db, request, command)
        target = command.id if command.action=="retire" else result["id"]
        access.audit(db, request, request.state.action, target=target)
        request.state.recorded = True
        return result


def _change(db, request, command):
    action = command.action
    if action == "create":
        repo = PRIMARY if command.project is None else command.project
        access.require(db, request, repo)
        if not db.execute("SELECT 1 FROM projects WHERE repo=? AND enabled=1 AND active_run IS NOT NULL",
                          (repo,)).fetchone():
            raise HTTPException(409, "먼저 모의 저장소 초기 수집을 완료해 주세요.")
        item = widget(Settings(title="새 활동 위젯"), project=repo)
    else:
        target = db.execute("SELECT repo FROM widgets WHERE id=?", (command.id,)).fetchone()
        if not target:
            raise HTTPException(404, "폐기되었거나 없는 위젯입니다.")
        user = access.require(db, request, target["repo"])
        items = [w for w in store.widgets(db) if w["project"] in user.admins]
        item = next((x for x in items if x["id"] == command.id), None)
        if not item or item["status"] == "retired":
            raise HTTPException(404, "폐기되었거나 없는 위젯입니다.")
        if item["version"] != command.version:
            raise HTTPException(412, "다른 창에서 변경했습니다. 새로고침 후 다시 시도하세요.")
        if command.project is not None and command.project != item["project"]:
            raise HTTPException(403, "위젯 소속을 바꿀 수 없습니다.")
        status = item["status"]
        if action == "duplicate":
            config = Settings(**item["config"])
            config.title = config.title[:42] + " 복사본"
            config.audience = "team"
            item = widget(config, project=item["project"])
        else:
            if action in {"save", "publish"} and command.config:
                if status != "draft" and command.config.audience != item["config"]["audience"]:
                    raise HTTPException(409, "공개 범위를 바꾸려면 복제한 초안을 사용하세요.")
                if action == "publish" and status != "draft":
                    raise HTTPException(409, "초안만 게시할 수 있습니다.")
                if action == "publish" and command.config.audience == "public" and not command.confirmPublic:
                    raise HTTPException(409, "공개 전 팀 합계 표시 범위를 확인하세요.")
                item["config"] = command.config.model_dump()
                if action == "publish" and status == "draft":
                    item["status"] = "active"
            elif action == "rotate" and status == "active":
                item["key"] = secrets.token_urlsafe(12)
            elif action == "pause" and status == "active":
                item["status"] = "paused"
            elif action == "resume" and status == "paused":
                item["status"] = "active"
            elif action == "retire":
                items.remove(item)
                item["status"] = "retired"
                item["version"] += 1
                store.save_widget(db, item)
                return items[0] if items else {"id":item["id"], "status":"retired"}
            else:
                raise HTTPException(409, "현재 상태에서 할 수 없는 작업입니다.")
            item["version"] += 1
    store.save_widget(db, item)
    return item


@app.get("/login")
async def login_screen():
    return FileResponse(ASSETS / "login.html")


@app.get("/admin/access")
async def access_screen():
    return FileResponse(ASSETS / "access.html")


@app.get("/admin/projects")
async def project_screen():
    return FileResponse(ASSETS / "projects.html")


@app.get("/admin/projects/{repo}/rules")
def rules_screen(request: Request, repo: int):
    with store.database(db_path()) as db:
        access.require(db, request, repo)
    return FileResponse(ASSETS / "rules.html")


@app.get("/admin")
async def editor():
    return FileResponse(ASSETS / "index.html")


@lru_cache(maxsize=16)
def reader_template(people, merges, bots):
    html = (ASSETS / "index.html").read_text(encoding="utf8")
    for name, enabled in (("admin", False), ("filters", people or merges or bots),
                          ("people", people), ("merge", merges), ("bot", bots),
                          ("personal", merges or bots)):
        if not enabled:
            html = re.sub(f"<!--{name}-->.*?<!--/{name}-->", "", html, flags=re.S)
    return html


@app.get("/")
@app.get("/view/{key}")
@app.get("/embed/{key}")
@app.get("/embed/{key}/{part}")
def reader(request: Request):
    # Take the route and enabled chart from the server path only.
    params = request.path_params
    part = params.get("part", "both")
    if part not in ("both","graph","heatmap"):
        raise HTTPException(404)
    with store.database(db_path()) as db, store.transaction(db):
        key = params.get("key") or request.query_params.get("widget") or first_widget(db, request)
        if not key:
            raise HTTPException(401 if not request.state.user else 403)
        cfg = resolve(db, request, key, part)["config"]
        return HTMLResponse(reader_template(cfg["people"], cfg["merges"], cfg["bots"]))


@app.get("/assets/frames.html")
async def frame_test():
    return FileResponse(ASSETS / "frames.html")


@app.get("/assets/{name}")
async def static_file(name: str):
    if not re.fullmatch(r"[a-zA-Z0-9_-]+\.(?:js|css|svg)", name) or not (ASSETS/name).is_file():
        raise HTTPException(404)
    return FileResponse(ASSETS / name)


@app.get("/echarts.js")
async def echarts():
    return FileResponse(ROOT / "node_modules/echarts/dist/echarts.min.js", media_type="text/javascript")




if __name__ == "__main__":
    import uvicorn
    db_path()
    uvicorn.run(app, host="127.0.0.1", port=8765, proxy_headers=False, access_log=False)
