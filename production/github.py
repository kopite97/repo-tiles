"""GitHub.com only. The worker never accepts a transport, a URL or a bearer."""
import httpx

from github_pilot.contract import Contract, READ, require
from tiles.commits import SourceError


class _Session(Contract):
    def __init__(self, cfg, sign, db, clock, pulse, *, history):
        self.db, self.pulse = db, pulse
        self._configure(cfg.target, httpx.HTTPTransport(verify=True, trust_env=False, retries=0),
                        sign, history=history, clock=clock)
        self.ticket = None

    def _send(self, request):
        if request.method != "DELETE":
            self.pulse()
        if request.url.path.endswith(("/commits", "/branches")) and self._remaining is not None:
            self.check_budget(8)
        request.headers["User-Agent"] = "RepoTiles"
        request.extensions["timeout"] = httpx.Timeout(5, connect=4).as_dict()
        return super()._send(request)

    def _grant(self, permissions, scope):
        # Record only an expiry bound, including crashes or an ambiguous POST.
        self.ticket = self.db.execute("INSERT INTO outstanding(expires) VALUES(?)",
                                      (self._clock()+3660,)).lastrowid
        super()._grant(permissions, scope)
        self.db.execute("UPDATE outstanding SET expires=? WHERE id=?", (int(self._expires), self.ticket))

    def _release(self, *, refreshing=False):
        if self._token is not None:
            # A 401 on DELETE is not confirmation of revocation, even during renewal.
            try:
                super()._release()
            except SourceError:
                if not refreshing:
                    raise
            else:
                self.db.execute("DELETE FROM outstanding WHERE id=?", (self.ticket,))


class _Scope(_Session):
    """Check the installation's entire selection before requesting scoped Contents."""
    def _issue_token(self):
        app, install = self._installation()
        require(install.get("target_type") == "Organization" and app.get("permissions") == READ)
        self._grant({"metadata": "read"}, {})

    def _repository(self):
        self._listing(self._token)


class Client(_Session):
    def __init__(self, cfg, sign, db, clock, pulse):
        self.cfg = cfg
        super().__init__(cfg, sign, db, clock, pulse, history=True)

    def _installation(self):
        with _Scope(self.cfg, self._sign, self.db, self._clock, self.pulse, history=False):
            pass

    def _not_found(self, path):
        if path == self._base+"/commits":
            self._repository()
            raise SourceError("The pinned tip is unavailable.")
        super()._not_found(path)
