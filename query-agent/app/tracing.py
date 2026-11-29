"""LangSmith 추적. LANGSMITH_API_KEY가 있으면 켠다(LANGSMITH_TRACING=false면 끈다).

민감 입력(원가·마진·키 등)은 그래프 전에 막고 나머지는 공개 가격 질문이라 가리지 않는다(cost-agent와 다른 점).
가리면 질문·SQL을 추적에서 볼 수 없어 디버깅·평가에 쓸 수 없다.
OpenAI 클라이언트는 wrap_openai로 감싸 노드 안 프롬프트·응답·토큰까지 남긴다.
"""

from __future__ import annotations

import os

DEFAULT_PROJECT = "gpuau-query-agent"


def configure() -> bool:
    if not os.getenv("LANGSMITH_API_KEY") or os.getenv("LANGSMITH_TRACING", "").lower() in ("false", "0", "off"):
        for k in ("LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2", "LANGCHAIN_TRACING"):  # 옛 이름도 끈다
            os.environ[k] = "false"
        return False
    os.environ["LANGSMITH_TRACING"] = "true"
    os.environ.setdefault("LANGSMITH_PROJECT", DEFAULT_PROJECT)
    return True


def wrap(client):
    if os.getenv("LANGSMITH_TRACING") != "true":
        return client
    from langsmith.wrappers import wrap_openai
    return wrap_openai(client)


def flush() -> None:
    """프로세스가 끝나기 전에 남은 추적을 보낸다(CLI·평가 실행기)."""
    if os.getenv("LANGSMITH_TRACING") == "true":
        from langchain_core.tracers.langchain import wait_for_all_tracers
        wait_for_all_tracers()
