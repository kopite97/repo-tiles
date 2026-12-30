"""Signature and delivery handling for one H App. No network or history reads on receipt."""

import asyncio
from hashlib import sha256
import hmac
import json
import re
import sqlite3
import time
from types import SimpleNamespace

from h2 import registry
from h2.github import positive
from production.config import unique
from production.receiver import MAX_BODY, Rejected, expect, parse as parse_push
from . import control

EVENTS = {
    "ping",
    "push",
    "installation",
    "installation_repositories",
    "github_app_authorization",
    "repository",
    "member",
}


def identifier(item):
    expect(isinstance(item, dict) and positive(item.get("id")))
    return item["id"]


def ids(items):
    expect(isinstance(items, list))
    result = {identifier(o) for o in items}
    expect(len(result) == len(items))
    return result


def route(db, app_id, event, raw, now, policy=None):
    obj = json.loads(
        raw.decode("utf8"), object_pairs_hook=unique, parse_constant=lambda _: expect(False)
    )
    expect(isinstance(obj, dict))
    action = obj.get("action")
    if event == "ping":
        expect("zen" in obj or "hook_id" in obj)
        return
    if event == "github_app_authorization":
        expect(action == "revoked")
        uid = identifier(obj["sender"])
        if policy and policy.open_signup and not db.execute(
                "SELECT 1 FROM accounts WHERE uid=?", (uid,)).fetchone():
            return
        if policy and not policy.open_signup and uid not in policy.allowed:
            return
        control.revoke_user(db, uid, now)
        return
    installation = obj["installation"]
    iid = identifier(installation)
    if "app_id" in installation:
        expect(positive(installation["app_id"]) and installation["app_id"] == app_id, 403)
    if policy:
        if policy.open_signup:
            selected = dict(db.execute("SELECT repo,owner FROM h6_scope WHERE installation=?", (iid,)))
        else:
            selected = {rid: owner for owner, approved, rid in policy.targets if approved == iid}
        if not selected:
            return
        if "account" in installation and identifier(installation["account"]) not in selected.values():
            control.hold(db, iid, now, reason="installation")
            return
    if event == "installation":
        expect(action in ("created", "deleted", "suspend", "unsuspend", "new_permissions_accepted"))
        if action in ("deleted", "suspend", "new_permissions_accepted"):
            control.hold(db, iid, now, reason="installation")
        # A new or resumed installation never grants or restores any local role.
        return
    if event == "installation_repositories":
        expect(action in ("added", "removed"))
        removed, added = ids(obj["repositories_removed"]), ids(obj["repositories_added"])
        expect(not removed.intersection(added))
        if (
            (policy and not policy.open_signup and added.difference(selected))
            or obj.get("repository_selection") != "selected"
            or (action == "removed" and not removed)
            or (action == "added" and not added)
        ):
            control.hold(db, iid, now, reason="installation")
        else:
            for rid in removed:
                control.hold(db, iid, now, rid=rid, reason="repository")
        return
    rid = identifier(obj["repository"])
    row = db.execute(
        """SELECT * FROM repositories WHERE repo=? AND installation=?
                         AND status='registered'""",
        (rid, iid),
    ).fetchone()
    if not row:
        return
    if policy and not policy.permits(row["owner"], iid, rid, db=db):
        return
    repository = obj["repository"]
    if ("owner" in repository and identifier(repository["owner"]) != row["owner"]) or (
        "visibility" in repository and repository["visibility"] != row["visibility"]
    ):
        control.hold(db, iid, now, rid=rid, reason="repository")
        return
    if event == "member":
        expect(action in ("added", "edited", "removed"))
        if action in ("edited", "removed"):
            control.revoke_user(db, identifier(obj["member"]), now, rid=rid)
        return
    if event == "repository":
        expect(isinstance(action, str))
        if action in ("transferred", "deleted", "privatized", "publicized", "archived"):
            control.hold(db, iid, now, rid=rid, reason="repository")
        elif action in ("renamed", "edited"):
            db.execute("UPDATE sources SET next_poll=0 WHERE repo=?", (rid,))
        return
    expect(event == "push")
    kind, head = parse_push(raw, event, SimpleNamespace(installation_id=iid, repo_id=rid))
    if kind == "push":
        return control.enqueue(db, rid, row["generation"], "push", now, head)


