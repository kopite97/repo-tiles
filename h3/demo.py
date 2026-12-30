"""Loopback demo. Webhooks are signed in memory. No webhook route is mounted."""

import asyncio
from contextlib import asynccontextmanager
import hmac
import json
from pathlib import Path
import secrets
from threading import Event, Thread
import time
from typing import Literal

from fastapi import Request

from h2 import demo, registry
from h2.github import check
from . import fixture, hooks, worker
from .management import Management


def signed(receiver, event, payload, delivery=None):
    raw = json.dumps(payload, separators=(",", ":")).encode()
    sig = b"sha256=" + hmac.digest(receiver.key, raw, "sha256").hex().encode()
    return receiver.deliver(raw, sig, delivery or secrets.token_hex(16).encode(), event.encode())


class Local(Management):
    def __init__(self, root, clock=time.time):
        self.clock = clock
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        # Rebuild synthetic histories from dates/IDs only. A restart must not change
        # previously verified commit metadata or lose a queued push's pinned head.
        self.timeline = self.root / "simulation.sqlite3"
        with registry.connection(self.timeline, create=True) as db:
            db.execute("CREATE TABLE IF NOT EXISTS seed(id INTEGER PRIMARY KEY,epoch INTEGER)")
            db.execute(
                "CREATE TABLE IF NOT EXISTS pushes(id INTEGER PRIMARY KEY,repo INTEGER,at INTEGER)"
            )
            db.execute("INSERT OR IGNORE INTO seed VALUES(1,?)", (int(clock()),))
            self.sim = fixture.Simulator(
                clock, epoch=db.execute("SELECT epoch FROM seed").fetchone()[0]
            )
            for rid, at in db.execute("SELECT repo,at FROM pushes ORDER BY id"):
                self.sim.push(rid, at=at)

    def initialize(self, path, config):
        super().initialize(path, config)
        policy = getattr(self, "policy", None)
        self.receiver = hooks.Receiver(
            path, config.app_id, secrets.token_bytes(32), "h3.example.invalid", clock=self.clock, policy=policy
        )
        connector = self.sim.connector()
        if policy:
            connector.policy = policy
        self.worker = worker.Worker(path, self.root / "data", connector, clock=self.clock)

    @asynccontextmanager
    async def lifespan(self, app):
        stop = Event()
        thread = Thread(target=self.worker.run, args=(stop,), daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            await asyncio.to_thread(thread.join)

    def bind_demo(self, app, guard):
        @app.post("/api/demo/repositories/{rid}/{action}")
        async def simulate(request: Request, rid: str, action: Literal["push", "cycle", "retry"]):
            _, row, _ = await guard(request, rid, admin=True)
            repo = row["repo"]
            if action == "retry":
                check(self.worker.retry(repo), 409, "재시도할 실패 작업이 없습니다.")
            elif action == "push":
                now = int(self.clock())
                with registry.write(self.timeline) as db:
                    db.execute("INSERT INTO pushes(repo,at) VALUES(?,?)", (repo, now))
                signed(self.receiver, "push", self.sim.push(repo, at=now))
            else:
                try:
                    signed(self.receiver, "installation_repositories", self.sim.selection(repo, True))
                finally:
                    signed(self.receiver, "installation_repositories", self.sim.selection(repo, False))
            return {"ok": True}


def create_demo(root=None, *, clock=time.time):
    root = Path(root) if root else Path(__file__).resolve().parents[1] / ".local/h3"
    local = Local(root, clock)
    app = demo.create_demo(root / "control.sqlite3", clock=clock, simulator=local.sim, ingestion=local)
    app.state.demo = local
    return app
