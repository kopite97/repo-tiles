"""An air-gapped Docker drill. Every run owns its temporary project, mock data and keys."""

import base64
from contextlib import contextmanager, ExitStack
from hashlib import sha256
import hmac
import json
import re
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile
import time
from urllib.parse import parse_qs, urlsplit

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
import httpx

from h3.fixture import Simulator
from h5_release import ENV, ROOT, OUT, ROLES, run, require, tag, engine

# Use docker exec stdin for local HTTP. No open ports, DNS, routes to GitHub, or live credentials.
RELAY = """
from http.client import HTTPConnection
import base64,json,sys
for line in sys.stdin:
    method,path,headers,body=json.loads(line)
    c=HTTPConnection('127.0.0.1',8000,timeout=12)
    c.request(method,path,base64.b64decode(body),dict(headers))
    r=c.getresponse()
    print(json.dumps([r.status,r.getheaders(),base64.b64encode(r.read()).decode()]),flush=True)
    c.close()
"""
ADMIN = "admin.example.invalid"
PUBLIC = "widgets.example.invalid"
HOOK = "events.example.invalid"


class Wire(httpx.BaseTransport):
    def __init__(self, container):
        self.proc = subprocess.Popen(
            ["docker", "exec", "-i", container, "python", "-u", "-c", RELAY],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            env=ENV,
            cwd=ROOT,
        )

    def handle_request(self, req):
        body = base64.b64encode(req.content).decode()
        self.proc.stdin.write(
            json.dumps(
                [req.method, req.url.raw_path.decode(), req.headers.multi_items(), body]
            ).encode()
            + b"\n"
        )
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        require(line, "Lost connection to test service")
        status, headers, content = json.loads(line)
        return httpx.Response(status, headers=headers, content=base64.b64decode(content))

    def close(self):
        self.proc.stdin.close()
        self.proc.wait(timeout=10)
        self.proc.stdout.close()


def stage(folder, *, open_signup=False):
    lab = folder / "lab"
    lab.mkdir()
    for name in [
        "h2/demo.py",
        "h2/session.py",
        "h2/server.py",
        "h3/fixture.py",
        "tiles/paths.py",
        "github_pilot/fixture.py",
        "github_pilot/api.py",
    ]:
        dst = lab / name
        dst.parent.mkdir(exist_ok=True)
        shutil.copyfile(ROOT / name, dst)
    shutil.copyfile(ROOT / "tests/h5_remote.py", lab / "offline.py")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    (lab / "public.der").write_bytes(pub)
    (lab / "epoch").write_text(str(int(time.time())))
    (folder / "app_pem").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    (folder / "oauth").write_bytes(b"synthetic-only-no-key")
    (folder / "webhook").write_bytes(secrets.token_hex(32).encode())
    for name in ("archive_key", "ledger_key"):
        (folder / name).write_bytes(Fernet.generate_key())
    policy = dict(
        instance=secrets.token_hex(16),
        app_id=5001,
        slug="repotiles-h2-demo",
        client_id="local-client",
        allowed=[1101, 1102],
        targets=[[2201, 5201, 101], [2201, 5201, 102], [1101, 4101, 103]],
        reserved=[9000],
        manage=ADMIN,
        public=PUBLIC,
        hooks=HOOK,
        spki_sha256=sha256(pub).hexdigest(),
        installation_metadata_probe=True,
    )
    if open_signup:
        policy.update(allowed=[], targets=[], open_signup=True,
                      launch=dict(revision=1, until=int(time.time())+3600, login="public", general=True,
                                  discover=True, register=True, history=True, receive=True, publish=True))
    (folder / "policy.json").write_text(json.dumps(policy))
    overlay = {
        "services": {
            role: {
                "entrypoint": ["python", "-m", "offline", role],
                "environment": {"PYTHONPATH": "/lab"},
                "volumes": [
                    {"type": "bind", "source": lab.as_posix(), "target": "/lab", "read_only": True}
                ],
            }
            for role in ("admin", "worker")
        }
    }
    grants = folder / "grants"
    grants.mkdir()
    overlay["services"]["reader"] = {"volumes": [
        {"type": "bind", "source": grants.as_posix(), "target": "/grants", "read_only": True}
    ]}
    (folder / "override.json").write_text(json.dumps(overlay))
    (folder / "empty.env").touch()


