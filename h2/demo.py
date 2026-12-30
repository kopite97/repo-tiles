"""Only this entry point has fake identities. All GitHub HTTP stays in MockTransport."""
from pathlib import Path
from secrets import token_urlsafe
import time
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse
import httpx

from .github import App, GitHub, READ, challenge, check, numeric
from .server import assemble, single

ORIGIN = "http://127.0.0.1:8773"
USERS = {1101: "hana", 1102: "jun"}
CONFIG = App(5001, "repotiles-h2-demo", "local-client", "synthetic-only-no-key",
             ORIGIN, frozenset(USERS), frozenset({9000}))


def user(uid):
    return {"id": uid, "login": USERS[uid], "type": "User"}


def installation(uid):
    org = uid == 2201
    owner = {"id": uid, "login": "PixelCrew", "type": "Organization"} if org else user(uid)
    return dict(id=uid+3000, account=owner, target_type=owner["type"], app_id=CONFIG.app_id,
                app_slug=CONFIG.slug, suspended_at=None, repository_selection="selected",
                permissions=READ.copy())


class Simulator:
    config = CONFIG

    def __init__(self, clock=time.time):
        self.clock = clock
        self.codes = {}
        self.tokens = {}
        self.revoked = set()
        self.installs = {uid: installation(uid) for uid in (*USERS, 2201)}
        self.repos = {2201: {101: "moon-garden", 102: "tile-engine"},
                      1101: {103: "sketchbook"}, 1102: {201: "orbit"}}

    def code(self, uid, proof):
        self.codes = {k: v for k, v in self.codes.items() if v[2] > self.clock()}
        code = token_urlsafe(24)
        self.codes[code] = (uid, proof, self.clock()+60)
        return code

    def repo(self, actor, owner, rid):
        name = self.repos[owner][rid]
        account = self.installs[owner]["account"]
        admin = (actor, rid) not in self.revoked and (actor, rid) != (1102, 101)
        return dict(id=rid, owner=account, name=name, full_name=account["login"]+"/"+name,
                    visibility="public" if rid == 102 else "private", private=rid != 102,
                    permissions={"admin": admin, "pull": True})

    def __call__(self, req):
        path = req.url.path
        if req.url.host == "github.com" and path == "/login/oauth/access_token":
            form = {k: v[0] for k, v in parse_qs(req.content.decode()).items()}
            item = self.codes.pop(form.get("code"), None)
            if (not item or item[2] <= self.clock() or req.method != "POST"
                    or form.get("client_id") != CONFIG.client_id
                    or form.get("client_secret") != CONFIG.client_secret
                    or form.get("redirect_uri") != self.config.callback
                    or challenge(form.get("code_verifier", "")) != item[1]):
                return httpx.Response(400)
            token = token_urlsafe(32)
            self.tokens[token] = item[0]
            return httpx.Response(200, json=dict(access_token=token, token_type="bearer", expires_in=28800))
        if req.method != "GET" or req.url.host != "api.github.com":
            return httpx.Response(403)
        uid = self.tokens.get(req.headers.get("authorization", "").removeprefix("Bearer "))
        if not uid:
            return httpx.Response(401)
        if path == "/user":
            return httpx.Response(200, json=user(uid))
        owners = [o for o in (uid, 2201) if o in self.installs]
        if path == "/user/installations":
            return httpx.Response(200, json=dict(total_count=len(owners), installations=[
                self.installs[o] for o in owners]))
        for owner in owners:
            install = self.installs[owner]
            repos = [self.repo(uid, owner, rid) for rid in self.repos[owner]]
            if path == f"/user/installations/{install['id']}/repositories":
                return httpx.Response(200, json=dict(total_count=len(repos), repositories=repos))
            for repo in repos:
                if path == "/repos/"+repo["full_name"]:
                    return httpx.Response(200, json=repo)
        return httpx.Response(404)


class DemoGitHub(GitHub):
    def authorize(self, state, verifier):
        query = parse_qs(urlsplit(super().authorize(state, verifier)).query)
        return "/demo/authorize?" + urlencode({"state": state, "proof": query["code_challenge"][0]})


def create_demo(path=None, *, clock=time.time, simulator=None, ingestion=None, widgets=None):
    path = path or Path(__file__).resolve().parents[1]/".local/h2/demo.sqlite3"
    fixture = simulator or Simulator(clock)
    gh = DemoGitHub(fixture.config, httpx.MockTransport(fixture))
    app = assemble(gh, path, clock, local=True, ingestion=ingestion, widgets=widgets)
    sessions = app.state.sessions

    @app.get("/demo/authorize")
    async def choose(request: Request):
        state, proof = single(request, "state"), single(request, "proof")
        choices = ""
        for uid, login in USERS.items():
            qs = urlencode({"state": state, "proof": proof, "uid": uid})
            label = "개인 저장소와 PixelCrew 두 곳의 관리자" if uid == 1101 else "공동 관리 수락과 읽기 전용 권한 시험"
            choices += f'<a class="choice" href="/demo/return?{qs}"><b>@{login} · {uid}</b><small>{label}</small></a>'
        return HTMLResponse(f"""<!doctype html><html lang="ko"><head><meta charset="utf-8">
        <meta name="viewport" content="width=device-width,initial-scale=1">
        <title>가상 계정 선택 · RepoTiles</title><link rel="stylesheet" href="/assets/style.css"></head>
        <body class="center"><main class="card login"><div class="brand"><img alt="" src="/assets/tiles.svg">
        RepoTiles <span class="tag">로컬 데모</span></div><h1>가상 GitHub 계정 선택</h1>
        <p>실제 GitHub에 로그인하거나 권한을 변경하지 않습니다.</p>{choices}
        <a href="/">취소하고 돌아가기</a></main></body></html>""")

    @app.get("/demo/return")
    async def complete(request: Request):
        uid = numeric(single(request, "uid"))
        check(uid in USERS)
        code = fixture.code(uid, single(request, "proof"))
        return RedirectResponse("/auth/callback?"+urlencode(
            {"state": single(request, "state"), "code": code}), 303)

    @app.post("/api/demo/toggle")
    async def toggle(request: Request):
        s = sessions.get(request)
        key = (s.uid, 102)
        fixture.revoked.symmetric_difference_update({key})
        return {"granted": key not in fixture.revoked}

    return app
