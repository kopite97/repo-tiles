"""Single local consumer. Tests can drive one claim at a time with a controlled clock."""
from contextlib import contextmanager
import logging
import sqlite3
from threading import Event, Thread

import httpx

from . import queue
from .collector import _locks
from .incremental import Reconcile, revision
from .mock import replay
from .source import MockREST, SourceError
from .store import database, transaction

log = logging.getLogger(__name__)
wake = Event()


def _responder(db, job):
    if job["mock_fault"] == "rate" and job["attempts"] == 1:
        return lambda request: httpx.Response(429, headers={"Retry-After": "8"})
    if job["mock_fault"] == "outage":
        return lambda request: httpx.Response(503)
    return replay(db, job["repo"]).respond


def _execute(db, job, clock, source):
    repo = job["repo"]
    lock = _locks[repo]
    if not lock.acquire(blocking=False):
        with transaction(db, write=True):
            queue.renew(db, job, clock())
            db.execute("""UPDATE jobs SET status='queued',attempts=attempts-1,owner=NULL,
                          lease_until=NULL,next_run=? WHERE id=?""", (clock()+1, job["id"]))
        return
    try:
        with transaction(db):
            queue.project(db, repo)
            version = revision(db, repo)
            responder = source or _responder(db, job)
        with MockREST(responder) as client:
            Reconcile(db, job, client, clock, version).run()
    finally:
        lock.release()


def run_once(path, *, clock=queue.timestamp, source=None):
    with database(path, existing=True) as db:
        with transaction(db, write=True):
            job = queue.claim(db, clock())
        if not job:
            return None
        try:
            try:
                _execute(db, job, clock, source)
                return job["id"]
            except queue.LostLease:
                raise
            except SourceError as exc:
                error = exc
            except sqlite3.Error:
                error = SourceError("페이지를 저장하지 못했습니다.")
            except Exception as exc:
                log.error("Local job %s failed (%s)", job["id"], type(exc).__name__)
                error = SourceError("작업 처리에 실패했습니다.")
            with transaction(db, write=True):
                queue.fail(db, job, error, clock())
        except queue.LostLease:
            # Access was revoked or a new worker owns this lease. Never overwrite its state.
            pass
        return job["id"]


@contextmanager
def background(path, *, heartbeat=None):
    stop = Event()

    def consume():
        while not stop.is_set():
            wake.clear()
            try:
                claimed = run_once(path)
                if heartbeat:
                    heartbeat()
                if claimed is not None:
                    continue
            except sqlite3.Error:
                log.warning("Local queue storage temporarily unavailable")
            except Exception as exc:
                log.error("Local worker tick failed (%s)", type(exc).__name__)
            wake.wait(timeout=1)

    thread = Thread(target=consume, name="repotiles-local", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        wake.set()
        thread.join(timeout=5)
