"""A deterministic, non-GitHub installation for the CLI and contract tests."""
from datetime import UTC, datetime
import json
import secrets

import httpx

from tiles.paths import EMPTY_TREE
from .api import ORIGIN, READ, VERSION, Target

TARGET = Target(4100, "Iv1.fixture", 5100, "example-owner", 6100, 7100, "sample", "private")
BASE = "/repos/" + TARGET.name


def fake_sign(data):
    # Deliberately unusable as an App signature.
    return b"offline-signature"


class Fixture:
    def __init__(self):
        self.now = 1781000000
        self.tokens = {}
        self.events = []
        self.objects = {}
        self.refs = {}
        self.webhook_key = secrets.token_bytes(32)
        root = self.add([], tree=EMPTY_TREE)
        tip = root
        for _ in range(102):
            tip = self.add([tip])
        side = self.add([tip], author=None, date="2026-06-03T15:00:00Z")
        bot = self.add([tip], author=99, bot=True)
        empty = self.add([bot], tree=self.objects[bot]["commit"]["tree"]["sha"])
        merged = self.add([empty, side])
        self.refs.update(main=merged, release=merged, topic=self.add([side], author=22))

    def add(self, parents, *, author=11, bot=False, tree=None, date="2026-06-03T14:59:59Z"):
        number = len(self.objects)+1
        key = f"{number:040x}"
        self.objects[key] = {
            "sha": key, "parents": [{"sha": p} for p in parents],
            "author": None if author is None else {"id": author, "type": "Bot" if bot else "User"},
            "commit": {"tree": {"sha": tree or f"{10000+number:040x}"},
                       "author": {"date": date, "name": "fixture-raw-name",
                                  "email": "fixture-private@example.invalid"},
                       "message": "fixture-raw-message"},
        }
        return key

    def history(self, head):
        todo, seen = [head], set()
        while todo:
            key = todo.pop()
            if key not in seen:
                seen.add(key)
                todo.extend(p["sha"] for p in self.objects[key]["parents"])
        return [self.objects[key] for key in sorted(seen, reverse=True)]

    def push(self, branch="topic", *, force=False, delete=False):
        before = self.refs.get(branch)
        if delete:
            self.refs.pop(branch)
            after = "0"*40
        else:
            after = self.add([self.refs["main"] if force or not before else before])
            self.refs[branch] = after
        return json.dumps({"installation": {"id": TARGET.installation_id},
                           "repository": {"id": TARGET.repo_id}, "ref": "refs/heads/"+branch,
                           "after": after, "deleted": delete, "forced": force,
                           "commits": [], "sender": {"login": "fixture-raw-login"}}).encode()

    def __call__(self, request):
        url, method = request.url, request.method
        assert str(url).startswith(ORIGIN+"/")
        assert request.headers["X-GitHub-Api-Version"] == VERSION
        assert request.headers["Accept"] == "application/vnd.github+json"
        assert "cookie" not in request.headers
        auth = request.headers["Authorization"]
        assert auth.startswith("Bearer ")
        bearer = auth[7:]
        self.events.append((method, url.path, dict(url.params)))
        owner = {"id": TARGET.owner_id, "login": TARGET.owner}
        grant = {"id": TARGET.repo_id}
        if url.path == "/app":
            assert method == "GET" and bearer.count(".") == 2
            return httpx.Response(200, json=dict(id=TARGET.app_id, client_id=TARGET.client_id, owner=owner))
        if url.path == BASE+"/installation":
            assert method == "GET" and bearer.count(".") == 2
            return httpx.Response(200, json=dict(id=TARGET.installation_id, app_id=TARGET.app_id,
                                  account=owner, suspended_at=None, repository_selection="selected",
                                  permissions=READ))
        if url.path == f"/app/installations/{TARGET.installation_id}/access_tokens":
            assert method == "POST" and bearer.count(".") == 2
            body = json.loads(request.content)
            assert body["repository_ids"] == [TARGET.repo_id]
            assert body["permissions"] in ({"metadata":"read"}, READ)
            token = "offline-" + secrets.token_urlsafe(39)
            self.tokens[token] = body["permissions"]
            return httpx.Response(201, json=dict(token=token, permissions=self.tokens[token],
                                  expires_at=datetime.fromtimestamp(self.now+3600, UTC).isoformat(),
                                  repositories=[grant], repository_selection="selected"))
        if bearer not in self.tokens:
            return httpx.Response(401)
        if url.path == "/installation/token":
            assert method == "DELETE"
            del self.tokens[bearer]
            return httpx.Response(204)
        assert method == "GET"
        if url.path == "/installation/repositories":
            return httpx.Response(200, json=dict(total_count=1, repositories=[grant]))
        if url.path == BASE:
            return httpx.Response(200, json=dict(**grant, owner=owner, full_name=TARGET.name,
                                  default_branch="main", visibility=TARGET.visibility))
        assert self.tokens[bearer] == READ
        if url.path == BASE+"/branches":
            items = [{"name": b, "commit": {"sha": h}} for b, h in self.refs.items()]
        elif url.path == BASE+"/commits":
            items = self.history(url.params["sha"])
        else:
            raise AssertionError("Unexpected request outside the pilot.")
        page, size = int(url.params["page"]), int(url.params["per_page"])
        headers = {"X-RateLimit-Remaining": "4800"}
        if size*page < len(items):
            nxt = url.copy_set_param("page", str(page+1))
            headers["Link"] = f'<{nxt}>; rel="next"'
        return httpx.Response(200, json=items[(page-1)*size:page*size], headers=headers)
