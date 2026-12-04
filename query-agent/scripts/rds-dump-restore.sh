#!/usr/bin/env bash
# 운영 RDS(public 스키마)를 덤프해 로컬 DB(gpuau-ai-db)의 새 DB gpu_erd_rds_YYYYMMDD로 복원한다.
# RDS는 읽기만 한다(사설 RDS라 EKS airflow-scheduler Pod 안에서 pg_dump).
#
#   ./query-agent/scripts/rds-dump-restore.sh                 # 덤프 → 복원 → 뷰·템플릿 테이블
#   ./query-agent/scripts/rds-dump-restore.sh --dump-only     # 덤프 파일만 받기
#   ./query-agent/scripts/rds-dump-restore.sh --from FILE     # 받아 둔 덤프로 복원만
#   ./query-agent/scripts/rds-dump-restore.sh --update-env    # 끝나고 query-agent/.env의 QUERY_DATABASE_URL 교체(.env.bak 남김)
#   ./query-agent/scripts/rds-dump-restore.sh --force         # 같은 이름 DB가 있으면 지우고 다시 만듦
#
# 환경변수: KUBECONFIG(없으면 ~/.kube/u1-3.yaml → ~/.kube/config 순), OUT_DIR(기본 ~/Desktop), DB_NAME(기본 gpu_erd_rds_오늘)
set -euo pipefail

NS=u1-3
CONTAINER=gpuau-ai-db
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
QA_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"     # AI/query-agent
AI_DIR="$(cd "$QA_DIR/.." && pwd)"         # AI (docker-compose.yml)
D="${DB_NAME:-gpu_erd_rds_$(date +%Y%m%d)}"
OUT_DIR="${OUT_DIR:-$HOME/Desktop}"
[ -d "$OUT_DIR" ] || OUT_DIR="$HOME"
DUMP="$OUT_DIR/$D.dump"

DUMP_ONLY=0; FROM=""; UPDATE_ENV=0; FORCE=0
while [ $# -gt 0 ]; do
  case "$1" in
    --dump-only) DUMP_ONLY=1 ;;
    --from) FROM="$2"; shift ;;
    --update-env) UPDATE_ENV=1 ;;
    --force) FORCE=1 ;;
    -h|--help) sed -n '2,11p' "$0"; exit 0 ;;
    *) echo "모르는 옵션: $1" >&2; exit 2 ;;
  esac
  shift
done

log() { printf '\n== %s\n' "$*"; }
die() { printf '\n[실패] %s\n' "$*" >&2; exit 1; }

# ---------- 1. 덤프 ----------
if [ -z "$FROM" ]; then
  command -v kubectl >/dev/null || die "kubectl이 없습니다 (brew install kubectl)"
  if [ -z "${KUBECONFIG:-}" ]; then
    if [ -f "$HOME/.kube/u1-3.yaml" ]; then export KUBECONFIG="$HOME/.kube/u1-3.yaml"
    else export KUBECONFIG="$HOME/.kube/config"; fi
  fi
  log "kubeconfig: $KUBECONFIG"

  kubectl -n "$NS" get deploy airflow-scheduler >/dev/null 2>&1 || {
    kubectl -n "$NS" get deploy airflow-scheduler || true
    die "클러스터 접근 실패. Unauthorized면 토큰/kubeconfig 경로, 타임아웃이면 네트워크(캠퍼스망)를 확인하세요"
  }

  [ -e "$DUMP" ] && [ "$FORCE" -ne 1 ] && die "$DUMP 가 이미 있습니다. --force 또는 --from $DUMP"
  log "덤프 → $DUMP"
  TMP="$DUMP.part"
  trap 'rm -f "$TMP"' EXIT
  kubectl -n "$NS" exec deploy/airflow-scheduler -c scheduler -- \
    sh -c 'pg_dump "$DATABASE_URL" -n public -Fc --no-owner --no-privileges' > "$TMP"
  [ -s "$TMP" ] || die "덤프가 비어 있습니다"
  mv "$TMP" "$DUMP"; trap - EXIT
  ls -lh "$DUMP"
