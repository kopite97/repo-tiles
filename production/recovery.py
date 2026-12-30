"""Online, authenticated snapshots. Recovery always starts on a fresh, held volume."""
from hashlib import sha256
import json
from pathlib import Path
import re
import secrets
from tempfile import TemporaryDirectory

from cryptography.fernet import Fernet

from . import collection, store, worker
from .config import check


def examine(db, cfg):
    state = store.schema(db, cfg)
    check(not state["blocked"])
    check([row[0] for row in db.execute("PRAGMA integrity_check")] == ["ok"])
    check(not db.execute("PRAGMA foreign_key_check").fetchone())
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    check(tables == {"state", "jobs", "deliveries", "tips", "stage", "seen", "commits",
                     "branches", "daily", "alerts", "outstanding"})
    count, team = collection.audit(db)
    return dict(schema=store.SCHEMA, version=state["version"], checked=state["checked"],
                authorized=state["authorized"], commits=count, team=team)


def crypt(cfg):
    return Fernet((cfg.secrets/"backup_key").read_bytes().strip())


def snapshot(cfg, vault, clock=store.now):
    try:
        with TemporaryDirectory() as tmp:
            key = crypt(cfg)
            path = Path(tmp)/"snapshot.sqlite3"
            path.touch(mode=0o600)
            with store.database(cfg) as db, store.connect(path) as copy:
                db.backup(copy, pages=256, sleep=0.05)
                check(copy.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete")
                meta = examine(copy, cfg)
            raw = path.read_bytes()
            meta.update(bytes=len(raw), sha256=sha256(raw).hexdigest(), created=clock())
            blob = key.encrypt(json.dumps(meta, sort_keys=True).encode("ascii")+b"\n"+raw)
            name = secrets.token_hex(16)+".fernet"
            store.exclusive_file(vault/name, blob)
            with store.database(cfg) as db:
                db.execute("UPDATE state SET backed_up=?", (meta["created"],))
            return dict(snapshot=name, bytes=len(blob), sha256=sha256(blob).hexdigest())
    except Exception:
        with store.database(cfg) as db:
            store.alert(db, "backup", clock())
        raise


def unpack(cfg, vault, name, path):
    check(re.fullmatch(r"[0-9a-f]{32}\.fernet", name) and not (vault/name).is_symlink())
    header, raw = crypt(cfg).decrypt((vault/name).read_bytes()).split(b"\n", 1)
    meta = json.loads(header)
    check(meta.pop("bytes") == len(raw) and meta.pop("sha256") == sha256(raw).hexdigest())
    created = meta.pop("created")
    store.exclusive_file(path, raw)
    with store.connect(path) as db:
        check(examine(db, cfg) == meta)
    return created


def verify(cfg, vault, name):
    with TemporaryDirectory() as tmp:
        stamp = unpack(cfg, vault, name, Path(tmp)/"verified.sqlite3")
        return dict(integrity=True, schema=store.SCHEMA, created=stamp)


def restore(cfg, vault, name):
    check(not any(cfg.data.iterdir()))
    store.exclusive_file(cfg.hold, b"quarantined")
    created = unpack(cfg, vault, name, cfg.db)
    with store.connect(cfg.db) as db:
        check(db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal")
        with store.write(db):
            db.execute("UPDATE state SET active=0,authorized=NULL,beat=NULL,next_poll=0")
            db.execute("UPDATE jobs SET status='queued',lease=NULL,until=NULL WHERE status='running'")
    return dict(held=True, created=created)


def recover(cfg, clock=store.now):
    """Operator-only cutover. Requires the original authority and both old roles stopped."""
    sign = cfg.signer()
    with store.lock(cfg, "receiver"), store.lock(cfg, "worker"):
        with store.database(cfg, held=True) as db, store.write(db):
            examine(db, cfg)
            check(not db.execute("SELECT 1 FROM jobs WHERE status='failed'").fetchone())
            store.enqueue(db, "full", clock())
        # Start with current authorization and a full verification. Drain saved deliveries too.
        while worker.step(cfg, sign, held=True, clock=clock):
            pass
        with store.database(cfg, held=True) as db, store.write(db):
            state = store.guard(db, cfg, held=True)
            check(state["authorized"] is not None and 0 <= clock()-state["authorized"] < store.POLL)
            check(not db.execute("SELECT 1 FROM jobs WHERE status<>'done'").fetchone())
            check(not db.execute("SELECT 1 FROM outstanding WHERE expires>?", (clock(),)).fetchone())
            examine(db, cfg)
            db.execute("UPDATE state SET active=1,beat=NULL")
        store.authority(cfg)
        cfg.hold.unlink()
    return dict(held=False, verified=True)
