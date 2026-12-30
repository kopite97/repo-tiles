"""Injected ONLY as a read-only test mount. No test hooks or token overrides in release images."""

from base64 import urlsafe_b64decode
from pathlib import Path
import sys
import time

import httpx
import h2
import h3
import tiles
from h5 import config

LAB = Path("/lab")
for package in (h2, h3, tiles):
    package.__path__.append(str(LAB / package.__name__))
cfg = config.read()
assert cfg.manage == "admin.example.invalid" and cfg.app_id == 5001


def admin():
    from h2 import demo
    from h2 import server
    from h5 import admin
    from h5.http import run
    from dataclasses import replace

    sim = demo.Simulator()
    sim.config = replace(sim.config, origin=cfg.origin)

    class Mock(demo.GitHub):
        def __init__(self, app):
            super().__init__(app, transport=httpx.MockTransport(sim))

        async def exchange(self, code, verifier):
            uid, proof = code.split(".")
            assert int(uid) in demo.USERS
            return await super().exchange(sim.code(int(uid), proof), verifier)

    server.GitHub = Mock
    run(admin.build())


def worker():
    import github_pilot

    github_pilot.__path__.append(str(LAB / "github_pilot"))
    from h3.fixture import Simulator
    from h5 import worker
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    sim = Simulator(epoch=int((LAB / "epoch").read_text()))
    public = serialization.load_der_public_key((LAB / "public.der").read_bytes())
    pushed = False

    def remote(request):
        nonlocal pushed
        if not pushed and (LAB / "push").exists():
            sim.push(101, at=int((LAB / "push").read_text()))
            pushed = True
        if request.url.path.startswith("/app"):
            token = request.headers["authorization"].removeprefix("Bearer ")
            message, sig = token.rsplit(".", 1)
            public.verify(
                urlsafe_b64decode(sig + "=="), message.encode(), padding.PKCS1v15(), hashes.SHA256()
            )
        result = sim.remote(request)
        if request.url.path == "/installation/token" and not sim.bearers:
            Path("/tmp/release-confirmed").write_text(str(time.time()))
        return result

    real = worker.RemoteConnector
    worker.RemoteConnector = lambda cfg: real(cfg, transport=lambda: httpx.MockTransport(remote))
    worker.main()


if __name__ == "__main__":
    {"admin": admin, "worker": worker}[sys.argv[1]]()