class Receiver:
    def __init__(self, path, app_id, key, host, *, clock=time.time, policy=None):
        self.policy = policy
        if not (
            positive(app_id)
            and isinstance(key, bytes)
            and len(key) >= 32
            and re.fullmatch(r"[a-z0-9.-]+", host)
        ):
            raise ValueError("H3 전용 수신 설정을 확인하세요.")
        with registry.connection(path) as db:
            control.active(db)
            control.require(db.execute("SELECT app_id FROM registry").fetchone()[0] == app_id)
        self.path, self.app_id, self.key, self.host, self.clock = (
            path,
            app_id,
            key,
            host.encode(),
            clock,
        )

    def deliver(self, raw, signature, delivery, event):
        expect(0 < len(raw) <= MAX_BODY, 413)
        expected = b"sha256=" + hmac.digest(self.key, raw, "sha256").hex().encode()
        expect(hmac.compare_digest(signature, expected), 401)
        expect(re.fullmatch(rb"[a-zA-Z0-9_-]{1,100}", delivery))
        expect(event.isascii() and event.decode() in EVENTS)
        delivery, event = delivery.decode(), event.decode()
        digest = sha256(event.encode() + b"\0" + raw).hexdigest()
        now = int(self.clock())
        with registry.write(self.path) as db:
            control.active(db)
            managed = registry.managed(db)
            if managed:
                expect(self.policy and self.policy.open_signup and self.policy.launch.receive
                       and now < self.policy.launch.until and db.execute(
                           "SELECT 1 FROM h6_live,h5 WHERE binding=? AND document=?",
                           (self.policy.binding, self.policy.launch.document)).fetchone(), 403)
                if registry.size(db) >= registry.CONTROL_LIMIT:
                    registry.halt(db, now, "capacity")
                    return 503
                db.execute("DELETE FROM receipts WHERE received<?", (now - 3*86400,))
            receipt = db.execute(
                "SELECT fingerprint FROM receipts WHERE delivery=?", (delivery,)
            ).fetchone()
            if receipt:
                if receipt[0] == digest:
                    return 200
                db.execute("UPDATE receipts SET conflicts=conflicts+1 WHERE delivery=?", (delivery,))
                registry.record(db, now, None, "delivery_conflict", result=409)
                return 409
            try:
                job = route(db, self.app_id, event, raw, now, self.policy)
            except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
                raise Rejected(400) from None
            if managed and not job and event in ("ping", "push"):
                # No replay state is needed for an ignored delivery.
                return 200
            if managed and db.execute("SELECT count(*) FROM receipts").fetchone()[0] >= 4096:
                registry.halt(db, now, "receipt_limit")
                return 503
            db.execute(
                """INSERT INTO receipts(delivery,fingerprint,event,received,job)
                          VALUES(?,?,?,?,?)""",
                (delivery, digest, event, now, job),
            )
            return 202 if job else 200

    async def handle(self, scope, receive):
        def header(key, optional=False):
            values = [v for k, v in scope["headers"] if k.lower() == key]
            if not values and optional:
                return None
            expect(len(values) == 1 and values[0])
            return values[0]

        expect(
            scope["method"] == "POST"
            and scope.get("raw_path") == b"/hooks/github"
            and not scope.get("query_string")
            and header(b"host").lower() == self.host,
            404,
        )
        expect(
            header(b"content-type").split(b";")[0].strip().lower() == b"application/json"
            and not header(b"content-encoding", True),
            415,
        )
        size = header(b"content-length", True)
        if size is not None:
            expect(re.fullmatch(rb"[0-9]{1,9}", size) and int(size) <= MAX_BODY, 413)
        signature = header(b"x-hub-signature-256")
        delivery, event = header(b"x-github-delivery"), header(b"x-github-event")
        body = bytearray()
        async with asyncio.timeout(6):
            while True:
                msg = await receive()
                expect(msg["type"] == "http.request")
                body.extend(msg.get("body", b""))
                expect(len(body) <= MAX_BODY, 413)
                if not msg.get("more_body"):
                    break
        expect(size is None or len(body) == int(size))
        return await asyncio.to_thread(self.deliver, bytes(body), signature, delivery, event)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            raise RuntimeError("HTTP only")
        try:
            status = await self.handle(scope, receive)
        except Rejected as e:
            status = e.status
        except TimeoutError:
            status = 408
        except (OSError, sqlite3.Error, control.Stale):
            status = 503
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [(b"content-length", b"0"), (b"cache-control", b"no-store")],
            }
        )
        await send({"type": "http.response.body", "body": b""})
