"""Durable 100/97 reads of fixed tips, followed by a single atomic publication."""
from collections import Counter
from datetime import UTC, datetime
from graphlib import CycleError, TopologicalSorter
from hashlib import sha256
import json
from zoneinfo import ZoneInfo

from tiles.commits import Commit, SourceError, sha
from . import store

EMPTY = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


class Mismatch(SourceError):
    pass


def verify(ok):
    if not ok:
        raise Mismatch("History or aggregate mismatch.")


def verify_graph(graph):
    try:
        TopologicalSorter({k: c.parents for k, c in graph.items()}).prepare()
    except CycleError:
        raise Mismatch("Invalid ancestry.") from None


def stored(rows):
    return {r["sha"]: Commit(r["sha"], r["author"], r["authored"], r["tree"],
                             tuple(json.loads(r["parents"])), bool(r["bot"])) for r in rows}


def values(c):
    return c.sha, c.author_id, c.authored_utc, c.tree, json.dumps(c.parents), c.bot


def walk(head, graph, boundary):
    """Follow both merge parents. A known object only closes its own ancestry."""
    stack, found, missing = [head], set(), set()
    while stack:
        key = stack.pop()
        if key in boundary or key in found:
            continue
        if key not in graph:
            missing.add(key)
        else:
            found.add(key)
            stack.extend(graph[key].parents)
    return found, missing


def reachable(heads, graph):
    current = set()
    for head in set(heads):
        found, missing = walk(head, graph, current)
        verify(not missing)
        current.update(found)
    return len(current)


def independent(row, saved):
    """Compare raw fields without parsing through the 100-item importer's mapper."""
    try:
        key = row["sha"]
        c = saved[key]
        meta, author = row["commit"], row["author"]
        authored = datetime.fromisoformat(meta["author"]["date"])
        verify(authored.tzinfo and authored.astimezone(UTC).isoformat() == c.authored_utc
               and c.tree == meta["tree"]["sha"]
               and c.parents == tuple(p["sha"] for p in row["parents"])
               and ((author is None and c.author_id is None)
                    or (type(author["id"]) is int and author["id"] == c.author_id))
               and bool(author and author["type"] == "Bot") == c.bot)
        return key
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        raise Mismatch("Invalid verification page.") from None


def classify(c, graph, zone):
    day = datetime.fromisoformat(c.authored_utc).astimezone(zone).date().isoformat()
    before = graph[c.parents[0]].tree if c.parents else EMPTY
    return day, not c.bot and len(c.parents) <= 1 and c.tree != before


def audit(db):
    """Also used on an offline copy. Recount each author independently of daily rows."""
    state = db.execute("SELECT * FROM state").fetchone()
    zone = ZoneInfo(state["timezone"])
    graph = stored(db.execute("SELECT * FROM commits"))
    verify(bool(graph) == bool(state["version"]))
    verify(bool(db.execute("SELECT 1 FROM branches LIMIT 1").fetchone()) == bool(graph))
    verify(state["reachable"] == reachable((r[0] for r in db.execute("SELECT head FROM branches")), graph))
    verify_graph(graph)
    expected = Counter()
    for row in db.execute("""SELECT c.*,p.tree AS parent_tree FROM commits c
                             LEFT JOIN commits p ON p.repo=c.repo AND p.sha=json_extract(c.parents,'$[0]')"""):
        parents = graph[row["sha"]].parents
        sha(row["sha"])
        sha(row["tree"])
        verify(set(parents) <= graph.keys() and len(set(parents)) == len(parents))
        stamp = datetime.fromisoformat(row["authored"])
        verify(stamp.tzinfo is not None)
        day = stamp.astimezone(zone).date().isoformat()
        excluded = (len(parents) >= 2 or row["bot"] or
                    row["tree"] == (row["parent_tree"] if parents else EMPTY))
        verify(row["day"] == day and row["included"] == int(not excluded))
        if not excluded:
            expected[day, row["author"] or 0] += 1
    actual = {(day, uid): n for day, uid, n in db.execute("SELECT * FROM daily")}
    verify(actual == expected)
    return len(graph), sum(expected.values())


