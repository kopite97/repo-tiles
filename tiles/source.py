"""Parse a narrow REST response shape. The transport cannot open network sockets."""
from email.utils import parsedate_to_datetime
import re

import httpx


from .commits import Commit, SourceError, parse_commit, sha


def _response_error(response):
    status, headers = response.status_code, response.headers
    after = headers.get("retry-after", "")
    delay = int(after) if re.fullmatch("[0-9]{1,9}", after) else 0
    reset = 0
    if after and not delay:
        try:
            reset = int(parsedate_to_datetime(after).timestamp())
        except (TypeError, ValueError, OverflowError, OSError):
            pass
    limit = headers.get("x-ratelimit-reset", "")
    if (status in (403, 429) or headers.get("x-ratelimit-remaining") == "0") and re.fullmatch("[0-9]{1,11}", limit):
        reset = max(reset, int(limit))
    if status == 429 and not (delay or reset):
        delay = 60
    return SourceError(f"모의 요청이 실패했습니다. HTTP {status}", retry_after=delay, reset_at=reset)


class MockREST:
    def __init__(self, responder):
        self.client = httpx.Client(base_url="https://repotiles.invalid",
                                   transport=httpx.MockTransport(responder),
                                   trust_env=False, follow_redirects=False)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.client.close()

    def _get(self, path, params=None):
        try:
            response = self.client.get(path, params=params)
        except httpx.HTTPError:
            raise SourceError("모의 응답을 받지 못했습니다.") from None
        if response.status_code != 200:
            raise _response_error(response)
        return response

    def metadata(self, repo):
        try:
            obj = self._get(f"/repositories/{repo}").json()
            name, default = obj["full_name"], obj["default_branch"]
            if obj["id"] != repo or not re.fullmatch(r"[\w.-]+/[\w.-]+", name) or not default:
                raise ValueError
            return name, default
        except (KeyError, TypeError, ValueError):
            raise SourceError("저장소 정보가 일치하지 않습니다.") from None

    def _list(self, path, page, size, parse, **params):
        response = self._get(path, dict(params, page=page, per_page=size))
        try:
            items = response.json()
            if not isinstance(items, list) or len(items) > size:
                raise ValueError
            # Only consume a verified page number. Never request an arbitrary Link URL.
            link = response.links.get("next")
            if link:
                url = httpx.URL(link["url"])
                if not items or url != response.request.url.copy_set_param("page", str(page+1)):
                    raise ValueError
            if page > 1 and not items:
                raise ValueError
            return [parse(obj) for obj in items], page+1 if link else None
        except (KeyError, TypeError, ValueError, AttributeError, httpx.InvalidURL):
            raise SourceError("응답 형식 또는 다음 페이지가 올바르지 않습니다.") from None

    def branches(self, name, page, size):
        def branch(obj):
            ref = obj["name"]
            if not isinstance(ref, str) or not ref:
                raise ValueError
            return ref, sha(obj["commit"]["sha"])
        return self._list(f"/repos/{name}/branches", page, size, branch)

    def commits(self, name, head, page, size):
        rows, cursor = self._list(f"/repos/{name}/commits", page, size, parse_commit, sha=head)
        if not rows or (page == 1 and rows[0].sha != head):
            raise SourceError("고정한 브랜치 끝 커밋과 응답이 다릅니다.")
        return rows, cursor
