# RepoTiles

RepoTiles는 팀의 커밋 활동을 일별 그래프와 히트맵으로 보여 주는 로컬 웹 앱입니다. 저장소마다 여러 위젯을 만들고, 팀 전용 화면과 로그인 없이 볼 수 있는 합계 화면을 나눌 수 있습니다.

**현재 버전은 모의 데이터로 실행됩니다.** 두 가상 저장소와 다섯 계정이 포함되어 있습니다. 실제 GitHub 연결이나 토큰 입력은 필요 없습니다. 앱은 `127.0.0.1`에서만 열립니다.

## 빠른 시작

Python 3.12, Node.js 24와 npm이 설치된 환경에서 프로젝트 폴더를 엽니다. 다음은 Windows PowerShell 기준입니다.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
npm ci --ignore-scripts
.\.venv\Scripts\python.exe repotiles.py
```

첫 실행에는 예제 데이터를 만들고 `.local/mock-accounts.txt`에 계정별 로그인 코드를 발급합니다. 이후에는 `start-local.cmd`로 다시 실행할 수 있습니다. 종료하려면 터미널에서 Ctrl+C를 누르세요.

1. [공개 캘린더](http://127.0.0.1:8765/embed/studio-calendar)를 열어 팀 합계를 확인합니다.
2. [로그인](http://127.0.0.1:8765/login)에서 `viewer`와 해당 계정의 코드를 입력합니다. [팀 위젯](http://127.0.0.1:8765/embed/studio-team)에서 작성자나 기간을 바꾸면 두 차트가 함께 갱신됩니다.
3. `admin`으로 로그인해 [위젯 편집기](http://127.0.0.1:8765/admin)에서 표시 항목을 바꾸거나 [수집 관리](http://127.0.0.1:8765/admin/projects)에서 두 번째 저장소의 초기 수집을 시작합니다.

| 모의 계정 | demo/Studio | demo/Orbit |
|---|---|---|
| `admin` | 관리자 | 관리자 |
| `viewer` | 팀 열람자 | 접근 없음 |
| `studio-admin` | 관리자 | 접근 없음 |
| `orbit-admin` | 접근 없음 | 관리자 |
| `orbit-viewer` | 접근 없음 | 팀 열람자 |

[접근 관리](http://127.0.0.1:8765/admin/access)에서 역할과 감사 기록을 확인할 수 있습니다. 새 위젯은 팀 전용 초안으로 시작합니다. 공개 위젯은 로그인 여부와 관계없이 팀 합계만 제공하며 공개 제목은 그대로 표시됩니다.

## 수집과 집계

- 모든 브랜치의 끝 커밋을 고정해 이력을 읽고, 한 저장소 안에서 같은 SHA를 한 번만 셉니다. 브랜치 삭제나 강제 Push 후에도 수집한 이력은 보존합니다.
- Git 작성 시각을 프로젝트 시간대로 변환합니다. 기본 시간대는 `Asia/Seoul`입니다. 기본 집계에서 머지·봇·빈 커밋은 제외하고 미확인 작성자는 팀 합계에 포함합니다.
- [집계 관리](http://127.0.0.1:8765/admin/projects/101/rules)에서 작성자, 봇, 시간대와 제외 경로를 교정할 수 있습니다. 재집계가 완료되면 새 결과를 한 번에 반영합니다.
- 예제 데이터를 재현하려고 첫 수집 날짜를 기준일로 고정합니다. 초기 상태에서 Studio는 브랜치 4개와 고유 커밋 1,315건, Orbit은 브랜치 2개와 고유 커밋 3건입니다.

누락 복구를 시험하려면 Orbit을 초기 수집한 뒤 **작업 대기열 → 웹훅 누락 · 3건 → 모의 실행**을 선택하세요. **지금 대조**를 실행하면 누락된 3건이 추가되고, 다시 대조해도 건수는 그대로입니다.

## 테스트와 운영

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests
npm test
```

Python 테스트는 임시 DB를 사용합니다. 앱의 DB와 모의 로그인 코드는 `.local/`, 백업은 `.repotiles-backups/`에 저장됩니다. 두 디렉터리는 Git에 포함하지 않습니다.

[운영 안내](OPERATIONS.md)에서 Docker 실행, 상태 점검, 백업·복원과 롤백 조건을 확인하세요. Docker 구성은 네트워크와 호스트 포트를 차단하므로 브라우저로 보려면 위의 빠른 시작을 사용하세요.