else
  DUMP="$FROM"
  [ -s "$DUMP" ] || die "덤프 파일이 없거나 비어 있습니다: $DUMP"
fi

[ "$DUMP_ONLY" -eq 1 ] && { log "완료(덤프만): $DUMP"; exit 0; }

# ---------- 2. 로컬 DB 컨테이너 ----------
command -v docker >/dev/null || die "docker가 없습니다"
if [ "$(docker inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null)" != "true" ]; then
  log "$CONTAINER 시작 ($AI_DIR/docker-compose.yml)"
  (cd "$AI_DIR" && docker compose up -d db)
fi
for _ in $(seq 1 30); do
  docker exec "$CONTAINER" pg_isready -U postgres -q && break; sleep 2
done
docker exec "$CONTAINER" pg_isready -U postgres -q || die "$CONTAINER 가 준비되지 않았습니다"

# ---------- 3. 복원 ----------
psql_c() { docker exec "$CONTAINER" psql -U postgres -d postgres -tAc "$1"; }
if [ "$(psql_c "SELECT 1 FROM pg_database WHERE datname='$D'")" = "1" ]; then
  [ "$FORCE" -eq 1 ] || die "로컬에 DB $D 가 이미 있습니다. --force 로 지우고 다시 만들거나 DB_NAME=다른이름"
  log "기존 DB $D 삭제"
  psql_c "DROP DATABASE \"$D\" WITH (FORCE)" >/dev/null
fi
log "createdb $D"
docker exec "$CONTAINER" createdb -U postgres "$D"

log "pg_restore (\"schema public already exists\" 1건은 정상)"
ERR="$(mktemp)"
set +e
docker exec -i "$CONTAINER" pg_restore -U postgres -d "$D" --no-owner --no-privileges < "$DUMP" 2> "$ERR"
RC=$?
set -e
if [ "$RC" -ne 0 ]; then
  REAL=$(grep 'pg_restore: error' "$ERR" | grep -vc 'schema "public" already exists' || true)
  if [ "$REAL" -gt 0 ]; then cat "$ERR" >&2; rm -f "$ERR"; die "복원 오류 $REAL건"; fi
fi
rm -f "$ERR"
docker exec "$CONTAINER" psql -U postgres -d "$D" -qc 'ANALYZE' # 첫 테스트가 느린 것 방지

# ---------- 4. 뷰·템플릿 테이블 ----------
U="postgresql://postgres:postgres@127.0.0.1:5435/$D"
command -v uv >/dev/null || die "uv가 없습니다. 복원은 끝났습니다. 남은 단계: cd $QA_DIR && QUERY_DATABASE_URL=$U uv run python -m app.template_admin views && ... init"
log "agent 뷰·템플릿 테이블"
(cd "$QA_DIR" && QUERY_DATABASE_URL="$U" uv run python -m app.template_admin views \
              && QUERY_DATABASE_URL="$U" uv run python -m app.template_admin init)

# ---------- 5. .env ----------
ENV_FILE="$QA_DIR/.env"
if [ "$UPDATE_ENV" -eq 1 ] && [ -f "$ENV_FILE" ]; then
  cp "$ENV_FILE" "$ENV_FILE.bak"
  if grep -q '^QUERY_DATABASE_URL=' "$ENV_FILE"; then
    sed -i.tmp "s#^QUERY_DATABASE_URL=.*#QUERY_DATABASE_URL=$U#" "$ENV_FILE" && rm -f "$ENV_FILE.tmp"
  else
    echo "QUERY_DATABASE_URL=$U" >> "$ENV_FILE"
  fi
  log ".env 갱신 (이전 값은 .env.bak)"
fi

log "완료"
echo "덤프: $DUMP"
echo "DB:   $U"
[ "$UPDATE_ENV" -eq 1 ] || echo "query-agent/.env 의 QUERY_DATABASE_URL 을 위 DB로 바꾸세요 (또는 --update-env)"
