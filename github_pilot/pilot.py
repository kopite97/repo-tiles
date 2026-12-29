"""One-shot pilot in a new, private directory. Does not start the web app or worker."""
from contextlib import contextmanager
from datetime import datetime
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from zoneinfo import ZoneInfo

from tiles import collector, hooks, queue, store
from tiles.incremental import Reconcile
from tiles.source import SourceError
from . import verify
from .api import Denied, GitHub, Target, require


class Pilot:
    def __init__(self, target, transport_factory, sign_rs256, *, clock=queue.timestamp,
                 sleep=time.sleep, webhook_key=None):
        require(type(target) is Target and callable(transport_factory) and callable(sign_rs256))
        self.target = target
        self._factory, self._sign = transport_factory, sign_rs256
        self.clock, self._sleep, self._key = clock, sleep, webhook_key
        self.released = True
        self._temp = None
        self.path = None

    def __enter__(self):
        require(self._temp is None)
        self._temp = TemporaryDirectory(prefix="repotiles-pilot-")
        self.path = Path(self._temp.name) / "pilot.sqlite3"
        return self

    def __exit__(self, *args):
        self._temp.cleanup()
        self.path = None

    def _binding(self):
        t = self.target
        return t.app_id, t.owner_id, t.installation_id, t.repo_id, t.name, t.visibility

    def _init(self):
        require(self.path is not None)
        if not self.path.exists():
            store.migrate(self.path)
            with store.database(self.path, existing=True) as db, store.transaction(db, write=True):
                db.execute("""CREATE TABLE pilot_target(
                    app INTEGER, owner INTEGER, installation INTEGER, repo INTEGER PRIMARY KEY,
                    name TEXT, visibility TEXT, blocked INTEGER DEFAULT 0, retry_at INTEGER DEFAULT 0)""")
                db.execute("INSERT INTO pilot_target(app,owner,installation,repo,name,visibility) "
                           "VALUES(?,?,?,?,?,?)", self._binding())

    def _check(self, db):
        row = db.execute("SELECT * FROM pilot_target").fetchone()
        require(row and tuple(row)[:6] == self._binding() and not row["blocked"])
        p = db.execute("SELECT * FROM projects WHERE repo=?", (self.target.repo_id,)).fetchone()
        if p:
            require(p["enabled"] and p["installation_id"] == self.target.installation_id
                    and p["full_name"] == self.target.name)
        if row["retry_at"] > self.clock():
            raise SourceError("호출 제한 대기 중입니다.", retry_after=row["retry_at"]-self.clock())

    @contextmanager
    def _access(self, db, *, history):
        if db is not None:
            self._check(db)
        api = GitHub(self.target, self._factory(), self._sign, history=history,
                     clock=self.clock, sleep=self._sleep)
        try:
            with api:
                yield api
        except Denied:
            if db is not None:
                with store.transaction(db, write=True):
                    db.execute("UPDATE pilot_target SET blocked=1")
                    queue.revoke(db, self.target.repo_id, self.clock())
            raise
        except SourceError as error:
            if db is not None and error.retry_after:
                db.execute("UPDATE pilot_target SET retry_at=?", (self.clock()+error.retry_after,))
            raise
        finally:
            self.released = api.released

    def connect(self):
        """No seed, database creation, branch read, or commit read."""
        require(self.path is not None)
        if self.path.exists():
            with store.database(self.path, existing=True) as db, self._access(db, history=False) as api:
                api.metadata(self.target.repo_id)
        else:
            with self._access(None, history=False) as api:
                api.metadata(self.target.repo_id)
        return dict(scope="metadata", repositories=1, requests=api.requests, released=self.released)

    def collect(self, *, max_pages=None):
        self._init()
        t = self.target
        with store.database(self.path, existing=True) as db, self._access(db, history=True) as api:
            run = collector.collect_from(
                db, t.repo_id, api, installation_id=t.installation_id,
                day=datetime.fromtimestamp(self.clock(), ZoneInfo("Asia/Seoul")).date(),
                max_pages=max_pages, prepare=partial(verify.prepare, api), clock=self.clock)
            added = db.execute("SELECT count(*) FROM commits WHERE first_run=?", (run["id"],)).fetchone()[0]
        if run["status"] != "complete":
            return dict(status=run["status"], pages=run["pages"], released=self.released)
        return dict(status="verified", **self.summary(), added=added, released=self.released)

    def summary(self):
        require(self.path is not None and self.path.exists())
        with store.database(self.path, existing=True) as db, store.transaction(db):
            self._check(db)
            repo = self.target.repo_id
            p = queue.project(db, repo)
            require(p["active_version"] and p["active_run"])
            branches, heads = db.execute("SELECT count(*),count(DISTINCT head) FROM branches "
                                          "WHERE run=? AND verifying=0", (p["active_run"],)).fetchone()
            unique = db.execute("SELECT count(*) FROM commits WHERE repo=? AND first_run<=?",
                                (repo, p["active_run"])).fetchone()[0]
            team, unknown = db.execute("""
                SELECT coalesce(sum(amount),0), coalesce(sum(amount) FILTER (WHERE author_id=0),0)
                FROM daily_activity WHERE repo=? AND version=? AND is_merge=0 AND is_bot=0
            """, (repo, p["active_version"])).fetchone()
            return dict(branches=branches, heads=heads, unique=unique, team=team, unknown=unknown)

    def deliver(self, raw, signature, delivery, event="push"):
        """In-process fixture entry only. Binding is independent of the payload."""
        require(self.path and self.path.exists() and isinstance(self._key, bytes) and self._key)
        binding = self.target.installation_id, self.target.repo_id
        return hooks.receive(self.path, raw, signature, delivery, event,
                             at=self.clock(), key=self._key, binding=binding)

    def work_once(self):
        require(self.path and self.path.exists())
        with store.database(self.path, existing=True) as db:
            with store.transaction(db, write=True):
                self._check(db)
                job = queue.claim(db, self.clock())
            if not job:
                return None
            try:
                with self._access(db, history=True) as api:
                    require(job["repo"] == self.target.repo_id)
                    Reconcile(db, job, api, self.clock, None, get_revision=None, branch_size=100,
                              before_publish=api.recheck, aggregate=verify.publish_checked).run()
            except queue.LostLease:
                self._check(db)
                raise
            except Denied:
                raise
            except SourceError as error:
                with store.transaction(db, write=True):
                    if db.execute("SELECT status FROM jobs WHERE id=?", (job["id"],)).fetchone()[0] == "running":
                        queue.fail(db, job, error, self.clock())
                raise
            return job["id"]
