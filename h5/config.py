"""Non-secret release binding. Credentials are passed only by role-specific file mounts."""

from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from pathlib import Path
import re

CONTROL = Path("/control/control.sqlite3")
DATA = Path("/data")
SECRETS = Path("/run/secrets")
QUERY = Path("/run/query/reader.sock")
SIGN = Path("/run/sign/signer.sock")


def require(ok):
    if not ok:
        raise ValueError("Invalid H service configuration or state")


def host(value):
    require(
        isinstance(value, str)
        and len(value) <= 253
        and "." in value
        and all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", p) for p in value.split("."))
    )
    return value


def audience(public, manage):
    require(host(public) != host(manage))
    return sha256((public + "\n" + manage).encode("ascii")).digest()


def ids(values):
    require(
        isinstance(values, list) and values and all(type(i) is int and 0 < i < 2**63 for i in values)
    )
    require(len(set(values)) == len(values))
    return frozenset(values)


def unique(pairs):
    obj = dict(pairs)
    require(len(pairs) == len(obj))
    return obj


@dataclass(frozen=True)
class Launch:
    """Time box and independent capabilities for a new open-signup instance."""
    revision: int
    until: int
    login: str = "off"
    operators: tuple = ()
    # (user, owner, installation, repository). Zero is only for pending setup.
    scope: tuple = ()
    general: bool = False
    persistent: bool = False
    discover: bool = False
    register: bool = False
    history: bool = False
    receive: bool = False
    publish: bool = False

    def __post_init__(self):
        ids([self.revision])
        require(type(self.until) is int and 0 <= self.until < 2**63)
        require(self.login in ("off", "operators", "public", "invited"))
        require(all(type(v) is bool for v in (
            self.general, self.persistent, self.discover, self.register, self.history, self.receive, self.publish)))
        if self.operators:
            ids(list(self.operators))
        if self.login == "operators":
            require(self.operators)
        if self.login == "invited":
            require(len(self.operators) == 1 and not self.scope and self.general)
        require(not self.persistent or (self.login == "invited" and self.publish))
        require(not self.general or (self.login in ("public", "invited") and not self.scope))
        require(not self.register or self.discover)
        require(not self.publish or self.history)
        require(not (self.general and self.history) or self.receive)
        owners, installs, repositories = {}, {}, {}
        for uid, owner, iid, rid in self.scope:
            require(type(iid) is int and 0 <= iid < 2**63)
            require(iid or (self.discover and not self.register and not self.history))
            for value in (uid, owner, rid):
                ids([value])
            require(uid in self.operators and owners.setdefault(owner, iid) == iid)
            require(not iid or installs.setdefault(iid, owner) == owner)
            require(repositories.setdefault(rid, iid) == iid)
        require(len(set(self.scope)) == len(self.scope))
        if self.discover or self.history:
            require(self.general or self.scope)
        if self.login != "off" or self.history or self.receive:
            require(self.until > 0)

    def accepts(self, uid):
        return self.login == "public" or (self.login == "operators" and uid in self.operators)

    def selected(self, uid=None, owner=None, iid=None, repo=None):
        if self.login == "invited":
            return uid is None or owner is None or uid == owner
        return self.general or any(
            all(value is None or value == actual
                for value, actual in zip((uid, owner, iid, repo), row))
            for row in self.scope
        )

    @property
    def document(self):
        fields = asdict(self)
        if not self.persistent:
            del fields["persistent"]  # Preserve the binding of deployed revisions.
        return json.dumps(fields, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True)
