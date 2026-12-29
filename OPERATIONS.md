# RepoTiles 로컬 운영

[빠른 시작](README.md)으로 실행하는 Windows 앱과 Docker 컨테이너는 계정, DB, 백업을 따로 관리합니다. 두 환경 모두 모의 데이터를 사용합니다. 아래 명령은 프로젝트 폴더의 PowerShell에서 실행합니다.

## 상태 점검

| 확인 위치 | 확인할 내용 |
|---|---|
| [생존 확인](http://127.0.0.1:8765/health/live) | 프로세스가 응답하면 HTTP 200 |
| [준비 확인](http://127.0.0.1:8765/health/ready) | DB, 스키마, 계정과 워커가 준비되면 HTTP 200. 워커가 시작 전이거나 90초 이상 응답하지 않으면 503 |
| [수집 관리](http://127.0.0.1:8765/admin/projects) | 저장소별 마지막 완료 시각, 대기 중인 작업, 오류, 일일 백업 상태 |
| [접근 관리](http://127.0.0.1:8765/admin/access) | 프로젝트 권한, 접근 거부와 관리자 변경 이력 |

앱이 실행 중이면 15분마다 브랜치를 대조합니다. 워커가 중단됐다면 앱을 한 번만 다시 시작하세요. 진행 중이던 작업은 30초 점유 기한이 지난 뒤 마지막 저장 지점에서 재개합니다. 수동으로 멈춘 전체 수집은 **이어서 수집**, 5회 연속 실패한 작업은 원인을 확인한 뒤 **작업 재개**를 선택합니다.

## Windows 백업과 복원

활성 DB는 `.local/repotiles.sqlite3`입니다. 앱은 한국 날짜 기준으로 실행 중인 날마다 백업을 만들고, 스키마 변경 전에도 사본을 검증합니다. 수동 백업은 두 프로젝트의 관리자 화면 또는 다음 명령으로 만들 수 있습니다.

```powershell
$python = '.\.venv\Scripts\python.exe'
& $python ops.py list
$backup = & $python ops.py backup | ConvertFrom-Json
if ($LASTEXITCODE -ne 0) { throw '백업 실패' }
$id = $backup.snapshot
& $python ops.py verify $id
if ($LASTEXITCODE -ne 0) { throw '백업 검증 실패' }
& $python ops.py restore $id
```

백업은 `.repotiles-backups/<ID>/`에 SQLite 사본과 검증 기록으로 남습니다. 세션은 제거합니다. 검증할 때는 파일 크기와 SHA-256, DB 무결성, 외래 키, 위젯 주소와 집계를 확인합니다.

**백업은 암호화되지 않습니다.** 권한, 계정 코드 해시, 공유 키, 감사 내역이 포함됩니다. 계정 코드 원본은 별도로 관리하세요. 앱은 백업을 자동 삭제하지 않습니다. 같은 디스크의 사본만으로는 장치 손실에 대비할 수 없습니다.

### 복원 결과 해석

복원은 매번 `.local/recovery/` 아래에 새 폴더를 만들고 실행 중인 DB는 유지합니다. 현재 모의 DB가 정상이며 최신 권한을 확인할 수 있을 때만 비교 옵션을 사용합니다.

```powershell
& $python ops.py restore $id --compare-current
```

| 결과 | 의미 |
|---|---|
| `quarantined` | 최신 권한 확인 전입니다. 공유 주소, 계정과 수집을 차단합니다. |
| `verified` | 현재 DB와 비교해 권한·주소 철회, 계보와 감사 기록, 누락된 모의 이력을 검증했습니다. 복원본은 계속 격리합니다. |
| 종료 코드 1 | 손상, 비호환 스키마, 설정 변경이나 이력 불일치를 점검하세요. 필요하면 더 최근의 백업을 사용하세요. |

두 복원 방식 모두 `report.json`과 `HOLD`를 남깁니다. 앱은 `HOLD`가 있는 위치에서 기동하지 않습니다. 복원본으로 활성 DB를 덮어쓰거나 이전 세션과 철회된 링크를 되살리지 마세요.

## Docker Desktop에서 독립 실행

Windows Docker Desktop의 Linux 컨테이너와 `desktop-linux` 컨텍스트를 사용합니다. 최초 빌드에는 기본 이미지와 패키지 다운로드가 필요합니다. 실행 중에는 `network_mode: none`이며 컨테이너 내부에서만 루프백 주소를 사용합니다. 호스트에 포트를 열지 않습니다.

```powershell
$python = '.\.venv\Scripts\python.exe'
$compose = @('--context','desktop-linux','compose','--env-file','NUL','-p','repotiles-mock','-f','compose.local.yaml')
docker @compose config --quiet
if ($LASTEXITCODE -ne 0) { throw 'Compose 설정 오류' }
docker @compose up -d --build --wait --wait-timeout 90
if ($LASTEXITCODE -ne 0) { throw '기동 실패' }
docker @compose ps
& $python docker_local.py check
```

`check`는 격리 설정, 이미지, 준비 상태, 백업과 공개 응답을 검사하고 기본 `admin`과 `viewer`로 로그인·로그아웃합니다. 감사 기록이 추가되며 기본 권한을 변경했다면 일부 검사가 실패할 수 있습니다.

| 설정 | 값 |
|---|---|
| 프로젝트와 서비스 | `repotiles-mock` |
| 이미지 | `repotiles-local:phase6` |
| 데이터 · 백업 볼륨 | `repotiles-mock_data` · `repotiles-mock_backups` |
| 프로세스 | UID/GID 10001, 읽기 전용 루트 파일 시스템, 추가 권한 없음 |

컨테이너의 DB를 백업하고 복원하려면 같은 PowerShell 세션에서 진행합니다.

```powershell
$backup = docker @compose exec -T repotiles-mock python ops.py backup | ConvertFrom-Json
if ($LASTEXITCODE -ne 0) { throw '컨테이너 백업 실패' }
$id = $backup.snapshot
docker @compose exec -T repotiles-mock python ops.py verify $id
if ($LASTEXITCODE -ne 0) { throw '백업 검증 실패' }
docker @compose exec -T repotiles-mock python ops.py restore $id --compare-current
```

`docker @compose stop`으로 중지하고 `docker @compose start`로 다시 시작합니다. 기존 배포를 교체하기 전에 수동 백업을 검증하세요. 두 볼륨은 컨테이너 재생성 후에도 유지합니다.

## 패키지와 롤백 연습

`ops.py package`는 실행 파일과 의존성 목록, 차트 라이브러리와 안내서를 `.local/releases/`에 묶습니다. DB, 인증 파일, 백업, 기존 ZIP은 포함하지 않습니다.

**롤백 연습은 선택 사항입니다.** 검증된 이전 릴리스 `.local/releases/phase5.zip`을 별도 보관한 환경에서만 아래 세 명령을 사용할 수 있습니다. 이 파일은 Git에 포함되지 않습니다. 새로 복제한 환경에서도 일반 테스트, 현재 이미지 빌드와 백업·복원을 실행할 수 있습니다.

```powershell
& $python ops.py drill
& $python docker_local.py build-previous
if ($LASTEXITCODE -ne 0) { throw '이전 이미지 빌드 실패' }
& $python docker_local.py drill
```

연습 도구는 이전 패키지의 고정 검증값을 확인합니다. 임시 환경에서 스키마 호환성, 손상 사본 거부, 접근 철회 유지, 누락 작업 복구와 집계 일치를 점검합니다. Docker 연습은 실행 중인 모의 서비스의 상태를 확인한 후 전용 임시 컨테이너와 볼륨에서 진행합니다. 보고서는 `.local/` 아래에 남습니다.
