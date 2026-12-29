"""Read daily projections from exactly one published rules version."""
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from . import rollup
from .mock import AUTHORS, CATALOG, KST


def activity(db, repo, config):
    p = rollup.project(db, repo)
    latest = rollup.latest(db, repo)
    version = p["active_version"]
    if not version or (latest["status"] != "ready" and latest["restricted"]):
        raise rollup.Incomplete
    active = rollup.rule(db, repo, version)
    anchor = datetime.combine(date.fromisoformat(p["sample_day"]), time(12), KST)
    end = anchor.astimezone(ZoneInfo(active["timezone"])).date()
    size = 394  # 365 heatmap days plus the preceding 29 graph days
    series = {}

    def row(key, label=None):
        if key not in series:
            bucket = {"key": key, "counts": [0]*size}
            if label:
                bucket["label"] = label
            if config["merges"]:
                bucket["merges"] = [0]*size
            series[key] = bucket
        return series[key]

    people = config["people"]
    users = {}
    if not people:
        row("all")
    else:
        for uid, alias in db.execute("""
            SELECT a.author_id,a.alias FROM authors a
            WHERE a.repo=? AND a.version=? AND EXISTS(
                SELECT 1 FROM daily_activity d WHERE d.repo=a.repo AND d.version=a.version
                  AND d.author_id=a.author_id AND d.is_bot=0 AND (d.is_merge=0 OR ?))
            ORDER BY a.author_id=0,a.author_id
        """, (repo, version, config["merges"])):
            key = "unknown" if not uid else AUTHORS.get(uid, (f"member{len(users)+1}",))[0]
            users[uid] = row(key, alias)
    for day, uid, bot, merge, count in db.execute("""
        SELECT day,author_id,is_bot,is_merge,amount FROM daily_activity
        WHERE repo=? AND version=? AND day BETWEEN ? AND ? AND (is_bot=0 OR ?) AND (is_merge=0 OR ?)
    """, (repo, version, (end-timedelta(days=size-1)).isoformat(), end.isoformat(),
          config["bots"], config["merges"])):
        offset = (end-date.fromisoformat(day)).days
        if bot:
            target = row("bot", "봇" if people else None)
        else:
            target = users[uid] if people else row("all")
        target["merges" if merge else "counts"][offset] += count
    if not series:
        row("all")
    sync = latest["status"] if latest["version"] != version else "complete"
    if sync == "complete" and db.execute("""
        SELECT 1 FROM runs WHERE repo=? AND status<>'complete'
        UNION ALL SELECT 1 FROM jobs WHERE repo=? AND status NOT IN ('done','cancelled') LIMIT 1
    """, (repo, repo)).fetchone():
        sync = "delayed"
    result = dict(today=end.isoformat(), series=list(series.values()), snapshot=active["finished"],
                  timezone=active["timezone"], sync=sync)
    if config.get("audience") != "public":
        result["projectName"] = p["full_name"].split("/")[-1].replace("-", " ")
    return result


def windows(data, config, query):
    """API summaries run oldest to newest. UI series use offsets from today."""
    if set(query) - {"days", "heatDays", "member", "merge", "bot", "end"}:
        raise ValueError
    for field, permission in (("member", "people"), ("merge", "merges"), ("bot", "bots")):
        if field in query and not config[permission]:
            raise PermissionError
    if any(query.get(f, "false") not in ("true","false") for f in ("bot", "merge")):
        raise ValueError
    days = int(query.get("days", config["days"]))
    heat = int(query.get("heatDays", config["heatDays"]))
    if days not in (7,14,30) or heat not in (91,182,365):
        raise ValueError
    today = date.fromisoformat(data["today"])
    end = date.fromisoformat(query.get("end", data["today"]))
    shift = (today-end).days
    if not 0 <= shift < heat:
        raise ValueError
    member = query.get("member", "all")
    if member != "all" and (member == "bot" or member not in {s["key"] for s in data["series"]}):
        raise ValueError
    chosen = [s for s in data["series"] if (member == "all" or s["key"] == member)
              and (s["key"] != "bot" or query.get("bot") == "true")]

    def interval(offset, length):
        counts = [sum(s["counts"][i] + (s["merges"][i] if query.get("merge") == "true" else 0)
                      for s in chosen) for i in reversed(range(offset,offset+length))]
        stop = today-timedelta(days=offset)
        return {"from":(stop-timedelta(days=length-1)).isoformat(), "to":stop.isoformat(),
                "days":length, "counts":counts, "total":sum(counts), "activeDays":sum(n > 0 for n in counts)}

    output = {k:data[k] for k in ("today","snapshot","timezone","sync")}
    if config.get("graph", True):
        output["graph"] = interval(shift, days)
    if config.get("heatmap", True):
        output["heatmap"] = interval(0, heat)
    return output


def reports(db):
    result = []
    for repo, name in CATALOG.items():
        project = db.execute("SELECT * FROM projects WHERE repo=?", (repo,)).fetchone()
        if project and not project["enabled"]:
            result.append(dict(repo=repo, name=name, status="revoked"))
            continue
        run = db.execute("SELECT * FROM runs WHERE repo=? ORDER BY id DESC LIMIT 1",
                         (repo,)).fetchone()
        if not project or not run:
            result.append(dict(repo=repo, name=name, status="new"))
            continue
        refs = [dict(r) for r in db.execute("""
            SELECT b.ref,b.head,h.next_page,h.received FROM branches b
            LEFT JOIN heads h ON h.run=b.run AND h.repo=b.repo AND h.sha=b.head
            WHERE b.repo=? AND b.run=? AND b.verifying=0 ORDER BY b.ref
        """, (repo, run["id"]))]
        total, published, added = db.execute("""
            SELECT count(*),count(*) FILTER(WHERE first_run<=?),count(*) FILTER(WHERE first_run=?)
            FROM commits WHERE repo=?
        """, (project["active_run"], run["id"], repo)).fetchone()
        summary = rollup.latest(db, repo)
        result.append(dict(
            aggregateStatus=summary["status"] if summary else None, activeVersion=project["active_version"],
            timezone=project["timezone"], repo=repo, name=project["full_name"], defaultBranch=project["default_branch"],
            activeRun=project["active_run"], lastSuccess=project["last_success"],
            sampleDay=project["sample_day"], run=run["id"], status=run["status"],
            phase=run["phase"], pages=run["pages"], historyPages=run["history_pages"],
            branchPage=run["branch_page"], received=run["received"], added=added,
            total=total, published=published, error=run["error"], branches=refs,
        ))
    return result
