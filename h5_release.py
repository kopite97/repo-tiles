"""Build and verify the H release locally. No push, remote Docker or deployment commands."""

import argparse
from hashlib import sha256
from hashlib import file_digest
import tarfile
import tempfile
import shutil
import json
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
OUT = ROOT / ".local" / "h5"
ROLES = ("signer", "reader", "web", "admin", "hooks", "worker", "ops")
ENV = {
    k: v for k, v in os.environ.items() if not k.startswith(("DOCKER_", "COMPOSE_", "BUILDX_", "H5_"))
}
ENV.update(COMPOSE_DISABLE_ENV_FILE="1", COMPOSE_ANSI="never", BUILDX_NO_DEFAULT_ATTESTATIONS="1")


def require(ok, msg):
    if not ok:
        raise RuntimeError(msg)


def run(*args, env=ENV, timeout=90, stdin=None):
    result = subprocess.run(args, cwd=ROOT, env=env, input=stdin, capture_output=True, timeout=timeout)
    if result.returncode:
        # No request bodies, credentials or configuration in exceptions.
        raise RuntimeError(
            f"{args[0]} {args[1]} failed: " + result.stderr.decode("utf8", "replace")[-1100:]
        )
    return result.stdout.decode("utf8", "replace").strip()


def engine():
    require(
        not os.getenv("DOCKER_HOST") and not os.getenv("DOCKER_CONTEXT"),
        "Use the local default Docker context",
    )
    endpoint = run("docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
    require(
        endpoint.startswith(("npipe:////./pipe/docker", "unix:///")), "Remote engine is not allowed"
    )
    require(run("docker", "info", "--format", "{{.OSType}}") == "linux", "Linux containers required")


def inputs():
    paths = set()
    for line in (ROOT / "Dockerfile.h5").read_text("utf8").splitlines():
        if line.startswith("COPY ") and "--from" not in line:
            paths.update(line.split()[1:-1])
    allow = {
        s[1:]
        for s in (ROOT / "Dockerfile.h5.dockerignore").read_text("utf8").splitlines()
        if s.startswith("!") and not s.endswith("/")
    }
    require(allow == paths | {"Dockerfile.h5"}, "Build allowlist drift")
    for name in sorted(allow | {"Dockerfile.h5.dockerignore", "compose.h5.yaml", "compose.h6.yaml"}):
        f = ROOT / name
        require(
            f.is_file()
            and f.resolve() == f
            and not re.search(
                r"(^|/)(\.local|tests?|demo|fixture|notion|\.env|secrets?)\b|\.(?:key|pem|sqlite3)$",
                name,
            ),
            "Unsafe input " + name,
        )
        yield name, f


def revision():
    digest = sha256()
    for name, file in inputs():
        digest.update(name.encode() + b"\0" + sha256(file.read_bytes()).digest())
    return digest.hexdigest()


def tag():
    return "h5-" + revision()[:16]


def image(role):
    return "repotiles-h5-" + role + ":" + tag()


def verify(role):
    name = image(role)
    data = json.loads(run("docker", "image", "inspect", name))[0]
    cfg = data["Config"]
    require(
        cfg.get("User") == "10001:10001"
        and cfg["Entrypoint"] == ["python", "-m", "h5." + role]
        and cfg["Labels"]["org.opencontainers.image.revision"] == revision(),
        "Invalid image: " + role,
    )
    contents = run(
        "docker",
        "run",
        "--rm",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--entrypoint",
        "python",
        name,
        "-c",
        "import pathlib,sys,importlib; importlib.import_module('h5.'+sys.argv[1]); "
        "print('\\n'.join(str(p) for p in pathlib.Path('.').rglob('*') if p.is_file()))",
        role,
    )
    files = set(contents.splitlines())
    allowed = {p for p, _ in inputs()}
    for f in files:
        require(f in allowed or f.startswith("node_modules/echarts/"), "Unexpected image file " + f)
        if role == "web":
            require(
                not f.startswith(
                    ("h2/", "h3/", "production/", "tiles/", "github_pilot/", "h4/store", "h4/admin")
                ),
                "Public build contains private code",
            )
        if role not in ("admin", "web"):
            require("/web/" not in f and not f.startswith("node_modules/"), "Unexpected frontend")
    require({f"h5/{r}.py" for r in ROLES} & files == {"h5/" + role + ".py"}, "Mixed roles")
    if role in ("web", "admin"):
        require(
            {
                "node_modules/echarts/dist/echarts.min.js",
                "node_modules/echarts/LICENSE",
                "node_modules/echarts/NOTICE",
                "web/charts.js",
                "widget/index.html",
            }
            <= files,
            "Incomplete assets",
        )
    return dict(name=name, id=data["Id"], size=data["Size"], files=len(files))


def build(rebuild):
    engine()
    OUT.mkdir(parents=True, exist_ok=True)
    original = revision()
    manifest = {}
    for role in ROLES:
        name = image(role)
        if rebuild:
            run(
                "docker",
                "build",
                "--file",
                "Dockerfile.h5",
                "--target",
                role,
                "--build-arg",
                "SOURCE_SHA256=" + original,
                "--tag",
                name,
                ".",
                timeout=600,
            )
        manifest[role] = verify(role)
        print(name, "OK", flush=True)
    require(revision() == original, "Source changed during build")
    record = {"source": original, "images": manifest}
    dest = OUT / (tag() + ".json")
    if rebuild:
        dest.write_text(json.dumps(record, indent=2) + "\n", encoding="utf8")
    else:
        require(json.loads(dest.read_text("utf8")) == record, "Image ID changed since build")
    return record


def bundle(record):
    """Verify the local drill and the contents of docker save before offering an offline archive."""
    stem = tag()
    proof = json.loads((OUT / (stem + "-drill.json")).read_bytes())
    require(
        proof["tag"] == stem
        and proof["cleanup"] and proof.get("open_signup") is True and proof.get("signup_only") is True
        and proof["restore"]["frozen"]
        and proof["manifest_sha256"] == sha256((OUT / (stem + ".json")).read_bytes()).hexdigest(),
        "Repeat the integration drill for this image set",
    )
    network = json.loads((OUT / (stem + "-network.json")).read_bytes())
    require(network == dict(tag=stem, disconnected=True, cleanup=True,
                            manifest_sha256=proof["manifest_sha256"]), "Repeat the offline overlay check")
    target = OUT / (stem + "-bundle")

    def verify_tar(folder):
        path = folder / "images.tar"
        with tarfile.open(path, "r") as archive:
            manifest = json.load(archive.extractfile("manifest.json"))
            tags = {t for part in manifest for t in (part["RepoTags"] or [])}
            require(
                tags == {v["name"] for v in record["images"].values()}, "Unexpected saved image list"
            )
            for item in manifest:
                conf = json.load(archive.extractfile(item["Config"]))["config"]
                require(
                    conf["Labels"]["org.opencontainers.image.revision"] == record["source"]
                    and conf["User"] == "10001:10001",
                    "Unexpected archive configuration",
                )
        lines = []
        for p in sorted(folder.iterdir()):
            if p.name != "SHA256SUMS":
                with p.open("rb") as stream:
                    lines.append(file_digest(stream, "sha256").hexdigest() + "  " + p.name + "\n")
        return "".join(lines)

    if not target.exists():
        with tempfile.TemporaryDirectory(dir=OUT) as temp:
            stage = Path(temp) / "bundle"
            stage.mkdir()
            names = [v["name"] for v in record["images"].values()]
            run("docker", "image", "save", "--output", str(stage / "images.tar"), *names, timeout=600)
            for name in ("compose.h5.yaml", "compose.h6.yaml"):
                shutil.copyfile(ROOT / name, stage / name)
            shutil.copyfile(OUT / (stem + ".json"), stage / "manifest.json")
            shutil.copyfile(OUT / (stem + "-drill.json"), stage / "drill.json")
            shutil.copyfile(OUT / (stem + "-network.json"), stage / "network.json")
            (stage / "SHA256SUMS").write_bytes(verify_tar(stage).encode("ascii"))
            require(revision() == record["source"], "Source changed during export")
            stage.rename(target)
    require(
        json.loads((target / "manifest.json").read_bytes()) == record
        and (target / "compose.h5.yaml").read_bytes() == (ROOT / "compose.h5.yaml").read_bytes()
        and (target / "compose.h6.yaml").read_bytes() == (ROOT / "compose.h6.yaml").read_bytes()
        and verify_tar(target).encode("ascii") == (target / "SHA256SUMS").read_bytes(),
        "Archive verification failed",
    )
    print(target)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("build", "verify", "drill", "network", "bundle"))
    parser.add_argument("--previous", help="Also rehearse rollback to a previously verified H5 build")
    args = parser.parse_args()
    if args.previous and args.action != "drill":
        parser.error("--previous is only used for drill")
    record = build(args.action == "build")
    if args.action == "bundle":
        bundle(record)
    if args.action == "network":
        sys.path.insert(0, str(ROOT / "tests"))
        from h6_network import check

        check()
    if args.action == "drill":
        sys.path.insert(0, str(ROOT / "tests"))
        from h5_lab import drill

        drill(args.previous)


if __name__ == "__main__":
    main()
