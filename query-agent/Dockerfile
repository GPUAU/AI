# query-agent 이미지. 빌드 컨텍스트는 query-agent/, 스키마 설명서는 collector에서 이름 붙인 컨텍스트로 가져온다.
#
#   docker buildx build --build-context schema=collector/src/gpu_collector/sql -t query-agent:dev query-agent
#
# - MCP 서버는 같은 이미지 안에서 stdio 자식 프로세스로 뜬다(python -m app.mcp_server, 작업 폴더 /app).
# - uvicorn 워커는 1개. 대화가 프로세스 메모리(MemorySaver)에 있어 워커가 여럿이면 대화가 갈린다.
# - 비밀값은 넣지 않는다. 실행할 때 Secret으로 받는다.
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 SCHEMA_DOC=/app/schema/agent_views.md
WORKDIR /app

# 1) 의존성만 먼저(pyproject.toml이 안 바뀌면 캐시)
COPY pyproject.toml ./
RUN python -c "import tomllib; print('\n'.join(tomllib.load(open('pyproject.toml','rb'))['project']['dependencies']))" \
        > /tmp/requirements.txt \
    && pip install --no-cache-dir -r /tmp/requirements.txt && rm /tmp/requirements.txt

# 2) 소스와 스키마 설명서. 패키지는 설치하지 않고 /app에서 바로 import한다(자식 프로세스도 같은 코드)
#    sql/·agent_views.sql은 관리 명령(kubectl exec ... python -m app.template_admin init|views)에 쓴다
COPY app ./app
COPY sql ./sql
COPY --from=schema agent_views.md agent_views.sql ./schema/
RUN useradd -u 10001 -m agent
USER 10001
EXPOSE 8000
# 종료 신호를 받으면 진행 중인 답변을 60초까지 기다린다(평가 최대 48초, Pod terminationGracePeriodSeconds 75보다 짧게)
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", \
     "--timeout-graceful-shutdown", "60"]