class Project:
    def __init__(self, folder):
        self.folder = folder
        self.name = "rt-h5-" + secrets.token_hex(7)
        self.env = dict(
            ENV, H5_TAG=tag(), H5_FILES=folder.as_posix(), H5_MANAGE=ADMIN, H5_PUBLIC=PUBLIC
        )
        self.mock = False

    def compose(self, *args):
        override = ["-f", str(self.folder / "override.json")] if self.mock else []
        return run(
            "docker",
            "compose",
            "--env-file",
            str(self.folder / "empty.env"),
            "-p",
            self.name,
            "-f",
            "compose.h5.yaml",
            *override,
            "--profile",
            "maintenance",
            "--profile",
            "receive",
            *args,
            env=self.env,
            timeout=180,
        )

    def ops(self, *args):
        return json.loads(self.compose("run", "--rm", "--no-deps", "ops", *args))

    def container(self, role):
        value = self.compose("ps", "-q", role)
        require(len(value) == 64, "Missing " + role)
        return value

    def client(self, role):
        site = {"admin": ADMIN, "web": PUBLIC, "hooks": HOOK}[role]
        return httpx.Client(
            transport=Wire(self.container(role)),
            base_url="https://" + site,
            headers={"Origin": "https://" + site},
            trust_env=False,
        )

    def up(self, *roles):
        self.compose("up", "--wait", "--wait-timeout", "65", "--no-build", *roles)

    def inspect(self):
        rows = json.loads(run("docker", "inspect", *self.compose("ps", "-q").split()))
        require(len(rows) == 6, "Expected exactly six running services")
        for item in rows:
            role = item["Config"]["Labels"]["com.docker.compose.service"]
            require(
                item["Config"]["Image"] == f"repotiles-h5-{role}:" + self.env["H5_TAG"], "Wrong image"
            )
            host = item["HostConfig"]
            require(
                host["NetworkMode"] == "none"
                and not host["PortBindings"]
                and host["ReadonlyRootfs"]
                and host["CapDrop"] == ["ALL"]
                and item["Config"]["User"] == "10001:10001"
                and item["State"]["Health"]["Status"] == "healthy",
                "Isolation or health error " + role,
            )
            mounts = {m["Destination"]: m["RW"] for m in item["Mounts"] if m["Type"] != "tmpfs"}
            require(
                ("/lab" in mounts) == (self.mock and role in ("admin", "worker"))
                and not mounts.get("/lab"),
                "Unexpected fixture mount",
            )
            if role == "web":
                require(mounts == {"/run/query": False}, "Unexpected public mount")
            if role == "reader":
                require(("/grants" in mounts) == self.mock and not mounts.get("/grants"),
                        "Incorrect authorization mount")
                require(not mounts["/control"] and "/data" not in mounts, "Unsafe reader")
            if role == "worker":
                require(not mounts["/run/sign"] and mounts["/data"], "Unsafe worker")
            granted = {p.split("/")[-1] for p in mounts if p.startswith("/run/secrets/")}
            expected = {"admin": {"oauth"}, "signer": {"app_pem"}, "hooks": {"webhook"}}.get(
                role, set()
            )
            require(
                granted == expected
                and all(not rw for p, rw in mounts.items() if p.startswith("/run/secrets/")),
                "Incorrect credential mount: " + role,
            )

    def verify_logs(self):
        logs = self.compose("logs", "--no-color", "--no-log-prefix")
        for needle in (
            "Traceback",
            "/auth/callback?",
            "/embed/w/",
            "Bearer ",
            "BEGIN PRIVATE KEY",
            "sha256=",
            *(((self.folder / "webhook").read_text(),) if (self.folder / "webhook").exists() else ()),
            (self.folder / "oauth").read_text(),
        ):
            require(needle not in logs, "Unexpected error or sensitive output in service logs")


