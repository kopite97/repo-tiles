"""Queues, registration fences and the aggregate read boundary. No GitHub calls here."""

from datetime import datetime, timedelta
import json
from pathlib import Path
import secrets
from zoneinfo import ZoneInfo

from h2 import registry
from tiles.commits import SourceError

POLL = 900
LEASE = 90
LIMIT = 5
ZONE = ZoneInfo("Asia/Seoul")


class Stale(Exception):
    """The registration, claim or isolated restore no longer permits this operation."""


class PendingRelease(SourceError):
    """Only this source must wait for an unconfirmed token to expire."""


def require(value):
    if not value:
        raise Stale


def initialize(path, config):
    registry.migrate(path, config)
    with registry.connection(path) as db:
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='h3'").fetchone():
            db.executescript(
                "BEGIN EXCLUSIVE;\n" + Path(__file__).with_name("001.sql").read_text("utf8")
            )
            db.commit()
        active(db)
        require(
            not db.execute("""SELECT 1 FROM repositories r LEFT JOIN sources s USING(repo)
                                  WHERE s.repo IS NULL OR r.generation<>s.generation""").fetchone()
        )


def active(db):
    require(db.execute("SELECT 1 FROM h3 WHERE schema_version=1 AND frozen=0").fetchone())


def revoke_user(db, uid, now, *, rid=None):
    """Apply a user revocation without revoking the installation's other administrators."""
    if rid is None:
        db.execute("INSERT INTO revoked(uid) VALUES(?)", (uid,))
    rows = db.execute(
        """SELECT repo,role FROM memberships WHERE uid=? AND (? IS NULL OR repo=?)""", (uid, rid, rid)
    ).fetchall()
    for row in rows:
        repo = row["repo"]
        if row["role"] == "suspended":
            continue
        if row["role"] == "invited":
            db.execute("DELETE FROM memberships WHERE repo=? AND uid=?", (repo, uid))
        else:
            db.execute("UPDATE memberships SET role='suspended' WHERE uid=? AND repo=?", (uid, repo))
            registry.cancel_invitations(db, repo, uid)
        last = not db.execute(
            "SELECT 1 FROM memberships WHERE repo=? AND role='admin'", (repo,)
        ).fetchone()
        if last:
            db.execute("UPDATE repositories SET status='held' WHERE repo=?", (repo,))
        version = registry.bump(db, repo, fence=last)
        registry.record(db, now, None, "revoked", repo, uid, version)


def hold(db, iid, now, *, rid=None, reason="scope"):
    """Only a fresh H2 administrator proof and explicit restoration can start another generation."""
    rows = db.execute(
        """SELECT repo FROM repositories WHERE installation=? AND status='registered'
                         AND (? IS NULL OR repo=?)""",
        (iid, rid, rid),
    ).fetchall()
    for (repo,) in rows:
        db.execute("DELETE FROM memberships WHERE repo=? AND role='invited'", (repo,))
        db.execute("UPDATE memberships SET role='suspended' WHERE repo=?", (repo,))
        db.execute("UPDATE repositories SET status='held' WHERE repo=?", (repo,))
        version = registry.bump(db, repo, fence=True)
        registry.record(db, now, None, reason, repo, version=version)


def enqueue(db, repo, generation, kind, now, head=None):
    return db.execute(
        """INSERT INTO work(repo,generation,kind,head,created,due)
                         VALUES(?,?,?,?,?,?)""",
        (repo, generation, kind, head, now, now),
    ).lastrowid


def collectible(db, repo, generation):
    return not registry.managed(db) or bool(db.execute(
        "SELECT 1 FROM h6_collectible WHERE repo=? AND generation=?", (repo,generation)).fetchone())


def schedule(db, now, startup):
    active(db)
    if registry.managed(db):
        db.execute("""UPDATE work SET status='cancelled',lease=NULL,until=NULL
                   WHERE status IN ('queued','running','failed') AND NOT EXISTS
                   (SELECT 1 FROM h6_collectible c WHERE c.repo=work.repo AND c.generation=work.generation)""")
        if not db.execute("SELECT 1 FROM h6_live").fetchone():
            db.execute("UPDATE h3 SET beat=NULL")
            return
    db.execute("UPDATE h3 SET beat=?", (now,))
    if startup:
        db.execute("""UPDATE sources SET failure='starting'
                      WHERE checked IS NOT NULL AND failure IS NULL""")
    db.execute(
        """UPDATE work SET status='queued',lease=NULL,until=NULL
                  WHERE status='running' AND until<=?""",
        (now,),
    )
    rows = db.execute(
        """SELECT s.* FROM sources s JOIN repositories r USING(repo,generation)
                         WHERE r.status='registered' AND (s.next_poll<=? OR ?)
                         ORDER BY s.repo""",
        (now, startup),
    ).fetchall()
    for row in rows:
        repo, gen = row["repo"], row["generation"]
        if not collectible(db, repo, gen):
            continue
        if registry.managed(db) and db.execute(
                "SELECT count(*) FROM work WHERE status IN ('queued','running','failed')").fetchone()[0] >= 128:
            break
        if not db.execute(
            """SELECT 1 FROM work WHERE repo=? AND generation=?
                             AND kind IN ('poll','full') AND status IN ('queued','running','failed')""",
            (repo, gen),
        ).fetchone():
            enqueue(db, repo, gen, "full" if row["checked"] is None else "poll", now)
        db.execute("UPDATE sources SET next_poll=? WHERE repo=?", (now + POLL, repo))


