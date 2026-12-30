"""Small pilot archives. Restore exclusively into a fresh, permanently quarantined folder."""

import base64
import json
import os
from pathlib import Path
import tempfile

from cryptography.fernet import Fernet

from h2 import registry
from . import control, worker

LIMIT = 128 * 1024**2
QUARANTINE = 1381257780


def audit_db(db):
    control.require(
        db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        and not db.execute("PRAGMA foreign_key_check").fetchone()
    )


def inventory(db):
    audit_db(db)
    control.require(
        db.execute("PRAGMA application_id").fetchone()[0] == registry.APP_ID
        and db.execute("PRAGMA user_version").fetchone()[0] == registry.VERSION
    )
    control.active(db)
    control.require(not db.execute("SELECT 1 FROM work WHERE status='running'").fetchone())
    rows = db.execute("""SELECT s.*,r.installation FROM sources s
                       JOIN repositories r USING(repo,generation)""").fetchall()
    control.require(len(rows) == db.execute("SELECT count(*) FROM repositories").fetchone()[0])
    return {row["storage"]: row for row in rows}


def check_source(db, row):
    audit_db(db)
    worker.validate(db, row)
    version, totals = worker.aggregate(db)
    if row["totals"] is not None:
        control.require(row["version"] == version and json.loads(row["totals"]) == totals)
    return sum(totals.values())


def backup(path, root, destination, key):
    """Refuse an in-flight claim. Persist only an authenticated, completely sealed file."""
    box = Fernet(key)
    files = {}
    size = 0

    def capture(name, db):
        nonlocal size
        size += (
            db.execute("PRAGMA page_size").fetchone()[0] * db.execute("PRAGMA page_count").fetchone()[0]
        )
        control.require(size <= LIMIT)
        files[name] = base64.b64encode(db.serialize()).decode("ascii")

    # The same write lock protects claim, scope, membership and receipt operations.
    with registry.write(path) as db:
        rows = inventory(db)
        capture("control", db)
        for storage, row in rows.items():
            if not worker.location(root, storage).exists():
                control.require(not row["initialized"])
                continue
            with worker.source(root, row) as child:
                check_source(child, row)
                capture(storage, child)
    sealed = box.encrypt(json.dumps({"format": 1, "files": files}, separators=(",", ":")).encode())
    with Path(destination).open("xb") as stream:
        stream.write(sealed)
        stream.flush()
        os.fsync(stream.fileno())


def restore(archive, folder, key):
    folder = Path(folder)
    if os.path.lexists(folder):
        raise FileExistsError("격리 복원에는 새 경로가 필요합니다.")
    control.require(Path(archive).stat().st_size < 2 * LIMIT)
    pack = json.loads(Fernet(key).decrypt(Path(archive).read_bytes()))
    control.require(pack["format"] == 1)
    files = pack["files"]
    control.require(isinstance(files, dict) and "control" in files)
    # Check decoded lengths before creating any SQLite file.
    control.require(sum(len(v)//4*3 - (len(v)-len(v.rstrip("="))) for v in files.values()) <= LIMIT)
    with tempfile.TemporaryDirectory(dir=folder.parent) as stage:
        out = Path(stage) / "isolated"
        data = out / "data"
        data.mkdir(parents=True)
        path = out / "control.sqlite3"
        path.write_bytes(base64.b64decode(files.pop("control"), validate=True))
        with registry.write(path) as db:
            rows = inventory(db)
            control.require(files.keys() <= rows.keys())
            report = {}
            for storage, row in rows.items():
                if storage not in files:
                    control.require(not row["initialized"])
                    continue
                worker.location(data, storage).write_bytes(
                    base64.b64decode(files[storage], validate=True)
                )
                with worker.source(data, row) as child:
                    report[row["repo"]] = check_source(child, row)
            # Block even an H2-only process from opening this old registry.
            db.execute("UPDATE h3 SET frozen=1,beat=NULL")
            db.execute(f"PRAGMA application_id={QUARANTINE}")
        (out / "QUARANTINE").write_text(
            "Offline audit only. Do not serve or promote this copy.\n", "ascii"
        )
        out.rename(folder)
        return report
