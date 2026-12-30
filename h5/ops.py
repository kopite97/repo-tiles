"""Explicit first initialization, encrypted snapshots and offline restore audits. Never promote an archive."""

from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sys
import time
from dataclasses import replace

from cryptography.fernet import Fernet
from h2 import registry
from h3 import control, recovery
from h4 import store

from . import config
from .config import require


def initialize(path, cfg):
    # No automatic adoption of an H2/H3/H4 DB or overwrite of an existing installation.
    require(not os.path.lexists(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(mode=0o600, exist_ok=False)
    registry.migrate(path, cfg, initialize=True)
    control.initialize(path, cfg)
    store.initialize(path)
    with registry.write(path) as db:
        db.execute(
            "CREATE TABLE h5(slot INTEGER PRIMARY KEY CHECK(slot=1),version INTEGER NOT NULL CHECK(version=1),binding TEXT NOT NULL) STRICT"
        )
        db.execute("INSERT INTO h5 VALUES(1,1,?)", (cfg.binding,))
        if cfg.open_signup:
            db.execute("""CREATE VIEW h6_scope AS
                          SELECT owner,installation,repo FROM connection_consent""")
            db.execute("CREATE TABLE protected_repos(repo INTEGER PRIMARY KEY) STRICT")
            db.executemany("INSERT INTO protected_repos VALUES(?)", [(r,) for r in cfg.reserved])
            db.execute("""CREATE TRIGGER protect_existing BEFORE INSERT ON connection_consent
                WHEN EXISTS (SELECT 1 FROM protected_repos WHERE repo=NEW.repo)
                BEGIN SELECT RAISE(ABORT,'protected repository'); END""")
        else:
            db.execute("""CREATE TABLE h6_scope(
                owner INTEGER NOT NULL, installation INTEGER NOT NULL, repo INTEGER PRIMARY KEY
            ) STRICT""")
            db.executemany("INSERT INTO h6_scope VALUES(?,?,?)", cfg.targets)
        db.execute("""CREATE TABLE h6_proofs(
            repo INTEGER NOT NULL, generation INTEGER NOT NULL, uid INTEGER NOT NULL,
            login TEXT NOT NULL, checked INTEGER NOT NULL, PRIMARY KEY(repo,uid)
        ) STRICT""")
        for action in ("UPDATE", "DELETE"):
            db.execute(f"""CREATE TRIGGER h6_forget_{action} AFTER {action} ON memberships
                BEGIN DELETE FROM h6_proofs WHERE uid=OLD.uid AND repo=OLD.repo; END""")
        db.execute("""CREATE TRIGGER h6_registration BEFORE INSERT ON repositories
            WHEN NOT EXISTS (SELECT 1 FROM h6_scope WHERE owner=NEW.owner AND
                installation=NEW.installation AND installation>0 AND repo=NEW.repo)
            BEGIN SELECT RAISE(ABORT,'unapproved registration'); END""")
        db.execute("""CREATE TRIGGER h6_work BEFORE INSERT ON work
            WHEN NOT EXISTS (SELECT 1 FROM h6_scope JOIN repositories USING(owner,installation,repo)
                WHERE repo=NEW.repo AND installation>0 AND generation=NEW.generation)
            BEGIN SELECT RAISE(ABORT,'unapproved job'); END""")
        if cfg.open_signup:
            import sqlite3
            statement = ""
            for line in Path(__file__).with_name("launch.sql").read_text("utf8").splitlines(True):
                statement += line
                if sqlite3.complete_statement(statement):
                    db.execute(statement)
                    statement = ""
            require(not statement.strip())
            db.execute("INSERT INTO h6_launch(slot,document) VALUES(1,?)", (cfg.launch.document,))
            db.execute("INSERT INTO h6_revisions VALUES(?,?)", (cfg.launch.revision, cfg.binding))
        config.bound(db, cfg)


def install_invites(db):
    # Upgrade a pre-invitation v2 registry, keeping all data and revision bindings.
    import sqlite3
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='h6_invitations'").fetchone():
        return
    db.execute("DROP VIEW h6_collectible")
    for trigger in ("h6_accounts", "h6_connect"):
        db.execute("DROP TRIGGER " + trigger)
    sql = Path(__file__).with_name("launch.sql").read_text("utf8")
    statement = ""
    for line in sql[sql.index("CREATE TABLE h6_invitations"):sql.index("CREATE TRIGGER h6_no_consent_edit")].splitlines(True):
        statement += line
        if sqlite3.complete_statement(statement):
            db.execute(statement)
            statement = ""
    require(not statement.strip())


def transition(path, cfg, proposed):
    """Apply only while services are stopped. Reverting capabilities also takes a new revision."""
    require(cfg.open_signup and proposed.open_signup)
    require(proposed.launch.revision == cfg.launch.revision + 1)
    require(proposed == replace(cfg, launch=proposed.launch, spki_sha256=proposed.spki_sha256,
                                 installation_metadata_probe=proposed.installation_metadata_probe))
    with registry.write(path) as db:
        config.bound(db, cfg)
        if proposed.launch.login == "invited":
            install_invites(db)
            require(not cfg.launch.login == "invited" or cfg.launch.operators == proposed.launch.operators)
        require(db.execute("SELECT beat FROM h3").fetchone()[0] is None)
        require(not db.execute("SELECT 1 FROM work WHERE status='running'").fetchone())
        now = int(time.time())
        db.execute("UPDATE work SET status='cancelled',lease=NULL,until=NULL WHERE status IN ('queued','failed')")
        db.execute("DELETE FROM h6_proofs")
        db.execute("UPDATE h6_launch SET document=?,halted=0", (proposed.launch.document,))
        db.execute("UPDATE h5 SET binding=?", (proposed.binding,))
        db.execute("INSERT INTO h6_revisions VALUES(?,?)", (proposed.launch.revision, proposed.binding))
        if now >= cfg.launch.until:
            db.execute("DELETE FROM h6_history")
        db.execute("DELETE FROM h6_history WHERE repo NOT IN (SELECT repo FROM h6_collectible)")
        if not proposed.launch.publish or now >= cfg.launch.until:
            db.execute("UPDATE widgets SET paused=1,version=version+1 WHERE published IS NOT NULL AND paused=0")
        registry.record(db, now, None, "transition", version=proposed.launch.revision)
        config.bound(db, proposed)


def status(path, cfg):
    with registry.connection(path, readonly=True) as db:
        db.execute("BEGIN")
        config.bound(db, cfg)
        recovery.audit_db(db)
        result = {table: db.execute("SELECT count(*) FROM " + table).fetchone()[0]
                  for table in ("accounts","repositories","work","widgets","receipts","h6_scope")}
        result["active_work"] = db.execute("SELECT count(*) FROM work WHERE status IN ('queued','running')").fetchone()[0]
        if cfg.open_signup:
            result["live"] = bool(db.execute("SELECT 1 FROM h6_live").fetchone())
            result["collectible"] = db.execute("SELECT count(*) FROM h6_collectible").fetchone()[0]
            result["revision"] = cfg.launch.revision
            result["halted"] = bool(db.execute("SELECT halted FROM h6_launch").fetchone()[0])
        return result


def nominate(path, cfg, proposed):
    """Offline transition from an empty pilot to one separately approved candidate."""
    require(not cfg.open_signup and not cfg.targets and len(proposed.targets) == 1)
    owner, iid, repo = proposed.targets[0]
    require(iid == 0 and owner in cfg.allowed)
    require(proposed == replace(cfg, targets=proposed.targets, spki_sha256=proposed.spki_sha256,
                                installation_metadata_probe=True))
    with registry.write(path) as db:
        config.bound(db, cfg)
        require(db.execute("SELECT beat FROM h3").fetchone()[0] is None)
        require(not db.execute("SELECT 1 FROM repositories").fetchone())
        db.execute("INSERT INTO h6_scope VALUES(?,?,?)", (owner, iid, repo))
        db.execute("UPDATE h5 SET binding=?", (proposed.binding,))
        registry.record(db, int(time.time()), None, "nominate", repo=repo)
        config.bound(db, proposed)


def bind_installation(path, cfg, owner, iid):
    """Offline only. Bind a predeclared owner once, never add a new target."""
    require(type(iid) is int and iid > 0)
    require(any(o == owner and i == 0 for o, i, _ in cfg.targets))
    updated = replace(cfg, targets=tuple(
        (o, iid if o == owner else i, r) for o, i, r in cfg.targets
    ))
    with registry.write(path) as db:
        config.bound(db, cfg)
        require(db.execute("SELECT beat FROM h3").fetchone()[0] is None)
        require(not db.execute("SELECT 1 FROM work WHERE status='running'").fetchone())
        db.execute("UPDATE h6_scope SET installation=? WHERE owner=?", (iid, owner))
        db.execute("UPDATE h5 SET binding=?", (updated.binding,))
        registry.record(db, int(time.time()), None, "bind_installation", subject=iid)
        config.bound(db, updated)
    return updated


def policy(db):
    """Independent of work heartbeats. Include changes affecting publication, not only retired keys."""

    def rows(sql):
        return [list(r) for r in db.execute(sql)]

    addresses = {}
    for key, retired, paused, revision, document in db.execute("""
        SELECT a.key,a.retired,w.paused,w.published,p.document FROM addresses a
        JOIN widgets w ON a.widget=w.id
        LEFT JOIN publications p ON p.widget=w.id AND p.revision=w.published"""):
        addresses[sha256(key.encode()).hexdigest()] = [
            retired,
            paused,
            revision,
            sha256(document.encode()).hexdigest() if document else None,
        ]
    return dict(
        binding=db.execute("SELECT binding FROM h5 WHERE slot=1").fetchone()[0],
        connections=rows("""SELECT r.repo,r.installation,r.owner,r.generation,r.version,r.status,s.storage
                          FROM repositories r JOIN sources s USING(repo,generation) ORDER BY r.repo"""),
        members=rows("SELECT repo,uid,role FROM memberships ORDER BY repo,uid"),
        revoked=rows("SELECT seq,uid FROM revoked ORDER BY seq"),
        addresses=addresses,
        **(dict(invitations=rows("SELECT * FROM h6_invitations ORDER BY uid"),
                approvals=rows("SELECT * FROM h6_publications ORDER BY widget"))
           if db.execute("SELECT 1 FROM sqlite_schema WHERE name='h6_invitations'").fetchone() else {}),
        **(dict(launch=rows("SELECT document,halted FROM h6_launch"),
                revisions=rows("SELECT revision,binding FROM h6_revisions ORDER BY revision"),
                consent=rows("SELECT * FROM connection_consent ORDER BY repo"),
                history=rows("SELECT * FROM h6_history ORDER BY repo"))
           if registry.managed(db) else {}),
    )


def checkpoint(path, cfg, destination, key):
    """Seal a separate access ledger. It must still match a live authority at comparison time."""
    with registry.write(path) as db:
        config.bound(db, cfg)
        record = {"v": 1, "policy": policy(db), "at": int(time.time())}
        sealed = Fernet(key).encrypt(json.dumps(record, sort_keys=True).encode())
        with destination.open("xb") as out:
            out.write(sealed)
            out.flush()
            os.fsync(out.fileno())


def audit(path, cfg, archive, ledger, folder, backup_key, ledger_key, *, offline=False):
    require(backup_key != ledger_key and not folder.exists())
    current = json.loads(Fernet(ledger_key).decrypt(ledger.read_bytes()))
    require(current["v"] == 1 and current["policy"]["binding"] == cfg.binding)

    def check_live(db):
        config.bound(db, cfg)
        require(current["policy"] == policy(db))

    if not offline:
        with registry.connection(path, readonly=True) as live:
            live.execute("BEGIN")
            check_live(live)
    report = recovery.restore(archive, folder, backup_key)
    copy = folder / "control.sqlite3"
    with registry.write(copy) as db:
        require(db.execute("PRAGMA application_id").fetchone()[0] == recovery.QUARANTINE)
        require(db.execute("SELECT frozen FROM h3").fetchone()[0] == 1)
        old = policy(db)
        now = current["policy"]
        if cfg.open_signup:
            # Only a prior policy in this independently sealed revision chain is comparable.
            chain = old["revisions"]
            require(chain and chain[-1][1] == old["binding"]
                    and chain == now["revisions"][:len(chain)])
        else:
            require(old["binding"] == cfg.binding)
        visible = {k for k, v in old["addresses"].items() if not v[0] and not v[1]}
        admins = {tuple(r) for r in old["members"] if r[2] == "admin"}
        revoked = admins - {tuple(r) for r in now["members"] if r[2] == "admin"}
        changed = sum(now["addresses"].get(k) != old["addresses"][k] for k in visible)
        # Defense in depth. Even changing the quarantine marker alone cannot republish anything.
        if registry.managed(db):
            registry.halt(db, int(time.time()), "quarantine")
        db.execute("DELETE FROM memberships")
        db.execute(
            "UPDATE repositories SET status='held',generation=generation+1 WHERE status='registered'"
        )
        db.execute("UPDATE addresses SET retired=1 WHERE retired=0")
        db.execute("UPDATE work SET status='cancelled',lease=NULL,until=NULL WHERE status!='done'")
        require(
            not db.execute(
                "SELECT 1 FROM memberships UNION ALL SELECT 1 FROM addresses WHERE retired=0"
            ).fetchone()
        )
        recovery.audit_db(db)
    # A new revocation during restore invalidates the comparison as well.
    if not offline:
        with registry.connection(path, readonly=True) as live:
            live.execute("BEGIN")
            check_live(live)
    return dict(
        repositories=len(report),
        commits=sum(report.values()),
        changed_addresses=changed,
        removed_admins=len(revoked),
        active_addresses=0,
        admins=0,
        frozen=True,
        **({"live_authority_verified": False} if offline else {}),
    )


def main(args):
    cfg = config.read()
    path = config.CONTROL
    os.umask(0o077)
    if args == ["init"]:
        initialize(path, cfg)
        return {"initialized": True}
    if args == ["status"]:
        return status(path, cfg)
    if args == ["halt"] and cfg.open_signup:
        with registry.write(path) as db:
            config.bound(db, cfg)
            registry.halt(db, int(time.time()))
        return status(path, cfg)
    if args == ["transition"] and cfg.open_signup:
        proposed = config.read(Path("/etc/nomination.json"))
        transition(path, cfg, proposed)
        return status(path, proposed)
    require(len(args) >= 2 and all(re.fullmatch("[a-z0-9_-]{1,48}", v) for v in args))
    cmd, label, *extra = args
    if cmd != "offline-audit":
        config.verify(cfg)
    archive = Path("/archive") / (label + ".fernet")
    if args == ["nominate", "first"]:
        proposed = config.read(Path("/etc/nomination.json"))
        nominate(path, cfg, proposed)
        return {"binding": proposed.binding}
    if cmd == "bind" and len(extra) == 1:
        updated = bind_installation(path, cfg, int(label), int(extra[0]))
        return {"binding": updated.binding}
    if cmd == "backup" and not extra:
        recovery.backup(path, config.DATA, archive, config.credential("archive_key"))
        return {"encrypted": True}
    if cmd == "checkpoint" and not extra:
        checkpoint(path, cfg, Path("/ledger") / (label + ".fernet"), config.credential("ledger_key"))
        return {"recorded": True}
    if cmd in ("audit", "offline-audit") and len(extra) == 2:
        return audit(
            path,
            cfg,
            archive,
            Path("/ledger") / (extra[0] + ".fernet"),
            Path("/restore") / extra[1],
            config.credential("archive_key"),
            config.credential("ledger_key"),
            offline=cmd == "offline-audit",
        )
    raise ValueError("Unsupported operation")


if __name__ == "__main__":
    try:
        print(json.dumps(main(sys.argv[1:])))
    except Exception:
        sys.exit("H5 operation refused. Check binding, current ledger, file names and idle worker.")
