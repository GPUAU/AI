"""개발용: 질문을 차례로 한 대화에서 실행한다. `python -m app.cli "질문" "후속 질문"`"""

from __future__ import annotations

import argparse
import asyncio
import uuid

from langgraph.checkpoint.memory import InMemorySaver

from .agent import ask
from .config import LLMSettings
from .graph import Background, build_graph
from .llm import OpenAILLM
from . import tracing
from .tools import Catalog, connect


async def main(questions: list[str]) -> None:
    llm = OpenAILLM(LLMSettings.from_env())  # .env를 먼저 읽어 MCP 자식에 임베딩 설정을 넘긴다
    async with connect() as tools:
        background = Background()
        graph = build_graph(InMemorySaver(), llm, tools, await Catalog.load(tools), background)
        thread_id = str(uuid.uuid4())
        for q in questions:
            print(f"\n▶ {q}")
            steps = []
            async for e in ask(graph, thread_id, q):
                if e["type"] == "step":
                    steps.append(e["node"])
                elif e["type"] == "sql":
                    print(f"  SQL: {' '.join(e['sql'].split())}")
                elif e["type"] == "retry":
                    print(f"  재시도: {e['error'][:200]}")
                elif e["type"] == "result":
                    print(f"  결과: {e['row_count']}행{' (잘림)' if e['truncated'] else ''} {e['rows'][:3]}")
                elif e["type"] == "template":
                    print(f"  템플릿 적중: id {e['id']} (유사도 {e['similarity']})")
                elif e["type"] == "answer":
                    print(f"  경로: {e['route']} | {' → '.join(steps)}\n  조건: {e['conditions']}\n\n{e['answer']}")
            await background.drain()
            if background.saved.get(thread_id):
                print(f"  템플릿 저장(pending): {background.saved.pop(thread_id)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("questions", nargs="+")
    try:
        asyncio.run(main(parser.parse_args().questions))
    finally:
        tracing.flush()
