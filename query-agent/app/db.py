"""읽기 전용 조회. run_query 전용 풀이다(템플릿 저장용 풀과 나눈다)."""

from __future__ import annotations

import time
from datetime import date, datetime, timezone
from decimal import Decimal

from psycopg import AsyncConnection, errors
from psycopg_pool import AsyncConnectionPool, PoolTimeout

from .config import Settings
from .sqlguard import validate_sql

# 같은 SQLSTATE 계열을 그래프가 다르게 처리한다(설계 문서 Q4 오류 분류)
SCHEMA_ERRORS = (errors.UndefinedTable, errors.UndefinedColumn, errors.UndefinedFunction)


def open_pool(settings: Settings) -> AsyncConnectionPool:
    options = (f"-c default_transaction_read_only=on -c search_path=agent "
               f"-c statement_timeout={settings.timeout_ms} -c work_mem=16MB")

    async def configure(conn: AsyncConnection) -> None:
        await conn.set_read_only(True)

    return AsyncConnectionPool(settings.database_url, min_size=1, max_size=4, open=False,
                               kwargs={"options": options, "application_name": "query-agent"},
                               configure=configure)


def open_template_pool(settings: Settings, readonly: bool) -> AsyncConnectionPool:
    """템플릿 저장소 풀. run_query 풀과 나눈다. --readonly(개발 도구)면 이것도 읽기 전용."""
    options = f"-c search_path=query_agent,public -c statement_timeout={settings.timeout_ms}"
    if readonly:
        options += " -c default_transaction_read_only=on"
    return AsyncConnectionPool(settings.database_url, min_size=1, max_size=2, open=False,
                               kwargs={"options": options, "application_name": "query-agent-templates",
                                       "autocommit": True})


def to_json(value):
    if isinstance(value, (list, tuple)):  # array_agg 결과
        return [to_json(v) for v in value]
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


async def run_query(pool: AsyncConnectionPool, sql: str, max_rows: int = 100) -> dict:
    verdict = validate_sql(sql)  # 마지막 방어선: 개발 도구가 직접 불러도 검증한다
    if not verdict.ok:
        return {"ok": False, "error": {"type": "invalid_sql", "reason": verdict.reason, "message": verdict.message}}

    wrapped = f"SELECT * FROM ({verdict.sql}) AS _q LIMIT {max_rows + 1}"
    started = time.monotonic()
    try:
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(wrapped)
            columns = [c.name for c in cur.description]
            rows = await cur.fetchmany(max_rows + 1)
    except errors.QueryCanceled:
        return _error("timeout", "조회 시간이 초과됐습니다. 조건을 좁혀 주세요")
    except (errors.OperationalError, PoolTimeout):  # 연결 실패: SQL을 다시 만들어도 같다
        return _error("unavailable", "가격 데이터베이스에 연결하지 못했습니다")
    except SCHEMA_ERRORS as e:
        return _error("schema", e.diag.message_primary or str(e))
    except errors.Error as e:
        return _error("sql_error", e.diag.message_primary or str(e))

    return {
        "ok": True,
        "columns": columns,
        "rows": [[to_json(v) for v in row] for row in rows[:max_rows]],
        "row_count": min(len(rows), max_rows),
        "truncated": len(rows) > max_rows,
        "elapsed_ms": round((time.monotonic() - started) * 1000),
        "sql": verdict.sql,
    }


SOURCES_SQL = """
SELECT provider_name, source_type, source_url, min(collected_at), max(collected_at), count(*),
       min(min(collected_at)) OVER (), max(max(collected_at)) OVER (), count(*) OVER ()
FROM agent.offer_latest
WHERE listing_status = 'listed' AND is_fresh
  AND (%(providers)s::text[] IS NULL OR provider_name = ANY(%(providers)s))
  AND (%(models)s::text[] IS NULL OR model_name = ANY(%(models)s))
  AND (%(countries)s::text[] IS NULL OR country_code = ANY(%(countries)s))
  AND (%(contracts)s::text[] IS NULL OR contract_type = ANY(%(contracts)s))
GROUP BY provider_name, source_type, source_url
ORDER BY provider_name, source_url
LIMIT %(limit)s
"""
SOURCE_FILTERS = ("providers", "models", "countries", "contracts")


async def lookup_sources(pool: AsyncConnectionPool, filters: dict, limit: int = 20) -> dict:
    """답변 근거의 출처·수집 시각(UTC). LLM SQL이 아니라 고정 SQL에 값만 넣는다(현재 가격표의 listed·fresh 오퍼).
    조건이 하나도 없으면 범위가 너무 넓어 조회하지 않는다."""
    params = {k: ([str(v) for v in filters[k]][:50] or None) if filters.get(k) else None for k in SOURCE_FILTERS}
    if not any(params.values()):
        return {"ok": True, "sources": [], "collected_at": None, "truncated": False}
    try:
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(SOURCES_SQL, params | {"limit": limit + 1})
            rows = await cur.fetchall()
    except (errors.Error, PoolTimeout) as e:
        return _error("unavailable", str(e)[:200])
    sources = [{"provider": p, "source_type": t, "url": u, "collected_from": utc(lo), "collected_to": utc(hi),
                "offers": n} for p, t, u, lo, hi, n, *_ in rows[:limit]]
    first = rows[0] if rows else None  # 전체 범위·그룹 수는 상한과 무관하게 SQL 창 함수로
    return {"ok": True, "sources": sources,
            "collected_at": {"min": utc(first[6]), "max": utc(first[7])} if first and first[6] else None,
            "truncated": bool(first) and first[8] > limit}


def utc(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).isoformat() if value else None


def _error(kind: str, message: str) -> dict:
    return {"ok": False, "error": {"type": kind, "message": message}}
