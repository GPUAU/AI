"""읽기 전용 조회. run_query 전용 풀이다(템플릿 저장용 풀과 나눈다)."""

from __future__ import annotations

import time
from datetime import date, datetime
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


def _error(kind: str, message: str) -> dict:
    return {"ok": False, "error": {"type": kind, "message": message}}
