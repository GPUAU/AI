"""query-agent MCP 서버 (stdio).

에이전트가 자식 프로세스로 띄운다. 개발 도구는 `python -m app.mcp_server --readonly`로 같은 코드를 새로 띄운다.
--readonly면 쓰기 도구(save_template)를 노출하지 않는다.
"""

from __future__ import annotations

import argparse
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass

from mcp.server.mcpserver import Context, MCPServer
from mcp.types import ToolAnnotations
from psycopg_pool import AsyncConnectionPool

from . import db
from .config import Settings
from .schema_doc import view_doc
from .sqlguard import PLACEHOLDER, VIEWS, views_in
from .sqlguard import validate_sql as check_sql
from .templates import Embedder, TemplateStore

READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)


@dataclass
class AppState:
    settings: Settings
    pool: AsyncConnectionPool
    templates: TemplateStore


def build_server(settings: Settings, readonly: bool = False, embedder: Embedder | None = None) -> MCPServer:
    """embedder를 넘기지 않으면 설정(EMBEDDING_MODEL·OPENAI_API_KEY)으로 만든다.
    없으면 템플릿 도구를 노출하지 않는다(그래프가 검색·뼈대 생성 LLM을 부르지 않게)."""
    if embedder is None and settings.embedding_model and settings.openai_api_key:
        embedder = Embedder(settings.openai_api_key, settings.embedding_model)

    @asynccontextmanager
    async def lifespan(_: MCPServer) -> AsyncIterator[AppState]:
        async with AsyncExitStack() as stack:  # 하나가 열리다 실패해도 연 것은 닫는다
            pool = await stack.enter_async_context(db.open_pool(settings))
            tpool = await stack.enter_async_context(db.open_template_pool(settings, readonly))
            yield AppState(settings, pool, TemplateStore(tpool, embedder, settings.min_similarity))

    mcp = MCPServer("gpu-query", instructions="GPU 가격 DB(agent 스키마 공개 뷰 5개) 조회 도구", lifespan=lifespan)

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

    @mcp.tool(annotations=READ_ONLY)
    async def lookup_sources(ctx: Context, providers: list[str] | None = None, models: list[str] | None = None,
                             countries: list[str] | None = None, contracts: list[str] | None = None) -> dict:
        """답변 근거의 출처 링크와 수집 시각 범위. 현재 가격표(listed)에서 사업자·모델·국가(ISO)·계약 유형으로 거른다.
        고정 SQL이라 검증이 필요 없다. 조건이 하나도 없으면 빈 목록."""
        state: AppState = ctx.request_context.lifespan_context
        return await db.lookup_sources(state.pool, {"providers": providers, "models": models,
                                                    "countries": countries, "contracts": contracts})

    if embedder is None:
        return mcp

    @mcp.tool(annotations=READ_ONLY)
    async def search_templates(question: str, ctx: Context, context: dict | None = None) -> dict:
        """SQL을 만들기 전에 검증된(approved) 쿼리 템플릿을 찾는다. question은 혼자 읽어도 뜻이 통하는 질문,
        context는 계약 유형(contract_type)·통화(currency) 같은 조건. 값을 빈칸으로 바꿔 임베딩한 뒤 유사도와
        조건이 맞는 템플릿 하나를 돌려준다. 없거나 실패하면 template=null(템플릿 없이 진행하면 된다)."""
        state: AppState = ctx.request_context.lifespan_context
        try:
            return await state.templates.search(question, context)
        except Exception as e:  # noqa: BLE001 - 템플릿은 없어도 답할 수 있다(설계 Q4: 4A)
            return {"template": None, "reason": f"검색 실패: {type(e).__name__}"}

    if not readonly:
        @mcp.tool()
        async def save_template(question: str, sql_template: str, example_sql: str, ctx: Context,
                                context: dict | None = None) -> dict:
            """답변에 성공한 질문의 템플릿을 pending으로 저장한다(사람이 승인해야 검색에 나온다).
            example_sql은 실제로 실행된 SQL로, 검증을 다시 통과해야 저장한다. 같은 구조가 있으면 저장하지 않는다."""
            state: AppState = ctx.request_context.lifespan_context
            # 실행된 SQL과 템플릿(자리표시자를 NULL로) 둘 다 검증을 통과해야 저장한다
            ok = check_sql(example_sql).ok and check_sql(PLACEHOLDER.sub("NULL", sql_template)).ok
            views = sorted(views_in(sql_template))
            if not ok or not views or not set(views) <= VIEWS:
                return {"saved": False, "reason": "검증 실패 또는 뷰를 알 수 없음"}
            try:
                return await state.templates.save(question, context, sql_template, views, example_sql)
            except Exception as e:  # noqa: BLE001 - 저장은 best-effort. 답변은 그대로 보낸다
                return {"saved": False, "reason": f"저장 실패: {type(e).__name__}"}

    return mcp


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--readonly", action="store_true", help="쓰기 도구를 노출하지 않는다")
    args = parser.parse_args()
    build_server(Settings.from_env(), readonly=args.readonly).run("stdio")


if __name__ == "__main__":
    main()
