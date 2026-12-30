"""Loopback-only widget preview. Synthetic rows in an isolated temporary production schema."""
from datetime import datetime, timedelta
from pathlib import Path
import random
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

import uvicorn

from github_pilot import fixture
from production import store
from production.config import Config
from widget import public, reader

HOST = "127.0.0.1:8771"
FRAME = """<!doctype html><html lang="ko"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>RepoTiles · 모의 데이터 미리보기</title>
<style>
body{font:14px system-ui;color-scheme:light dark;color:CanvasText;background:Canvas;
margin:16px auto;padding:0 8px;max-width:960px;text-align:center}
button{font:inherit;background:none;color:inherit;border:1px solid #8886;border-radius:7px;
cursor:pointer;padding:5px 9px;margin:2px}iframe{display:block;max-width:100%;width:100%;
height:730px;margin:14px auto;border:0}
</style>
<b>모의 데이터</b>
<button onclick="frame.style.width='100%'">전체 너비</button>
<button onclick="frame.style.width='520px'">520px</button>
<button onclick="frame.style.width='320px'">320px</button>
<iframe id="frame" title="팀 커밋 활동" src="/embed/team"></iframe></html>"""


def sample(directory):
    cfg = Config(fixture.TARGET, "a"*32, "hooks.example.invalid",
                 directory/"data", directory/"authority", directory/"unused")
    cfg.data.mkdir()
    cfg.authority.mkdir()
    store.initialize(cfg)
    rng = random.Random(42)
    today = datetime.now(ZoneInfo("Asia/Seoul")).date()
    with store.connect(cfg.db) as db, store.write(db):
        db.execute("UPDATE state SET version=1")
        for i in range(365):
            day = today-timedelta(days=i)
            n = rng.choice([0, 1, 2, 3, 5, 7, 9, 12, 16, 21] if day.weekday() < 5 else [0, 0, 1, 3])
            if n:
                db.execute("INSERT INTO daily VALUES (?,?,?)", (day.isoformat(), 1001, n))
    return cfg


def preview(cfg):
    async def series():
        at = store.now()
        with store.connect(cfg.db) as db:
            db.execute("UPDATE state SET authorized=?, beat=?, checked=?", (at, at, at))
        return reader.snapshot(cfg)

    widget = public.application(HOST, series)

    async def app(scope, receive, send):
        if scope["path"] == "/" and (b"host", HOST.encode()) in scope["headers"]:
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", b"text/html; charset=utf-8")]})
            return await send({"type": "http.response.body", "body": FRAME.encode("utf-8")})
        await widget(scope, receive, send)

    return app


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        uvicorn.run(preview(sample(Path(directory))), host="127.0.0.1", port=8771,
                    proxy_headers=False, lifespan="off", ws="none", access_log=False)
