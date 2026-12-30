"""GitHub App web flow. The only allowed remote operations are token exchange and GETs."""
from base64 import urlsafe_b64encode
from dataclasses import dataclass, field
from hashlib import sha256
import re
import time
from urllib.parse import urlencode

import httpx

API = "https://api.github.com"
WEB = "https://github.com"
VERSION = "2026-03-10"
READ = {"contents": "read", "metadata": "read"}
MAX_ID = (1 << 63) - 1


class Problem(Exception):
    def __init__(self, status, message):
        self.status = status
        self.message = message
        super().__init__(message)


def check(ok, status=403, message="현재 계정의 저장소 관리 권한을 확인할 수 없습니다."):
    if not ok:
        raise Problem(status, message)


def positive(value):
    return type(value) is int and 0 < value <= MAX_ID


def numeric(text):
    check(isinstance(text, str) and re.fullmatch("[1-9][0-9]{0,18}", text)
          and positive(int(text)), 422, "올바른 숫자 ID를 입력하세요.")
    return int(text)


def valid_login(value):
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,99}", value)


@dataclass(frozen=True)
class App:
    app_id: int
    slug: str
    client_id: str
    client_secret: str = field(repr=False)
    origin: str
    allowed: frozenset[int]
    reserved: frozenset[int]
    targets: tuple | None = None
    proxy: str | None = None
    open_signup: bool = False
    launch: object | None = None
    binding: str | None = None

    def selected(self, install):
        if self.targets is None:
            return None
        return {rid for owner, iid, rid in self.targets
                if owner == install.owner and iid == install.id and iid}

    def __post_init__(self):
        if not (positive(self.app_id) and valid_login(self.slug)
                and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", self.client_id)
                and re.fullmatch(r"[!-~]{16,256}", self.client_secret)
                and type(self.open_signup) is bool
                and (self.allowed == frozenset() and self.targets is None and self.reserved
                     if self.open_signup else self.allowed)
                and all(positive(i) for i in (*self.allowed, *self.reserved))
                and (re.fullmatch(r"https://[a-z0-9][a-z0-9.-]{1,251}[a-z0-9]", self.origin)
                     or self.origin in ("http://127.0.0.1:8773","http://127.0.0.1:8774","http://127.0.0.1:8775"))):
            raise ValueError("H2 전용 설정을 확인하세요.")

    @property
    def callback(self):
        return self.origin + "/auth/callback"


