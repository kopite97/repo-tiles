"""One authenticated HTTP route. No GitHub API client, sessions or query endpoints."""
import asyncio
import hashlib
import hmac
import json
import re

from . import store
from .config import Unsafe, unique

MAX_BODY = 2 * 1024 * 1024
ZERO = "0" * 40


class Rejected(Exception):
    def __init__(self, status):
        self.status = status


def expect(valid, status=400):
    if not valid:
        raise Rejected(status)


def identifier(obj):
    value = obj["id"]
    expect(type(value) is int and 0 < value < 2**63)
    return value


def parse(raw, event, target):
    try:
        obj = json.loads(raw.decode("utf-8"), object_pairs_hook=unique,
                         parse_constant=lambda _: expect(False))
        expect(isinstance(obj, dict))
        if event != "ping" or "installation" in obj:
            expect(identifier(obj["installation"]) == target.installation_id, 403)
        if event == "push" or "repository" in obj:
            expect(identifier(obj["repository"]) == target.repo_id, 403)
        if event == "ping":
            expect(not {"ref", "after", "action"}.intersection(obj) and
                   (isinstance(obj.get("zen"), str) or type(obj.get("hook_id")) is int))
            return "ignore", None
        if event == "installation":
            expect(obj["action"] in ("deleted", "suspend", "created", "unsuspend", "new_permissions_accepted"))
            return ("revoke" if obj["action"] in ("deleted", "suspend") else "ignore"), None
        if event == "installation_repositories":
            expect(obj["action"] in ("removed", "added"))
            removed = obj["repositories_removed"]
            expect(isinstance(removed, list))
            ids = {identifier(row) for row in removed}
            if obj["action"] == "removed":
                expect(target.repo_id in ids, 403)
                return "revoke", None
            expect(not ids and isinstance(obj["repositories_added"], list))
            # An expansion requires review. Never grant access from a webhook.
            return ("revoke" if any(identifier(r) != target.repo_id for r in obj["repositories_added"])
                    else "ignore"), None
        expect(event == "push" and "action" not in obj)
        ref, head = obj["ref"], obj["after"]
        expect(ref.startswith(("refs/heads/", "refs/tags/")) and len(ref.encode("utf-8")) <= 1024)
        name = ref.split("/", 2)[2]
        expect(name and ".." not in name and "@{" not in name and not name.endswith(".")
               and not re.search(r"[\x00-\x20\x7f~^:?*\[\\]", name)
               and all(p and not p.startswith(".") and not p.endswith(".lock") for p in name.split("/")))
        expect(re.fullmatch("[0-9a-f]{40}", head) and
               all(type(obj[k]) is bool for k in ("deleted", "forced", "created") if k in obj)
               and obj.get("deleted", head == ZERO) == (head == ZERO))
        if ref.startswith("refs/tags/"):
            return "ignore", None
        return "push", None if head == ZERO else head
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
        raise Rejected(400) from None


