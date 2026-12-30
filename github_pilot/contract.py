"""Shared App protocol. Concrete clients choose the transport and scope policy."""
from base64 import urlsafe_b64encode
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
import json
import random
import re
import time

import httpx

from tiles.commits import SourceError, parse_commit, sha

ORIGIN = "https://api.github.com"
VERSION = "2026-03-10"
READ = {"metadata": "read", "contents": "read"}


class Denied(SourceError):
    """Stop this installation. Never fall back to public access or a demo source."""


class ReleasePending(SourceError):
    """The server did not confirm token invalidation."""


def require(ok):
    if not ok:
        raise Denied("승인된 앱, 설치, 권한 또는 저장소와 일치하지 않습니다.")


def same_id(value, expected):
    return type(value) is int and value == expected


@dataclass(frozen=True)
class Target:
    app_id: int
    client_id: str
    owner_id: int
    owner: str
    installation_id: int
    repo_id: int
    repo: str
    visibility: str

    def __post_init__(self):
        require(all(type(n) is int and 0 < n < 2**63 for n in
                    (self.app_id, self.owner_id, self.installation_id, self.repo_id)))
        for value, pattern in ((self.client_id, r"[\w.-]{1,128}"),
                               (self.owner, r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}"),
                               (self.repo, r"[\w.-]{1,100}")):
            require(isinstance(value, str) and re.fullmatch(pattern, value, re.ASCII)
                    and value not in (".", ".."))
        require(self.visibility in ("private", "public", "internal"))

    @property
    def name(self):
        return self.owner + "/" + self.repo


def _b64(value):
    return urlsafe_b64encode(value).rstrip(b"=")


def app_jwt(client_id, sign_rs256, now):
    """The signer receives only the signing input, never a key path or a shell argument."""
    claims = {"iss": client_id, "iat": int(now)-60, "exp": int(now)+300}
    data = _b64(b'{"alg":"RS256","typ":"JWT"}') + b"." + _b64(json.dumps(claims).encode())
    try:
        signature = sign_rs256(data)
    except Exception:
        raise Denied("앱 서명을 만들 수 없습니다.") from None
    require(isinstance(signature, bytes) and signature)
    return (data + b"." + _b64(signature)).decode("ascii")


def _json(response):
    try:
        return response.json()
    except (ValueError, UnicodeError, RecursionError):
        raise SourceError("GitHub 응답 형식이 잘못되었습니다.") from None


def _retry(response, now):
    """Differentiate rate limiting from a permission failure using response headers."""
    status, headers = response.status_code, response.headers
    retry, reset = headers.get("retry-after", ""), headers.get("x-ratelimit-reset", "")
    exhausted = headers.get("x-ratelimit-remaining") == "0"
    if status == 429 or (status == 403 and (retry or exhausted)) or (status >= 500 and retry):
        seconds = int(retry) if re.fullmatch("[0-9]{1,9}", retry) else 0
        until = int(reset) if exhausted and re.fullmatch("[0-9]{1,11}", reset) else 0
        if retry and not seconds:
            try:
                until = max(until, int(parsedate_to_datetime(retry).timestamp()))
            except (TypeError, ValueError, OverflowError, OSError):
                pass
        return max(seconds, until - int(now), 1 if seconds or until else 60)
    return None


