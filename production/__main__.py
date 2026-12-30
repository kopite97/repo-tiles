"""Small, explicit service and one-shot commands. Never log arguments or exceptions."""
import argparse
import http.client
import json
import os
from pathlib import Path
import signal
import sys
from threading import Event

import uvicorn

from . import recovery, store, worker
from .config import Config, check
from .receiver import receiver

VAULT = Path("/backups")


def run(action, snapshot):
    if action == "version":
        return dict(schema=store.SCHEMA, sqlite=store.sql.sqlite_version, python=sys.version.split()[0])
    if action == "receiver-ready":
        conn = http.client.HTTPConnection("127.0.0.1", 8765, timeout=3)
        try:
            conn.request("GET", "/health/ready")
            check(conn.getresponse().status == 204)
        finally:
            conn.close()
        return dict(ready=True)
    cfg = Config.load()
    if action == "init":
        store.initialize(cfg)
        return dict(initialized=True, schema=store.SCHEMA)
    if action == "check-key":
        cfg.signer()
        return dict(verified=True)
    if action == "receiver":
        with store.lock(cfg, "receiver"):
            app = receiver(cfg)
            uvicorn.run(app, host="0.0.0.0", port=8765, proxy_headers=False, server_header=False,
                        log_level="critical", access_log=False, lifespan="off", ws="none",
                        timeout_graceful_shutdown=10, limit_concurrency=32)
        return dict(stopped=True)
    if action == "worker":
        stop = Event()
        for signum in (signal.SIGTERM, signal.SIGINT):
            signal.signal(signum, lambda *_: stop.set())
        worker.run(cfg, stop)
        return dict(stopped=True)
    if action == "worker-ready":
        check(store.status(cfg, store.now())["worker"])
        return dict(ready=True)
    if action == "diagnose":
        store.probe(cfg)
        return dict(writable=True, **store.status(cfg, store.now()))
    if action in ("reconcile", "full"):
        with store.database(cfg) as db, store.write(db):
            store.guard(db, cfg)
            worker.schedule(db, store.now(), startup=True, full=action == "full")
        return dict(scheduled=True)
    if action in ("resume", "resume-held"):
        worker.resume(cfg, held=action == "resume-held")
        return dict(resumed=True)
    if action == "backup":
        return recovery.snapshot(cfg, VAULT)
    if action == "verify":
        return recovery.verify(cfg, VAULT, snapshot)
    if action == "restore":
        return recovery.restore(cfg, VAULT, snapshot)
    if action == "recover":
        return recovery.recover(cfg)
    raise ValueError


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("version", "init", "check-key", "receiver", "worker", "receiver-ready",
                   "worker-ready", "diagnose", "full", "reconcile", "resume", "resume-held",
                   "backup", "verify", "restore", "recover"):
        command = actions.add_parser(action)
        if action in ("verify", "restore"):
            command.add_argument("snapshot")
    args = parser.parse_args()
    try:
        result = run(args.action, getattr(args, "snapshot", None))
    except Exception as exc:
        print(json.dumps(dict(ok=False, error=type(exc).__name__)), file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