@contextmanager
def sandbox(*, open_signup=False, signup_only=False):
    engine()
    with tempfile.TemporaryDirectory(dir=OUT, prefix="isolated-") as work:
        folder = Path(work)
        stage(folder, open_signup=open_signup)
        if signup_only:
            policy_file = folder / "policy.json"
            policy = json.loads(policy_file.read_text())
            policy.update(spki_sha256=None, installation_metadata_probe=False,
                          launch=dict(revision=1, until=int(time.time())+1800, login="public"))
            policy_file.write_text(json.dumps(policy))
            (folder / "app_pem").unlink()
            (folder / "webhook").unlink()
        p = Project(folder)
        require(
            not run("docker", "ps", "-aq", "--filter", "label=com.docker.compose.project=" + p.name),
            "Project in use",
        )
        try:
            p.compose("config", "--quiet")
            p.compose("run", "--no-deps", "--rm", "init")
            if signup_only:
                p.mock = True
                p.up("admin")
                require(p.compose("ps", "--services", "--status", "running") == "admin",
                        "Only the admin may start")
                yield p
                return
            p.up("admin", "hooks", "reader", "web", "worker", "signer")
            p.inspect()
            print("Closed production services healthy. Six images running, no ports.", flush=True)
            yield p
        finally:
            p.compose("down", "--volumes", "--timeout", "20")
            for kind in ("volume", "network"):
                require(
                    not run(
                        "docker",
                        kind,
                        "ls",
                        "-q",
                        "--filter",
                        "label=com.docker.compose.project=" + p.name,
                    ),
                    "Unreleased drill " + kind,
                )


def login(client, uid):
    reply = client.get("/auth/github")
    require(
        reply.status_code == 303
        and "Secure" in reply.headers["set-cookie"]
        and "HttpOnly" in reply.headers["set-cookie"],
        "Secure login",
    )
    auth = urlsplit(reply.headers["location"])
    params = parse_qs(auth.query)
    require(auth.hostname == "github.com" and params["code_challenge_method"] == ["S256"], "PKCE")
    # Do not follow the GitHub redirect. The fake API consumes only the single-use challenge.
    reply = client.get(
        "/auth/callback",
        params={"state": params["state"][0], "code": str(uid) + "." + params["code_challenge"][0],
                "iss": "https://github.com/login/oauth"},
    )
    require(reply.status_code == 303 and reply.headers["location"] == "/", "Mock sign-in failed")
    session = client.get("/api/session").json()
    require(not session["local"] and session["user"]["id"] == str(uid), "Expected the non-demo API")
    client.headers["x-csrf-token"] = session["csrf"]


def perform(client, path, body=None, *, status=200, method="POST"):
    reply = client.request(method, "/api/" + path, json=body or {})
    require(
        reply.status_code == status,
        "Unexpected HTTP " + str(reply.status_code) + " for " + path.split("/")[0],
    )
    return reply.json()


def ready(client, rid, total):
    deadline = time.monotonic() + 28
    while time.monotonic() < deadline:
        res = client.get(f"/api/repositories/{rid}")
        if res.status_code == 200:
            summary = res.json()["collection"]
            if summary.get("total") == total and not summary.get("pending"):
                return summary
            require(
                summary["state"] not in ("failed", "held", "retry"), "Worker error " + summary["state"]
            )
        time.sleep(0.4)
    raise RuntimeError("Worker did not publish a verified aggregate")


def grant(folder, widget, rid, expired=False):
    digest = sha256(widget["key"].encode()).hexdigest()
    start = int(time.time()) - (2000 if expired else 1)
    data = dict(instance=json.loads((folder / "policy.json").read_text())["instance"],
                repo=rid, widget=widget["id"], revision=widget["revision"],
                generation=1, key_hash=digest,
                limit=widget["published"]["style"]["limit"], start=start, end=start+1800)
    (folder / "grants" / (digest + ".json")).write_text(json.dumps(data))


def publish(client, rid, days):
    base = f"repositories/{rid}/widgets"
    created = perform(
        client,
        base,
        {
            "request_id": secrets.token_hex(16),
            "draft": {
                "name": "Private draft",
                "title": "",
                "style": {"layout": "graph" if days == 30 else "both", "limit": days},
            },
        },
    )
    wid = created["id"]
    perform(
        client,
        f"widgets/{wid}/publish",
        dict(request_id=secrets.token_hex(16), confirmed_limit=days, version=created["version"]),
    )
    return next(w for w in client.get("/api/" + base).json()["widgets"] if w["id"] == wid)


def deliver(client, folder, kind, obj, delivery, *, status=200, bad=False):
    raw = json.dumps(obj).encode()
    secret = (folder / "webhook").read_bytes()
    headers = {
        "x-github-delivery": delivery,
        "x-github-event": kind,
        "content-type": "application/json",
        "x-hub-signature-256": "sha256="
        + hmac.digest(secret, raw if not bad else b"bad", "sha256").hex(),
    }
    reply = client.post("/hooks/github", headers=headers, content=raw)
    require(
        reply.status_code == status, "Mock delivery " + kind + " failed with " + str(reply.status_code)
    )