class Settings:
    instance: str
    app_id: int
    slug: str
    client_id: str
    allowed: frozenset
    reserved: frozenset
    manage: str
    public: str
    hooks: str
    spki_sha256: str | None
    installation_metadata_probe: bool
    targets: tuple  # (owner, installation or 0 while pending, repository)

    open_signup: bool = False
    launch: Launch | None = None

    @property
    def collection_enabled(self):
        return self.launch.history if self.open_signup else any(i for _, i, _ in self.targets)

    def permits(self, owner, installation, repo, *, db=None, generation=None):
        if not self.open_signup:
            return installation > 0 and (owner, installation, repo) in self.targets
        if db is None or repo in self.reserved or not self.launch.selected(None, owner, installation, repo):
            return False
        return db.execute("""SELECT 1 FROM h6_collectible JOIN repositories USING(owner,installation,repo,generation)
            WHERE owner=? AND installation=? AND repo=? AND status='registered'
            AND (? IS NULL OR generation=?)
            AND EXISTS (SELECT 1 FROM memberships WHERE repo=? AND role='admin')""",
            (owner, installation, repo, generation, generation, repo)).fetchone() is not None

    def __post_init__(self):
        require(re.fullmatch("[a-f0-9]{32}", self.instance))
        ids([self.app_id])
        require(re.fullmatch("[A-Za-z0-9_-]{1,100}", self.slug))
        require(re.fullmatch("[A-Za-z0-9_.-]{1,128}", self.client_id))
        require(len({host(self.manage), host(self.public), host(self.hooks)}) == 3)
        require(type(self.open_signup) is bool)
        ids(list(self.reserved))
        if self.open_signup:
            require(self.allowed == frozenset() and self.targets == ())
            require(isinstance(self.launch, Launch))
            require(not any(row[3] in self.reserved for row in self.launch.scope))
            require(self.installation_metadata_probe is self.launch.history)
            if self.spki_sha256 is None:
                require(not self.launch.history)
                return
        else:
            require(self.launch is None)
            ids(list(self.allowed))
        if not self.targets and not self.open_signup:
            # H6-2: no repository, signing identity or installation-wide access.
            require(self.targets == () and self.spki_sha256 is None
                    and self.installation_metadata_probe is False)
            return
        require(isinstance(self.spki_sha256, str) and re.fullmatch("[a-f0-9]{64}", self.spki_sha256))
        require(self.open_signup or self.installation_metadata_probe is True)
        if self.open_signup:
            return
        owners, installs, repos = {}, {}, set()
        for owner, installation, repo in self.targets:
            ids([owner])
            ids([repo])
            require(type(installation) is int and 0 <= installation < 2**63)
            require(repo not in self.reserved and repo not in repos)
            require(owners.setdefault(owner, installation) == installation)
            if installation:
                require(installs.setdefault(installation, owner) == owner)
            repos.add(repo)
        require(repos)

    @property
    def origin(self):
        return "https://" + self.manage

    @property
    def binding(self):
        # Key rotation does not change the logical instance. A changed scope must be reviewed.
        identity = [
            self.instance,
            self.app_id,
            self.client_id,
            self.slug,
            self.manage,
            self.public,
            self.hooks,
            sorted(self.reserved),
            sorted(self.allowed),
            sorted(self.targets),
        ]
        if self.open_signup:
            identity.extend(["open-signup-v2", self.launch.document, self.spki_sha256])
        return sha256(json.dumps(identity).encode()).hexdigest()


def read(path=Path("/etc/repotiles.json")):
    raw = json.loads(path.read_bytes(), object_pairs_hook=unique)
    raw["reserved"] = ids(raw["reserved"])
    raw["allowed"] = (frozenset() if raw.get("open_signup") is True and raw["allowed"] == []
                      else ids(raw["allowed"]))
    targets = raw.get("targets")
    require(isinstance(targets, list) and all(isinstance(row, list) for row in targets))
    raw["targets"] = tuple(tuple(row) for row in targets)
    if raw.get("launch") is not None:
        plan = raw["launch"]
        require(isinstance(plan, dict) and isinstance(plan.get("scope", []), list)
                and isinstance(plan.get("operators", []), list))
        try:
            plan["scope"] = tuple(tuple(row) for row in plan.get("scope", ()))
            plan["operators"] = tuple(plan.get("operators", ()))
            raw["launch"] = Launch(**plan)
        except TypeError:
            raise ValueError("Invalid launch settings") from None
    return Settings(**raw)


def bound(db, cfg):
    row = db.execute("""SELECT h5.binding,registry.app_id,registry.origin,registry.client_id
        FROM registry,h3,h4,h5 WHERE h3.frozen=0 AND h3.schema_version=1
        AND h4.version=1 AND h5.version=1""").fetchone()
    if cfg.open_signup:
        require(db.execute("SELECT 1 FROM sqlite_schema WHERE name='h6_scope' AND type='view'").fetchone())
        require(db.execute("SELECT 1 FROM h6_launch WHERE slot=1 AND document=?",
                           (cfg.launch.document,)).fetchone())
        if cfg.launch.login == "invited":
            require(db.execute("SELECT count(*) FROM sqlite_schema WHERE type='table' AND name IN "
                               "('h6_invitations','h6_publications')").fetchone()[0] == 2)
        require(tuple(db.execute("SELECT revision,binding FROM h6_revisions ORDER BY revision DESC LIMIT 1")
                      .fetchone() or ()) == (cfg.launch.revision, cfg.binding))
        require(frozenset(r[0] for r in db.execute("SELECT repo FROM protected_repos")) == cfg.reserved)
        for rid in cfg.reserved:
            require(not db.execute("SELECT 1 FROM h6_scope WHERE repo=?", (rid,)).fetchone())
    else:
        require(sorted(cfg.targets) == sorted(tuple(r) for r in db.execute(
            "SELECT owner,installation,repo FROM h6_scope"
        )))
    require(row and tuple(row) == (cfg.binding, cfg.app_id, cfg.origin, cfg.client_id))
    require(
        db.execute("PRAGMA application_id").fetchone()[0] == 1381257778
        and db.execute("PRAGMA user_version").fetchone()[0] == 1
    )


def verify(cfg, path=CONTROL):
    import sqlite3
    from contextlib import closing

    require(not path.is_symlink())
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        bound(db, cfg)


def credential(name, minimum=32):
    p = SECRETS / name
    require(not p.is_symlink() and p.is_file() and p.stat().st_size <= 16384)
    value = p.read_bytes().rstrip(b"\r\n")
    require(len(value) >= minimum)
    return value
