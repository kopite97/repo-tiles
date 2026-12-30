"""Separate the App identity, selection metadata, and single-repository history scopes."""

from dataclasses import dataclass, replace
import time

import httpx

from github_pilot.contract import Contract, Denied, READ, Target, _json, require, same_id
from h2.github import positive, valid_login
from tiles.commits import SourceError, sha


class InstallationDenied(Denied):
    pass


class YieldPages(Exception):
    """Page already committed. Give another repository a turn."""


@dataclass(frozen=True)
class Identity:
    app_id: int
    client_id: str
    slug: str
    reserved: frozenset

    @classmethod
    def from_config(cls, app):
        return cls(app.app_id, app.client_id, app.slug, app.reserved)


class Connector:
    # No OAuth client secret or user token is needed in the worker.
    def __init__(self, identity, sign, *, clock=time.time, transport=None):
        self.identity, self.sign, self.clock = identity, sign, clock
        self.transport = transport or (
            lambda: httpx.HTTPTransport(verify=True, trust_env=False, retries=0)
        )

    def open(self, job, db, pulse, pages):
        app = self.identity
        require(job["repo"] not in app.reserved)
        owner, repo = job["full_name"].split("/")
        target = Target(
            app.app_id,
            app.client_id,
            job["owner"],
            owner,
            job["installation"],
            job["repo"],
            repo,
            job["visibility"],
        )
        return History(self, target, job["account_type"], db, pulse, pages)


class Session(Contract):
    def __init__(self, connector, target, kind, db, pulse, *, history):
        self.connector, self.kind, self.db, self.pulse = connector, kind, db, pulse
        self._configure(
            target, connector.transport(), connector.sign, clock=connector.clock, history=history
        )
        self.ticket = None
        self.calls = 0

    def _installation_path(self):
        return f"/app/installations/{self.target.installation_id}"

    def _send(self, request):
        if request.method != "DELETE":
            self.pulse()
            self.calls += 1
            if self.calls > 128:
                raise SourceError("단일 작업 호출 한도 초과")
        if request.url.path.endswith(("/commits", "/branches")) and self._remaining is not None:
            self.check_budget(8)
        request.extensions["timeout"] = httpx.Timeout(5, connect=4).as_dict()
        return super()._send(request)

    def _grant(self, permissions, scope):
        self.ticket = self.db.execute(
            "INSERT INTO outstanding(expires) VALUES(?)", (int(self._clock()) + 3660,)
        ).lastrowid
        super()._grant(permissions, scope)
        self.db.execute(
            "UPDATE outstanding SET expires=? WHERE id=?", (int(self._expires), self.ticket)
        )

    def _release(self, *, refreshing=False):
        if self._token is not None:
            super()._release()
            self.db.execute("DELETE FROM outstanding WHERE id=?", (self.ticket,))

    def _installation(self):
        t = self.target
        try:
            app = self._app("/app")
            require(
                same_id(app.get("id"), t.app_id)
                and app.get("client_id") == t.client_id
                and app.get("slug") == self.connector.identity.slug
                and app.get("permissions") == READ
            )
            install = self._app(self._installation_path())
            account = install.get("account")
            require(
                same_id(install.get("id"), t.installation_id)
                and same_id(install.get("app_id"), t.app_id)
                and isinstance(account, dict)
                and same_id(account.get("id"), t.owner_id)
                and account.get("type") == self.kind == install.get("target_type")
                and valid_login(account.get("login"))
                and install.get("repository_selection") == "selected"
                and install.get("suspended_at", True) is None
                and install.get("permissions") == READ
            )
            return account["login"]
        except Denied:
            raise InstallationDenied("설치 또는 앱 권한을 확인할 수 없습니다.") from None


