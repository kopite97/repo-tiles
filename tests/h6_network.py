"""Run the H6 overlay locally with BOTH relay uplinks disconnected and fake keys."""
import json
from hashlib import sha256
import tempfile

from h5_lab import Project, stage
from h5_release import OUT, engine, require, run, tag


class Pilot(Project):
    def compose(self, *args):
        return run(
            "docker", "compose", "--env-file", str(self.folder / "empty.env"),
            "-p", self.name, "-f", "compose.h5.yaml", "-f", "compose.h6.yaml",
            "-f", str(self.folder / "disconnected.json"), "--profile", "*", *args,
            env=self.env, timeout=180,
        )

    def check(self):
        cfg = json.loads(self.compose("config", "--format", "json"))
        require(all(v.get("internal") for v in cfg["networks"].values()), "Unexpected uplink")
        roles = cfg["services"]
        for role, profile in dict(worker="collect", signer="collect", hooks="receive",
                                  reader="publish", web="publish", ops="maintenance").items():
            require(roles[role]["profiles"] == [profile], "Unexpected service activation")
        for role in ("ops", "signer", "init", "reader"):
            require(roles[role]["network_mode"] == "none", "Network must be off")
        for role, networks in {
            "worker": {"history_api"}, "admin": {"admin_in", "auth_api"},
            "hooks": {"hooks_in"}, "web": {"widget_in"},
            "worker-relay": {"history_api", "history_out"},
            "admin-relay": {"auth_api", "auth_out"},
        }.items():
            require(set(roles[role]["networks"]) == networks, "Network boundary changed")
        require(all(not s.get("ports") and s["read_only"] for s in roles.values()), "Port or root")
        for role in ("worker-relay", "admin-relay"):
            require(not roles[role].get("secrets") and not roles[role].get("volumes"),
                    "Relay must not have credentials or data mounts")

    def probe(self):
        for role in ("worker", "admin"):
            # A forbidden CONNECT is rejected locally before any DNS lookup.
            script = """
import socket, sys
with socket.create_connection((sys.argv[1],8080), timeout=3) as s:
    s.sendall(b'CONNECT rejected.invalid:443 HTTP/1.1\\r\\nHost: rejected.invalid\\r\\n\\r\\n')
    assert s.recv(64).startswith(b'HTTP/1.1 403')
"""
            self.compose("exec", "-T", role, "python", "-B", "-c", script, role+"-relay")
        with self.client("web") as web:
            require(web.get("/embed/start").status_code == 200, "Web unavailable")
            require(web.get("/embed/w/" + "0"*32).status_code == 404, "Unexpected access")
        with self.client("admin") as admin:
            require(admin.get("/api/session").status_code == 200, "Management unavailable")
        with self.client("hooks") as hooks:
            require(hooks.get("/hooks/github").status_code == 404, "Receiver boundary")
        self.verify_logs()


def check():
    engine()
    with tempfile.TemporaryDirectory(dir=OUT, prefix="pilot-") as folder:
        from pathlib import Path
        root = Path(folder)
        stage(root)
        (root / "disconnected.json").write_text(json.dumps({
            "networks": {name: {"internal": True} for name in ("auth_out","history_out")}
        }))
        project = Pilot(root)
        selector = "label=com.docker.compose.project=" + project.name
        for cmd in (("ps","-aq"), ("network","ls","-q"), ("volume","ls","-q")):
            require(not run("docker", *cmd, "--filter", selector), "Project in use")
        project.check()
        try:
            project.compose("run", "--no-deps", "--rm", "init")
            project.up("worker", "admin", "hooks", "reader", "web")
            project.probe()
        finally:
            project.compose("down", "--volumes", "--timeout", "15")
        for cmd in (("ps","-aq"), ("network","ls","-q"), ("volume","ls","-q")):
            require(not run("docker", *cmd, "--filter", selector), "Cleanup failed")
    proof = {"tag": tag(), "disconnected": True, "cleanup": True,
             "manifest_sha256": sha256((OUT / (tag()+".json")).read_bytes()).hexdigest()}
    (OUT / (tag()+"-network.json")).write_text(json.dumps(proof))
    print("H6 offline overlay, isolated networks, relay denials and cleanup OK")
