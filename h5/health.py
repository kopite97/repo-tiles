"""Probe infrastructure, never a particular public key or a GitHub endpoint."""

from http.client import HTTPConnection
import os
import sqlite3
import sys
import time
from contextlib import closing
from . import config, ipc


def http(host, path, status):
    with closing(HTTPConnection("127.0.0.1", 8000, timeout=2)) as c:
        c.request("GET", path, headers={"Host": host})
        response = c.getresponse()
        config.require(response.status == status)
        response.read()


def check(role):
    if role == "web":
        http(os.environ["PUBLIC_HOST"], "/embed/start", 200)
        pair = config.audience(os.environ["PUBLIC_HOST"], os.environ["MANAGE_HOST"])
        config.require(ipc.call(config.QUERY, pair + ipc.PING, 1) == ipc.OK)
    elif role == "signer":
        ipc.probe(config.SIGN)
    elif role == "reader":
        ipc.probe(config.QUERY)
    else:
        cfg = config.read()
        config.verify(cfg)
        if role == "worker":
            ipc.probe(config.SIGN)
            with closing(sqlite3.connect(config.CONTROL.as_uri() + "?mode=ro", uri=True)) as db:
                beat = db.execute("SELECT beat FROM h3").fetchone()[0]
                config.require(beat is not None and 0 <= int(time.time()) - beat <= 90)
        elif role == "admin":
            http(cfg.manage, "/api/session", 200)
        elif role == "hooks":
            http(cfg.hooks, "/", 404)
        else:
            raise ValueError("Unknown service")


if __name__ == "__main__":
    try:
        check(sys.argv[1])
    except Exception:
        sys.exit(1)