def challenge(verifier):
    return urlsafe_b64encode(sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


@dataclass(frozen=True)
class Installation:
    id: int
    owner: int
    login: str
    kind: str


@dataclass(frozen=True)
class Repo:
    id: int
    installation: Installation
    name: str
    visibility: str
    admin: bool | None


class GitHub:
    def __init__(self, app, transport=None):
        self.app = app
        self.transport = transport
        self.retry_at = 0

    def authorize(self, state, verifier):
        return WEB + "/login/oauth/authorize?" + urlencode({
            "client_id": self.app.client_id, "redirect_uri": self.app.callback,
            "state": state, "code_challenge": challenge(verifier), "code_challenge_method": "S256",
        })

    async def _json(self, method, url, **kwargs):
        check(time.time() >= self.retry_at, 503, "GitHub 호출 재개 시각까지 기다려 주세요.")
        try:
            async with httpx.AsyncClient(transport=self.transport, follow_redirects=False,
                                         proxy=None if self.transport else self.app.proxy,
                                         trust_env=False, timeout=8) as client:
                response = await client.request(method, url, **kwargs)
        except httpx.HTTPError:
            raise Problem(503, "GitHub 연결이 지연되고 있습니다. 잠시 후 다시 시도하세요.") from None
        status = response.status_code
        if status == 401:
            raise Problem(401, "인증이 만료되었습니다. 다시 로그인하세요.")
        if status == 429 or (status == 403 and ("retry-after" in response.headers
                                                 or response.headers.get("x-ratelimit-remaining") == "0")):
            def seconds(name, default):
                value = response.headers.get(name, "")
                return int(value) if re.fullmatch("[0-9]{1,12}", value) else default
            if self.app.open_signup:
                self.retry_at = max(self.retry_at, time.time() + seconds("retry-after", 60),
                                    seconds("x-ratelimit-reset", 0))
            raise Problem(503, "GitHub 호출 한도에 도달했습니다. 잠시 후 다시 시도하세요.")
        check(status not in (403, 404, 451), 403, "GitHub 접근 권한 또는 조직 SSO를 확인하세요.")
        check(status == 200, 502, "GitHub 응답을 확인할 수 없습니다.")
        try:
            data = response.json()
        except (ValueError, RecursionError):
            raise Problem(502, "GitHub 응답 형식이 올바르지 않습니다.") from None
        check(isinstance(data, dict), 502, "GitHub 응답 형식이 올바르지 않습니다.")
        return data

    async def exchange(self, code, verifier):
        body = await self._json("POST", WEB+"/login/oauth/access_token",
                                headers={"Accept": "application/json"},
                                data={"client_id": self.app.client_id,
                                      "client_secret": self.app.client_secret,
                                      "redirect_uri": self.app.callback,
                                      "code": code, "code_verifier": verifier})
        token, ttl = body.get("access_token"), body.get("expires_in")
        check(isinstance(token, str) and re.fullmatch("[!-~]{1,2048}", token)
              and body.get("token_type") in ("bearer", "Bearer")
              and positive(ttl) and ttl <= 28800, 401, "만료형 사용자 인증을 완료하지 못했습니다.")
        return token, ttl

    async def get(self, token, path, **params):
        return await self._json("GET", API+path, params=params, headers={
            "Accept": "application/vnd.github+json", "Authorization": "Bearer "+token,
            "X-GitHub-Api-Version": VERSION,
        })

    async def identity(self, token):
        item = await self.get(token, "/user")
        uid, login = item.get("id"), item.get("login")
        check(positive(uid) and valid_login(login) and item.get("type") == "User", 401,
              "사용자를 확인할 수 없습니다.")
        check(self.app.open_signup or uid in self.app.allowed, 403, "초대받은 GitHub 계정으로 로그인하세요.")
        return uid, login

    async def pages(self, token, path, key):
        # Only ever advance our own page number. Do not follow external Link URLs.
        seen = set()
        rows = []
        total = None
        for page in range(1, 101):
            obj = await self.get(token, path, per_page=100, page=page)
            count, items = obj.get("total_count"), obj.get(key)
            check(type(count) is int and 0 <= count <= 10000 and isinstance(items, list)
                  and len(items) <= 100 and (total is None or total == count), 502,
                  "설치 목록이 변경되었습니다. 새로고침하세요.")
            total = count
            for item in items:
                check(isinstance(item, dict) and positive(item.get("id")) and item["id"] not in seen,
                      502, "목록에 중복되거나 잘못된 항목이 있습니다.")
                seen.add(item["id"])
                rows.append(item)
            if len(rows) == total:
                return rows
            if not items or len(rows) > total:
                break
        raise Problem(502, "전체 목록을 확인할 수 없습니다.")

    async def installations(self, token, *, pending=False):
        items = await self.pages(token, "/user/installations", "installations")
        result = {}
        for item in items:
            account = item.get("account")
            kind = item.get("target_type")
            if not (isinstance(account, dict) and positive(account.get("id"))
                    and valid_login(account.get("login")) and kind in ("User", "Organization")
                    and account.get("type") == kind
                    and positive(item.get("app_id")) and item["app_id"] == self.app.app_id
                    and item.get("app_slug") == self.app.slug
                    and item.get("suspended_at", True) is None
                    and item.get("repository_selection") == "selected"
                    and item.get("permissions") == READ):
                continue
            install = Installation(item["id"], account["id"], account["login"], kind)
            if pending:
                if any(o == install.owner and i == 0 for o, i, _ in self.app.targets or ()):
                    result[item["id"]] = install
            elif self.app.targets is None or self.app.selected(install):
                result[item["id"]] = install
        return result

    def _repo(self, raw, install):
        owner, name = raw.get("owner"), raw.get("name")
        check(isinstance(owner, dict) and positive(owner.get("id")) and owner["id"] == install.owner
              and owner.get("type") == install.kind and owner.get("login") == install.login
              and positive(raw.get("id")) and isinstance(name, str)
              and re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}", name) and name not in (".", "..")
              and raw.get("full_name") == install.login + "/" + name
              and raw.get("visibility") in ("public", "private")
              and raw.get("private") is (raw["visibility"] == "private"))
        permissions = raw.get("permissions")
        flag = permissions.get("admin") if isinstance(permissions, dict) else None
        # The installation list may omit permissions. Only an explicit boolean in
        # the separate repository detail response can establish administration.
        return Repo(raw["id"], install, name, raw["visibility"], flag if type(flag) is bool else None)

    async def repositories(self, token, install):
        path = f"/user/installations/{install.id}/repositories"
        items = await self.pages(token, path, "repositories")
        selected = self.app.selected(install)
        if selected is not None:
            check(selected and all(r["id"] in selected for r in items))
        return {r["id"]: self._repo(r, install) for r in items
                if r["id"] not in self.app.reserved and r.get("visibility") != "internal"}

    async def verify(self, token, candidate):
        target = candidate.installation
        selected = self.app.selected(target)
        check(selected is None or candidate.id in selected)
        item = await self.get(token, f"/repos/{target.login}/{candidate.name}")
        detail = self._repo(item, target)
        check(detail.id == candidate.id and detail.name == candidate.name
              and detail.visibility == candidate.visibility and detail.id not in self.app.reserved)
        return detail
