"""This process has only the read-only registry volume and the query socket."""

from hashlib import sha256
from pathlib import Path
import json
import re
import time

from h4.store import lookup
from . import config, ipc


def permitted(folder, cfg, key, row, limit, now, *, db=None):
    digest = sha256(key).hexdigest()
    file = folder / (digest + ".json")
    try:
        if file.is_symlink() or not file.is_file() or file.stat().st_size > 2048:
            return False
        grant = json.loads(file.read_bytes(), object_pairs_hook=config.unique)
        start, end = grant["start"], grant["end"]
        return (
            type(start) is int and type(end) is int and start <= now < end <= start + 1800
            and all(type(grant[k]) is int for k in ("repo", "limit", "revision", "generation"))
            and cfg.permits(row["owner"], row["installation"], row["repo"],
                            db=db, generation=row["generation"])
            and grant == dict(instance=cfg.instance, repo=row["repo"], widget=row["id"],
                              key_hash=digest, revision=row["revision"], generation=row["generation"],
                              limit=limit, start=start, end=end)
        )
    except (KeyError, OSError, ValueError, TypeError, RecursionError):
        return False


def fresh_admin(db, row, now, cfg=None):
    # A long history scan must not extend the lifetime of a permission proof.
    proofs = db.execute("""SELECT p.uid FROM h6_proofs p JOIN memberships USING(repo,uid)
                         JOIN accounts USING(uid,login)
                         WHERE p.repo=? AND p.generation=? AND role='admin'
                         AND ?-p.checked BETWEEN 0 AND 899""",
                      (row["repo"], row["generation"], now))
    return any(not cfg or not cfg.open_signup or
               cfg.launch.selected(uid, row["owner"], row["installation"], row["repo"])
               for (uid,) in proofs)


def answer(path, request, now, cfg=None, folder=Path("/grants")):
    if not re.fullmatch(rb"[a-f0-9]{32}", request):
        return ipc.MISSING

    def authorize(db, row, limit):
        config.bound(db, cfg)
        if cfg.open_signup and (not cfg.launch.publish or now >= cfg.launch.until):
            return False
        if cfg.open_signup and cfg.launch.persistent:
            if not (cfg.permits(row["owner"], row["installation"], row["repo"], db=db,
                                generation=row["generation"]) and db.execute(
                    """SELECT 1 FROM h6_publications WHERE widget=? AND revision=? AND uid=?
                       AND days=? AND uid IN (SELECT uid FROM h6_admitted)""",
                    (row["id"], row["revision"], row["owner"], limit)).fetchone()):
                return False
        elif not permitted(folder, cfg, request, row, limit, now, db=db):
            return False
        if not fresh_admin(db, row, now, cfg):
            raise RuntimeError("Administrator verification expired")
        return True

    if cfg is None:
        return ipc.MISSING
    record = lookup(path, request.decode("ascii"), now, authorize=authorize)
    return (
        ipc.MISSING if record is None else ipc.OK + json.dumps(record, separators=(",", ":")).encode()
    )


def main():
    cfg = config.read()
    config.verify(cfg)
    audience = config.audience(cfg.public, cfg.manage)

    def query(request):
        # Never serve a different pair of public/management hosts after a volume mix-up.
        config.require(request[:32] == audience)
        if request[32:] == ipc.PING:
            config.verify(cfg)
            return ipc.OK
        return answer(config.CONTROL, request[32:], int(time.time()), cfg)

    with ipc.server(config.QUERY, query, 64, lambda: config.verify(cfg)) as sock:
        ipc.serve(sock)


if __name__ == "__main__":
    main()
