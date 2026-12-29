"""Local Docker Desktop verification. Never publish ports or mount host directories."""
import argparse
from datetime import UTC, datetime
import hashlib
from io import BytesIO
import json
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
from zipfile import ZipFile

from ops_drill import BASELINE

ROOT = Path(__file__).resolve().parent
CONTEXT = "desktop-linux"
CURRENT = "repotiles-local:phase6"
PREVIOUS = "repotiles-local:phase5"
LABEL = "org.repotiles.local.drill"
WORK = "/opt/repotiles"
DATA = WORK+"/.local"
VAULT = WORK+"/.repotiles-backups"
ISOLATION = ["--pull=never","--network=none","--read-only","--user=10001:10001","--cap-drop=ALL",
             "--security-opt=no-new-privileges:true","--tmpfs=/tmp:rw,noexec,nosuid,size=64m"]


def check(ok, message):
    if not ok:
        raise RuntimeError(message)


def docker(*args, content="", timeout=90):
    result = subprocess.run(["docker","--context",CONTEXT,*args], input=content, capture_output=True,
                            cwd=ROOT,timeout=timeout,text=True,encoding="utf-8",errors="replace")
    if result.returncode:
        # stdout may contain a temporary session or a login response. Never log it.
        raise RuntimeError("Docker "+args[0]+" failed: "+result.stderr[-750:].strip())
    return result.stdout.strip()


def local_engine():
    endpoint = docker("context","inspect",CONTEXT,"--format","{{.Endpoints.docker.Host}}")
    check(endpoint=="npipe:////./pipe/dockerDesktopLinuxEngine","이 PC의 Docker Desktop Linux 엔진만 지원합니다.")
    check(docker("version","--format","{{.Server.Os}}")=="linux","Linux 컨테이너 엔진을 확인하세요.")


def baseline():
    data = (ROOT/".local/releases/phase5.zip").read_bytes()
    check(hashlib.sha256(data).hexdigest()==BASELINE,"기존 5단계 패키지 검증 실패")
    return ZipFile(BytesIO(data))


def build_previous():
    with baseline() as old, tempfile.TemporaryDirectory(prefix="repotiles-phase5-") as tmp:
        directory = Path(tmp)
        for name in ("requirements.txt","package.json","package-lock.json"):
            check(old.read(name)==(ROOT/name).read_bytes(),"5단계 런타임 의존성 변경")
        for name in old.namelist():
            if name.startswith(("tiles/","web/")) or name in (
                    "repotiles.py","requirements.txt","package.json","package-lock.json"):
                old.extract(name,directory)
        for name in ("Dockerfile",".dockerignore"):
            shutil.copyfile(ROOT/name,directory/name)
        docker("buildx","build","--builder",CONTEXT,"--target","runtime","--load",
               "--tag",PREVIOUS,"--file",str(directory/"Dockerfile"),str(directory),timeout=600)
    return docker("image","inspect",PREVIOUS,"--format","{{.Id}}")



def inspect_container(name):
    return json.loads(docker("inspect","--type","container",name))[0]


def isolation(info, image, volumes):
    host = info["HostConfig"]
    check(info["Image"]==image and info["Config"]["User"]=="10001:10001","이미지 또는 실행 사용자 오류")
    check(host["NetworkMode"]=="none" and not host["PortBindings"] and host["ReadonlyRootfs"]
          and not host["Privileged"] and "ALL" in host["CapDrop"]
          and "no-new-privileges:true" in host["SecurityOpt"],"컨테이너 격리 설정 오류")
    check(all(m["Type"]=="volume" for m in info["Mounts"])
          and {m["Destination"]:m["Name"] for m in info["Mounts"]}==volumes,"볼륨 격리 확인 실패")


def image_id(tag):
    return docker("image","inspect",tag,"--format","{{.Id}}")


def probe():
    return (ROOT/"docker_probe.py").read_text(encoding="utf-8")


