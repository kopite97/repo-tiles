"""Durable queue. Every mutation runs inside the caller's short write transaction."""
import random
import secrets
import time

from .source import SourceError

POLL_SECONDS = 900
LEASE_SECONDS = 30
MAX_ATTEMPTS = 5


class LostLease(Exception):
    pass


def timestamp():
    return int(time.time())


def project(db, repo):
    row = db.execute("SELECT * FROM projects WHERE repo=? AND enabled=1", (repo,)).fetchone()
    if not row:
        raise LookupError("수집 가능한 모의 저장소가 없습니다.")
    return row


def enqueue(db, repo, kind, at, ref="", head="", fault=None):
    project(db, repo)
    active = db.execute("""
        SELECT id FROM jobs WHERE repo=? AND ref=? AND head=?
        AND status IN ('queued','running','retry')
    """, (repo, ref, head)).fetchone()
    if active:
        return active["id"]
    return db.execute("""
        INSERT INTO jobs(repo,kind,ref,head,created,updated,next_run,status,mock_fault)
        VALUES(?,?,?,?,?,?,?,'queued',?)
    """, (repo, kind, ref, head, at, at, at, fault)).lastrowid


def schedule(db, at):
    for repo, in db.execute("""
        SELECT repo FROM projects WHERE enabled=1 AND active_run IS NOT NULL AND next_poll<=?
    """, (at,)).fetchall():
        enqueue(db, repo, "poll", at)
        db.execute("UPDATE projects SET next_poll=? WHERE repo=?", (at + POLL_SECONDS, repo))


def retry(db, job_id, at):
    job = db.execute("SELECT * FROM jobs WHERE id=? AND status='failed'", (job_id,)).fetchone()
    if not job:
        raise ValueError("실패한 작업만 재개할 수 있습니다.")
    project(db, job["repo"])
    if db.execute("""SELECT 1 FROM jobs WHERE repo=? AND ref=? AND head=?
                     AND status IN ('queued','running','retry')""",
                  (job["repo"], job["ref"], job["head"])).fetchone():
        raise ValueError("같은 대상의 작업이 이미 대기 중입니다.")
    db.execute("""UPDATE jobs SET status='queued',error=NULL,attempts=0,next_run=?,updated=?,
                  mock_fault=NULL WHERE id=?""", (at, at, job_id))


def revoke(db, repo, at):
    db.execute("UPDATE projects SET enabled=0 WHERE repo=?", (repo,))
    db.execute("""UPDATE jobs SET status='cancelled',owner=NULL,lease_until=NULL,updated=?
                  WHERE repo=? AND status NOT IN ('done','cancelled')""", (at, repo))
    db.execute("""DELETE FROM job_stage WHERE job_id IN
                  (SELECT id FROM jobs WHERE repo=? AND status='cancelled')""", (repo,))


def claim(db, at):
    schedule(db, at)
    db.execute("""UPDATE jobs SET status='failed',owner=NULL,lease_until=NULL,updated=?,
                  error='작업 점유가 반복해서 만료되었습니다. 마지막 저장 지점에서 재개하세요.'
                  WHERE status='running' AND lease_until<=? AND attempts>=?""",
               (at, at, MAX_ATTEMPTS))
    # A paused full scan owns its unpublished commit rows until the user resumes it.
    row = db.execute("""
        SELECT j.id FROM jobs j JOIN projects p ON j.repo=p.repo
        WHERE p.enabled=1 AND p.active_run IS NOT NULL AND p.limited_until<=?
          AND NOT EXISTS(SELECT 1 FROM runs r WHERE r.repo=p.repo AND r.status<>'complete')
          AND ((j.status='running' AND j.lease_until<=?) OR
            (j.status IN ('queued','retry') AND j.next_run<=? AND NOT EXISTS(
              SELECT 1 FROM jobs b WHERE b.repo=j.repo AND b.status='running')))
        ORDER BY (j.status='running') DESC,j.next_run,j.id LIMIT 1
    """, (at, at, at)).fetchone()
    if not row:
        return None
    return db.execute("""
        UPDATE jobs SET status='running',owner=?,lease_until=?,attempts=attempts+1,updated=?
        WHERE id=? RETURNING *
    """, (secrets.token_hex(16), at+LEASE_SECONDS, at, row["id"])).fetchone()


def renew(db, job, at):
    changed = db.execute("""
        UPDATE jobs SET updated=?,lease_until=? WHERE id=? AND owner=? AND lease_until>?
        AND status='running' AND EXISTS (SELECT 1 FROM projects WHERE repo=jobs.repo AND enabled=1)
    """, (at, at+LEASE_SECONDS, job["id"], job["owner"], at))
    if not changed.rowcount:
        raise LostLease


def fail(db, job, error: SourceError, at):
    renew(db, job, at)
    deadline = max(at+error.retry_after, error.reset_at)
    if deadline > at:
        db.execute("UPDATE projects SET limited_until=max(limited_until,?) WHERE repo=?",
                   (deadline, job["repo"]))
    else:
        delay = min(300, 2 ** min(job["attempts"], 9))
        deadline = at + delay + random.randint(0, delay//2)
    status = "failed" if job["attempts"] >= MAX_ATTEMPTS else "retry"
    db.execute("""UPDATE jobs SET status=?,error=?,next_run=?,owner=NULL,lease_until=NULL
                  WHERE id=?""", (status, str(error), deadline, job["id"]))


def overview(db, repo, at):
    p = project(db, repo)
    pending, oldest, failed = db.execute("""
        SELECT count(*) FILTER (WHERE status IN ('queued','retry','running')),
               min(created) FILTER (WHERE status IN ('queued','retry','running')),
               count(*) FILTER (WHERE status='failed') FROM jobs WHERE repo=?
    """, (repo,)).fetchone()
    recent = [dict(row) for row in db.execute("""
        SELECT id,kind,ref,head,status,attempts,next_run,updated,error,pages,added,received,
            (SELECT action FROM deliveries WHERE job_id=j.id LIMIT 1) AS action,
            (SELECT next_page FROM job_targets t WHERE t.job_id=j.id
             AND next_page IS NOT NULL ORDER BY t.rowid LIMIT 1) AS next_page
        FROM jobs j WHERE repo=? AND (status NOT IN ('done','cancelled') OR id IN
            (SELECT id FROM jobs WHERE repo=? AND status='done' ORDER BY updated DESC,id DESC LIMIT 4))
        ORDER BY (status='failed') DESC,(status='done'),updated DESC,id DESC
    """, (repo, repo))]
    return dict(pending=pending, failed=failed, oldest=0 if oldest is None else max(0, at-oldest),
                nextPoll=p["next_poll"], lastCheck=p["last_check"], limitedUntil=p["limited_until"],
                jobs=recent)
