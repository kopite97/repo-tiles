"""Build and exercise both widget images on Docker Desktop using disposable local volumes."""
import argparse
from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path
import secrets
import tarfile
from tempfile import TemporaryDirectory

from github_pilot import fixture
from github_pilot.contract import VERSION
from production_release import ROOT, checksum, docker, require

COMPOSE = "compose.widget.yaml"
IGNORE = "Dockerfile.widget.dockerignore"
HOST = "widget.example.invalid"


def inputs():
    paths = [COMPOSE, IGNORE] + [line[1:] for line in (ROOT/IGNORE).read_text().splitlines()
                                 if line.startswith("!") and not line.endswith("/")]
    require(all((ROOT/name).resolve() == ROOT/name for name in paths))
    hashes = {name: checksum(ROOT/name)["sha256"] for name in sorted(paths)}
    return hashes, sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()


def exercise(tags, directory):
    name = "repotiles-drill-"+secrets.token_hex(8)
    binding = directory/"binding"
    config = dict(target=asdict(fixture.TARGET), instance=secrets.token_hex(16),
                  host="hooks.example.invalid", api_version=VERSION)
    binding.write_text(json.dumps(config), encoding="utf-8")
    env = dict(os.environ, WIDGET_HOST=HOST, WIDGET_BINDING=str(binding),
               WIDGET_READER_IMAGE=tags["reader"], WIDGET_WEB_IMAGE=tags["web"],
               REPOTILES_DATA=name+"-data", REPOTILES_AUTHORITY=name+"-authority")

    def compose(*args, stdin=None):
        return docker("compose", "-p", name, "--env-file", os.devnull, "-f", COMPOSE,
                      *args, env=env, stdin=stdin)

    spec = json.loads(compose("config", "--format", "json"))
    web, reader = (spec["services"][s] for s in ("widget", "reader"))
    for service in (web, reader):
        require(service["user"] == "10001:10001" and service["read_only"] and
                service["cap_drop"] == ["ALL"] and not service.get("ports"))
    require(reader["network_mode"] == "none" and spec["networks"]["ingress"]["internal"])
    require(not web.get("secrets") and len(web["volumes"]) == 1 and web["volumes"][0]["read_only"])
    require(reader["secrets"][0]["source"] == "binding" and len(reader["secrets"]) == 1)
    volumes = []
    setup = ["run", "--rm", "-i", "--pull", "never", "--network", "none", "--read-only",
             "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--entrypoint", "python"]
    started = False
    try:
        for part in ("data", "authority"):
            volume = name+"-"+part
            require(docker("volume", "create", "--label", "repotiles.drill="+name, volume) == volume)
            volumes.append(volume)
            setup += ["--mount", f"type=volume,src={volume},dst=/{part}"]
        setup += [tags["reader"], "-"]
        sql = (ROOT/"production/001.sql").read_text("utf-8")
        init = f"""from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from production import store
from production.config import Config, Target
cfg = Config(Target(**{config["target"]!r}), {config["instance"]!r}, 'hooks.example.invalid',
             Path('/data'), Path('/authority'), Path('/unused'))
(cfg.authority/'identity').write_text(cfg.identity)
cfg.db.touch()
with store.connect(cfg.db) as db:
    db.execute('PRAGMA journal_mode=WAL')
    db.executescript({sql!r})
    at = store.now()
    db.execute('INSERT INTO state(slot,identity,repo,installation,beat,checked,authorized,version) '
               'VALUES(1,?,?,?,?,?,?,1)', (cfg.identity,cfg.target.repo_id,cfg.target.installation_id,at,at,at))
    day = datetime.fromtimestamp(at,ZoneInfo('Asia/Seoul')).date().isoformat()
    db.executemany('INSERT INTO daily VALUES (?,?,?)', [(day,0,3),(day,123456,4)])
"""
        docker(*setup, stdin=init.encode())
        started = True
        compose("up", "-d", "--no-build", "--pull", "never")
        check = """import http.client, json, os, time
from pathlib import Path
assert not Path('production').exists() and not Path('/run/secrets/binding').exists()
def request(path, method='GET'):
    for _ in range(30):
        try:
            c=http.client.HTTPConnection('127.0.0.1',8770,timeout=3)
            c.request(method,path,headers={'Host':os.environ['WIDGET_HOST']})
            r=c.getresponse()
            return r.status,r.read()
        except ConnectionRefusedError:
            time.sleep(.2)
        finally:
            c.close()
    raise RuntimeError
"""
        def verify(code):
            compose("exec", "-T", "widget", "python", "-", stdin=(check+code).encode())

        verify("""assert request('/embed/team')[0]==200
assert len(request('/embed/assets/echarts.js')[1])>100000
assert request('/admin')==(404,b'')
assert request('/embed/team/activity.json','POST')==(404,b'')
for _ in range(25):
    status, raw=request('/embed/team/activity.json')
    if status==200: break
    time.sleep(.2)
assert status==200
d=json.loads(raw)
assert set(d)=={'today','counts'} and d['counts']==[7]+[0]*364
""")
        docker(*setup, stdin=b"from pathlib import Path\nPath('/authority/REVOKED').touch()\n")
        verify("assert request('/embed/team/activity.json')==(503,b'')\n")
        return dict(team_sum=7, history_days=365, revoked=503, admin=404, post=404)
    finally:
        if started:
            compose("down", "--volumes", "--timeout", "3")
        for volume in volumes:
            info = json.loads(docker("volume", "inspect", volume))[0]
            require(info["Name"] == volume and info["Labels"].get("repotiles.drill") == name)
            docker("volume", "rm", volume)