def get_widget(client, w, status=200):
    base = "/embed/w/" + w["key"]
    for suffix in ("", "/activity.json"):
        for method in ("HEAD", "GET"):
            r = client.request(method, base + suffix)
            require(
                r.status_code == status
                and r.headers.get("cache-control") == "no-store"
                and "set-cookie" not in r.headers
                and (method != "HEAD" or not r.content),
                "Unexpected publication response " + str(r.status_code),
            )
            if status != 200:
                require(b"counts" not in r.content, "Closed widget leaked data")
    if status != 200:
        return None
    doc = r.json()
    require(
        set(doc) == {"today", "counts", "title", "style", "version"}
        and not any(
            s in r.text for s in ["PixelCrew", "Private draft", "moon-garden", "hana", w["id"]]
        ),
        "Public fields",
    )
    require(len(doc["counts"]) == w["published"]["style"]["limit"], "Public limit mismatch")
    return doc


def capture(client, w):
    # A static copy of only the public, synthetic HTTP responses for fixed-size browser checks.
    from h4.public import ASSETS

    dest = OUT / (tag() + "-frames")
    dest.mkdir(exist_ok=True)
    base = "/embed/w/" + w["key"]
    for url, name in [(base, "index.html"), (base + "/activity.json", "activity.json")] + [
        ("/embed/assets/" + s, s) for s in ASSETS
    ]:
        response = client.get(url)
        require(response.status_code == 200 and response.content, "Missing published asset " + name)
        (dest / name).write_bytes(response.content)


def known_release(previous):
    require(re.fullmatch(r"h5-[0-9a-f]{16}", previous) and previous != tag(), "Invalid rollback tag")
    record = json.loads((OUT / (previous + ".json")).read_bytes())
    proof = json.loads((OUT / (previous + "-drill.json")).read_bytes())
    require(
        proof["cleanup"] and proof["tag"] == previous and previous == "h5-" + record["source"][:16],
        "No prior verification",
    )
    for role in ROLES:
        name = f"repotiles-h5-{role}:" + previous
        info = json.loads(run("docker", "image", "inspect", name))[0]
        require(
            record["images"][role]["id"] == info["Id"]
            and info["Config"]["Labels"]["org.opencontainers.image.revision"] == record["source"],
            "Prior image ID changed",
        )


