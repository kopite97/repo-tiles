"""Reconcile signed push tips and current branch tips against the published Git DAG."""
from contextlib import contextmanager
import json

from . import queue
from .collector import _refs, _save_commit
from .mock import ZERO
from .rollup import collected
from .source import Commit, SourceError
from .store import now, transaction

BRANCH_SIZE = 2
HISTORY_SIZE = 100


def revision(db, repo):
    return db.execute("SELECT max(seq) FROM mock_events WHERE repo=?", (repo,)).fetchone()[0]


def _staged(db, job_id):
    return {r["sha"]: Commit(r["sha"], r["author_id"], r["authored_utc"], r["tree_sha"],
                             tuple(json.loads(r["parents"])), bool(r["is_bot"]))
            for r in db.execute("SELECT * FROM job_stage WHERE job_id=?", (job_id,))}


def _walk(tips, known, staged):
    """Follow every parent, including merge sides. Only published history is a boundary."""
    todo, visited, missing = list(tips), set(), set()
    while todo:
        sha = todo.pop()
        if sha in known or sha in visited:
            continue
        if sha not in staged:
            missing.add(sha)
            continue
        visited.add(sha)
        todo.extend(staged[sha].parents)
    return visited, missing


class Reconcile:
    def __init__(self, db, job, source, clock, expected_revision, *,
                 before_publish=None, aggregate=collected, get_revision=revision,
                 branch_size=BRANCH_SIZE):
        self.db, self.job, self.source, self.clock = db, job, source, clock
        self.repo, self.id = job["repo"], job["id"]
        self.expected_revision = expected_revision
        self.before_publish = before_publish
        self.aggregate = aggregate
        self.get_revision = get_revision
        self.branch_size = branch_size
        self.project = queue.project(db, self.repo)
        self.name = self.project["full_name"]
        self.known = set()
        self.staged = _staged(db, self.id)
        saved = db.execute("SELECT sha FROM job_targets WHERE job_id=?", (self.id,))
        self.lookup(self.staged.values(), (row[0] for row in saved))
        self.branch_pages = 0

    def lookup(self, commits=(), tips=()):
        # Resolve only the page and its immediate parents, not the entire stored history.
        candidates = set(tips)
        for c in commits:
            candidates.add(c.sha)
            candidates.update(c.parents)
        unseen = list(candidates - self.known)
        for offset in range(0, len(unseen), 400):
            chunk = unseen[offset:offset+400]
            marks = ",".join("?" for _ in chunk)
            rows = self.db.execute(f"""
                SELECT c.sha FROM commits c JOIN runs r ON c.first_run=r.id
                WHERE c.repo=? AND c.first_run<=? AND r.status='complete' AND c.sha IN ({marks})
            """, (self.repo, self.project["active_run"], *chunk))
            self.known.update(row[0] for row in rows)

    @contextmanager
    def checkpoint(self):
        with transaction(self.db, write=True):
            queue.renew(self.db, self.job, self.clock())
            yield

    def heartbeat(self):
        with transaction(self.db, write=True):
            queue.renew(self.db, self.job, self.clock())

    def branches(self):
        refs, page = {}, 1
        while page:
            self.heartbeat()
            rows, page = self.source.branches(self.name, page, self.branch_size)
            self.branch_pages += 1
            for name, head in rows:
                if name in refs:
                    raise SourceError("브랜치 목록이 변경되어 다시 확인합니다.")
                refs[name] = head
        return refs

    def history(self, target):
        head, page = target["sha"], target["next_page"]
        _, missing = _walk([head], self.known, self.staged)
        if not missing:
            with self.checkpoint():
                self.db.execute("UPDATE job_targets SET next_page=NULL WHERE job_id=? AND sha=?",
                                (self.id, head))
            return
        while page:
            self.heartbeat()
            rows, cursor = self.source.commits(self.name, head, page, HISTORY_SIZE)
            self.lookup(rows)
            new = []
            for c in rows:
                if c.sha in self.known:
                    continue
                if c.sha not in self.staged:
                    new.append(c)
                    self.staged[c.sha] = c
                elif self.staged[c.sha] != c:
                    raise SourceError("동일한 SHA에 서로 다른 커밋 정보가 있습니다.")
            # A known SHA early in the page does not close other parents.
            _, missing = _walk(missing, self.known, self.staged)
            if not missing:
                cursor = None
            elif cursor is None:
                # A previous page may have silently omitted an ancestor. Recheck the
                # same immutable tip from the beginning; retain already staged objects.
                if page > 1:
                    with self.checkpoint():
                        self.db.execute("""UPDATE job_targets SET next_page=1,received=0
                                           WHERE job_id=? AND sha=?""", (self.id, head))
                raise SourceError("이력에서 부모 커밋을 찾지 못했습니다.")
            with self.checkpoint():
                self.db.executemany("""
                    INSERT INTO job_stage(job_id,sha,author_id,authored_utc,tree_sha,parents,is_bot)
                    VALUES(?,?,?,?,?,?,?)
                """, ((self.id, c.sha, c.author_id, c.authored_utc, c.tree,
                       json.dumps(c.parents), c.bot) for c in new))
                self.db.execute("""UPDATE job_targets SET next_page=?,received=received+?
                                   WHERE job_id=? AND sha=?""", (cursor, len(rows), self.id, head))
                self.db.execute("UPDATE jobs SET pages=pages+1,received=received+? WHERE id=?",
                                (len(rows), self.id))
            page = cursor

    def run(self):
        refs = self.branches()
        for _ in range(3):
            # Retain every observed tip across branch deletion, force push or a restart.
            tips = dict.fromkeys([self.job["head"], *refs.values()])
            self.lookup(tips=tips)
            with self.checkpoint():
                self.db.executemany("""
                    INSERT INTO job_targets(job_id,sha,next_page) VALUES(?,?,1)
                    ON CONFLICT(job_id,sha) DO NOTHING
                """, ((self.id, head) for head in tips if head and head != ZERO))
            for target in self.db.execute("""
                SELECT * FROM job_targets WHERE job_id=? AND next_page IS NOT NULL
                ORDER BY rowid
            """, (self.id,)).fetchall():
                self.history(target)
            checked = self.branches()
            if checked == refs:
                if self.before_publish:
                    self.before_publish()
                self.publish(refs)
                return
            refs = checked
        raise SourceError("브랜치 변경이 계속되어 잠시 후 다시 대조합니다.")

    def publish(self, refs):
        db, repo = self.db, self.repo
        targets = dict(db.execute("SELECT sha,received FROM job_targets WHERE job_id=?", (self.id,)))
        reachable, missing = _walk(targets, self.known, self.staged)
        if missing or not set(refs.values()) <= targets.keys():
            raise SourceError("끝점의 모든 이력을 확인하지 못했습니다.")
        with self.checkpoint():
            project = queue.project(db, repo)
            if (project["active_run"] != self.project["active_run"]
                    or (self.get_revision and self.get_revision(db, repo) != self.expected_revision)
                    or db.execute("SELECT 1 FROM runs WHERE repo=? AND status<>'complete'", (repo,)).fetchone()):
                raise SourceError("대조 중 저장소가 변경되어 재확인합니다.")
            added, instant = 0, self.clock()
            if reachable or _refs(db, project["active_run"]) != refs:
                stamp = now()
                rid = db.execute("""
                    INSERT INTO runs(repo,status,phase,branch_size,history_size,pages,history_pages,
                                     received,started,updated)
                    SELECT repo,'complete','done',?,?,pages+?,pages,received,?,? FROM jobs WHERE id=?
                """, (self.branch_size, HISTORY_SIZE, self.branch_pages, stamp, stamp, self.id)).lastrowid
                added = sum(_save_commit(db, repo, rid, self.staged[s]) for s in reachable)
                db.executemany("INSERT INTO branches(repo,run,ref,head,verifying) VALUES(?,?,?,?,0)",
                               ((repo, rid, ref, head) for ref, head in refs.items()))
                db.executemany("INSERT INTO heads(repo,run,sha,received) VALUES(?,?,?,?)",
                               ((repo, rid, sha, n) for sha, n in targets.items()))
                db.execute("UPDATE projects SET active_run=?,last_success=? WHERE repo=?",
                           (rid, stamp, repo))
                self.aggregate(db, repo)
            db.execute("UPDATE projects SET last_check=? WHERE repo=?", (instant, repo))
            db.execute("""UPDATE jobs SET status='done',error=NULL,owner=NULL,lease_until=NULL,
                          added=?,updated=? WHERE id=?""", (added, instant, self.id))
            db.execute("DELETE FROM job_stage WHERE job_id=?", (self.id,))
