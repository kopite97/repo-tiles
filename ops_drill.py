"""Offline rollback exercise. All mutations and logins are in a disposable directory."""
import asyncio
import hashlib
from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import httpx

import repotiles
from tiles import access, hooks, operations, queue, recovery, store, worker
from tiles.collector import collect
from tiles.recovery import require

# Captured before any phase 6 edits. Do not execute arbitrary user-provided archives.
BASELINE = "9b89ec839ad0ce9d476e667477de627e0de677622b70deba7ee2beb9dd257daa"
ORIGIN = "https://127.0.0.1:8765"
API = "/api/v1/admin/"


def _worker_faults(path):
    at = queue.timestamp()
    delivery = hooks.simulate(path,202,"outage",at=at)[0]
    for i in range(queue.MAX_ATTEMPTS):
        job = worker.run_once(path,clock=lambda:at)
        require(job==delivery["job"],"장애 작업 불일치")
        with store.database(path) as db:
            state,at = db.execute("SELECT status,next_run FROM jobs WHERE id=?",(job,)).fetchone()
            require(state==("retry" if i+1<queue.MAX_ATTEMPTS else "failed"),"장애 재시도 불일치")
    with store.database(path) as db, store.transaction(db,write=True):
        queue.retry(db,job,at)
        lost = queue.claim(db,at)
        require(lost and lost["id"]==job,"작업 중단 준비 실패")
    require(worker.run_once(path,clock=lambda:at+1) is None,"작업 점유 만료 전 중복 실행")
    require(worker.run_once(path,clock=lambda:at+queue.LEASE_SECONDS)==job,"점유 만료 후 재시작 실패")
    with store.database(path) as db:
        result = db.execute("SELECT status,added FROM jobs WHERE id=?",(job,)).fetchone()
        require(tuple(result)==("done",3),"장애 복구 후 중복 또는 누락")
    return dict(failures=queue.MAX_ATTEMPTS,reclaimed=True,added=3)


async def _checkpoint(path, codes):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=repotiles.app),
            base_url=ORIGIN,headers={"origin":ORIGIN,"x-repotiles":"local"}) as client:
        login = await client.post("/api/v1/session/login",json={"username":"admin","code":codes["admin"]})
        require(login.status_code==200,"모의 계정 준비 실패")
        client.headers["x-csrf-token"] = login.json()["csrf"]
        old_session = client.cookies[access.COOKIE]
        rows = (await client.get(API+"widgets")).json()["items"]
        team,public = rows[0:2]
        base = recovery.snapshot(path,"rollback")
        for item,action in ((public,"rotate"),(rows[2],"retire"),(rows[3],"pause")):
            result = await client.post(API+"widgets",json=dict(id=item["id"],version=item["version"],action=action))
            require(result.status_code==200,"모의 위젯 변경 실패")
            if action=="rotate":
                replacement = result.json()["key"]
        result = await client.post(API+"projects/101/access",json=dict(username="viewer",role="none",version=1))
        require(result.status_code==200,"모의 권한 회수 실패")
        body = json.dumps({"installation":{"id":8202},"action":"deleted"}).encode()
        hooks.receive(path,body,hooks.signature(body),"mock-remove","installation")
        hooks.simulate(path,101,"missed")
        return base, dict(previous=old_session,newKey=replacement,teamKey=team["key"],
                          blocked=[w["key"] for w in rows[1:]],codes=codes)