def exercise(p, previous):
    with ExitStack() as stack:
        a, b, web, hooks = (
            stack.enter_context(p.client(role)) for role in ("admin", "admin", "web", "hooks")
        )
        login(a, 1101)
        login(b, 1102)
        for url in ("/demo/authorize", "/notion", "/app/notion.js", "/embed/start"):
            require(a.get(url).status_code == 404, "Test or public routes available on admin")
        require(
            a.get("/studio").status_code == 200 and a.get("/preview").status_code == 200,
            "Studio missing",
        )
        require(b"demo/" not in a.get("/assets/app.js").content, "Demo controls found")
        for url in ("/api/session", "/studio", "/preview", "/hooks/github", "/embed/team"):
            require(web.get(url).status_code == 404, "Management or pilot route available on web")
        require(web.get("/embed/start").status_code == 200, "Missing starter")
        require(hooks.get("/api/session").status_code == 404, "Receiver has other routes")
        for rid, iid in ((101, 5201), (102, 5201), (103, 4101)):
            perform(a, "repositories", dict(repository_id=str(rid), installation_id=str(iid)))
        for rid, total in ((101, 104), (102, 105), (103, 105)):
            ready(a, rid, total)
        one = publish(a, 101, 365)
        short = publish(a, 101, 30)
        other = publish(a, 102, 91)
        private = publish(a, 103, 182)
        require(b.get("/api/repositories/101/widgets").status_code == 404, "Cross-account read")
        perform(
            b,
            "widgets/" + one["id"] + "/pause",
            {"version": 2, "request_id": secrets.token_hex(16)},
            status=404,
        )
        get_widget(web, one, 404)
        grant(p.folder, one, 101, expired=True)
        get_widget(web, one, 404)
        grant(p.folder, one, 102)
        get_widget(web, one, 404)
        for w, rid in ((one, 101), (short, 101), (other, 102), (private, 103)):
            grant(p.folder, w, rid)
        first = get_widget(web, one)
        require(first["counts"][:30] == get_widget(web, short)["counts"], "Slice mismatch")
        second = get_widget(web, other)
        get_widget(web, private)
        require(web.get("/embed/w/" + short["key"] + "?days=365").status_code == 404, "Query accepted")
        print(
            "OAuth, PKCE, user and organization, 3 repositories, 4 widgets and isolation OK", flush=True
        )
        sim = Simulator()
        when = int(time.time())
        push = sim.push(101, at=when)
        (p.folder / "lab" / "push").write_text(str(when))
        deliver(hooks, p.folder, "push", push, "first", bad=True, status=401)
        deliver(hooks, p.folder, "push", push, "first", status=202)
        deliver(hooks, p.folder, "push", push, "first")
        deliver(hooks, p.folder, "push", dict(push, forced=True), "first", status=409)
        ready(a, 101, 105)
        latest = get_widget(web, one)
        require(
            latest["counts"][0] == first["counts"][0] + 1
            and first["counts"][1:] == latest["counts"][1:]
            and get_widget(web, other) == second
            and latest["counts"][:30] == get_widget(web, short)["counts"],
            "Duplicate or cross-repository data",
        )
        capture(web, one)
        print("Signed Push, redelivery, conflicting ID, scope and public asset export OK", flush=True)
        p.ops("backup", "before")
        p.ops("checkpoint", "before")
        rotate = dict(version=2, request_id=secrets.token_hex(16))
        perform(a, "widgets/" + one["id"] + "/rotate", rotate)
        perform(a, "widgets/" + one["id"] + "/rotate", rotate)
        get_widget(web, one, 404)
        rotated = next(
            w for w in a.get("/api/repositories/101/widgets").json()["widgets"] if w["id"] == one["id"]
        )
        get_widget(web, rotated, 404)
        grant(p.folder, rotated, 101)
        require(get_widget(web, rotated) == latest, "Rotated address mismatch")
        deliver(hooks, p.folder, "installation_repositories", sim.selection(102, True), "scope")
        get_widget(web, other, 404)
        get_widget(web, short)
        perform(
            a, "widgets/" + short["id"] + "/pause", {"version": 2, "request_id": secrets.token_hex(16)}
        )
        get_widget(web, short, 404)
        # Stop only this rehearsal's reader. A missing socket must not fall back to a cache.
        reader = p.container("reader")
        run("docker", "stop", "--timeout", "5", reader)
        get_widget(web, rotated, 503)
        run("docker", "start", reader)
        p.up("reader")
        require(get_widget(web, rotated) == latest, "Reader did not resume")
        event = {"action": "revoked", "sender": {"id": 1101}}
        deliver(hooks, p.folder, "github_app_authorization", event, "user")
        for widget in (private, rotated, one, other, short):
            get_widget(web, widget, 404)
        require(a.get("/api/repositories").status_code == 401, "Revoked session survived")
        print(
            "Reader outage closed both routes. Rotation, pause, scope and user revocation OK",
            flush=True,
        )
    p.ops("checkpoint", "latest")
    try:
        p.ops("audit", "before", "before", "reject")
    except RuntimeError as exc:
        require("operation refused" in str(exc), "Unexpected audit failure")
    else:
        raise RuntimeError("Stale ledger accepted")
    result = p.ops("audit", "before", "latest", "quarantine")
    require(
        result["frozen"]
        and result["changed_addresses"] == 4
        and result["removed_admins"] == 3
        and result["admins"] == result["active_addresses"] == 0,
        "Unsafe restore",
    )
    print("Quarantine restore", result, flush=True)
    p.verify_logs()
    # Remove all test mounts by returning to the original production definitions and current DB.
    p.mock = False
    for target in [previous, tag()] if previous else [tag()]:
        if previous:
            # Change every binary together. Do not roll back the control or source volumes.
            p.compose("down", "--timeout", "8")
            p.env["H5_TAG"] = target
        p.up("worker", "admin", "web", "reader", "hooks", "signer")
        p.inspect()
        with p.client("web") as web:
            require(web.get("/embed/start").status_code == 200, "Public service not ready")
            for widget in (one, other, short, private, rotated):
                get_widget(web, widget, 404)
        # Prove the authoritative database and access history survived the container change.
        require(
            p.ops("audit", "before", "latest", "check-" + target) == result, "Rollback policy changed"
        )
        p.verify_logs()
        print("Checked release", target, "with the current revocations and no test mounts", flush=True)
    return result


