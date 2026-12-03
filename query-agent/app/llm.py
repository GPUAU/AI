"""OpenAI 호출. 노드는 task 이름만 넘기고 모델은 설정이 정한다."""

from __future__ import annotations

import json
from contextvars import ContextVar
from typing import Protocol

from . import tracing
from .config import LLMSettings

LIGHT_TASKS = frozenset({"router", "schema"})  # 짧은 판단은 ROUTER_MODEL

# 호출한 쪽이 설정하면 토큰 사용량을 task별로 모은다(평가 실행기가 문항별로 씀)
usage: ContextVar[dict | None] = ContextVar("llm_usage", default=None)


def record_tokens(task: str, tokens: int) -> None:
    """LLM 밖(예: MCP 서버의 임베딩)에서 쓴 토큰도 같은 표에 모은다."""
    acc = usage.get()
    if acc is not None:
        acc.setdefault(task, {"calls": 0, "tokens": 0})
        acc[task]["calls"] += 1
        acc[task]["tokens"] += tokens


def record(task: str, resp) -> None:
    acc = usage.get()
    if acc is not None and getattr(resp, "usage", None):
        acc.setdefault(task, {"calls": 0, "tokens": 0})
        acc[task]["calls"] += 1
        acc[task]["tokens"] += resp.usage.total_tokens


class LLM(Protocol):
    async def json(self, task: str, system: str, user: str, schema: dict) -> dict: ...

    async def text(self, task: str, system: str, user: str) -> str: ...


class OpenAILLM:
    def __init__(self, settings: LLMSettings):
        from openai import AsyncOpenAI

        # 일시적 오류 재시도는 SDK 한 곳에서만 한다(그래프는 LLM 오류를 재시도하지 않는다)
        self.client = tracing.wrap(AsyncOpenAI(api_key=settings.api_key, timeout=settings.timeout, max_retries=2))
        self.settings = settings

    def model(self, task: str) -> str:
        if task == "review":
            return self.settings.review_model or self.settings.model
        return self.settings.router_model if task in LIGHT_TASKS else self.settings.model

    async def json(self, task: str, system: str, user: str, schema: dict) -> dict:
        resp = await self.client.chat.completions.create(
            model=self.model(task),
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            response_format={"type": "json_schema", "json_schema": {"name": task, "schema": schema, "strict": True}},
        )
        record(task, resp)
        return json.loads(resp.choices[0].message.content or "{}")

    async def text(self, task: str, system: str, user: str) -> str:
        resp = await self.client.chat.completions.create(
            model=self.model(task),
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
        )
        record(task, resp)
        return (resp.choices[0].message.content or "").strip()

    async def stream(self, task: str, system: str, user: str):
        """답변을 조각으로 흘려보낸다(SSE token). 마지막 조각의 usage로 토큰을 집계한다."""
        resp = await self.client.chat.completions.create(
            model=self.model(task), stream=True, stream_options={"include_usage": True},
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
        )
        async for chunk in resp:
            if chunk.usage:
                record(task, chunk)
            if chunk.choices and chunk.choices[0].delta.content:
                yield chunk.choices[0].delta.content