class Collection:
    def __init__(self, db, job, api, pulse):
        self.db, self.job, self.api, self.pulse = db, job, api, pulse
        self.id = job["id"]
        self.full = job["kind"] == "full"
        self.name = api.target.name
        self.prior = stored(db.execute("SELECT * FROM commits"))
        self.stage = stored(db.execute("SELECT * FROM stage WHERE job=?", (self.id,)))
        # Another job or a recovery scan may have committed this prefix during backoff.
        for k in self.stage.keys() & self.prior.keys():
            verify(self.stage.pop(k) == self.prior[k])
        self.graph = self.prior | self.stage
        self.boundary = set() if self.full else self.prior.keys()

    def branches(self):
        refs, page = {}, 1
        while page:
            rows, page = self.api.branches(self.name, page, 100)
            for name, head in rows:
                verify(name not in refs)
                refs[name] = head
        verify(refs and self.api.default in refs)
        return refs

    def read_tip(self, head, size, page):
        args = (self.id, head)
        observed = {row[0] for row in self.db.execute(
            "SELECT sha FROM seen WHERE job=? AND head=? AND size=?", (*args, size))}
        observed.difference_update(self.boundary)
        while page is not None:
            new = []
            if size == 100:
                items, cursor = self.api.commits(self.name, head, page, size)
                keys = [c.sha for c in items]
                for c in items:
                    if c.sha not in self.graph:
                        self.graph[c.sha] = self.stage[c.sha] = c
                        new.append(c)
                    else:
                        verify(c == self.graph[c.sha])
            else:
                rows, response = self.api.page(self.name, page, size, head=head)
                cursor = self.api._cursor(response, page, rows)
                # Last incremental pages can extend farther into the published prefix.
                keys = [independent(r, self.graph) for r in rows]
            verify(keys and (page != 1 or keys[0] == head))
            visible = [k for k in keys if k not in self.boundary]
            verify(not observed.intersection(visible) and len(set(visible)) == len(visible))
            observed.update(visible)
            if not self.full or not cursor:
                required, missing = walk(head, self.graph, self.boundary)
                if not cursor:
                    verify(not missing and observed == required)
                elif not missing and required == observed:
                    cursor = None
            with store.write(self.db):
                self.pulse()
                self.db.executemany("INSERT INTO stage VALUES(?,?,?,?,?,?,?)",
                                    ((self.id, *values(c)) for c in new))
                self.db.executemany("INSERT INTO seen VALUES(?,?,?,?)",
                                    ((*args, size, k) for k in visible))
                if not cursor and size == 100:
                    size, cursor = 97, 1
                    observed.clear()
                self.db.execute("UPDATE tips SET size=?,page=? WHERE job=? AND head=?",
                                (size, cursor, *args))
            page = cursor

    def prepare(self):
        refs = self.branches()
        for _ in range(3):
            targets = set(refs.values())
            if self.job["head"]:
                targets.add(self.job["head"])
            with store.write(self.db):
                self.pulse()
                self.db.executemany("""INSERT INTO tips(job,head,page) VALUES(?,?,?)
                                       ON CONFLICT DO NOTHING""",
                                    ((self.id, h, None if h in self.boundary else 1) for h in sorted(targets)))
            for row in self.db.execute("SELECT * FROM tips WHERE job=? AND page IS NOT NULL",
                                       (self.id,)).fetchall():
                self.read_tip(row["head"], row["size"], row["page"])
            fresh = self.branches()
            if refs == fresh:
                break
            refs = fresh
        else:
            raise SourceError("Branches changed repeatedly.")
        seen = set()
        for head, page in self.db.execute("SELECT head,page FROM tips WHERE job=?", (self.id,)):
            reach, missing = walk(head, self.graph, self.boundary)
            verify(page is None and not missing)
            seen.update(reach)
        verify(self.graph.keys() == self.prior.keys() | seen)
        verify_graph(self.graph)
        zone = ZoneInfo(self.db.execute("SELECT timezone FROM state").fetchone()[0])
        self.rows = [(self.api.target.repo_id, *values(c), *classify(c, self.graph, zone))
                     for c in self.stage.values()]
        self.current = reachable(refs.values(), self.graph)
        self.refs = {sha256(name.encode("utf-8")).hexdigest(): head for name, head in refs.items()}
        self.api.recheck()

    def publish(self, at):
        """Caller owns the lease and write transaction. All remote work has ended."""
        db = self.db
        if self.rows or self.refs != dict(db.execute("SELECT ref,head FROM branches")):
            db.executemany("INSERT INTO commits VALUES(?,?,?,?,?,?,?,?,?)", self.rows)
            db.execute("DELETE FROM branches")
            db.executemany("INSERT INTO branches VALUES(?,?)", self.refs.items())
            db.execute("DELETE FROM daily")
            db.execute("""INSERT INTO daily SELECT day,coalesce(author,0),count(*)
                          FROM commits WHERE included GROUP BY day,coalesce(author,0)""")
            db.execute("UPDATE state SET version=version+1,reachable=?", (self.current,))
        if self.full or self.rows:
            verify(audit(db)[0] == len(self.graph))
        self.pulse()
        db.execute("""UPDATE state SET authorized=?,checked=?,retry_at=0""", (at, at))
        db.execute("""UPDATE jobs SET status='done',finished=?,added=?,lease=NULL,until=NULL
                      WHERE id=?""", (at, len(self.rows), self.id))
        db.execute("DELETE FROM tips WHERE job=?", (self.id,))
        db.execute("DELETE FROM stage WHERE job=?", (self.id,))