# Run the real earlier Python and web bundle in a fresh interpreter using only ASGI in memory.
# The login fixture travels through stdin, never through argv, a report, or the package.
_PREVIOUS = r"""
import asyncio, json, sys
from pathlib import Path
sys.path.insert(0,str(Path.cwd()))
import httpx, repotiles
from tiles import access,store
def check(ok):
    if not ok: raise RuntimeError("rollback check failed")
async def main():
    args=json.load(sys.stdin)
    check(Path(repotiles.__file__).resolve().parent==Path.cwd())
    repotiles.STATE=Path(args["path"]).with_name("widgets.json")
    path=repotiles.db_path()
    with store.database(path) as db:
        check(db.execute("PRAGMA user_version").fetchone()[0]==4)
        check(db.execute("select count(*) from sessions").fetchone()[0]==0)
        check(db.execute("select enabled from projects where repo=202").fetchone()[0]==0)
    origin="https://127.0.0.1:8765"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=repotiles.app),
            base_url=origin,headers={"origin":origin,"x-repotiles":"local"}) as c:
        c.cookies.set(access.COOKIE,args["previous"])
        check((await c.get("/admin")).status_code==401)
        c.cookies.clear()
        check((await c.get("/assets/app.js")).status_code==200)
        route="/api/v1/widgets/{}/activity"
        for key in args["blocked"]:
            for template in (route,"/embed/{}","/view/{}"):
                check((await c.get(template.format(key))).status_code==404)
        public=(await c.get(route.format(args["newKey"]))).json()
        check(len(public["series"])==1 and set(public["series"][0])=={"counts","key"})
        for user,status in (("viewer",403),("admin",200)):
            r=await c.post("/api/v1/session/login",json={"username":user,"code":args["codes"][user]})
            check(r.status_code==200)
            c.headers["x-csrf-token"]=r.json()["csrf"]
            check((await c.get(route.format(args["teamKey"]))).status_code==status)
            check((await c.get("/admin")).status_code==status)
            check((await c.get(route.format(args["newKey"]))).json()==public)
            check((await c.post("/api/v1/session/logout")).status_code==200)
    print("rollback-ok")
asyncio.run(main())
"""


def _previous(archive, work, path, args):
    require(archive.is_file(),"보관된 5단계 패키지가 없습니다.")
    artifact = archive.read_bytes()
    require(hashlib.sha256(artifact).hexdigest()==BASELINE,"보관된 5단계 패키지를 확인하세요.")
    code = work/"previous"
    with ZipFile(BytesIO(artifact)) as z:
        z.extractall(code)
    result = subprocess.run([sys.executable,"-I","-B","-c",_PREVIOUS], cwd=code,
            input=json.dumps(dict(path=str(path),**args)),text=True,capture_output=True,timeout=45)
    require(result.returncode==0 and result.stdout.strip()=="rollback-ok","5단계 실행 검증 실패")


def rehearse(archive):
    original = repotiles.STATE, repotiles._ready_path
    with TemporaryDirectory(prefix="repotiles-drill-") as folder:
        work = Path(folder)
        try:
            repotiles.STATE = work/"fixture"/"widgets.json"
            path = repotiles.db_path()
            collect(path,202)
            with store.database(path) as db, store.transaction(db,write=True):
                for repo in (101,101,202):
                    store.save_widget(db,repotiles.widget(repotiles.Settings(),status="active",project=repo))
            credentials = path.with_name("mock-accounts.txt").read_text(encoding="utf-8").splitlines()
            codes = dict(row.split() for row in credentials if row and not row.startswith("#"))
            fault = _worker_faults(path)
            snap,args = asyncio.run(_checkpoint(path,codes))
            before = recovery.verify(snap)
            # Simulate an incompatible deployment with collection stopped; no server is started.
            candidate = work/"candidate.sqlite3"
            recovery.copy_database(path,candidate)
            with store.database(candidate) as db:
                db.execute(f"PRAGMA user_version={store.SCHEMA+1}")
            probe = operations.Runtime(candidate)
            probe.pulse()
            require(not probe.ready(),"준비 검사에서 비호환 DB를 승인했습니다.")
            try:
                store.migrate(candidate)
            except RuntimeError:
                pass
            else:
                raise recovery.UnsafeRecovery("비호환 스키마가 열렸습니다.")
            isolated = recovery.restore(snap,work/"quarantined")
            require(isolated["revoked"]==before["widgets"],"격리 복원 중 공유 주소가 남았습니다.")
            out = work/"recovered"
            checked = recovery.restore(snap,out,authority=path)
            require(checked["commits"]==before["commits"]+3,"누락된 Push 대조 결과 오류")
            _previous(archive,work,out/"repotiles.sqlite3",args)
            with recovery.readonly(out/"repotiles.sqlite3") as db:
                require(recovery.validate(db)["totals"]==checked["totals"],"롤백 이후 집계 오류")
            return dict(completed=store.now(),mode="local-mock",worker=fault,backupCommits=before["commits"],
                        afterReconcile=checked["commits"],recoveredMissing=3,quarantinedLinks=isolated["revoked"],
                        blockedLinks=len(args["blocked"]),oldSessionDenied=True,revokedRoleDenied=True,
                        revokedInstallationDenied=True,publicAggregateOnly=True,failedCandidateRejected=True,
                        rollback="phase5",schema=checked["schema"],result="passed")
        finally:
            repotiles.STATE, repotiles._ready_path = original
