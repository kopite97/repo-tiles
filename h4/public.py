"""Dedicated public host with only fixed assets and aggregate-only widget reads."""

from pathlib import Path
import re

from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

WEB = Path(__file__).with_name("web")
ROOT = WEB.parents[1]
BOARD = ROOT / "widget/index.html"
ASSETS = {
    "tiles.svg": ROOT / "web/tiles.svg",
    "echarts.js": ROOT / "node_modules/echarts/dist/echarts.min.js",
    "charts.js": ROOT / "web/charts.js",
    "model.js": ROOT / "web/model.js",
    "embed.css": ROOT / "widget/embed.css",
    "theme.css": ROOT / "h1/web/frame.css",
    "embed.js": WEB / "frame.js",
    "frame.css": WEB / "frame.css",
    "preferences.js": WEB / "preferences.js",
}
KEY = re.compile("[a-f0-9]{32}")


def create_public(read, origin, manage, *, allow_embedding=False):
    if not (manage == "http://127.0.0.1:8775" or re.fullmatch(r"https://[a-z0-9.-]+", manage)):
        raise ValueError("관리 주소를 확인하세요.")
    ancestors = "'self' https:" if allow_embedding else f"'self' {manage}"
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, redirect_slashes=False)

    @app.middleware("http")
    async def boundary(request, call_next):
        h = request.headers
        if (
            h.getlist("host") != [origin.split("//")[1]]
            or request.method not in ("GET", "HEAD")
            or request.scope["query_string"]
            or request.scope["raw_path"] != request.url.path.encode()
            or h.getlist("content-length") not in ([], ["0"])
            or "transfer-encoding" in h
        ):
            return Response(status_code=404, headers={"Cache-Control": "no-store"})
        result = await call_next(request)
        result.headers.update(
            {
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; base-uri 'none'; object-src 'none'; "
                f"frame-ancestors {ancestors}; form-action 'none'",
            }
        )
        return result

    @app.api_route("/embed/assets/{name}", methods=["GET", "HEAD"])
    async def asset(name: str):
        if name not in ASSETS:
            return Response(status_code=404)
        return FileResponse(ASSETS[name])

    @app.api_route("/embed/start", methods=["GET", "HEAD"])
    async def starter():
        return HTMLResponse((WEB / "start.html").read_text("utf8").replace("{{manage}}", manage))

    @app.api_route("/embed/w/{key}", methods=["GET", "HEAD"])
    @app.api_route("/embed/w/{key}/activity.json", methods=["GET", "HEAD"])
    def published(key: str, request: Request):
        status = 404
        try:
            feed = read(key) if KEY.fullmatch(key) else None
        except (ValueError, OSError):
            feed, status = None, 503
        data = request.url.path.endswith(".json")
        if feed is None:
            if data:
                return Response(status_code=status)
            return HTMLResponse((WEB / "unavailable.html").read_text("utf8"), status_code=status)
        if data:
            response = JSONResponse(feed)
            if request.method == "HEAD":
                response.body = b""
            return response
        return HTMLResponse(BOARD.read_text("utf8").replace("<body>", f'<body data-manage="{manage}">'))

    return app
