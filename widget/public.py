"""Public Notion widget. No production imports, credentials, accounts or write endpoints."""
import asyncio
from datetime import date
import json
import os
from pathlib import Path
import re

import uvicorn

from . import DAYS, SOCKET

ROOT = Path(__file__).resolve().parent.parent
PAGE = b"/embed/team"
FEED = PAGE + b"/activity.json"
FILES = {
    PAGE: ("text/html", "widget/index.html"),
    b"/embed/assets/embed.css": ("text/css", "widget/embed.css"),
    b"/embed/assets/embed.js": ("text/javascript", "widget/embed.js"),
    b"/embed/assets/charts.js": ("text/javascript", "web/charts.js"),
    b"/embed/assets/model.js": ("text/javascript", "web/model.js"),
    b"/embed/assets/tiles.svg": ("image/svg+xml", "web/tiles.svg"),
    b"/embed/assets/echarts.js": ("text/javascript", "node_modules/echarts/dist/echarts.min.js"),
}
POLICY = (b"default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
          b"connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'self' https:")
HEADERS = [(b"content-security-policy", POLICY), (b"x-content-type-options", b"nosniff"),
           (b"referrer-policy", b"no-referrer"), (b"x-robots-tag", b"noindex, nofollow"),
           (b"permissions-policy", b"camera=(), microphone=(), geolocation=()")]


async def fetch():
    async with asyncio.timeout(2):
        reader, writer = await asyncio.open_unix_connection(SOCKET, limit=8192)
        try:
            return json.loads(await reader.readuntil(b"\n"))
        finally:
            writer.close()
            await writer.wait_closed()


def encode(data):
    # Enforce the public schema at the network boundary, including nested values.
    if (not isinstance(data, dict) or data.keys() != {"today", "counts"}
            or not isinstance(data["today"], str)
            or date.fromisoformat(data["today"]).isoformat() != data["today"]
            or not isinstance(data["counts"], list) or len(data["counts"]) != DAYS
            or not all(type(n) is int and 0 <= n <= 2**53-1 for n in data["counts"])):
        raise ValueError
    return json.dumps(data, separators=(",", ":")).encode()


def application(host, source=fetch):
    expected = host.encode("ascii")
    assets = {path: (mime.encode()+b"; charset=utf-8", (ROOT/name).read_bytes())
              for path, (mime, name) in FILES.items()}

    async def app(scope, receive, send):
        method, path = scope["method"], scope["raw_path"]
        hosts = [v.lower() for k, v in scope["headers"] if k.lower() == b"host"]
        status, mime, body = 404, b"text/plain", b""
        cache = b"no-store"
        if (hosts == [expected] and not scope.get("query_string") and method in ("GET", "HEAD")
                and not any(k.lower() == b"transfer-encoding" or
                            (k.lower() == b"content-length" and v != b"0") for k, v in scope["headers"])):
            if path in assets:
                status = 200
                mime, body = assets[path]
                if path != PAGE:
                    cache = b"public, max-age=300"
            elif path == FEED:
                try:
                    body = encode(await source())
                    status, mime = 200, b"application/json"
                except Exception:
                    # Permission loss, stale data and an unavailable reader are indistinguishable.
                    status = 503
        headers = HEADERS + [(b"content-type", mime), (b"content-length", str(len(body)).encode()),
                             (b"cache-control", cache)]
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": b"" if method == "HEAD" else body})

    return app


if __name__ == "__main__":
    hostname = os.environ["WIDGET_HOST"]
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if len(hostname) > 253 or not re.fullmatch(rf"(?:{label}\.)+[a-z]{{2,63}}", hostname):
        raise SystemExit("Invalid widget hostname")
    uvicorn.run(application(hostname), host="0.0.0.0", port=8770, proxy_headers=False,
                server_header=False, log_level="critical", access_log=False, lifespan="off",
                ws="none", timeout_graceful_shutdown=5, limit_concurrency=32)
