"""Local-only H4 configuration. Separate origins and no public management routes."""

from dataclasses import replace
from pathlib import Path
import sqlite3
import time

from h2 import demo
from h2.github import Problem
from h3.demo import Local
from . import store
from .admin import Studio
from .public import create_public

MANAGE = "http://127.0.0.1:8775"
PUBLIC = "http://localhost:8776"


def create_demo(root=None, *, clock=time.time, open_signup=False):
    root = Path(root) if root else Path(__file__).resolve().parents[1] / ".local" / ("open-signup-v2" if open_signup else "h4")
    local = Local(root, clock)
    local.sim.config = replace(local.sim.config, origin=MANAGE)
    path = root / "control.sqlite3"
    if open_signup:
        from h5 import config, ops

        class LocalSettings(config.Settings):
            @property
            def origin(self):
                return MANAGE

        app = local.sim.config
        launch = config.Launch(1, 4102444800, login="public", general=True, discover=True,
                               register=True, history=True, receive=True, publish=True)
        policy = LocalSettings("a"*32, app.app_id, app.slug, app.client_id, frozenset(),
                               app.reserved or frozenset({9000}), "admin.example.invalid",
                               "view.example.invalid", "hooks.example.invalid", "b"*64,
                               True, (), True, launch)
        if not path.exists():
            ops.initialize(path, policy)
        config.verify(policy, path)
        local.policy = policy
        local.sim.config = replace(app, open_signup=True, allowed=frozenset(), reserved=policy.reserved,
                                   launch=launch, binding=policy.binding)
    admin = demo.create_demo(
        path, clock=clock, simulator=local.sim, ingestion=local, widgets=Studio(PUBLIC)
    )
    admin.state.demo = local
    def read(key):
        try:
            return store.lookup(path, key, int(clock()))
        except (Problem, sqlite3.Error) as exc:
            raise OSError("Unavailable") from exc

    public = create_public(read, PUBLIC, MANAGE)
    return admin, public
