"""그래프가 MCP 서버를 부르는 통로. 운영은 stdio 자식 프로세스, 테스트는 같은 프로세스 안 서버."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from mcp import Client
from mcp.client.stdio import StdioServerParameters

from .config import MCP_KEYS, ROOT
from .schema_doc import sections

# 자식 프로세스에 넘기는 환경변수(허용 목록). 임베딩용 OpenAI 키는 넘기고 LLM 모델·추적 키는 안 넘긴다
CHILD_ENV = MCP_KEYS | {"PATH", "HOME", "LANG", "LC_ALL", "TZ", "VIRTUAL_ENV", "PYTHONPATH"}


class MCPTools:
    def __init__(self, client: Client, names: set[str]):
        self.client, self.names = client, names

    async def call(self, name: str, args: dict) -> dict:
        result = await self.client.call_tool(name, args)
        if result.structured_content is not None:
            return result.structured_content
        text = result.content[0].text if result.content else "{}"
        if result.is_error:
            return {"ok": False, "error": {"type": "tool_error", "message": text}}
        return json.loads(text)

    async def read(self, uri: str) -> str:
        return (await self.client.read_resource(uri)).contents[0].text


@asynccontextmanager
async def connect(target=None) -> AsyncIterator[MCPTools]:
    """target이 없으면 `python -m app.mcp_server`를 자식 프로세스로 띄운다. 테스트는 MCPServer를 넘긴다."""
    if target is None:
        env = {k: v for k, v in os.environ.items() if k in CHILD_ENV}
        target = StdioServerParameters(command=sys.executable, args=["-m", "app.mcp_server"], cwd=str(ROOT), env=env)
    async with Client(target) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        yield MCPTools(client, names)


class Catalog:
    """스키마 설명서. 기동 때 Resource로 한 번 읽어 둔다(천천히 바뀌는 데이터)."""

    def __init__(self, text: str):
        self.sections = sections(text)

    @classmethod
    async def load(cls, tools: MCPTools) -> "Catalog":
        return cls(await tools.read("schema://agent/views"))

    def get(self, title: str) -> str:
        return self.sections.get(title, "")

    def views(self, names) -> str:
        return "\n".join(self.get(f"agent.{n}") for n in sorted(names))
