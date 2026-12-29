"""Second read of immutable heads and independent checks before publication."""
from collections import Counter
from datetime import UTC, datetime
from graphlib import TopologicalSorter
from zoneinfo import ZoneInfo

from tiles import paths, rollup
from tiles.source import SourceError

PAGE = 97  # Deliberately different boundaries from the importer.


def check(ok):
    if not ok:
        raise SourceError("독립 검산이 일치하지 않아 결과 반영을 중단했습니다.")


def _history(api, head, count, saved):
    # Derive the number of pages from the observed count and independently probe
    # the boundary when the last page is full. Never follow a returned URL.
    graph = {}
    for page in range(1, count // PAGE + 2):
        rows, response = api.page(api.target.name, page, PAGE, head=head)
        check(len(rows) == min(PAGE, count-(page-1)*PAGE))
        check(("next" in response.links) == (page*PAGE < count))
        for row in rows:
            key = row["sha"]
            check(key not in graph)
            graph[key] = tuple(parent["sha"] for parent in row["parents"])
            author = row["author"]
            authored = datetime.fromisoformat(row["commit"]["author"]["date"])
            check(authored.tzinfo is not None)
            check(saved[key] == (
                row["commit"]["tree"]["sha"], authored.astimezone(UTC).isoformat(),
                author["id"] if author is not None else None,
                bool(author and author.get("type") == "Bot"), len(graph[key])))
    check(head in graph and len(graph) == count)
    seen, todo = set(), [head]
    while todo:
        current = todo.pop()
        check(current in graph)
        if current not in seen:
            todo.extend(graph[current])
            seen.add(current)
    check(len(seen) == count)
    TopologicalSorter(graph).prepare()
    return seen


def prepare(api, db, run):
    """Do all I/O before the SQLite write transaction. Keep historical removed tips."""
    heads = db.execute("SELECT sha,received FROM heads WHERE run=?", (run["id"],)).fetchall()
    check(heads)
    api.check_budget(sum(count//PAGE+1 for _, count in heads)+5)
    saved = {key: tuple(metadata) for key, *metadata in db.execute("""
        SELECT sha,tree_sha,authored_utc,author_id,is_bot,parent_count FROM commits WHERE repo=?
    """, (run["repo"],))}
    expected = set()
    try:
        for head, count in heads:
            expected.update(_history(api, head, count, saved))
    except (TypeError, KeyError, ValueError, AttributeError, OverflowError):
        raise SourceError("독립 검산에 필요한 이력이 올바르지 않습니다.") from None
    api.recheck()
    prior = {row[0] for row in db.execute("SELECT sha FROM commits WHERE repo=? AND first_run<?",
                                          (run["repo"], run["id"]))}

    def publish(conn, repo):
        actual = {row[0] for row in conn.execute("SELECT sha FROM commits WHERE repo=?", (repo,))}
        check(actual == expected | prior)
        publish_checked(conn, repo)

    return publish


def publish_checked(db, repo):
    """Recompute the default team and per-author totals independently from commit rows."""
    rollup.collected(db, repo, demo=False)
    project = rollup.project(db, repo)
    version = project["active_version"]
    rule = rollup.latest(db, repo)
    check(rule["status"] == "ready" and rule["version"] == version
          and rule["run"] == project["active_run"])
    zone = ZoneInfo("Asia/Seoul")
    by_author, by_day = Counter(), Counter()
    for row in db.execute("""
        SELECT c.*,p.tree_sha AS parent_tree FROM commits c
        LEFT JOIN commit_parents e ON e.repo=c.repo AND e.sha=c.sha AND e.position=0
        LEFT JOIN commits p ON p.repo=e.repo AND p.sha=e.parent_sha WHERE c.repo=?
    """, (repo,)):
        parents = row["parent_count"]
        check(not parents or row["parent_tree"])
        if parents > 1 or row["is_bot"]:
            continue
        if row["tree_sha"] == (row["parent_tree"] if parents else paths.EMPTY_TREE):
            continue
        day = datetime.fromisoformat(row["authored_utc"]).astimezone(zone).date().isoformat()
        by_author[day, row["author_id"] or 0] += 1
        by_day[day] += 1
    actual = {(day, uid): amount for day, uid, amount in db.execute("""
        SELECT day,author_id,amount FROM daily_activity
        WHERE repo=? AND version=? AND is_bot=0 AND is_merge=0
    """, (repo, version))}
    totals = Counter()
    for (day, _), amount in actual.items():
        totals[day] += amount
    check(actual == by_author and totals == by_day)
