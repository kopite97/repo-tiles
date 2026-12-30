"""Optional bridge into H2. Only verified administrators get a collection summary."""

from contextlib import asynccontextmanager

from h2 import registry
from . import control


class Management:
    def initialize(self, path, config):
        self.path = path
        control.initialize(path, config)

    def checkpoint(self, uid):
        with registry.connection(self.path) as db:
            if uid is None:
                return db.execute("SELECT coalesce(max(seq),0) FROM revoked").fetchone()[0]
            return db.execute(
                "SELECT coalesce(max(seq),0) FROM revoked WHERE uid=?", (uid,)
            ).fetchone()[0]

    def status(self, db, repo, now):
        info = control.snapshot(db, repo, now)
        if "counts" in info:
            counts = info.pop("counts")
            info.update(total=sum(counts), recent=counts[-14:])
        return info

    @asynccontextmanager
    async def lifespan(self, app):
        yield
