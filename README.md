# GPUAU AI

GPU 공개 가격을 수집·적재하고, 그 데이터를 AI Agent로 조회하는 레포다.
부서 문서·청구서를 읽어 원가를 검토하는 원가 검토 에이전트(cost-agent)도 여기에 있다.
컴포넌트마다 의존성과 실행 환경을 따로 가진다.

> 서비스 전체 개요·아키텍처·팀 구성은 [GPUAU 조직 README](https://github.com/GPUAU)를 참고한다.

```mermaid
flowchart LR
  SRC[사업자 공개 가격<br/>AWS·Azure·Oracle·Nebius 등] --> COL[collector]
  AF[airflow DAG] -->|일정·재시도·알림| COL
  COL --> DB[(PostgreSQL<br/>ERD 스키마)]
  DB -->|agent 조회용 뷰| QA[query-agent]
  DB --> BE[GPUAU/BE]
  CA[cost-agent] -->|원가 계산 API| BE
  FE[GPUAU/FE] -->|/query| QA
  FE -->|/agent| CA
  FE -->|/api/v1| BE
```

| 폴더 | 역할 | 배포 단위 |
| --- | --- | --- |
| [`collector/`](collector/) | 사업자별 공개 가격 수집, ERD 스키마(DDL·seed) 소유, DB 적재 | Airflow 이미지에 패키지로 설치 |
| [`airflow/`](airflow/) | 수집 일정·재시도·알림 (DAG) | Airflow 이미지 |
| [`cost-agent/`](cost-agent/) | IDC 청구서(엑셀·CSV·PDF) → 원가 항목 AI 매핑·검증 → BE 원가 계산 API로 제안가, 근거 보고서 (FastAPI + LangGraph) | 자체 이미지 |
| [`query-agent/`](query-agent/) | 가격 질문 챗봇. 질문을 SQL로 바꿔 조회용 뷰에서 답한다 (FastAPI + LangGraph + MCP) | 자체 이미지 |
| [`k8s/airflow/`](k8s/airflow/) | Airflow 매니페스트(EKS). cost-agent·query-agent 매니페스트는 각 폴더의 `k8s/` | — |
| [`docs/`](docs/) | ERD 기준 문서, 수집 원천·이용 조건, query-agent 설계·평가 | — |

## 디렉터리 구조

```text
AI/
├── collector/                  # 공개 가격 수집·적재, ERD 스키마 소유
│   ├── src/gpu_collector/
│   │   ├── sql/                # ddl.sql · seed.sql · agent_views.sql(query-agent용 뷰)
│   │   ├── erd/                # 수집 명령(__main__.py), 적재 공통(db.py)
│   │   │   └── aws/ azure/ oracle/ nebius/ verda/ scaleway/ hyperstack/ fx/   # 사업자별 수집·백필
│   │   └── fetch.py · normalize.py · aws_offer.py …   # HTTP 조회, 단위 환산, 가격 파일 파서
│   └── tests/
├── airflow/                    # 수집 일정·재시도·Slack 알림
│   ├── dags/                   # gpu_collect.py(DAG), common.py
│   ├── compose.yaml · Dockerfile
│   └── tests/
├── cost-agent/                 # 원가 검토 에이전트 (FastAPI + LangGraph)
│   ├── app/                    # 문서 읽기·OCR, 청구서 매핑, 검증, 마스킹, 에이전트, 보고서
│   ├── scripts/                # 샘플 생성·채점
│   ├── samples*/               # 가상 청구서·부서 문서 묶음과 정답지
│   └── tests/ · k8s/ · Dockerfile
├── query-agent/                # 가격 질의 챗봇 (FastAPI + LangGraph + MCP, text-to-SQL)
│   ├── app/                    # 그래프, SQL 검증, 템플릿 RAG, MCP 서버, 평가
│   ├── sql/ · eval/ · scripts/
│   └── tests/ · k8s/ · Dockerfile
├── k8s/airflow/                # Airflow EKS 매니페스트
├── docs/                       # ERD, 수집 원천·이용 조건, query-agent 설계·평가
├── docker-compose.yml          # 로컬 PostgreSQL 18 + pgvector (127.0.0.1:5435)
└── .github/workflows/          # 컴포넌트별 배포 워크플로
```

컴포넌트별 상세 구조와 실행 방법은 각 폴더의 README에 있다.

## 컴포넌트 규칙

- **가상환경·의존성 파일은 컴포넌트마다 따로 둔다.** Airflow는 constraints로 패키지 버전을 고정하므로 다른 컴포넌트 의존성과 섞지 않는다.
- **컴포넌트끼리 코드를 import하지 않는다.** query-agent는 LLM이 만든 SQL을 조회용 뷰(`agent` 스키마)에만 실행하고, 템플릿은 `query_agent` 스키마에 둔다.
  cost-agent는 DB를 보지 않고 BE API를 부른다. query-agent 전용 읽기 계정은 아직 없어 읽기 전용 트랜잭션과 SQL 검증으로 막는다([설계](docs/query-agent-architecture.md) "DB 접근과 SQL 검증").
- **스키마는 collector가 소유한다(`collector/src/gpu_collector/sql/`).** 설계 문서는 [`docs/erd.md`](docs/erd.md)이고 DDL과 같이 고친다.
- **비밀값은 컴포넌트별 `.env`에 둔다.** 저장소에는 `.env.example`(이름만)만 커밋한다(airflow는 로컬 Slack 연결 하나뿐이라 예시 없이 [airflow README](airflow/README.md)에 적었다). 배포 환경에서는 Kubernetes Secret 등으로 주입하고 이미지에 넣지 않는다.

## 로컬 개발 환경

필요한 것: Docker(Compose 포함), Python 3.12, [uv](https://docs.astral.sh/uv/)(권장)

### 1. 로컬 DB 실행

```bash
docker compose up -d
docker compose ps        # db 상태가 healthy인지 확인
```

- PostgreSQL 18(pgvector 포함), `127.0.0.1:5435`, DB `gpu_erd`, 계정 `postgres`/`postgres`(로컬 전용)
- 맥에 설치된 PostgreSQL(5432)과 겹치지 않도록 5435 포트를 쓴다.
- 중지: `docker compose down` (데이터 유지) / 초기화: `docker compose down -v` (데이터 삭제)
- query-agent는 같은 컨테이너에 RDS 덤프를 `gpu_erd_rds_YYYYMMDD` DB로 받아 쓴다([query-agent README](query-agent/README.md) "로컬 테스트 DB").

### 2. 컴포넌트별 실행

각 폴더의 README를 따른다.

- [collector](collector/README.md)
- [airflow](airflow/README.md)
- [cost-agent](cost-agent/README.md)
- [query-agent](query-agent/README.md)

## 배포

main에 push되면 GitHub Actions가 바뀐 경로의 컴포넌트만 EKS(`u1-3` 네임스페이스)에 배포한다.
OIDC 역할(`gha-u1-3`)로 ECR `teams/u1-3/app:<컴포넌트>-<커밋 SHA>`에 이미지를 올리고 매니페스트를 적용한 뒤 rollout을 확인한다.

| 워크플로 | 도는 경로 |
| --- | --- |
| [`airflow-deploy`](.github/workflows/airflow-deploy.yml) | `airflow/`, `collector/`, `k8s/airflow/` |
| [`cost-agent-deploy`](.github/workflows/cost-agent-deploy.yml) | `cost-agent/` |
| [`query-agent-deploy`](.github/workflows/query-agent-deploy.yml) | `query-agent/`의 `app/`·`sql/`·`k8s/`·`pyproject.toml`·`Dockerfile`·`.dockerignore`, `collector/.../agent_views.md`·`.sql` |

- 각 워크플로 파일이 바뀌어도 돈다. 손으로 돌릴 때는 `workflow_dispatch`.
- 태그가 커밋 SHA라 코드가 그대로여도 경로에 걸리면 Pod가 다시 뜬다. README만 고쳐도 `collector/` 아래면 Airflow가 재시작된다.
- Secret은 워크플로 역할로 만들 수 없어 개인 kubeconfig로 먼저 만든다(각 컴포넌트 README).

## 브랜치·이슈 규칙

- 이슈 제목: `<이모지> [유형] 제목` (유형: FEAT, FIX, BUG, REFACTOR, SETTING, DEPLOY, DOCS)
- 브랜치는 `develop`에서 만든다.
  - 이슈가 있는 기능: 이슈 화면의 Development → Create a branch. 이름은 `feature/<기능-케밥>#<이슈번호>`
  - 이슈 없이 하는 작업: `feat/`·`fix/`·`docs/`·`chore/` + 케밥
- PR: base는 `develop`, 본문에 변경과 검증 결과를 적는다.
- 기본 브랜치가 `main`이라 develop PR의 `Closes #번호`로는 이슈가 닫히지 않는다. 머지 후 완료 코멘트와 함께 직접 닫는다.
- 배포는 `develop` → `main` PR을 머지할 때 일어난다(위 "배포").