def claim(db, now, startup=False):
    schedule(db, now, startup)
    row = db.execute(
        """SELECT w.*,r.owner,r.installation,r.full_name,r.kind AS account_type,
                               r.visibility,s.storage,s.initialized
        FROM work w JOIN repositories r USING(repo,generation) JOIN sources s USING(repo,generation)
        LEFT JOIN cooldown c ON c.installation=r.installation
        WHERE w.status='queued' AND w.due<=? AND coalesce(c.retry_at,0)<=?
          AND r.status='registered' AND (s.checked IS NOT NULL OR w.kind='full')
          AND NOT EXISTS(SELECT 1 FROM work a WHERE a.status='running'
                         AND (a.repo=w.repo OR (a.kind='full' AND w.kind='full')))
          AND NOT EXISTS(SELECT 1 FROM work b WHERE b.repo=w.repo AND b.status='failed')
          AND NOT EXISTS(SELECT 1 FROM work p WHERE p.repo=w.repo AND p.id<w.id AND p.status='queued'
                         AND (w.kind<>'full' OR p.kind='full') AND (s.checked IS NOT NULL OR p.kind='full'))
        ORDER BY w.turn,w.due,w.id LIMIT 1""",
        (now, now),
    ).fetchone()
    if not row:
        return None
    key = secrets.token_hex(16)
    db.execute("UPDATE h3 SET sequence=sequence+1")
    db.execute(
        """UPDATE work SET status='running',lease=?,until=?,turn=(SELECT sequence FROM h3)
                  WHERE id=?""",
        (key, now + LEASE, row["id"]),
    )
    return dict(row, lease=key)


def renew(db, job, now):
    active(db)
    require(collectible(db, job["repo"], job["generation"]))
    require(
        db.execute(
            """UPDATE work SET until=? WHERE id=? AND generation=? AND status='running'
                          AND lease=? AND until>? AND EXISTS(
                          SELECT 1 FROM repositories r JOIN sources s USING(repo,generation)
                          WHERE r.repo=work.repo AND r.generation=work.generation
                          AND r.status='registered' AND s.storage=?)""",
            (now + LEASE, job["id"], job["generation"], job["lease"], now, job["storage"]),
        ).rowcount
    )
    db.execute("UPDATE h3 SET beat=?", (now,))


def finish(db, job, now, version, totals, name):
    renew(db, job, now)
    db.execute("UPDATE work SET status='done',lease=NULL,until=NULL WHERE id=?", (job["id"],))
    db.execute(
        """UPDATE sources SET checked=?,version=?,totals=?,failure=NULL,initialized=1 WHERE repo=?""",
        (now, version, json.dumps(totals, sort_keys=True), job["repo"]),
    )
    db.execute("UPDATE repositories SET full_name=? WHERE repo=?", (name, job["repo"]))


def postpone(db, job, now, error=None):
    renew(db, job, now)
    attempts, due, status = job["attempts"], now, "queued"
    if error is not None:
        until = max(now + error.retry_after, error.reset_at)
        if isinstance(error, PendingRelease):
            due, reason = until, "release"
        elif until > now:
            db.execute(
                """INSERT INTO cooldown VALUES(?,?) ON CONFLICT(installation)
                          DO UPDATE SET retry_at=max(retry_at,excluded.retry_at)""",
                (job["installation"], until),
            )
            due, reason = until, "limited"
        else:
            attempts += 1
            if attempts >= LIMIT:
                status = "failed"
            due, reason = now + 2**attempts, "failed" if status == "failed" else "retry"
        db.execute("UPDATE sources SET failure=? WHERE repo=?", (reason, job["repo"]))
    db.execute(
        """UPDATE work SET status=?,attempts=?,due=?,lease=NULL,until=NULL
                  WHERE id=?""",
        (status, attempts, due, job["id"]),
    )


def snapshot(db, repo, now):
    """Call within the authorized reader's transaction. No source names, IDs or raw records."""
    row = db.execute(
        """SELECT s.*,h.beat,h.frozen,r.status AS registration,c.retry_at,
                       (SELECT min(created) FROM work w WHERE w.repo=s.repo
                        AND w.status IN ('running','queued','failed')) AS oldest
                       FROM sources s JOIN repositories r USING(repo,generation)
                       JOIN h3 h ON h.slot=1 LEFT JOIN cooldown c ON c.installation=r.installation
                       WHERE s.repo=?""",
        (repo,),
    ).fetchone()
    if not row or row["frozen"] or row["registration"] != "registered":
        return {"state": "held"}
    checked = row["checked"]
    info = {"checked": checked, "version": row["version"], "pending": row["oldest"] is not None}
    if row["failure"] == "failed":
        return dict(info, state="failed")
    if row["retry_at"] and row["retry_at"] > now:
        return dict(info, state="limited", retry_at=row["retry_at"])
    if row["failure"] == "starting":
        return dict(info, state="collecting")
    if row["failure"]:
        return dict(info, state="retry")
    if row["beat"] is None or not 0 <= now - row["beat"] <= 90:
        return dict(info, state="offline")
    if row["oldest"] is not None and now - row["oldest"] > 300:
        return dict(info, state="delayed")
    if checked is None:
        return dict(info, state="collecting")
    if not 0 <= now - checked <= 990 or row["totals"] is None:
        return dict(info, state="stale")
    today = datetime.fromtimestamp(now, ZONE).date()
    totals = json.loads(row["totals"])
    counts = [totals.get((today - timedelta(days=i)).isoformat(), 0) for i in range(364, -1, -1)]
    return dict(
        info, state="ready" if row["version"] else "empty", today=today.isoformat(), counts=counts
    )
