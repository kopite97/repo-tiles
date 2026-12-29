"""Executed inside disposable network-isolated containers by docker_local.py."""
from hashlib import sha256
from http.client import HTTPConnection
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import time

from tiles import access, hooks, store

DB = Path(".local/repotiles.sqlite3")
CODES = DB.with_name("mock-accounts.txt")
API = "/api/v1/admin/"
WIDGETS = API+"widgets"
TEAM = "/api/v1/widgets/studio-team/activity"
PUBLIC = "/api/v1/widgets/studio-calendar/activity"
ORIGIN = "http://127.0.0.1:8765"


def check(ok, reason):
    if not ok:
        raise RuntimeError(reason)


class Client:
    def __init__(self, token=""):
        self.token = token
        self.csrf = ""

    def request(self, method, path, body=None, status=200):
        headers = {"Origin":ORIGIN,"X-RepoTiles":"local","Content-Type":"application/json"}
        if self.token:
            headers.update(Cookie=access.COOKIE+"="+self.token)
        if self.csrf:
            headers["X-CSRF-Token"] = self.csrf
        conn = HTTPConnection("127.0.0.1",8765,timeout=12)
        try:
            conn.request(method,path,json.dumps(body) if body is not None else None,headers)
            response = conn.getresponse()
            payload = response.read()
            check(response.status==status,f"{method} expected {status}, received {response.status}")
            if response.getheader("Set-Cookie"):
                self.token = SimpleCookie(response.getheader("Set-Cookie"))[access.COOKIE].value
            return json.loads(payload) if "application/json" in response.getheader("Content-Type","") else None
        finally:
            conn.close()

    def get(self, path, status=200):
        return self.request("GET",path,status=status)

    def post(self, path, body=None, status=200):
        return self.request("POST",path,body,status)

    def login(self, name):
        codes = dict(s.split() for s in CODES.read_text(encoding="utf8").splitlines() if s and not s.startswith("#"))
        session = self.post("/api/v1/session/login",{"username":name,"code":codes[name]})
        self.csrf = session["csrf"]
        check(self.get("/api/v1/session")["user"]==name,"wrong mock identity")
        return self

    def logout(self):
        self.post("/api/v1/session/logout")


def inspect_service(previous=False):
    check(os.getuid()==10001,"wrong uid")
    guest = Client()
    for _ in range(100):
        try:
            guest.get("/login")
            break
        except OSError:
            time.sleep(.1)
    if not previous:
        from tiles import recovery
        guest.get("/health/live")
        guest.get("/health/ready")
        daily = recovery.verify(recovery.vault(DB)/recovery.daily_id())
        check(daily["kind"]=="daily","missing daily")
    guest.get("/echarts.js")
    guest.get("/admin",401)
    guest.get(TEAM,401)
    data = guest.get("/api/v1/home")
    key = data["key"]
    route = "/api/v1/widgets/"+key+"/activity"
    public = guest.get(route)
    check(len(public["series"])==1 and set(public["series"][0])=={"key","counts"},"unexpected public fields")
    admin = Client().login("admin")
    check(admin.get(route)==public,"public view changed with identity")
    admin.get(WIDGETS)
    if not previous:
        running = admin.get(API+"operations")
        check(running["ready"] and running["worker"] and running["lastDaily"]
              and not running["backupError"],"worker or backup not ready")
    admin.logout()
    with store.database(DB) as db:
        check(db.execute("PRAGMA integrity_check").fetchall()[0][0]=="ok","integrity check failed")
        check(not db.execute("PRAGMA foreign_key_check").fetchone(),"foreign key failure")
        return dict(schema=db.execute("PRAGMA user_version").fetchone()[0],
                    accounts=db.execute("SELECT count(*) FROM accounts").fetchone()[0],
                    commits=db.execute("SELECT count(*) FROM commits").fetchone()[0],
                    widgets=len(store.widgets(db)),sqlite=sqlite3.sqlite_version,
                    code=sha256(Path("repotiles.py").read_bytes()).hexdigest(),publicAggregate=True)