class Selection(Session):
    def _issue_token(self):
        self.owner = self._installation()
        self._grant({"metadata": "read"}, {})

    def _only_target(self, items):
        # The metadata grant can list many repositories. No Contents calls on this client.
        require(
            isinstance(items, list)
            and all(isinstance(o, dict) and positive(o.get("id")) for o in items)
        )

    def _repository(self):
        seen, total, match = set(), None, None
        for page in range(1, 101):
            data = _json(
                self._request(
                    "GET",
                    "/installation/repositories",
                    self._token,
                    params={"per_page": 100, "page": page},
                )
            )
            if not isinstance(data, dict):
                raise SourceError("설치 목록 오류")
            count, items = data.get("total_count"), data.get("repositories")
            if (
                type(count) is not int
                or not 0 <= count <= 10000
                or not isinstance(items, list)
                or len(items) > 100
                or (total is not None and total != count)
            ):
                raise SourceError("설치 목록 변경")
            total = count
            for r in items:
                if not isinstance(r, dict) or not positive(r.get("id")) or r["id"] in seen:
                    raise SourceError("불완전한 설치 목록")
                seen.add(r["id"])
                if r["id"] == self.target.repo_id:
                    match = r
            if len(seen) == count:
                break
            if not items or len(seen) > count:
                raise SourceError("설치 목록 누락")
        else:
            raise SourceError("설치 목록 상한 초과")
        policy = getattr(self.connector, "policy", None)
        if policy and not policy.open_signup and any(not policy.permits(self.target.owner_id, self.target.installation_id, rid)
                          for rid in seen):
            raise InstallationDenied("승인하지 않은 저장소가 설치에 포함되어 있습니다.")
        if policy and policy.open_signup and any(
                not policy.launch.selected(None, self.target.owner_id, self.target.installation_id, rid)
                for rid in seen):
            raise InstallationDenied("시험 설치 범위를 벗어났습니다.")
        require(match is not None)
        owner = match.get("owner")
        require(
            isinstance(owner, dict)
            and same_id(owner.get("id"), self.target.owner_id)
            and owner.get("login") == self.owner
            and owner.get("type") == self.kind
            and match.get("visibility") == self.target.visibility
        )
        self.resolved = replace(self.target, owner=self.owner, repo=match.get("name"))
        require(match.get("full_name") == self.resolved.name)


class History(Session):
    def __init__(self, connector, target, kind, db, pulse, pages):
        super().__init__(connector, target, kind, db, pulse, history=True)
        self.pages = pages

    def _issue_token(self):
        with Selection(
            self.connector, self.target, self.kind, self.db, self.pulse, history=False
        ) as scope:
            self.target = scope.resolved
            self._base = "/repos/" + self.target.name
        self._grant(READ.copy(), {"repository_ids": [self.target.repo_id]})

    _permission_route = None

    def _additional_reads(self):
        return (self._permission_route,) if self._permission_route else ()

    def administrator(self, uid, login):
        require(positive(uid) and valid_login(login))
        self._permission_route = self._base + "/collaborators/" + login + "/permission"
        try:
            result = _json(self._request("GET", self._permission_route, self._token))
        finally:
            self._permission_route = None
        user = result.get("user") if isinstance(result, dict) else None
        if not (isinstance(user, dict) and same_id(user.get("id"), uid)
                and result.get("permission") in ("admin", "write", "read", "none")):
            raise SourceError("관리자 권한 응답을 확인할 수 없습니다.")
        return result["permission"] == "admin"

    def _not_found(self, path):
        if path == self._base + "/commits":
            self._repository()
            raise SourceError("고정된 커밋을 조회할 수 없습니다.")
        super()._not_found(path)

    def page(self, name, page, size, *, head=None):
        if head is not None:
            if not self.pages:
                raise YieldPages
            self.pages -= 1
        return super().page(name, page, size, head=head)

    def branches(self, name, page, size):
        rows, response = self.page(name, page, size)
        cursor = self._cursor(response, page, rows)
        if not rows and (page != 1 or cursor):
            raise SourceError("불완전한 브랜치 목록")
        try:
            result = [(r["name"], sha(r["commit"]["sha"])) for r in rows]
            if any(
                not isinstance(n, str) or not n.isprintable() or not 0 < len(n) <= 1024
                for n, _ in result
            ):
                raise ValueError
            return result, cursor
        except (KeyError, TypeError, ValueError):
            raise SourceError("브랜치 형식 오류") from None
