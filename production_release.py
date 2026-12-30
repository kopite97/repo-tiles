"""Build, test and export only on the local Docker Desktop Linux engine."""
import argparse
from datetime import UTC, datetime
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import secrets
import subprocess
import tarfile
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parent
IGNORE = "Dockerfile.production.dockerignore"
COMPOSE = "compose.production.yaml"
DOCKER = ["docker", "--context", "desktop-linux"]


def require(ok):
    if not ok:
        raise RuntimeError("A production image check failed.")


def docker(*args, stdin=None, env=None):
    result = subprocess.run([*DOCKER, *args], cwd=ROOT, env=env, input=stdin, stdout=subprocess.PIPE,
                            check=True)
    return result.stdout.decode("utf-8").strip()


def inputs():
    files = [IGNORE, COMPOSE]
    files.extend(line[1:] for line in (ROOT/IGNORE).read_text().splitlines()
                 if line.startswith("!") and not line.endswith("/"))
    require(all((ROOT/name).resolve() == ROOT/name and (ROOT/name).is_file() for name in files))
    hashes = {name: sha256((ROOT/name).read_bytes()).hexdigest() for name in sorted(files)}
    return hashes, sha256(json.dumps(hashes, sort_keys=True, separators=(",",":")).encode()).hexdigest()


def compose(tag):
    env = dict(os.environ, REPOTILES_IMAGE=tag, REPOTILES_SECRETS="/run/repotiles-example",
               REPOTILES_DATA="repotiles-prod-data")
    base = ["compose", "--env-file", os.devnull, "-f", COMPOSE]
    require(docker(*base, "config", "--services", env=env) == "repotiles")
    spec = json.loads(docker(*base, "--profile", "*", "config", "--format", "json", env=env))
    for service in spec["services"].values():
        require(service["read_only"] and service["user"] == "10001:10001" and
                service["cap_drop"] == ["ALL"] and not service.get("ports")
                and service["image"] == tag and service["pull_policy"] == "never")
    require(spec["networks"]["ingress"]["internal"] and spec["networks"]["github"]["external"])


def exercise(image):
    support = {Path(p).name:(ROOT/p).read_text("utf-8") for p in
               ("tests/test_production.py", "github_pilot/fixture.py", "github_pilot/api.py", "tiles/paths.py")}
    test = "support = "+repr(support)+"\n"+(ROOT/"tests/production_image.py").read_text("utf-8")
    label = "repotiles-a-"+secrets.token_hex(10)
    volumes = []
    run = ["run","--pull","never","--rm","-i","--network","none","--user","10001:10001",
           "--read-only","--cap-drop","ALL","--security-opt","no-new-privileges",
           "--entrypoint","python"]
    for path in ("/tmp","/run/secrets","/backups"):
        run.extend(["--tmpfs",path+":rw,noexec,nosuid,nodev,size=512m,mode=0700,uid=10001,gid=10001"])
    try:
        for name in ("data","authority"):
            volume = label+"-"+name
            require(docker("volume","create","--label","repotiles.drill="+label,volume) == volume)
            volumes.append(volume)
            run.extend(["--mount",f"type=volume,source={volume},target=/{name}"])
        result = docker(*run, image, "-", stdin=test.encode("utf-8"))
        report = json.loads(result.splitlines()[-1])
        # After both roles and the first test container exit, the volume must survive.
        code = """from pathlib import Path
from production import store
with store.connect(Path('/data/production.sqlite3')) as db:
    assert db.execute("SELECT count(*) FROM deliveries").fetchone()[0] == 30
    assert db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 31
    assert db.execute("SELECT beat FROM state").fetchone()[0] is None
    assert db.execute("PRAGMA integrity_check").fetchone()[0] == 'ok'
"""
        docker(*run, image, "-", stdin=code.encode("utf-8"))
        return dict(first_install_rollback=True, **report)
    finally:
        for volume in volumes:
            meta = json.loads(docker("volume","inspect",volume))[0]
            require(meta["Name"] == volume and meta["Labels"].get("repotiles.drill") == label)
            docker("volume","rm",volume)