class Contract:
    """One installation token per scope. No auto-redirects, environment or cookie jar."""

    def _configure(self, target, transport, sign_rs256, *, history=False, clock=time.time,
                   sleep=time.sleep):
        require(type(target) is Target
                and callable(sign_rs256) and type(history) is bool)
        self.target, self._transport, self._sign = target, transport, sign_rs256
        self._clock, self._sleep = clock, sleep
        self._history = history
        self._token = None
        self._expires = 0
        self._base = "/repos/" + target.name
        self._issue = f"/app/installations/{target.installation_id}/access_tokens"
        self._remaining = None
        self._reset = 0
        self._renewed = False
        self._closed = False
        self.released = True
        self.requests = 0
        self.default = None

    def __enter__(self):
        require(not self._closed and not self._token)
        try:
            self._issue_token()
            self._authenticated(self._repository)
            return self
        except BaseException:
            self._finish(failed=True)
            raise

    def __exit__(self, kind, value, trace):
        self._finish(failed=kind is not None)

    def _finish(self, *, failed):
        try:
            self._release()
        except ReleasePending:
            if not failed:
                raise
        finally:
            self._closed = True
            self._transport.close()

    def _release(self, *, refreshing=False):
        token, self._token = self._token, None
        if token is not None:
            try:
                self._request("DELETE", "/installation/token", token)
            except _Expired:
                # A rejected/expired bearer may no longer authenticate its own DELETE.
                if not refreshing:
                    raise ReleasePending("설치 토큰 폐기 응답을 확인하지 못했습니다.") from None
            except SourceError:
                raise ReleasePending("설치 토큰 폐기 응답을 확인하지 못했습니다.") from None
            self.released = True

    def _send(self, request):
        return self._transport.handle_request(request)

    def _not_found(self, path):
        raise Denied("GitHub access denied.")

    def _installation_path(self):
        return self._base + "/installation"

    def _additional_reads(self):
        return ()

    def _request(self, method, path, bearer, *, params=None, body=None):
        allowed = {("GET", "/app"), ("GET", self._installation_path()),
                   ("POST", self._issue), ("GET", "/installation/repositories"),
                   ("GET", self._base), ("DELETE", "/installation/token")}
        if self._history:
            allowed.update({("GET", self._base+"/branches"), ("GET", self._base+"/commits")})
        if self._history and bearer == self._token:
            allowed.update(("GET", route) for route in self._additional_reads())
        require(not self._closed and (method, path) in allowed and bearer)
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": VERSION,
                   "User-Agent": "RepoTiles-pilot", "Authorization": "Bearer " + bearer}
        expected = {"POST": 201, "GET": 200, "DELETE": 204}[method]
        # Do not retry an ambiguous token issuance, or hold a database lock while waiting.
        for attempt in range(3):
            self.requests += 1
            try:
                request = httpx.Request(method, ORIGIN+path, params=params, json=body, headers=headers)
                try:
                    response = self._send(request)
                finally:
                    del request.headers["Authorization"]
                response.request = request
                response.read()
            except httpx.TransportError:
                if method != "GET" or attempt == 2:
                    raise SourceError("GitHub 통신을 완료하지 못했습니다.") from None
            else:
                status = response.status_code
                if status == expected:
                    remaining = response.headers.get("x-ratelimit-remaining", "")
                    if re.fullmatch("[0-9]{1,10}", remaining):
                        self._remaining = int(remaining)
                        reset = response.headers.get("x-ratelimit-reset", "")
                        self._reset = int(reset) if re.fullmatch("[0-9]{1,11}", reset) else 0
                    return response
                delay = _retry(response, self._clock())
                if delay is not None:
                    raise SourceError("GitHub 요청 한도에 도달했습니다.", retry_after=delay)
                if status == 401 and (method == "DELETE" or (method == "GET" and bearer == self._token)):
                    raise _Expired("설치 토큰이 만료되었습니다.")
                if status == 404:
                    self._not_found(path)
                if status in (401, 403, 404) or 300 <= status < 400:
                    raise Denied("GitHub 접근을 확인할 수 없습니다.")
                if not (500 <= status < 600 and method == "GET" and attempt < 2):
                    raise SourceError(f"GitHub 요청이 실패했습니다. HTTP {status}")
            self._sleep(2**attempt + random.random())

    def _app(self, path, body=None):
        jwt = app_jwt(self.target.client_id, self._sign, self._clock())
        result = _json(self._request("GET" if body is None else "POST", path, jwt, body=body))
        require(isinstance(result, dict))
        return result

    def _owner(self, obj):
        require(isinstance(obj, dict) and same_id(obj.get("id"), self.target.owner_id)
                and obj.get("login") == self.target.owner)

    def _installation(self):
        t = self.target
        app = self._app("/app")
        require(same_id(app.get("id"), t.app_id) and app.get("client_id") == t.client_id)
        self._owner(app.get("owner"))
        install = self._app(self._installation_path())
        self._owner(install.get("account"))
        require(same_id(install.get("id"), t.installation_id)
                and same_id(install.get("app_id"), t.app_id)
                and install.get("repository_selection") == "selected"
                and "suspended_at" in install and install["suspended_at"] is None
                and install.get("permissions") == READ)
        return app, install

    def _issue_token(self):
        self._installation()
        permissions = READ.copy() if self._history else {"metadata": "read"}
        self._grant(permissions, {"repository_ids": [self.target.repo_id]})

    def _grant(self, permissions, scope):
        token = self._app(self._issue, {**scope, "permissions": permissions})
        value = token.get("token")
        require(isinstance(value, str) and value.isascii() and value.isprintable()
                and value and " " not in value)
        # Set it before validation so even an excessive grant is revoked on exit.
        self._token, self.released = value, False
        require(token.get("permissions") == permissions
                and token.get("repository_selection", "selected") == "selected")
        if "repositories" in token:
            self._only_target(token["repositories"])
        try:
            expiry = datetime.fromisoformat(token["expires_at"])
            require(expiry.tzinfo is not None)
            self._expires = expiry.timestamp()
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            raise Denied("설치 토큰 만료 시각을 확인할 수 없습니다.") from None
        require(0 < self._expires - self._clock() <= 3660)

    def _only_target(self, items):
        require(isinstance(items, list) and len(items) == 1 and isinstance(items[0], dict)
                and same_id(items[0].get("id"), self.target.repo_id))

    def _listing(self, token):
        listing = self._request("GET", "/installation/repositories", token,
                                params={"per_page": 100})
        items = _json(listing)
        require(isinstance(items, dict) and same_id(items.get("total_count"), 1)
                and "link" not in listing.headers)
        self._only_target(items.get("repositories"))

    def _repository(self):
        self._listing(self._token)
        obj = _json(self._request("GET", self._base, self._token))
        require(isinstance(obj, dict) and same_id(obj.get("id"), self.target.repo_id)
                and obj.get("full_name") == self.target.name
                and obj.get("visibility") == self.target.visibility)
        self._owner(obj.get("owner"))
        default = obj.get("default_branch")
        require(isinstance(default, str) and default and default.isprintable())
        self.default = default

    def _refresh(self):
        if self._renewed:
            raise Denied("토큰을 갱신한 뒤에도 인증되지 않았습니다.")
        self._renewed = True
        self._release(refreshing=True)
        self._issue_token()

    def _authenticated(self, operation):
        require(self._token and not self._closed)
        if self._expires > self._clock():
            try:
                return operation()
            except _Expired:
                pass
        self._refresh()
        if operation != self._repository:
            self._repository()
        return operation()

    def recheck(self):
        self._installation()
        self._authenticated(self._repository)

    def metadata(self, repo):
        require(self._token and same_id(repo, self.target.repo_id))
        return self.target.name, self.default

    def check_budget(self, reads):
        if self._remaining is None or self._remaining < reads:
            delay = self._reset-int(self._clock())
            raise SourceError("별도 검산과 토큰 폐기에 필요한 호출량이 부족합니다.",
                              retry_after=delay if delay > 0 else 60)

    def page(self, name, page, size, *, head=None):
        require(self._history and name == self.target.name)
        if (type(page) is not int or not 1 <= page <= 100000 or
                type(size) is not int or not 1 <= size <= 100):
            raise SourceError("페이지 범위를 확인하세요.")
        params = {"page": page, "per_page": size}
        endpoint = "/branches" if head is None else "/commits"
        if head is not None:
            params["sha"] = sha(head)
        response = self._authenticated(lambda: self._request(
            "GET", self._base+endpoint, self._token, params=params))
        rows = _json(response)
        if not isinstance(rows, list) or len(rows) > size:
            raise SourceError("GitHub 목록 형식을 확인하세요.")
        return rows, response

    def _cursor(self, response, page, rows):
        # Only copy a validated page number. Never send credentials to a supplied URL.
        links = response.headers.get("link", "")
        if not links:
            return None
        try:
            parts = links.split(",")
            seen = set()
            for part in parts:
                match = re.fullmatch(r'\s*<([^>]+)>;\s*rel="(first|prev|next|last)"\s*', part)
                if not match or match[2] in seen:
                    raise ValueError
                seen.add(match[2])
                if match[2] != "next":
                    continue
                current, nxt = response.request.url, httpx.URL(match[1])
                canonical = current.path.replace(self._base, "/repositories/"+str(self.target.repo_id))
                expected = current.params.set("page", str(page+1))
                if (not rows or nxt.scheme != "https" or nxt.host != current.host or nxt.port
                        or nxt.userinfo or nxt.fragment or nxt.path not in (current.path, canonical)
                        or sorted(nxt.params.multi_items()) != sorted(expected.multi_items())):
                    raise ValueError
            if "last" in seen and "next" not in seen:
                raise ValueError
            return page+1 if "next" in seen else None
        except (ValueError, httpx.InvalidURL):
            raise SourceError("다음 페이지의 범위 또는 커서가 잘못되었습니다.") from None

    def branches(self, name, page, size):
        rows, response = self.page(name, page, size)
        if not rows:
            raise SourceError("브랜치 목록이 비어 있어 수집을 확정하지 않았습니다.")
        try:
            pairs = [(row["name"], sha(row["commit"]["sha"])) for row in rows]
            if not all(isinstance(ref, str) and ref.isprintable() and 0 < len(ref) <= 1024
                       for ref, _ in pairs):
                raise ValueError
            return pairs, self._cursor(response, page, rows)
        except (KeyError, TypeError, ValueError):
            raise SourceError("브랜치 형식을 확인하세요.") from None

    def commits(self, name, head, page, size):
        rows, response = self.page(name, page, size, head=sha(head))
        try:
            items = [parse_commit(row) for row in rows]
            if (not items or (page == 1 and items[0].sha != head)
                    or len({item.sha for item in items}) != len(items)
                    or any(row["author"] is not None and
                           (c.author_id is None or c.author_id >= 2**63)
                           for row, c in zip(rows, items))):
                raise ValueError
            return items, self._cursor(response, page, rows)
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            raise SourceError("고정된 커밋 이력 형식을 확인하세요.") from None


class _Expired(Denied):
    pass
