"""Offline operator commands for RepoTiles. No network clients, live replacement or deploy."""
import argparse
import json
from pathlib import Path
import re
import secrets
import sqlite3
from zipfile import ZipFile, ZIP_DEFLATED

from tiles import recovery, store

ROOT = Path(__file__).resolve().parent
LOCAL = ROOT/".local"
DB = LOCAL/"repotiles.sqlite3"
VAULT = recovery.vault(DB)
RELEASES = LOCAL/"releases"
SNAPSHOT_ID = re.compile(r"(?:daily-\d{4}-\d\d-\d\d|(?:manual|migration|rollback)-\d{8}T\d{6}Z-[a-f0-9]{8})")


def snapshots():
    if not VAULT.is_dir():
        return []
    return sorted((p for p in VAULT.iterdir() if SNAPSHOT_ID.fullmatch(p.name)
                   and p.is_dir() and not p.is_symlink()), key=lambda p:p.name)


def release_files():
    names = [
        "repotiles.py","ops.py","ops_drill.py","docker_local.py","docker_probe.py",
        "requirements.txt","package.json","package-lock.json",
        "start-local.cmd","Dockerfile","compose.local.yaml",".dockerignore","README.md","OPERATIONS.md",
        "node_modules/echarts/dist/echarts.min.js","node_modules/echarts/LICENSE",
        "node_modules/echarts/NOTICE","node_modules/echarts/licenses/LICENSE-d3",
    ]
    names.extend("tiles/"+name+".py" for name in (
        "__init__","access","activity","collector","commits","hooks","incremental","mock","operations",
        "paths","queue","recovery","review","rollup","source","store","worker"))
    names.extend("tiles/"+name for name in store.MIGRATIONS)
    names.extend("web/"+name for name in (
        "access.css","access.html","access.js","app.js","charts.js","forbidden.html","frames.html",
        "frames.js","gate.js","index.html","login.html","login.js","model.js","preferences.js",
        "projects.css","projects.html","projects.js","required.html","rules.css","rules.html","rules.js",
        "session.js","style.css","tiles.svg","unavailable.html"))
    return sorted(names)


def package():
    RELEASES.mkdir(mode=0o700,parents=True,exist_ok=True)
    files = release_files()
    for name in files:
        p = ROOT/name
        recovery.require(p.is_file() and p.resolve()==p, "패키지 원본 파일을 확인하세요.")
    bundle = RELEASES/("phase6-"+secrets.token_hex(5)+".zip")
    with ZipFile(bundle,"x",compression=ZIP_DEFLATED) as archive:
        for name in files:
            archive.write(ROOT/name,name)
    with ZipFile(bundle) as archive:
        recovery.require(archive.namelist()==files and archive.testzip() is None,"패키지 검증 실패")
        for name in files:
            recovery.require(archive.read(name)==(ROOT/name).read_bytes(),"패키지와 원본이 다릅니다.")
    meta = dict(release="phase6",schema=store.SCHEMA,sha256=recovery.digest(bundle),files=files)
    bundle.with_suffix(".json").write_text(json.dumps(meta,indent=2)+"\n",encoding="utf-8")
    return dict(bundle=bundle.name,files=len(files),sha256=meta["sha256"],schema=store.SCHEMA)


def run(args):
    if args.command=="package":
        return package()
    if args.command=="drill":
        from ops_drill import rehearse
        result = rehearse(RELEASES/"phase5.zip")
        report = LOCAL/("rehearsal-"+secrets.token_hex(4)+".json")
        report.write_text(json.dumps(result,indent=2)+"\n",encoding="utf-8")
        return dict(report=report.name,**result)
    if args.command=="backup":
        target = recovery.snapshot(DB)
        return dict(snapshot=target.name,**recovery.verify(target))
    if args.command=="list":
        return [p.name for p in snapshots()]
    options = {p.name:p for p in snapshots()}
    recovery.require(args.snapshot in options, "이 PC의 백업 ID를 지정하세요.")
    target = options[args.snapshot]
    if args.command=="verify":
        return recovery.verify(target)
    destination = LOCAL/"recovery"/(target.name+"-"+secrets.token_hex(4))
    report = recovery.restore(target,destination,authority=DB if args.compare_current else None)
    return dict(directory=destination.relative_to(ROOT).as_posix(), **report)


def main():
    parser = argparse.ArgumentParser(description="RepoTiles · 모의 데이터 전용 로컬 운영 도구")
    actions = parser.add_subparsers(dest="command",required=True)
    commands = ["backup","list"]
    if (ROOT/"ops_drill.py").is_file():
        commands.extend(["package","drill"])
    for name in commands:
        actions.add_parser(name)
    actions.add_parser("verify").add_argument("snapshot")
    restore = actions.add_parser("restore",help="새 격리 폴더에만 복원합니다.")
    restore.add_argument("snapshot")
    restore.add_argument("--compare-current",action="store_true",help="현재 모의 DB에서 권한과 누락 이력을 확인합니다.")
    try:
        print(json.dumps(run(parser.parse_args()),indent=2,ensure_ascii=False))
    except recovery.UnsafeRecovery as error:
        parser.exit(1,str(error)+"\n")
    except (ValueError,KeyError,TypeError,OSError,sqlite3.Error) as error:
        parser.exit(1,"작업 실패 · 입력 파일과 저장 상태를 확인하세요. "+type(error).__name__+"\n")


if __name__ == "__main__":
    main()