def build(save):
    require(docker("context", "inspect", "desktop-linux", "--format", "{{.Endpoints.docker.Host}}")
            == "npipe:////./pipe/dockerDesktopLinuxEngine")
    files, revision = inputs()
    tags = {role: f"repotiles-widget-{role}:g-{revision[:16]}" for role in ("reader", "web")}
    folder = ROOT/".local"/"widget"/revision[:16]
    record = folder/"release.json"
    prior = json.loads(record.read_text("utf-8")) if save and record.exists() else None
    images = {}
    for role, tag in tags.items():
        if not prior:
            docker("build", "--platform", "linux/amd64", "--provenance=false", "-f", "Dockerfile.widget",
                   "--target", role, "--build-arg", "SOURCE_SHA256="+revision, "--tag", tag, ".")
        info = json.loads(docker("image", "inspect", tag))[0]
        require(info["Config"]["Labels"]["org.opencontainers.image.revision"] == revision)
        require(info["Config"]["User"] == "10001:10001" and not info["Config"].get("ExposedPorts"))
        images[role] = info["Id"]
    (ROOT/".local").mkdir(exist_ok=True)
    with TemporaryDirectory(dir=ROOT/".local") as tmp:
        tests = exercise(tags, Path(tmp))
    require(inputs()[0] == files)
    report = dict(revision=revision, tags=tags, images=images, tests=tests)
    if save:
        archive = folder/"images.tar"
        if not prior:
            folder.mkdir(parents=True, exist_ok=True)
            require(not archive.exists())
            docker("image", "save", "--output", str(archive), *tags.values())
        with tarfile.open(archive) as tar:
            manifest = json.load(tar.extractfile("manifest.json"))
            require({tag for entry in manifest for tag in (entry["RepoTags"] or [])} == set(tags.values()))
            for entry in manifest:
                config = json.load(tar.extractfile(entry["Config"]))["config"]
                require(config["Labels"]["org.opencontainers.image.revision"] == revision)
        report["archive"] = checksum(archive)
        complete = dict(report, files=files, compose=COMPOSE)
        if prior:
            require(prior == complete)
        else:
            record.write_text(json.dumps(complete, indent=2)+"\n", encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--save", action="store_true")
    build(parser.parse_args().save)
