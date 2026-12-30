"""Widget management routes on the H2 authenticated host."""

import re
from typing import Literal

from fastapi import Request
from fastapi.responses import FileResponse, RedirectResponse

from h2 import registry
from h2.github import check
from . import store
from .model import Draft, New, Edit, Operation, DefaultChange, payload
from .public import ASSETS, BOARD, KEY, ROOT, WEB

FILES = {
    "icons.js": ROOT / "h1/web/icons.js",
    "app.css": ROOT / "h1/web/app.css",
    "studio.css": WEB / "studio.css",
    "studio.js": WEB / "studio.js",
    "notion.js": WEB / "notion.js",
}
Action = Literal["publish", "pause", "resume", "rotate", "duplicate", "revert", "archive", "restore"]


class Studio:
    def __init__(self, origin):
        if not (origin == "http://localhost:8776" or re.fullmatch(r"https://[a-z0-9.-]+", origin)):
            raise ValueError("공개 주소를 확인하세요.")
        self.origin = origin

    def counts(self, db, repo):
        return dict(
            db.execute(
                """SELECT count(*) AS widget_count,
                count(*) FILTER (WHERE published IS NOT NULL AND paused=0) AS published_count
                FROM widgets w JOIN sources s USING(repo,storage)
                WHERE w.repo=? AND archived=0""",
                (repo,),
            ).fetchone()
        )

    def headers(self, req, response):
        if req.url.path in ("/studio", "/preview", "/notion"):
            frame = "'self'" if req.url.path == "/preview" else "'none'"
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; style-src 'self' 'unsafe-inline'; object-src 'none'; base-uri 'none'; "
                f"frame-ancestors {frame}; frame-src 'self' {self.origin}; form-action 'self'"
            )

    def bind(self, app, path, clock, guard, sessions, authenticate, cfg):
        store.initialize(path)

        async def access(request, rid=None, wid=None):
            if wid is not None:
                s = sessions.get(request)
                check(KEY.fullmatch(wid), 404, store.MISSING)
                with registry.connection(path) as db:
                    row = db.execute(
                        """SELECT w.repo FROM widgets w JOIN sources s USING(storage,repo)
                        JOIN memberships m USING(repo) WHERE w.id=? AND m.uid=? AND m.role='admin'""",
                        (wid, s.uid),
                    ).fetchone()
                    check(row, 404, store.MISSING)
                    rid = str(row[0])
            s, row, proof = await guard(request, rid, admin=True)
            check(not cfg.launch or cfg.launch.publish)
            return s, row, proof

        def current(db, request, accessed):
            s, row, proof = accessed
            sessions.active(request, s)
            registry.live(db, cfg, clock())
            if cfg.launch:
                check(db.execute("SELECT 1 FROM h6_collectible WHERE repo=?", (proof.id,)).fetchone())
            repo = store.current(db, s.uid, proof, int(clock()))
            check(repo["generation"] == row["generation"], 409, store.CONFLICT)
            return repo

        async def change(request, action, cmd, *, rid=None, wid=None):
            request.state.action = "widget_" + action
            checked = await access(request, rid, wid)
            with registry.write(path) as db:
                repo = current(db, request, checked)
                uid = checked[0].uid
                approving = cfg.launch and cfg.launch.persistent and action == "publish"
                replay = approving and db.execute(
                    "SELECT 1 FROM widget_requests WHERE uid=? AND request_id=?", (uid, cmd.request_id)
                ).fetchone()
                result = store.mutate(db, repo, uid, wid, action, cmd, int(clock()))
                if approving and not replay:
                    check(cmd.confirmed_limit is not None)
                    db.execute("""INSERT OR REPLACE INTO h6_publications
                               SELECT id,published,?,? FROM widgets WHERE id=?""",
                               (uid, cmd.confirmed_limit, wid))
                return result

        @app.get("/api/repositories/{rid}/widgets")
        async def listing(request: Request, rid: str):
            checked = await access(request, rid)
            with registry.connection(path) as db:
                db.execute("BEGIN")
                return store.describe(db, current(db, request, checked))

        @app.post("/api/repositories/{rid}/widgets")
        async def new(request: Request, rid: str, cmd: New):
            return await change(request, "create", cmd, rid=rid)

        @app.patch("/api/repositories/{rid}/widget-defaults")
        async def defaults(request: Request, rid: str, cmd: DefaultChange):
            return await change(request, "defaults", cmd, rid=rid)

        @app.post("/api/repositories/{rid}/preview")
        async def preview(request: Request, rid: str, cmd: Draft):
            checked = await access(request, rid)
            with registry.connection(path) as db:
                db.execute("BEGIN")
                repo = current(db, request, checked)
                data = store.stats_for(db, repo["repo"], int(clock()), preview=True)
                return payload(cmd, data, 0)

        @app.get("/api/widgets/{wid}/history")
        async def history(request: Request, wid: str):
            checked = await access(request, wid=wid)
            with registry.connection(path) as db:
                db.execute("BEGIN")
                current(db, request, checked)
                return store.history(db, wid)

        @app.patch("/api/widgets/{wid}/draft")
        async def draft(request: Request, wid: str, cmd: Edit):
            return await change(request, "draft", cmd, wid=wid)

        @app.post("/api/widgets/{wid}/{action}")
        async def operate(request: Request, wid: str, action: Action, cmd: Operation):
            return await change(request, action, cmd, wid=wid)

        @app.get("/studio")
        async def studio(request: Request):
            if not sessions.get(request, optional=True):
                return RedirectResponse("/", 303)
            session = await authenticate(request)
            check(not cfg.launch or (cfg.launch.publish and cfg.launch.selected(session.uid)))
            return FileResponse(WEB / "studio.html")

        @app.get("/preview")
        async def frame(request: Request):
            sessions.get(request)
            return FileResponse(BOARD)

        local = self.origin == "http://localhost:8776"
        if local:
            @app.get("/notion")
            async def notion():
                return FileResponse(WEB / "notion.html")

        @app.get("/app/{file}")
        async def script(file: str):
            check(file in FILES and (local or file != "notion.js"), 404)
            return FileResponse(FILES[file])

        @app.get("/embed/assets/{file}")
        async def asset(file: str):
            check(file in ASSETS, 404)
            return FileResponse(ASSETS[file])