def service_check():
    name = docker("compose","--env-file","NUL","-p","repotiles-mock","-f","compose.local.yaml",
                  "ps","-q","repotiles-mock")
    check(len(name)==64,"로컬 RepoTiles Compose 서비스가 없습니다.")
    info = inspect_container(name)
    check(info["State"]["Health"]["Status"]=="healthy","Compose 상태 확인 실패")
    isolation(info,image_id(CURRENT),{DATA:"repotiles-mock_data",VAULT:"repotiles-mock_backups"})
    result = json.loads(docker("exec","-i",name,"python","-c",probe(),"check"))
    check(result["code"]==hashlib.sha256((ROOT/"repotiles.py").read_bytes()).hexdigest(),"앱 버전 불일치")
    return dict(**result,container=name[:12],image=info["Image"],health="healthy",
                network="none",publishedPorts=[],readOnly=True,uid=10001,dailyBackup="verified")


class Trial:
    """Own only unique, labelled scratch resources. Never stop the Compose service."""
    def __init__(self):
        self.name = "repotiles-drill-"+secrets.token_hex(7)
        self.containers = []
        self.volumes = []

    def volume(self,kind):
        name = self.name+"-"+kind
        check(not docker("volume","ls","--quiet","--filter","name="+name),"시험 볼륨 이름 충돌")
        volume = docker("volume","create","--label",LABEL+"="+self.name,name)
        check(name==volume,"시험 볼륨 생성 실패")
        self.volumes.append(name)
        return name

    def run(self,kind,image,mounts,*cmd):
        name = self.name+"-"+kind
        options = [*ISOLATION,"--label",LABEL+"="+self.name,"--name",name]
        for path,volume in mounts.items():
            check(volume in self.volumes,"시험 전용 볼륨만 허용됩니다.")
            mode = ",readonly,volume-nocopy" if path=="/source" or (kind=="restore" and path==VAULT) else ""
            options.extend(["--mount",f"type=volume,src={volume},dst={path}{mode}"])
        container = docker("run","--detach",*options,image,*cmd)
        self.containers.append(container)
        info = inspect_container(container)
        isolation(info,image,mounts)
        for m in info["Mounts"]:
            check(m["RW"]==(m["Destination"]!="/source" and not (kind=="restore" and m["Destination"]==VAULT)),
                  "시험용 마운트의 쓰기 설정 오류")
        return container

    def boot(self,kind,image,data,backups,*,previous=False):
        container = self.run(kind,image,{DATA:data,VAULT:backups})
        route = "/login" if previous else "/health/ready"
        code = ("from http.client import HTTPConnection\nimport time\n"
                "for attempt in range(120):\n"
                "    try:\n"
                "        c=HTTPConnection('127.0.0.1',8765,timeout=2)\n"
                f"        c.request('GET','{route}')\n"
                "        if c.getresponse().status==200:break\n"
                "    except OSError:pass\n"
                "    finally:c.close()\n"
                "    time.sleep(.2)\n"
                "else:raise RuntimeError('startup timeout')")
        docker("exec",container,"python","-c",code,timeout=45)
        return container

    def request(self,container,mode,state=None):
        return json.loads(docker("exec","-i",container,"python","-c",probe(),mode,content=json.dumps(state)))

    def stop(self,container):
        info = inspect_container(container)
        check(info["Config"]["Labels"].get(LABEL)==self.name,"다른 컨테이너는 중지할 수 없습니다.")
        if info["State"]["Running"]:
            docker("stop","--time","30",container)
        docker("rm",container)
        self.containers.remove(container)

    def cleanup(self):
        for container in list(reversed(self.containers)):
            self.stop(container)
        for volume in self.volumes:
            info = json.loads(docker("volume","inspect",volume))[0]
            check(info["Labels"].get(LABEL)==self.name and info["Name"]==volume,"볼륨 소유 확인 실패")
            docker("volume","rm",volume)