def deliver(cfg, key, raw, signature, delivery, event, at):
    expected = b"sha256=" + hmac.digest(key, raw, "sha256").hex().encode("ascii")
    expect(hmac.compare_digest(expected, signature), 401)
    expect(re.fullmatch(rb"[A-Za-z0-9_-]{1,100}", delivery))
    expect(event in (b"push", b"ping", b"installation", b"installation_repositories"))
    delivery, event = delivery.decode("ascii"), event.decode("ascii")
    fingerprint = hashlib.sha256(event.encode("ascii")+b"\0"+raw).hexdigest()
    # A running receiver may still see redelivery of the revocation itself.
    # Only a matching receipt may be acknowledged, with no new writes or reads of activity.
    if (cfg.authority/"REVOKED").exists() and not cfg.hold.exists():
        with store.connect(cfg.db) as db:
            state = store.schema(db, cfg)
            expect(state["blocked"] and state["active"], 403)
            prior = db.execute("SELECT fingerprint FROM deliveries WHERE delivery=?", (delivery,)).fetchone()
            expect(prior, 403)
            return 200 if prior[0] == fingerprint else 409
    with store.database(cfg) as db:
        prior = db.execute("SELECT fingerprint FROM deliveries WHERE delivery=?", (delivery,)).fetchone()
        if prior:
            return 200 if prior[0] == fingerprint else 409
        action, head = parse(raw, event, cfg.target)
        with store.write(db):
            store.guard(db, cfg)
            saved = db.execute("""INSERT INTO deliveries(delivery,fingerprint,event,received)
                                  VALUES(?,?,?,?) ON CONFLICT DO NOTHING""",
                               (delivery, fingerprint, event, at))
            if not saved.rowcount:
                old = db.execute("SELECT fingerprint FROM deliveries WHERE delivery=?", (delivery,)).fetchone()
                return 200 if old[0] == fingerprint else 409
            if action == "revoke":
                store.block(db, cfg, at)
            if action == "push":
                job = store.enqueue(db, "push", at, head)
                db.execute("UPDATE deliveries SET job=? WHERE delivery=?", (job, delivery))
                return 202
            return 200


def record(cfg, status, at):
    with store.database(cfg) as db, store.write(db):
        store.alert(db, "http_"+str(status), at)
        if status == 413:
            # A size rejection is unauthenticated. Cap forced polls at one per minute.
            db.execute("UPDATE state SET next_poll=min(next_poll,max(?,coalesce(checked,0)+60))", (at,))


def receiver(cfg):
    key = cfg.hook_key()
    store.probe(cfg)

    async def handle(scope, receive):
        def header(name, *, optional=False):
            values = [v for k, v in scope["headers"] if k.lower() == name]
            if optional and not values:
                return None
            expect(len(values) == 1 and values[0])
            return values[0]

        host = header(b"host")
        path = scope["raw_path"]
        expect(not scope.get("query_string"), 404)
        if (scope["method"] == "GET" and path == b"/health/ready" and host == b"127.0.0.1:8765"
                and scope.get("client") and scope["client"][0] == "127.0.0.1"):
            await asyncio.to_thread(store.probe, cfg)
            return 204
        expect(host.lower() == cfg.host.encode("ascii") and path == b"/hooks/github", 404)
        expect(scope["method"] == "POST", 405)
        expect(re.fullmatch(rb"application/json(?:\s*;\s*charset=utf-8)?", header(b"content-type").lower()), 415)
        expect(header(b"content-encoding", optional=True) is None, 415)
        size = header(b"content-length", optional=True)
        if size:
            expect(re.fullmatch(rb"[0-9]{1,16}", size) and header(b"transfer-encoding", optional=True) is None)
            expect(int(size) <= MAX_BODY, 413)
        signature = header(b"x-hub-signature-256")
        delivery = header(b"x-github-delivery")
        event = header(b"x-github-event")
        raw = bytearray()
        async with asyncio.timeout(6):
            while True:
                msg = await receive()
                expect(msg["type"] == "http.request")
                chunk = msg.get("body", b"")
                expect(len(raw)+len(chunk) <= MAX_BODY, 413)
                raw.extend(chunk)
                if not msg.get("more_body"):
                    break
        expect(size is None or int(size) == len(raw))
        return await asyncio.to_thread(deliver, cfg, key, bytes(raw), signature, delivery, event, store.now())

    async def app(scope, receive, send):
        try:
            status = await handle(scope, receive)
        except Rejected as exc:
            status = exc.status
        except TimeoutError:
            status = 408
        except (OSError, Unsafe, store.sql.Error):
            status = 503
        if status in (400, 401, 403, 409, 413):
            try:
                await asyncio.to_thread(record, cfg, status, store.now())
            except (OSError, Unsafe, store.sql.Error):
                print("receiver: alert storage unavailable", flush=True)
        elif status == 503:
            print("receiver: storage unavailable", flush=True)
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"cache-control", b"no-store"), (b"content-length", b"0")]})
        await send({"type": "http.response.body", "body": b""})

    return app
