"""Authenticated local webhook boundary and in-process synthetic deliveries."""
import hmac
import json
import re
import secrets
import uuid

from . import queue
from .mock import DEMO_REF, ZERO, replay
from .store import database, transaction

# Generated for this local process only. No credentials or remote App configuration.
_SECRET = secrets.token_bytes(32)
MAX_BYTES = 2 * 1024 * 1024


class Rejected(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


def signature(raw, key=_SECRET):
    return "sha256=" + hmac.digest(key, raw, "sha256").hex()


def _id(value):
    if type(value) is not int or not 0 < value < 2**63:
        raise ValueError
    return value


def _parse(raw, event):
    try:
        data = json.loads(raw.decode("utf-8"))
        installation = _id(data["installation"]["id"])
        if event == "installation" and data.get("action") in ("deleted", "suspend"):
            return installation, None, data["action"], "", ""
        if event == "installation_repositories" and data.get("action") == "removed":
            removed = {_id(r["id"]) for r in data["repositories_removed"]}
            if removed:
                return installation, removed, "removed", "", ""
        if event != "push":
            raise ValueError
        repo = _id(data["repository"]["id"])
        ref, head = data["ref"], data["after"]
        if not re.fullmatch(r"[0-9a-f]{40}", head):
            raise ValueError
        if not ref.startswith(("refs/heads/", "refs/tags/")) or len(ref.encode("utf-8")) > 1024:
            raise ValueError
        name = ref.split("/", 2)[2]
        if (not name or ".." in name or "@{" in name or name.endswith(".")
                or re.search(r"[\x00-\x20\x7f~^:?*\[\\]", name)
                or any(not s or s.startswith(".") or s.endswith(".lock") for s in name.split("/"))):
            raise ValueError
        if any(type(data[k]) is not bool for k in ("deleted", "forced", "created") if k in data):
            raise ValueError
        if data.get("deleted", head == ZERO) != (head == ZERO):
            raise ValueError
        action = ("tag" if ref.startswith("refs/tags/") else "delete" if head == ZERO else
                  "force" if data.get("forced") else "create" if data.get("created") else "update")
        return installation, repo, action, name, head
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
        raise Rejected(400, "지원하지 않는 이벤트 또는 잘못된 본문입니다.") from None


def receive(path, raw, signed, delivery, event, *, at=None, fault=None, key=_SECRET, binding=None):
    if len(raw) > MAX_BYTES:
        raise Rejected(413, "모의 이벤트 크기를 초과했습니다.")
    if (not key or not isinstance(signed, str) or not signed.isascii()
            or not hmac.compare_digest(signature(raw, key), signed)):
        raise Rejected(401, "서명이 일치하지 않습니다.")
    if not isinstance(delivery, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", delivery):
        raise Rejected(400, "전달 ID가 올바르지 않습니다.")
    if binding and event == "ping":
        return dict(result="pong", job=None)
    installation, repo, action, ref, head = _parse(raw, event)
    if binding and installation != binding[0]:
        raise Rejected(403, "등록되지 않은 설치입니다.")
    at = queue.timestamp() if at is None else at
    with database(path) as db, transaction(db, write=True):
        bound_repo = binding[1] if binding else None
        registered = db.execute("""SELECT repo,enabled FROM projects
                                   WHERE installation_id=? AND (? IS NULL OR repo=?)""",
                                (installation, bound_repo, bound_repo)).fetchone()
        allowed = repo if isinstance(repo, set) else {repo}
        if not registered or (repo is not None and registered["repo"] not in allowed):
            raise Rejected(403, "등록되지 않은 설치 또는 저장소입니다.")
        repo = registered["repo"]
        previous = db.execute("SELECT repo,job_id FROM deliveries WHERE delivery_id=?",
                              (delivery,)).fetchone()
        if previous:
            if previous["repo"] != repo:
                raise Rejected(409, "이미 사용한 전달 ID입니다.")
            return dict(result="duplicate", job=previous["job_id"])
        if not registered["enabled"]:
            raise Rejected(403, "수집 권한이 철회되었습니다.")
        job = None
        if event in ("installation", "installation_repositories"):
            queue.revoke(db, repo, at)
            result = "revoked"
        elif action == "tag":
            result = "ignored"
        else:
            # Only the immutable head matters. Never use the event's truncated commit array.
            job = queue.enqueue(db, repo, "push", at, ref, head, fault)
            result = "accepted"
        db.execute("""INSERT INTO deliveries(delivery_id,repo,received,event,action,job_id)
                      VALUES(?,?,?,?,?,?)""", (delivery, repo, at, event, action, job))
        return dict(result=result, job=job)


def simulate(path, repo, scenario, *, at=None):
    """Upstream edits survive missed notifications, independently of webhook storage."""
    with database(path) as db, transaction(db, write=True):
        if not queue.project(db, repo)["active_run"]:
            raise ValueError("초기 수집을 먼저 완료하세요.")
        upstream = replay(db, repo)
        if scenario in ("tag", "invalid"):
            payload = upstream.advance("create")
            if scenario == "tag":
                payload["ref"] = "refs/tags/test"
            payloads = [payload]
        else:
            if scenario == "delete" and DEMO_REF not in upstream.refs:
                raise ValueError("먼저 모의 Push로 lab/updates 브랜치를 만드세요.")
            if scenario == "create" and DEMO_REF in upstream.refs:
                raise ValueError("lab/updates 브랜치가 이미 있습니다.")
            actions = (["push", "force"] if scenario == "reverse" else
                       [scenario] if scenario in ("bulk", "force", "delete", "create", "examples") else ["push"])
            payloads = []
            for action in actions:
                db.execute("INSERT INTO mock_events(repo,action) VALUES(?,?)", (repo, action))
                payloads.append(upstream.advance(action))
    if scenario == "missed":
        return [dict(result="missed", job=None)]
    results = []
    for payload in reversed(payloads):
        raw = json.dumps(payload, separators=(",", ":")).encode()
        signed = signature(raw + b" " if scenario == "invalid" else raw)
        delivery = str(uuid.uuid4())
        fault = scenario if scenario in ("rate", "outage") else None
        for _ in range(2 if scenario == "duplicate" else 1):
            results.append(receive(path, raw, signed, delivery, "push", at=at, fault=fault))
    return results
