"""Single ingestion process. An unavailable signer is not a GitHub revocation."""

from contextlib import contextmanager
import signal
import httpx
from h2 import registry
from h3 import control
from threading import Event
from github_pilot.contract import Denied
from h3.github import Connector, Identity
from h3.worker import Worker
from tiles.commits import SourceError
from . import config, ipc


class RemoteConnector(Connector):
    def __init__(self, cfg, **kwargs):
        self.unavailable = False
        self.policy = cfg
        kwargs.setdefault("transport", lambda: httpx.HTTPTransport(
            proxy="http://worker-relay:8080", verify=True, trust_env=False, retries=0
        ))
        super().__init__(Identity.from_config(cfg), self.signature, **kwargs)

    def signature(self, message):
        try:
            reply = ipc.call(config.SIGN, message, 1025)
            if not reply.startswith(ipc.OK) or len(reply) < 257:
                raise OSError("Signer unavailable")
            return reply[1:]
        except OSError:
            self.unavailable = True
            raise

    @contextmanager
    def open(self, job, *args, **kwargs):
        if self.policy.open_signup:
            with registry.connection(config.CONTROL, readonly=True) as db:
                config.bound(db, self.policy)
                allowed = self.policy.permits(job["owner"], job["installation"], job["repo"],
                                              db=db, generation=job["generation"])
        else:
            allowed = self.policy.permits(job["owner"], job["installation"], job["repo"])
        if self.policy.open_signup and self.clock() >= self.policy.launch.until:
            allowed = False
        if not allowed:
            raise Denied("승인 대상이 아닙니다.")
        self.unavailable = False
        try:
            with super().open(job, *args, **kwargs) as session:
                review(config.CONTROL, self.policy, session, job, self.clock)
                yield session
        except Denied:
            if self.unavailable:
                raise SourceError("서명 서비스 대기 중") from None
            raise


def review(path, cfg, api, job, clock):
    # Do not hold the SQLite write lock during API calls.
    def admins(db):
        rows = list(map(tuple, db.execute(
            """SELECT uid,login FROM memberships JOIN accounts USING(uid)
               WHERE repo=? AND role='admin' ORDER BY uid""", (job["repo"],)
        )))

        if cfg.open_signup:
            return [(uid, login) for uid, login in rows
                    if cfg.launch.selected(uid, job["owner"], job["installation"], job["repo"])]
        return rows

    with registry.connection(path, readonly=True) as db:
        config.bound(db, cfg)
        before = admins(db)
    if not before:
        raise Denied("관리자 없음")
    started = int(clock())
    removed = [uid for uid, login in before
               if (not cfg.open_signup and uid not in cfg.allowed) or not api.administrator(uid, login)]
    now = int(clock())
    with registry.write(path) as db:
        control.renew(db, job, now)
        if admins(db) != before:
            raise SourceError("관리자 목록 변경")
        for uid in removed:
            control.revoke_user(db, uid, now, rid=job["repo"])
        db.execute("DELETE FROM h6_proofs WHERE repo=?", (job["repo"],))
        db.executemany("INSERT INTO h6_proofs VALUES(?,?,?,?,?)", [
            (job["repo"], job["generation"], uid, login, started)
            for uid, login in before if uid not in removed
        ])
        # Start early enough to complete the next check before its 15-minute deadline.
        db.execute("UPDATE sources SET next_poll=min(next_poll,?) WHERE repo=?",
                   (started + control.POLL - 30, job["repo"]))
    # Last-admin loss invalidates the job. Commit the revocation first.
    if len(removed) == len(before):
        raise control.Stale


def main():
    cfg = config.read()
    config.verify(cfg)
    config.require(cfg.collection_enabled)
    import fcntl
    lock = (config.DATA / ".worker.lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    worker = Worker(config.CONTROL, config.DATA, RemoteConnector(cfg))
    stop = Event()
    for event in (signal.SIGINT, signal.SIGTERM):
        signal.signal(event, lambda *_: stop.set())
    worker.run(stop)


if __name__ == "__main__":
    main()