def checksum(path):
    with path.open("rb") as stream:
        return dict(bytes=path.stat().st_size, sha256=file_digest(stream,"sha256").hexdigest())


def verify_files(directory, report):
    for name in ("source.zip", "image.tar"):
        require(checksum(directory/name) == report[name])
    with ZipFile(directory/"source.zip") as bundle:
        require(bundle.namelist() == sorted(report["files"]))
        for name, expected in report["files"].items():
            require(sha256(bundle.read(name)).hexdigest() == expected)
    with tarfile.open(directory/"image.tar") as tar:
        entry, = json.load(tar.extractfile("manifest.json"))
        require(report["tag"] in entry["RepoTags"])
        config = tar.extractfile(entry["Config"]).read()
        require(json.loads(config)["config"]["Labels"]["org.opencontainers.image.revision"]
                == report["source_sha256"])
        config_id = "sha256:"+sha256(config).hexdigest()
        manifest, = json.load(tar.extractfile("index.json"))["manifests"]
        digest = manifest["digest"]
        require(digest.startswith("sha256:"))
        raw = tar.extractfile("blobs/sha256/"+digest.split(":")[1]).read()
        require("sha256:"+sha256(raw).hexdigest() == digest)
        require(json.loads(raw)["config"]["digest"] == config_id)
        require(report["image"] in (config_id, digest))
        return dict(config=config_id, manifest=digest)


def build(save):
    require(docker("context","inspect","desktop-linux","--format","{{.Endpoints.docker.Host}}")
            == "npipe:////./pipe/dockerDesktopLinuxEngine")
    files, revision = inputs()
    tag = "repotiles-production:a-"+revision[:16]
    directory = ROOT/".local"/"production"/revision[:16]
    record = directory/"release.json"
    compose(tag)
    if save and record.exists():
        previous = json.loads(record.read_text("utf-8"))
        require(previous["files"] == files and previous["source_sha256"] == revision)
        require(verify_files(directory, previous)["config"] == previous["config"])
        require(json.loads(docker("image","inspect",tag))[0]["Id"] == previous["image"])
        print(json.dumps(dict(verified=True, tag=tag, tests=exercise(previous["image"])),indent=2))
        return
    docker("build","--platform","linux/amd64","--provenance=false","--build-arg","SOURCE_SHA256="+revision,
           "-f","Dockerfile.production","--tag",tag,".")
    info = json.loads(docker("image","inspect",tag))[0]
    require(info["Config"]["Labels"]["org.opencontainers.image.revision"] == revision)
    require(info["Config"]["User"] == "10001:10001" and not info["Config"].get("ExposedPorts"))
    require(info["Os"] == "linux" and info["Architecture"] == "amd64")
    result = exercise(info["Id"])
    require(inputs()[1] == revision)
    report = dict(created=datetime.now(UTC).isoformat(), platform="linux/amd64", tag=tag, image=info["Id"],
                  source_sha256=revision, files=files, tests=result)
    if save:
        directory.mkdir(parents=True, exist_ok=True)
        archive = directory/"image.tar"
        require(not archive.exists())
        require(json.loads(docker("image","inspect",tag))[0]["Id"] == info["Id"])
        docker("image","save","--output",str(archive),tag)
        with ZipFile(directory/"source.zip","x") as bundle:
            for filename in files:
                bundle.write(ROOT/filename, filename)
        for name in ("image.tar", "source.zip"):
            report[name] = checksum(directory/name)
        report.update(verify_files(directory, report))
        record.write_text(json.dumps(report,indent=2)+"\n",encoding="utf-8")
    print(json.dumps({k:v for k,v in report.items() if k != "files"}, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--save", action="store_true")
    build(parser.parse_args().save)