def drill():
    service = service_check()
    current,previous = service["image"],image_id(PREVIOUS)
    check(current!=previous,"이전 이미지가 현재 이미지와 같습니다.")
    with baseline() as old:
        old_hash = hashlib.sha256(old.read("repotiles.py")).hexdigest()
    trial = Trial()
    try:
        original,backups = trial.volume("original"),trial.volume("backups")
        recovered,new_backups = trial.volume("restored"),trial.volume("new-backups")
        running = trial.boot("source",current,original,backups)
        checkpoint = trial.request(running,"checkpoint")
        check(checkpoint["code"]==service["code"],"실행 코드 확인 실패")
        trial.stop(running)

        # Only the candidate volume gets a simulated incompatible migration.
        bad = trial.run("candidate",current,{DATA:trial.volume("candidate"),"/source":original},
                        "python","-c","""import os,sqlite3,sys,shutil
from pathlib import Path
source=Path('/source/repotiles.sqlite3')
wal=Path(str(source)+'-wal')
if wal.exists() and wal.stat().st_size:raise RuntimeError('source not checkpointed')
target=Path('.local/repotiles.sqlite3')
shutil.copyfile(source,target)
db=sqlite3.connect(target)
db.execute('PRAGMA user_version=5')
db.close()
os.execl(sys.executable,'python','repotiles.py')""")
        exit_code = docker("wait",bad,timeout=30)
        check(exit_code=="1" and "현재 앱보다 새로운 DB입니다" in container_logs(bad),"비호환 배포 차단 확인 실패")
        trial.stop(bad)

        task = trial.run("restore",current,{DATA:recovered,VAULT:backups,"/source":original},
                         "python","-c",probe(),"restore")
        status = docker("wait",task,timeout=60)
        output = container_logs(task)
        check(status=="0","격리 복원 실패 · "+output[-450:])
        report = json.loads(output)
        trial.stop(task)

        returned = trial.boot("previous",previous,recovered,new_backups,previous=True)
        old = trial.request(returned,"phase5",checkpoint)
        check(old["code"]==old_hash,"5단계 원본과 일치하지 않습니다.")
        trial.stop(returned)
        next_run = trial.boot("forward",current,recovered,new_backups)
        new = trial.request(next_run,"phase6",checkpoint)
        check(new["code"]==service["code"],"6단계 재기동 실패")
        trial.stop(next_run)
    finally:
        trial.cleanup()
    running = inspect_container(service["container"])
    check(running["State"]["Health"]["Status"]=="healthy" and running["Image"]==current,
          "독립 서비스 상태 확인 실패")
    return dict(mode="Docker Desktop / local mock",finished=datetime.now(UTC).isoformat(),service=service,
                backupCommits=checkpoint["before"],incompatibleDeploymentRejected=True,
                restored=report,rollback=dict(image=previous,**old),forward=dict(image=current,**new),
                scratchResourcesRemoved=True,result="passed")


def container_logs(container):
    # Only short-lived migration and restore task output is inspected.
    result = subprocess.run(["docker","--context",CONTEXT,"logs","--tail","12",container],
                            capture_output=True,text=True,encoding="utf-8",errors="replace",timeout=15,check=True)
    return (result.stdout+result.stderr).strip()


def main():
    parser = argparse.ArgumentParser(description="RepoTiles · Docker Desktop 로컬 모의 배포 검증")
    parser.add_argument("action",choices=["build-previous","check","drill"])
    args = parser.parse_args()
    local_engine()
    if args.action=="build-previous":
        print(build_previous())
    elif args.action=="check":
        print(json.dumps(service_check(),indent=2))
    else:
        result = drill()
        name = ROOT/".local"/("docker-drill-"+secrets.token_hex(4)+".json")
        name.write_text(json.dumps(result,indent=2)+"\n",encoding="utf-8")
        print(json.dumps(result,indent=2))
        print(name.relative_to(ROOT))


if __name__ == "__main__":
    try:
        main()
    except (OSError,RuntimeError,ValueError,subprocess.SubprocessError) as error:
        sys.exit(str(error))
