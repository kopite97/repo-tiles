"""Synthetic accounts and activity. Never load the user's GitHub or production state."""
from contextlib import contextmanager
from datetime import datetime, timedelta
from random import Random
import sqlite3
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class Style(Strict):
    layout: Literal["both", "graph", "heatmap"] = "both"
    theme: Literal["auto", "light", "dark"] = "auto"
    color: Literal["purple", "blue", "mint", "orange"] = "purple"
    transparent: bool = False
    days: Literal[7, 14, 30] = 14
    weeks: Literal[0, 13, 26, 52] = 0  # 0 follows the frame width, 52 is the full year
    limit: Literal[30, 91, 182, 365] = 365

    @model_validator(mode="after")
    def valid_periods(self):
        if self.layout != "graph":
            needed = {0: 91, 13: 91, 26: 182, 52: 365}[self.weeks]
            if self.limit < needed:
                raise ValueError("히트맵 기간이 공개 범위를 초과합니다.")
        return self


class Draft(Strict):
    name: str = Field(min_length=1, max_length=48)
    title: str = Field(default="", max_length=48)
    style: Style


USERS = {"hana": "윤하나", "jun": "이준"}
# Installation, name, visibility, accounts and their simulated permissions
CATALOG = {
    101: ("PixelCrew", "moon-garden", "private", {"hana": "admin", "jun": "read"}),
    102: ("PixelCrew", "tile-engine", "public", {"hana": "admin"}),
    103: ("hana", "sketchbook", "public", {"hana": "admin"}),
    104: ("Studio-Owl", "nightfall", "private", {"hana": "pending"}),
    201: ("jun", "orbit", "private", {"jun": "admin"}),
    202: ("jun", "orbit-site", "public", {"jun": "admin"}),
}


def activity(repo):
    today = datetime.now(ZoneInfo("Asia/Seoul")).date()
    counts = []
    for i in range(365):
        day = today - timedelta(days=i)
        rng = Random(repo * 10000000 + day.toordinal())
        count = rng.randrange(1, 24) if rng.random() > (.53 if day.weekday() >= 5 else .15) else 0
        counts.append(count)
    return {"today": today.isoformat(), "counts": counts}


def setup(path):
    path.parent.mkdir(exist_ok=True, parents=True)
    with transaction(path) as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS sessions (
            token TEXT PRIMARY KEY, account TEXT NOT NULL, expires INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS approvals (
            account TEXT NOT NULL, repo INTEGER NOT NULL, PRIMARY KEY(account,repo)
        );
        CREATE TABLE IF NOT EXISTS repos (
            id INTEGER PRIMARY KEY, account TEXT NOT NULL, defaults TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS widgets (
            id INTEGER PRIMARY KEY, repo INTEGER NOT NULL REFERENCES repos(id),
            draft TEXT NOT NULL, published TEXT, version INTEGER NOT NULL DEFAULT 1,
            paused INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS links (
            key TEXT PRIMARY KEY, widget INTEGER NOT NULL REFERENCES widgets(id),
            retired INTEGER NOT NULL DEFAULT 0
        );
        CREATE UNIQUE INDEX IF NOT EXISTS one_live_link ON links(widget) WHERE retired=0;
        """)


@contextmanager
def transaction(path):
    # A FastAPI dependency and its endpoint can run on different pool threads.
    # This connection belongs to one request and is never used concurrently.
    db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        yield db
        db.commit()
    finally:
        db.close()


def permission(db, account, repo):
    role = CATALOG.get(repo, (None, None, None, {}))[3].get(account)
    if role == "pending" and db.execute(
        "SELECT 1 FROM approvals WHERE account=? AND repo=?", (account, repo)
    ).fetchone():
        return "admin"
    return role


def summary(db, account):
    catalog = []
    for rid, (owner, name, visibility, _) in CATALOG.items():
        role = permission(db, account, rid)
        if role:
            catalog.append(dict(id=rid, owner=owner, name=name, visibility=visibility,
                                type="개인" if owner in USERS else "조직", role=role))
    repos = []
    for r in db.execute("SELECT * FROM repos WHERE account=? ORDER BY id", (account,)):
        if permission(db, account, r["id"]) != "admin":
            continue
        widgets = []
        for w in db.execute("""SELECT w.*,l.key FROM widgets w LEFT JOIN links l
                               ON l.widget=w.id AND l.retired=0 WHERE w.repo=? ORDER BY w.id""",
                            (r["id"],)):
            widgets.append(dict(id=w["id"], version=w["version"], key=w["key"],
                                draft=Draft.model_validate_json(w["draft"]),
                                published=Draft.model_validate_json(w["published"]) if w["published"] else None,
                                paused=bool(w["paused"])))
        repos.append(dict(id=r["id"], defaults=Style.model_validate_json(r["defaults"]),
                          widgets=widgets))
    return dict(catalog=catalog, repos=repos)
