"""Deterministic, synthetic REST responses. No account, credentials or network."""
from datetime import date, datetime, time, timedelta, timezone

import httpx

PRIMARY = 101
CATALOG = {PRIMARY: "demo/Studio", 202: "demo/Orbit"}
AUTHORS = {11: ("a", "mira"), 22: ("b", "junho"), 33: ("c", "sori")}
KST = timezone(timedelta(hours=9))
DEMO_REF = "lab/updates"
ZERO = "0" * 40


def replay(db, repo, day=None):
    """Rebuild the same synthetic upstream across requests and process restarts."""
    if day is None:
        day = date.fromisoformat(db.execute(
            "SELECT sample_day FROM projects WHERE repo=?", (repo,)).fetchone()[0])
    source = MockRepository(repo, day)
    for action, in db.execute("SELECT action FROM mock_events WHERE repo=? ORDER BY seq", (repo,)):
        source.advance(action)
    return source


def today():
    return datetime.now(KST).date()


def activity_counts(i, index):
    """Retain the first prototype's visual distribution using synthetic commits."""
    noise = (i * 73 + index * 37 + i * i * 7) % 101
    active = i < 16 or 42 < i < 52 or 87 < i < 140 or 196 < i < 237 or 272 < i < 350
    value = 1 + noise % 6 if active and noise < (36 if index == 0 else 16) else 0
    if i < 7:
        value = [[18, 44, 67, 17, 36, 21, 33], [7, 21, 24, 9, 13, 12, 8], [0]*7][index][i]
    elif i < 16 and index == 0:
        value = [53, 31, 0, 0, 0, 9, 19, 12, 17][i-7]
    if index == 2 and i < 46:
        value = 0
    return value, (value + noise % 4) // 5 if value else 0


class MockRepository:
    """A small Git DAG served only through an in-process HTTPX transport."""

    def __init__(self, repo, day):
        self.repo = repo
        self.full_name = CATALOG[repo]
        self.day = day
        self.refs = {}
        self.objects = {}
        self.requests = []
        self._history = {}
        self.examples = {}
        # Both repositories share the exact same root (outside the chart).
        root = self.add(11, 400, [], number=1)
        if repo == PRIMARY:
            tip = root
            for offset in reversed(range(394)):
                for index, author in enumerate(AUTHORS):
                    count, merges = activity_counts(offset, index)
                    if offset == 0 and author == 11:
                        count -= 3  # Three ordinary commits live only on side branches.
                    for _ in range(count):
                        tip = self.add(author, offset, [tip])
                    for _ in range(merges):
                        previous = self.objects[tip]["parents"][0]["sha"]
                        tip = self.add(author, offset, [tip, previous])
                if offset % 6 == 0:
                    for _ in range(2):
                        tip = self.add(99, offset, [tip])
            side = self.add(11, 0, [tip])
            self.refs = {"main": tip, "release/preview": tip,
                         "art/sky-v2": self.add(11, 0, [side]),
                         "임시_조명": self.add(11, 0, [tip])}
        else:
            tip = self.add(22, 5, [root])
            self.refs = {"main": tip, "sound-jam": self.add(33, 1, [tip])}

    def add(self, author, offset, parents, number=None):
        number = number or self.repo * 100000 + len(self.objects)
        sha = f"{number:040x}"
        day = self.day - timedelta(days=offset)
        timestamp = datetime.combine(day, time(0, 30), KST).astimezone(timezone.utc)
        self.objects[sha] = {
            "sha": sha,
            "author": {"id": author, "type": "Bot" if author == 99 else "User"},
            "commit": {"tree": {"sha": f"{number + 100000000:040x}"},
                       "author": {"date": timestamp.isoformat()}},
            "parents": [{"sha": p} for p in parents],
        }
        return sha

    def history(self, head):
        if head not in self._history:
            todo, seen = [head], set()
            while todo:
                sha = todo.pop()
                if sha not in seen:
                    seen.add(sha)
                    todo.extend(p["sha"] for p in self.objects[sha]["parents"])
            self._history[head] = [self.objects[s] for s in sorted(seen, reverse=True)]
        return self._history[head]

    def advance(self, action):
        before = self.refs.get(DEMO_REF, ZERO)
        tip = self.refs.get(DEMO_REF, self.refs["main"])
        pushed = []
        if action == "delete":
            self.refs.pop(DEMO_REF, None)
            tip = ZERO
        else:
            if action == "force":
                tip = self.refs["main"]
            sample = ("unknown", "empty", "docs", "mixed", "rename", "binary", "bot", "merge")
            count = {"create": 0, "push": 3, "force": 1, "bulk": 2051, "examples": len(sample)}[action]
            for i in range(count):
                case = sample[i] if action == "examples" else None
                author = {"unknown": None, "bot": 99}.get(case, 11 if i % 2 == 0 else 22)
                prev = tip
                tip = self.add(author, 0, [prev, self.refs["main"]] if case == "merge" else [prev])
                if case:
                    self.examples[tip] = case
                    if case in ("empty", "merge"):
                        self.objects[tip]["commit"]["tree"] = self.objects[prev]["commit"]["tree"]
                if i < 2048:
                    pushed.append({"id": tip})
            self.refs[DEMO_REF] = tip
        return dict(installation={"id": 8000+self.repo}, repository={"id": self.repo},
                    ref="refs/heads/"+DEMO_REF, before=before, after=tip, commits=pushed,
                    created=before == ZERO, deleted=tip == ZERO, forced=action == "force")

    def respond(self, request):
        url = request.url
        if request.method != "GET" or url.host != "repotiles.invalid":
            raise AssertionError("모의 GET 요청만 허용합니다.")
        self.requests.append(url)
        if url.path == f"/repositories/{self.repo}":
            return httpx.Response(200, json={"id": self.repo, "full_name": self.full_name,
                                              "default_branch": "main"})
        base = f"/repos/{self.full_name}"
        if url.path == base + "/branches":
            rows = [{"name": ref, "commit": {"sha": sha}} for ref, sha in self.refs.items()]
        elif url.path == base + "/commits" and url.params["sha"] in self.objects:
            rows = self.history(url.params["sha"])
        else:
            return httpx.Response(404)
        page, size = int(url.params["page"]), int(url.params["per_page"])
        headers = {}
        if page * size < len(rows):
            next_url = url.copy_set_param("page", str(page+1))
            headers["Link"] = f'<{next_url}>; rel="next"'
        return httpx.Response(200, json=rows[(page-1)*size:page*size], headers=headers)
