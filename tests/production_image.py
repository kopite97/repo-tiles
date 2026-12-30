"""Executed from stdin inside a disposable, network-disabled image test."""
import http.client
import importlib.util
import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
import hmac

import github_pilot
import tiles
from production import store
from production.config import Config

assert os.getuid() == os.getgid() == 10001
assert not os.access("/opt/repotiles", os.W_OK)
assert os.listdir("/sys/class/net") == ["lo"]
assert all(importlib.util.find_spec(mod) is None for mod in
           ("repotiles", "tiles.mock", "tiles.access", "tiles.hooks", "github_pilot.fixture",
            "github_pilot.api", "github_pilot.__main__"))
assert not Path("web").exists()


def command(*args, ok=True):
    result = subprocess.run([sys.executable, "-m", "production", *args], capture_output=True, timeout=12)
    assert (result.returncode == 0) == ok, (args[0], result.returncode)
    if ok:
        return json.loads(result.stdout)


def start(role):
    child = subprocess.Popen([sys.executable, "-m", "production", role],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(40):
        if child.poll() is not None:
            raise RuntimeError(role+" failed to start")
        try:
            command(role+"-ready")
            return child
        except AssertionError:
            time.sleep(.15)
    child.terminate()
    raise RuntimeError(role+" readiness failed")


def stop(child):
    child.terminate()
    assert child.wait(timeout=12) in (0, -15)


def send(raw, key, delivery):
    conn = http.client.HTTPConnection("127.0.0.1", 8765, timeout=5)
    conn.request("POST", "/hooks/github", raw, {
        "Host": HOST, "Content-Type":"application/json", "X-GitHub-Event":"push",
        "X-GitHub-Delivery":delivery, "X-Hub-Signature-256":"sha256="+hmac.digest(key,raw,"sha256").hex()})
    response = conn.getresponse()
    assert not response.read()
    conn.close()
    return response.status


# Temporary tests are injected by the host and cannot ship in the image.
with tempfile.TemporaryDirectory() as folder:
    root = Path(folder)
    for name, body in support.items():
        (root/name).write_text(body, encoding="utf-8")
    sys.path.insert(0, folder)
    github_pilot.__path__.append(folder)
    tiles.__path__.append(folder)
    import test_production
    from test_production import HOST, TARGET
    suite = unittest.defaultTestLoader.loadTestsFromModule(test_production)
    tests = unittest.TextTestRunner().run(suite)
    assert tests.wasSuccessful() and not tests.skipped
    command("init", ok=False)
    cfg = test_production.setup_files(root)
    for secret in cfg.secrets.iterdir():
        shutil.copyfile(secret, Path("/run/secrets")/secret.name)

cfg = Config.load()
command("receiver", ok=False)
command("worker", ok=False)
command("init")
command("init", ok=False)
command("check-key")
assert command("diagnose")["queued"] == 0
# Pause the work queue before launching the real worker. No attempted live API calls.
with store.database(cfg) as db:
    db.execute("UPDATE state SET retry_at=?", (store.now()+3600,))
rx = start("receiver")
wk = start("worker")
command("worker", ok=False)
raw = json.dumps(dict(repository=dict(id=TARGET.repo_id), installation=dict(id=TARGET.installation_id),
                      ref="refs/heads/main", after="a"*40)).encode()
assert send(raw, b"invalid", "invalid") == 401
elapsed = []
for index in range(30):
    start_time = time.monotonic()
    assert send(raw, cfg.hook_key(), "local-"+str(index)) == 202
    elapsed.append(time.monotonic()-start_time)
p95 = statistics.quantiles(elapsed, n=100, method="inclusive")[94]
assert p95 < 2 and max(elapsed) < 10
stop(wk)
stop(rx)
command("receiver-ready", ok=False)
command("worker-ready", ok=False)
state = command("diagnose")
assert not state["worker"] and state["queued"] == 31
rx = start("receiver")
assert send(raw, cfg.hook_key(), "local-0") == 200
stop(rx)
assert command("diagnose")["queued"] == 31
backup = command("backup")
assert command("verify", backup["snapshot"])["integrity"]
print(json.dumps(dict(integration=tests.testsRun, loopback_requests=len(elapsed),
                      loopback_p95_ms=round(p95*1000,2), shutdown=True, restart=True,
                      backup=True, **command("version"))))
