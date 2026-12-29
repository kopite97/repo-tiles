"""Administrator-only data. Keep IDs, reasons and corrections out of the widget API."""
from . import rollup


def summary(db, repo, version):
    p = rollup.project(db, repo)
    latest = rollup.latest(db, repo)
    version = latest["version"] if version is None else version
    current = rollup.rule(db, repo, version)
    original = dict(p, active_run=current["run"])
    config = rollup.settings(db, original, version)
    detected = rollup.accounts(db, original)
    counts = dict(db.execute("""
        SELECT count(*) AS total, count(*) FILTER(WHERE verdict='include') AS included,
            count(*) FILTER(WHERE verdict='empty') AS empty,
            count(*) FILTER(WHERE verdict='excluded') AS excluded,
            count(*) FILTER(WHERE verdict='pending') AS pending,
            count(*) FILTER(WHERE author_id=0) AS unknown,
            count(*) FILTER(WHERE is_merge) AS merges, count(*) FILTER(WHERE is_bot) AS bots,
            count(*) FILTER(WHERE verdict='include' AND NOT is_merge AND NOT is_bot) AS ordinary
        FROM classifications WHERE repo=? AND version=?
    """, (repo, version)).fetchone())
    amounts = dict(db.execute("""SELECT author_id,count(*) FROM classifications
                                 WHERE repo=? AND version=? GROUP BY author_id""", (repo,version)))
    evidence = [{"id": uid, "detectedBot": bot, "amount": amounts.get(uid, 0)}
                for uid, bot in detected.items()]
    history = [dict(r) for r in db.execute("""
        SELECT version,cause,restored_from,created,finished,timezone,status,
               json_array_length(exclusions) AS patterns FROM rule_sets
        WHERE repo=? ORDER BY version DESC
    """, (repo,))]
    return dict(repo=repo, name=p["full_name"], version=version, latest=latest["version"],
                active=p["active_version"], status=current["status"], run=current["run"],
                filePages=current["file_pages"], treeReads=current["tree_reads"],
                blocked=bool(latest["status"] != "ready" and latest["restricted"]),
                config=config, evidence=evidence, counts=counts, history=history)


def decisions(db, repo, version, category, search, page):
    rollup.project(db, repo)
    rollup.rule(db, repo, version)
    filters = {
        "all": "1", "include": "x.verdict='include'", "empty": "x.verdict='empty'",
        "excluded":"x.verdict='excluded'", "pending":"x.verdict='pending'",
        "unknown":"x.author_id=0", "bots":"x.is_bot", "merges":"x.is_merge",
        "corrected":"m.sha IS NOT NULL",
    }
    if category not in filters:
        raise ValueError
    # SQL fragments are constant, and a hex-only search is validated by the API.
    join = f"""
        FROM classifications x JOIN commits c ON c.repo=x.repo AND c.sha=x.sha
        LEFT JOIN author_map m ON m.repo=x.repo AND m.version=x.version AND m.sha=x.sha
        WHERE x.repo=? AND x.version=? AND {filters[category]} AND x.sha LIKE ?
    """
    args = (repo, version, "%"+search+"%")
    total = db.execute("SELECT count(*) " + join, args).fetchone()[0]
    size = 12
    items = [dict(r) for r in db.execute("""
        SELECT x.sha,x.day,x.author_id AS author,c.author_id AS original,c.authored_utc,
               x.is_merge,x.is_bot,x.verdict,x.reason,m.sha IS NOT NULL AS corrected
    """ + join + " ORDER BY x.day DESC,x.sha DESC LIMIT ? OFFSET ?", (*args, size, (page-1)*size))]
    return dict(items=items,total=total,page=page,pages=(total+size-1)//size,version=version)