def create_checkpoint():
    from tiles import recovery
    initial = inspect_service()
    viewer = Client().login("viewer")
    viewer.get(TEAM)
    viewer.get(WIDGETS,403)
    viewer.post(API+"operations/backup",{},403)
    viewer.logout()
    admin = Client().login("admin")
    admin.post(API+"projects/202/sync",{})
    team, public = admin.get(WIDGETS)["items"]
    for repo in (101,101,202):
        item = admin.post(WIDGETS,dict(action="create",project=repo))
        admin.post(WIDGETS,dict(action="publish",id=item["id"],version=item["version"],config=item["config"]))
    items = admin.get(WIDGETS)["items"]
    check(len(items)==5,"widget setup failed")
    saved = admin.post(API+"operations/backup",{})
    manual, = recovery.vault(DB).glob("manual-*")
    meta = recovery.verify(manual)
    check(saved["created"]==meta["created"] and meta["commits"]==1318,"checkpoint mismatch")
    for item, action in ((public,"rotate"),(items[2],"pause"),(items[3],"retire")):
        result = admin.post(WIDGETS,dict(action=action,id=item["id"],version=item["version"]))
        if action=="rotate":
            replacement = result["key"]
    admin.post(API+"projects/101/access",dict(username="viewer",role="none",version=1))
    admin.post(API+"projects/101/simulate",dict(scenario="missed"),202)
    body = json.dumps({"installation":{"id":8202},"action":"deleted"}).encode()
    hooks.receive(DB,body,hooks.signature(body),"trial-access-revoked","installation")
    check(admin.get("/api/v1/session")["admin"],"session should be valid before stop")
    # Returned via an in-memory pipe. The caller excludes this object from reports.
    return {"session":admin.token,"replacement":replacement,"blocked":[w["key"] for w in items[1:]],
            "before":meta["commits"],"code":initial["code"]}


def restore_copy():
    from tiles import recovery
    source = Path("/source/repotiles.sqlite3")
    wal = Path(str(source)+"-wal")
    check(not wal.exists() or wal.stat().st_size==0,"source not cleanly stopped")
    check(not DB.exists() and not CODES.exists(),"restore requires a fresh volume")
    manual, = Path(".repotiles-backups").glob("manual-*")
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        # The stopped source and the backup are mounted read-only.
        latest = root/"latest.sqlite3"
        shutil.copyfile(source,latest)
        rejected = root/"damaged"
        shutil.copytree(manual,rejected)
        with (rejected/"data.sqlite3").open("ab") as out:
            out.write(b"damaged")
        try:
            recovery.restore(rejected,root/"invalid")
        except recovery.UnsafeRecovery:
            check(not (root/"invalid").exists(),"damaged restore published")
        else:
            raise RuntimeError("damaged snapshot accepted")
        isolated = recovery.restore(manual,root/"offline")
        check(isolated["revoked"]==5 and isolated["state"]=="quarantined","quarantine failed")
        verified = recovery.restore(manual,root/"validated",authority=latest)
        check(verified["commits"]==1321 and verified["state"]=="verified","reconcile mismatch")
        # Test-only copy for booting the rollback image. Never move the HOLD-marked result.
        recovery.copy_database(root/"validated"/DB.name,DB)
        with recovery.readonly(DB) as db:
            check(not db.execute("SELECT 1 FROM sessions").fetchone(),"restored session")
            check(recovery.validate(db)["totals"]==verified["totals"],"copy verification failed")
        shutil.copyfile("/source/mock-accounts.txt",CODES)
        CODES.chmod(0o600)
    return dict(damagedRejected=True,quarantined=isolated["revoked"],commits=verified["commits"],
                missingRecovered=3,sessions=0,integrity="ok",foreignKeys="ok")


def verify_return(state,previous):
    Client(state["session"]).get("/admin",401)
    guest = Client()
    for key in state["blocked"]:
        for path in ("/embed/{}", "/view/{}", "/api/v1/widgets/{}/activity"):
            guest.get(path.format(key),404)
    check(guest.get("/api/v1/home")["key"]==state["replacement"],"replacement link mismatch")
    viewer = Client().login("viewer")
    viewer.get(TEAM,403)
    viewer.get(WIDGETS,403)
    viewer.logout()
    admin = Client().login("admin")
    admin.get(TEAM)
    projects = admin.get(API+"projects")
    check(next(p for p in projects if p["repo"]==202)["status"]=="revoked","installation restored")
    admin.logout()
    info = inspect_service(previous)
    check(info["commits"]==state["before"]+3,"duplicate or missing commits")
    return dict(**info,oldSessionDenied=True,viewerRevoked=True,installationRevoked=True,
                blockedLinks=len(state["blocked"]),newPublicLink=True)


def run(mode):
    if mode=="check":
        viewer = Client().login("viewer")
        viewer.get(TEAM)
        viewer.get(WIDGETS,403)
        viewer.logout()
        return inspect_service()
    if mode=="checkpoint":
        return create_checkpoint()
    if mode=="restore":
        return restore_copy()
    if mode in ("phase5","phase6"):
        return verify_return(json.load(sys.stdin),mode=="phase5")
    raise RuntimeError("unknown probe")


if __name__=="__main__":
    check(sys.argv[0]=="-c" and Path.cwd()==Path("/opt/repotiles"),
          "Run the host-side docker_local.py command instead")
    print(json.dumps(run(sys.argv[1])))
