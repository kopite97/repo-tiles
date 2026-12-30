"""Synthetic installation and commit endpoints for two users and one organization."""

from dataclasses import replace
from datetime import UTC, datetime
import json
import secrets
import time

import httpx

from github_pilot.fixture import Fixture, fake_sign
from h2 import demo
from h2.github import READ
from .github import Connector, Identity


class Simulator(demo.Simulator):
    config = replace(demo.CONFIG, origin="http://127.0.0.1:8774")

    def __init__(self, clock=time.time, *, epoch=None):
        super().__init__(clock)
        self.epoch = int(clock()) if epoch is None else epoch
        self.bearers = {}
        self.grants = []
        self.history_reads = []
        self.graphs = {}
        self.filter = None
        self.owners = {rid: owner for owner, rows in self.repos.items() for rid in rows}
        for rid in self.owners:
            graph = self.graphs[rid] = Fixture()
            for i, row in enumerate(graph.objects.values()):
                row["commit"]["author"]["date"] = datetime.fromtimestamp(
                    self.epoch - (110 - i) * 7200, UTC
                ).isoformat()
            if rid == 201:
                graph.refs.clear()
                graph.objects.clear()
        self.push(102, at=self.epoch)
        self.push(103, at=self.epoch)

    def connector(self):
        return Connector(
            Identity.from_config(self.config),
            fake_sign,
            clock=self.clock,
            transport=lambda: httpx.MockTransport(self.remote),
        )

    def push(self, rid, *, branch="main", force=False, at=None):
        graph = self.graphs[rid]
        parent = graph.refs.get(branch) or graph.refs.get("main")
        parents = [] if not parent or force else [parent]
        date = datetime.fromtimestamp(int(self.clock()) if at is None else at, UTC).isoformat()
        old = graph.add(parents, date=date)
        row = graph.objects.pop(old)
        key = row["sha"] = f"{rid * 1000000 + len(graph.objects) + 1:040x}"
        graph.objects[key] = row
        graph.refs[branch] = key
        return {
            "installation": {"id": self.owners[rid] + 3000},
            "repository": {"id": rid},
            "ref": "refs/heads/" + branch,
            "after": key,
            "forced": force,
            "deleted": False,
        }

    def selection(self, rid, remove):
        owner = self.owners[rid]
        if remove:
            self.repos[owner].pop(rid, None)
        else:
            self.repos[owner][rid] = demo.Simulator().repos[owner][rid]
        return dict(
            action="removed" if remove else "added",
            installation=self.installs[owner],
            repository_selection="selected",
            repositories_removed=[{"id": rid}] if remove else [],
            repositories_added=[] if remove else [{"id": rid}],
        )

    def remote(self, req):
        assert req.url.host == "api.github.com" and req.url.scheme == "https"
        response = self.respond(req)
        return self.filter(req, response) if self.filter else response

    def respond(self, req):
        path = req.url.path
        bearer = req.headers["authorization"].removeprefix("Bearer ")
        if path == "/app":
            return httpx.Response(
                200,
                json=dict(
                    id=self.config.app_id,
                    slug=self.config.slug,
                    client_id=self.config.client_id,
                    permissions=READ,
                    owner={"id": 7700, "login": "AppOwner"},
                ),
            )
        for owner, install in self.installs.items():
            base = "/app/installations/" + str(install["id"])
            if path == base:
                return httpx.Response(200, json=install)
            if path == base + "/access_tokens":
                assert req.method == "POST" and bearer.count(".") == 2
                body = json.loads(req.content)
                self.grants.append((install["id"], body))
                if body == {"permissions": {"metadata": "read"}}:
                    scope = None
                else:
                    assert body["permissions"] == READ and len(body["repository_ids"]) == 1
                    scope = body["repository_ids"][0]
                    if scope not in self.repos[owner]:
                        return httpx.Response(403)
                token = secrets.token_urlsafe(24)
                self.bearers[token] = (owner, scope)
                return httpx.Response(
                    201,
                    json=dict(
                        token=token,
                        permissions=body["permissions"],
                        expires_at=datetime.fromtimestamp(self.clock() + 3600, UTC).isoformat(),
                        repository_selection="selected",
                    ),
                )
        if bearer not in self.bearers:
            return httpx.Response(401)
        if path == "/installation/token":
            assert req.method == "DELETE"
            del self.bearers[bearer]
            return httpx.Response(204)
        assert req.method == "GET"
        owner, scope = self.bearers[bearer]
        rows = {rid: self.repo(1101, owner, rid) for rid in self.repos[owner] if scope in (None, rid)}
        if path == "/installation/repositories":
            page = int(req.url.params.get("page", "1"))
            return httpx.Response(
                200,
                json=dict(
                    total_count=len(rows),
                    repositories=list(rows.values())[(page - 1) * 100 : page * 100],
                ),
            )
        assert scope is not None, "metadata token used for contents"
        if scope not in rows:
            return httpx.Response(404)
        repo = rows[scope]
        base = "/repos/" + repo["full_name"]
        if path == base:
            return httpx.Response(200, json=dict(**repo, default_branch="main"))
        for uid, login in demo.USERS.items():
            if path == base + "/collaborators/" + login + "/permission":
                admin = self.repo(uid, owner, scope)["permissions"]["admin"]
                return httpx.Response(200, json={"permission": "admin" if admin else "read",
                                                 "user": {"id": uid, "login": login}})
        graph = self.graphs[scope]
        self.history_reads.append((scope, path, dict(req.url.params)))
        if path == base + "/branches":
            items = [{"name": ref, "commit": {"sha": head}} for ref, head in graph.refs.items()]
        elif path == base + "/commits":
            head = req.url.params["sha"]
            if head not in graph.objects:
                return httpx.Response(404)
            items = graph.history(head)
        else:
            return httpx.Response(404)
        page, size = int(req.url.params["page"]), int(req.url.params["per_page"])
        headers = {"X-RateLimit-Remaining": "4800"}
        if size * page < len(items):
            nxt = req.url.copy_set_param("page", str(page + 1))
            headers["Link"] = f'<{nxt}>; rel="next"'
        return httpx.Response(200, json=items[(page - 1) * size : page * size], headers=headers)
