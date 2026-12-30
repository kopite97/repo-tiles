"""Single worker, durable claims, no database write lock during GitHub requests."""
from contextlib import contextmanager, nullcontext
import random
import secrets
import shutil
from threading import Event, Thread

from github_pilot.contract import Denied, ReleasePending
from tiles.commits import SourceError
from . import store
from .collection import Collection, Mismatch
from .config import Unsafe, check
from .github import Client

LEASE = 30
HEARTBEAT = 8
MAX_ATTEMPTS = 5


class Stopped(Exception):
    pass


def schedule(db, at, *, startup=False, full=False):
    state = db.execute("SELECT * FROM state").fetchone()
    if full or startup or state["next_poll"] <= at:
        store.enqueue(db, "full" if full or not state["version"] else "poll", at)
        db.execute("UPDATE state SET next_poll=?", (at+store.POLL,))


def resume(cfg, *, held=False):
    with store.database(cfg, held=held) as db, store.write(db):
        store.guard(db, cfg, held=held)
        check(db.execute("""UPDATE jobs SET attempts=0,status='queued',due=?
                            WHERE status='failed'""", (store.now(),)).rowcount)


def claim(db, at):
    db.execute("UPDATE state SET beat=?", (at,))
    db.execute("DELETE FROM outstanding WHERE expires<=?", (at,))
    db.execute("""UPDATE jobs SET status=CASE WHEN attempts>=? THEN 'failed' ELSE 'queued' END,
                  lease=NULL,until=NULL WHERE status='running' AND until<=?""", (MAX_ATTEMPTS, at))
    row = db.execute("""SELECT id FROM jobs,state WHERE status='queued' AND due<=? AND retry_at<=?
                        AND (version>0 OR kind='full') AND NOT EXISTS(
                            SELECT 1 FROM jobs WHERE status='running')
                        ORDER BY (kind='full') DESC,due,id LIMIT 1""", (at, at)).fetchone()
    if not row:
        return None
    return db.execute("""UPDATE jobs SET status='running',attempts=attempts+1,lease=?,until=?
                         WHERE id=? RETURNING *""", (secrets.token_hex(16), at+LEASE, row[0])).fetchone()


def renew(db, cfg, held, job, at):
    store.guard(db, cfg, held=held)
    check(db.execute("""UPDATE jobs SET until=? WHERE id=? AND lease=? AND until>?""",
                     (at+LEASE, job["id"], job["lease"], at)).rowcount)
    db.execute("UPDATE state SET beat=?", (at,))


@contextmanager
def heartbeat(cfg, held, job, clock):
    """A blocked read must not silently expire a lease. Never revive a lost one."""
    done, lost = Event(), Event()

    def tick():
        try:
            while not done.wait(HEARTBEAT):
                with store.database(cfg, held=held) as db, store.write(db):
                    renew(db, cfg, held, job, clock())
        except (OSError, Unsafe, store.sql.Error):
            lost.set()

    thread = Thread(target=tick, daemon=True)
    thread.start()
    try:
        yield lost
    finally:
        done.set()
        thread.join()


def fail(db, job, exc, at):
    kind = ("verification" if isinstance(exc, Mismatch) else
            "release" if isinstance(exc, ReleasePending) else "github")
    store.alert(db, kind, at)
    failed = job["attempts"] >= MAX_ATTEMPTS
    if job["kind"] in ("poll", "full") and job["attempts"] == 2:
        store.alert(db, "repeated_reconciliation", at)
    until = max(at+exc.retry_after, exc.reset_at)
    db.execute("UPDATE state SET authorized=NULL,retry_at=max(retry_at,?)", (until,))
    delay = 2**job["attempts"]
    due = until if until > at else at+delay+random.randint(0, delay//2)
    db.execute("UPDATE jobs SET status=?,due=?,lease=NULL,until=NULL WHERE id=?",
               ("failed" if failed else "queued", due, job["id"]))


def step(cfg, sign, *, startup=False, full=False, held=False, clock=store.now, stopping=None):
    with store.database(cfg, held=held) as db:
        with store.write(db):
            store.guard(db, cfg, held=held)
            if shutil.disk_usage(cfg.data).free < store.LOW_DISK:
                store.alert(db, "disk", clock())
                return False
            schedule(db, clock(), startup=startup, full=full)
            job = claim(db, clock())
        if not job:
            return False

        def pulse():
            check(not lost.is_set())
            if stopping and stopping.is_set():
                raise Stopped
            with nullcontext() if db.in_transaction else store.write(db):
                renew(db, cfg, held, job, clock())

        try:
            with heartbeat(cfg, held, job, clock) as lost:
                with Client(cfg, sign, db, clock, pulse) as api:
                    work = Collection(db, job, api, pulse)
                    work.prepare()
            # A failed token release, a revoked installation or a lost lease prevents publication.
            with store.write(db):
                pulse()
                work.publish(clock())
        except Denied:
            with store.write(db):
                store.block(db, cfg, clock())
            raise
        except Stopped:
            with store.write(db):
                renew(db, cfg, held, job, clock())
                db.execute("""UPDATE jobs SET status='queued',lease=NULL,until=NULL,attempts=attempts-1
                              WHERE id=?""", (job["id"],))
            return False
        except SourceError as exc:
            with store.write(db):
                renew(db, cfg, held, job, clock())
                fail(db, job, exc, clock())
            return False
        return True


def run(cfg, stop):
    sign = cfg.signer()
    with store.lock(cfg, "worker"):
        try:
            startup = True
            while not stop.is_set():
                done = step(cfg, sign, startup=startup, stopping=stop)
                startup = False
                stop.wait(0.1 if done else 3)
        finally:
            with store.database(cfg) as db:
                db.execute("UPDATE state SET beat=NULL")
