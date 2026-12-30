"""Durable page slices. Publication crosses the source/control DB boundary idempotently."""

from contextlib import contextmanager
from pathlib import Path
import re
import shutil
import sqlite3
import time

from github_pilot.contract import Denied
from h2 import registry
from production import collection, store
from tiles.commits import SourceError
from . import control
from .github import InstallationDenied, YieldPages

SOURCE_ID = 1381257779


def location(root, storage):
    control.require(re.fullmatch("[0-9a-f]{32}", storage))
    file = Path(root) / (storage + ".sqlite3")
    control.require(not file.is_symlink())
    return file


def validate(db, job):
    control.require(
        db.execute("PRAGMA application_id").fetchone()[0] == SOURCE_ID
        and db.execute("PRAGMA user_version").fetchone()[0] == 1
    )
    row = db.execute("SELECT identity,repo,installation,timezone FROM state WHERE slot=1").fetchone()
    control.require(
        row and tuple(row) == (job["storage"], job["repo"], job["installation"], "Asia/Seoul")
    )


@contextmanager
def source(root, job, *, create=False):
    path = location(root, job["storage"])
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    with registry.connection(path, create=create) as db:
        if create and not db.execute("SELECT 1 FROM sqlite_schema").fetchone():
            # Same importer tables and constraints. Distinct file & application ID from the G service.
            schema = Path(collection.__file__).with_name("001.sql").read_text("utf8")
            db.executescript("BEGIN IMMEDIATE;\n" + schema)
            db.execute(f"PRAGMA application_id={SOURCE_ID}")
            db.execute(
                "INSERT INTO state(slot,identity,repo,installation) VALUES(1,?,?,?)",
                (job["storage"], job["repo"], job["installation"]),
            )
            db.commit()
        try:
            validate(db, job)
        except control.Stale:
            raise SourceError("저장소 DB의 식별 정보가 일치하지 않습니다.") from None
        yield db


class HistoryWork(collection.Collection):
    def branches(self):
        refs, page = {}, 1
        while page:
            pairs, page = self.api.branches(self.name, page, 100)
            for name, head in pairs:
                collection.verify(name not in refs)
                refs[name] = head
        # A genuinely new repository can have no refs. Never replace old history
        # with an unexpected empty response or claim an unverified pinned push.
        if not refs:
            collection.verify(not self.graph and not self.job["head"])
        else:
            collection.verify(self.api.default in refs)
        return refs


def aggregate(db):
    collection.audit(db)
    return (
        db.execute("SELECT version FROM state").fetchone()[0],
        dict(db.execute("SELECT day,sum(amount) FROM daily GROUP BY day")),
    )


def local_job(db, job, now):
    with store.write(db):
        db.execute("DELETE FROM outstanding WHERE expires<=?", (now,))
        pending = db.execute("SELECT max(expires) FROM outstanding").fetchone()[0]
        if pending:
            raise control.PendingRelease("설치 토큰 만료 확인 대기", reset_at=pending)
        db.execute(
            """INSERT INTO jobs(id,kind,head,created,due) VALUES(?,?,?,?,?)
                      ON CONFLICT(id) DO NOTHING""",
            (job["id"], job["kind"], job["head"], job["created"], job["due"]),
        )
        row = db.execute("SELECT * FROM jobs WHERE id=?", (job["id"],)).fetchone()
        control.require((row["kind"], row["head"]) == (job["kind"], job["head"]))
        return row


def budget(root, path, db):
    # One worker per volume. The management DB has a separate allocation.
    other = sum(p.stat().st_size for p in root.glob("*.sqlite3") if p != path)
    page = db.execute("PRAGMA page_size").fetchone()[0]
    available = (registry.HISTORY_LIMIT - other) // page
    if available <= db.execute("PRAGMA page_count").fetchone()[0]:
        raise sqlite3.DataError("History budget exhausted")
    db.execute(f"PRAGMA max_page_count={available}")


