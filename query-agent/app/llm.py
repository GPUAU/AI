"""OpenAI 호출. 노드는 task 이름만 넘기고 모델은 설정이 정한다."""

from __future__ import annotations

import json
from typing import Protocol

from . import tracing
from .config import LLMSettings

LIGHT_TASKS = frozenset({"router", "schema"})  # 짧은 판단은 ROUTER_MODEL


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
        return self.settings.router_model if task in LIGHT_TASKS else self.settings.model

    async def json(self, task: str, system: str, user: str, schema: dict) -> dict:
        resp = await self.client.chat.completions.create(
            model=self.model(task),
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            response_format={"type": "json_schema", "json_schema": {"name": task, "schema": schema, "strict": True}},
        )
        return json.loads(resp.choices[0].message.content or "{}")

    async def text(self, task: str, system: str, user: str) -> str:
        resp = await self.client.chat.completions.create(
            model=self.model(task),
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
        )
        return (resp.choices[0].message.content or "").strip()