def exercise_signup(p):
    with p.client("admin") as a, p.client("admin") as b, p.client("web") as web, p.client("hooks") as hooks:
        require(a.get("/api/session").json()["open_signup"], "Wrong signup mode")
        login(a, 1101)
        login(b, 1102)
        rows = b.get("/api/github/installations/5201/repositories").json()["items"]
        require([r["id"] for r in rows] == ["102"], "Read-only repository offered")
        repo = dict(repository_id="101", installation_id="5201")
        perform(a, "repositories", repo, status=422)
        perform(b, "repositories", dict(repo, consent=True, history=True), status=403)
        perform(a, "repositories", dict(repo, consent=True, history=True))
        require(not b.get("/api/repositories").json()["items"], "Unexpected membership")
        ready(a, 101, 104)
        widget = publish(a, 101, 30)
        get_widget(web, widget, 404)
        grant(p.folder, widget, 101)
        get_widget(web, widget)
        deliver(hooks, p.folder, "installation_repositories", Simulator().selection(102, False), "extra")
        get_widget(web, widget)
        deliver(hooks, p.folder, "github_app_authorization",
                {"action": "revoked", "sender": {"id": 1101}}, "removed")
        get_widget(web, widget, 404)
        require(a.get("/api/repositories").status_code == 401, "Revoked session survived")
        require(p.ops("status")["accounts"] == 2, "Non-empty status failed")
        require(p.ops("halt")["halted"], "Emergency stop not persisted")
        require(a.get("/auth/github").status_code == 403, "Stopped login remained available")
        p.verify_logs()
        print("Open signup, administrator-only selection, consent, collection and revocation OK", flush=True)


def drill(previous=None):
    if previous:
        known_release(previous)
    engine()
    pressure = run(
        "docker", "run", "--rm", "-i", "--pull", "never", "--network", "none", "--read-only",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--memory", "2g",
        "--tmpfs", "/tmp:size=700m,noexec,nosuid,nodev,mode=0700,uid=10001,gid=10001",
        "--entrypoint", "python", "repotiles-h5-ops:" + tag(), "-B", "-",
        stdin=(ROOT / "tests/h6_capacity.py").read_bytes(), timeout=180,
    )
    print(pressure, flush=True)
    with sandbox() as p:
        p.mock = True
        p.up("admin", "worker", "reader")
        p.inspect()
        result = exercise(p, previous)
    with sandbox(open_signup=True, signup_only=True) as p:
        with p.client("admin") as account:
            login(account, 1102)
            info = account.get("/api/session").json()
            require(not info["discovery"] and "install" not in info, "Installation advertised")
            require(account.get("/api/github/installations").status_code == 403, "Discovery enabled")
            status = p.ops("status")
            require(status["accounts"] == 1 and not status["repositories"] and not status["work"],
                    "Signup triggered other operations")
            p.ops("backup", "signup")
            p.ops("checkpoint", "signup")
            audit = p.ops("offline-audit", "signup", "signup", "isolated")
            require(audit["frozen"] and not audit["live_authority_verified"], "Unsafe offline audit")
            p.verify_logs()
            print("Keyless signup with admin only, zero work and offline audit OK", flush=True)
    with sandbox(open_signup=True) as p:
        p.mock = True
        p.up("admin", "worker", "reader")
        p.inspect()
        exercise_signup(p)
    report = dict(
        open_signup=True,
        signup_only=True,
        capacity=pressure,
        tag=tag(),
        rollback=previous,
        restore=result,
        checked_at=int(time.time()),
        cleanup=True,
        manifest_sha256=sha256((OUT / (tag() + ".json")).read_bytes()).hexdigest(),
        assets={
            p.name: sha256(p.read_bytes()).hexdigest() for p in (OUT / (tag() + "-frames")).iterdir()
        },
    )
    (OUT / (tag() + "-drill.json")).write_text(json.dumps(report, indent=2) + "\n")
    print("Rollback to clean definitions succeeded. Temporary project removed.", flush=True)