class Worker:
    def __init__(self, path, root, connector, *, clock=time.time, pages=8):
        self.path, self.root, self.connector = Path(path), Path(root), connector
        self.clock, self.pages = clock, pages
        self.policy = getattr(connector, "policy", None)
        ident = connector.identity
        with registry.connection(path) as db:
            control.active(db)
            control.require(
                tuple(db.execute("SELECT app_id,client_id FROM registry").fetchone())
                == (ident.app_id, ident.client_id)
            )
        control.require(type(pages) is int and pages > 0)
        self.startup = True

    def now(self):
        return int(self.clock())

    def pulse(self, job):
        with registry.write(self.path) as db:
            if registry.managed(db):
                control.require(self.policy and self.policy.open_signup)
                control.require(self.now() < self.policy.launch.until and db.execute(
                    "SELECT 1 FROM h5 WHERE binding=?", (self.policy.binding,)).fetchone())
                if registry.size(db) >= registry.CONTROL_LIMIT:
                    raise sqlite3.DataError("Control budget exhausted")
            control.renew(db, job, self.now())

    def collect(self, job):
        def pulse():
            self.pulse(job)

        pulse()
        if self.policy and self.policy.open_signup:
            if (shutil.disk_usage(self.root.parent if not self.root.exists() else self.root).free < store.LOW_DISK
                    or shutil.disk_usage(self.path.parent).free < store.LOW_DISK):
                raise sqlite3.DataError("Disk budget exhausted")
        if shutil.disk_usage(self.path.parent).free < store.LOW_DISK:
            raise SourceError("저장 공간 부족")
        with source(self.root, job, create=not job["initialized"] and job["kind"] == "full") as db:
            if self.policy and self.policy.open_signup:
                budget(self.root, location(self.root, job["storage"]), db)
            task = local_job(db, job, self.now())
            with self.connector.open(job, db, pulse, self.pages) as api:
                if task["status"] != "done":
                    batch = HistoryWork(db, task, api, pulse)
                    batch.prepare()
                else:
                    # A previous process committed the source transaction but not the receipt.
                    api.recheck()
            pulse()
            if task["status"] != "done":
                with store.write(db):
                    pulse()
                    batch.publish(self.now())
            version, totals = aggregate(db)
            return version, totals, api.target.name

    def step(self):
        with registry.write(self.path) as db:
            if registry.managed(db):
                if not self.policy or not self.policy.open_signup or not db.execute(
                        "SELECT 1 FROM h5 WHERE binding=?", (self.policy.binding,)).fetchone():
                    return False
                if self.now() >= self.policy.launch.until or registry.size(db) >= registry.CONTROL_LIMIT:
                    registry.halt(db, self.now(), "expiry_or_capacity")
                    return False
            job = control.claim(db, self.now(), self.startup)
            self.startup = False
        if not job:
            return False
        try:
            try:
                version, totals, name = self.collect(job)
            except Denied as exc:
                with registry.write(self.path) as db:
                    control.renew(db, job, self.now())
                    control.hold(
                        db,
                        job["installation"],
                        self.now(),
                        rid=None if isinstance(exc, InstallationDenied) else job["repo"],
                    )
            except YieldPages:
                with registry.write(self.path) as db:
                    control.postpone(db, job, self.now())
            except (SourceError, sqlite3.Error, OSError, ValueError, KeyError, OverflowError) as exc:
                error = exc if isinstance(exc, SourceError) else SourceError("저장소 검증 실패")
                with registry.write(self.path) as db:
                    if registry.managed(db) and (isinstance(exc, sqlite3.DataError)
                            or getattr(exc, "sqlite_errorcode", 0) == sqlite3.SQLITE_FULL):
                        registry.halt(db, self.now(), "capacity")
                    else:
                        control.postpone(db, job, self.now(), error)
            else:
                with registry.write(self.path) as db:
                    control.finish(db, job, self.now(), version, totals, name)
        except control.Stale:
            # A revocation, disconnect or lease expiry wins over a late result.
            pass
        return True

    def retry(self, repo):
        with registry.write(self.path) as db:
            control.active(db)
            result = db.execute(
                """UPDATE work SET status='queued',attempts=0,due=?
                       WHERE repo=? AND status='failed' AND generation=(
                         SELECT generation FROM repositories WHERE repo=? AND status='registered')""",
                (self.now(), repo, repo),
            )
            return result.rowcount

    def run(self, stop):
        try:
            while not stop.is_set():
                try:
                    stop.wait(0.05 if self.step() else 2)
                except sqlite3.OperationalError as exc:
                    if exc.sqlite_errorcode not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                        raise
                    stop.wait(2)
        finally:
            with registry.write(self.path) as db:
                db.execute("UPDATE h3 SET beat=NULL")
