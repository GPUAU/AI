"""query-agent MCP 서버 (stdio).

에이전트가 자식 프로세스로 띄운다. 개발 도구는 `python -m app.mcp_server --readonly`로 같은 코드를 새로 띄운다.
--readonly면 쓰기 도구(save_template, 다음 단계)를 노출하지 않는다.
"""

from __future__ import annotations

import argparse
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from mcp.server.mcpserver import Context, MCPServer
from mcp.types import ToolAnnotations
from psycopg_pool import AsyncConnectionPool

from . import db
from .config import Settings
from .schema_doc import view_doc
from .sqlguard import validate_sql as check_sql

READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)


@dataclass
class AppState:
    settings: Settings
    pool: AsyncConnectionPool


def build_server(settings: Settings, readonly: bool = False) -> MCPServer:
    @asynccontextmanager
    async def lifespan(_: MCPServer) -> AsyncIterator[AppState]:
        pool = db.open_pool(settings)
        await pool.open()
        try:
            yield AppState(settings, pool)
        finally:
            await pool.close()

    mcp = MCPServer("gpu-query", instructions="GPU 가격 DB(agent 스키마 공개 뷰 4개) 조회 도구", lifespan=lifespan)

    @mcp.resource("schema://agent/views", name="agent_views", mime_type="text/markdown",
                  description="agent 스키마 설명서 전체: 뷰 목록, 공통 규칙, 컬럼, 예시")
    def views_doc() -> str:
        return settings.schema_doc.read_text(encoding="utf-8")

    @mcp.resource("schema://agent/view/{name}", name="agent_view", mime_type="text/markdown",
                  description="뷰 하나의 설명 + 공통 규칙")
    def one_view_doc(name: str) -> str:
        return view_doc(settings.schema_doc, name)

    @mcp.tool(annotations=READ_ONLY)
    def validate_sql(sql: str) -> dict:
        """SQL을 규칙으로 검사한다. DB에 가지 않는다. 통과하면 정규화한 SQL을 돌려준다."""
        return check_sql(sql).to_dict()

    @mcp.tool(annotations=READ_ONLY)
    async def run_query(sql: str, ctx: Context) -> dict:
        """agent 스키마 공개 뷰에 SELECT를 읽기 전용으로 실행한다. 최대 100행, 넘으면 truncated=true."""
        state: AppState = ctx.request_context.lifespan_context
        return await db.run_query(state.pool, sql, state.settings.max_rows)

    return mcp


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--readonly", action="store_true", help="쓰기 도구를 노출하지 않는다")
    args = parser.parse_args()
    build_server(Settings.from_env(), readonly=args.readonly).run("stdio")


if __name__ == "__main__":
    main()
