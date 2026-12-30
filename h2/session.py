"""One-process, ephemeral sessions. No bearer tokens in cookies or persistent state."""
from dataclasses import dataclass, field
from hashlib import sha256
from secrets import compare_digest, token_urlsafe

from .github import Problem, check


def digest(value):
    return sha256(value.encode()).digest()


@dataclass(repr=False)
class Session:
    uid: int
    login: str
    token: str
    expires: float
    idle: float
    checkpoint: int = 0
    csrf: str = field(default_factory=lambda: token_urlsafe(32))


class Sessions:
    # Used from the ASGI event loop only. Restart deliberately requires fresh sign-in.
    def __init__(self, secure, clock, checkpoint=None, *, local_prefix="h2_local_", open_signup=False):
        self.secure = secure
        self.clock = clock
        self.checkpoint = checkpoint or (lambda uid: 0)
        prefix = "__Host-repotiles-" if secure else local_prefix
        if open_signup:
            prefix += "signup-"
        self.cookie = prefix+"session"
        self.flow_cookie = prefix+"flow"
        self.pending = {}
        self.live = {}

    def purge(self):
        now = self.clock()
        for key, (_, _, until, _) in list(self.pending.items()):
            if until <= now:
                del self.pending[key]
        for key, session in list(self.live.items()):
            if min(session.expires, session.idle) <= now:
                del self.live[key]

    def set(self, response, name, value, age):
        response.set_cookie(name, value, httponly=True, secure=self.secure, max_age=age,
                            samesite="lax", path="/")

    def start(self, req, response):
        self.purge()
        old = req.cookies.get(self.flow_cookie)
        if old:
            self.pending.pop(digest(old), None)
        check(len(self.pending) < 1024, 429, "잠시 후 로그인을 다시 시도하세요.")
        binding, state, verifier = (token_urlsafe(32) for _ in range(3))
        self.pending[digest(binding)] = state, verifier, self.clock()+600, self.checkpoint(None)
        self.set(response, self.flow_cookie, binding, 600)
        return state, verifier

    def consume(self, req, state):
        self.purge()
        flow = self.pending.pop(digest(req.cookies.get(self.flow_cookie, "")), None)
        check(flow and state and state.isascii() and compare_digest(flow[0], state),
              400, "로그인 요청이 만료되었거나 올바르지 않습니다.")
        req.state.checkpoint = flow[3]
        return flow[1]

    def issue(self, req, response, uid, login, token, expires):
        self.purge()
        self.end(req)
        raw = token_urlsafe(32)
        ttl = int(expires-self.clock())
        check(ttl > 0, 401, "로그인 인증이 만료되었습니다.")
        check(len(self.live) < 1024, 429, "잠시 후 다시 시도하세요.")
        check(self.checkpoint(uid) <= req.state.checkpoint, 401, "인증이 철회되었습니다.")
        self.live[digest(raw)] = Session(uid, login, token, expires, self.clock()+1800,
                                        req.state.checkpoint)
        self.set(response, self.flow_cookie, "", 0)
        self.set(response, self.cookie, raw, ttl)

    def end(self, req):
        self.pending.pop(digest(req.cookies.get(self.flow_cookie, "")), None)
        self.live.pop(digest(req.cookies.get(self.cookie, "")), None)

    def get(self, req, *, optional=False):
        self.purge()
        session = self.live.get(digest(req.cookies.get(self.cookie, "")))
        if session and self.checkpoint(session.uid) > session.checkpoint:
            self.end(req)
            session = None
        if not session:
            if optional:
                return None
            raise Problem(401, "로그인이 필요합니다.")
        if req.method not in ("GET", "HEAD"):
            values = req.headers.getlist("x-csrf-token")
            check(len(values) == 1 and values[0].isascii()
                  and compare_digest(values[0], session.csrf), 403, "요청을 확인할 수 없습니다.")
        session.idle = self.clock()+1800
        return session

    def active(self, req, expected):
        check(self.get(req) is expected, 401, "세션이 변경되었습니다.")
