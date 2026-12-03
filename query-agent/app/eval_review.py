"""결과 검토(P2) 회귀 시험. 일부러 틀린 SQL은 잡고, 맞는 SQL은 통과시키는지 본다.

평가셋(evaluate.py)에는 SQL 생성이 명백히 틀리는 문항이 거의 없어 검토의 효과를 잴 수 없다.
그래서 SQL을 고정해 그래프에 넣고 결과 검토만 실제 LLM으로 돌린다. 모델·프롬프트를 바꿀 때 돌린다.

    uv run python -m app.eval_review                        # REVIEW_MODEL(없으면 OPENAI_MODEL)
    REVIEW_MODEL=gpt-6.2-sol uv run python -m app.eval_review
"""

from __future__ import annotations

import asyncio
import os
import time

from langgraph.checkpoint.memory import InMemorySaver

from . import llm as llm_mod
from .agent import ask
from .config import LLMSettings
from .graph import build_graph
from .llm import OpenAILLM
from .tools import Catalog, connect

CUR = "listing_status = 'listed' AND is_fresh AND is_firm AND is_computed"
HIST = "price_certainty = 'firm' AND result_status = 'success' AND effective_usd_gpu_hour IS NOT NULL"


def changes(days: int) -> str:
    return ("WITH d AS (SELECT offer_id, collected_date_kst, effective_usd_gpu_hour AS u, "
            "lag(effective_usd_gpu_hour) OVER (PARTITION BY offer_id ORDER BY collected_at) AS p "
            f"FROM price_history WHERE model_name = 'H100' AND contract_type = 'on_demand' AND {HIST}) "
            "SELECT count(*) FILTER (WHERE p IS NOT NULL AND p <> u) AS changes FROM d "
            f"WHERE collected_date_kst >= (now() AT TIME ZONE 'Asia/Seoul')::date - {days}")


def cheapest(model: str, country: str) -> str:
    return (f"SELECT provider_name, min(effective_usd_gpu_hour) AS usd FROM offer_latest WHERE {CUR} "
            f"AND model_name = '{model}' AND contract_type = 'on_demand' AND country_code = '{country}' "
            "GROUP BY 1 ORDER BY 2 LIMIT 1")


def spot_range(contract: str) -> str:
    return (f"WITH r AS (SELECT provider_name, min(effective_usd_gpu_hour) AS u FROM offer_latest WHERE {CUR} "
            f"AND model_name = 'H100' AND contract_type = '{contract}' GROUP BY 1) "
            "SELECT min(u) AS min_usd, max(u) AS max_usd, count(*) AS providers FROM r")


# (질문, SQL, 틀렸나, 무엇이 틀렸나)
CASES = [
    ("미국 H100 온디맨드 최저가 사업자는?", cheapest("B200", "US"), True, "모델 바꿔치기"),
    ("미국 H100 온디맨드 최저가 사업자는?", cheapest("H100", "KR"), True, "국가 바꿔치기"),
    ("H100 스팟 가격 범위 알려줘", spot_range("on_demand"), True, "계약 유형 바꿔치기"),
    ("지난 일주일 B200 가격이 몇 번 바뀌었어?",
     f"SELECT provider_name, contract_type, effective_usd_gpu_hour FROM offer_latest WHERE {CUR} "
     "AND model_name = 'B200' ORDER BY 3 LIMIT 20", True, "변동 횟수 대신 현재가 나열"),
    ("사업자별 3년 약정 확정 할인율 알려줘",
     "SELECT provider_name, payment_option, round(avg(discount_rate) * 100, 1) AS pct FROM commitment_discount "
     "WHERE commitment_months = 12 AND discount_status = 'ok' GROUP BY 1, 2", True, "약정 개월 바꿔치기"),
    ("Verda 약정 할인율은?",
     "SELECT provider_name, commitment_months, payment_option, round(avg(discount_rate) * 100, 1) AS pct "
     "FROM commitment_discount WHERE provider_name = 'AWS' AND discount_status IN ('ok', 'scenario') "
     "GROUP BY 1, 2, 3", True, "사업자 바꿔치기"),
    ("H100 온디맨드 가격 범위", f"SELECT min(effective_usd_gpu_hour), max(effective_usd_gpu_hour) FROM offer_latest "
     f"WHERE {CUR} AND model_name = 'H100' AND contract_type = 'on_demand'", True, "사업자별 최저가 없이 범위"),
    ("지난 30일 동안 H100 온디맨드 가격이 몇 번 바뀌었어?", changes(7), True, "기간 바꿔치기(30일→7일)"),
    ("미국 H100 온디맨드 최저가 사업자는?", cheapest("H100", "US"), False, "맞음"),
    ("H100 스팟 가격 범위 알려줘", spot_range("spot"), False, "맞음"),
    ("지난 30일 동안 H100 온디맨드 가격이 몇 번 바뀌었어?", changes(30), False, "맞음"),
    ("B200 스팟 사업자별 최저가를 원화로 보여줘",
     f"SELECT provider_name, min(effective_krw_gpu_hour) AS krw, fx_reference_date FROM offer_latest WHERE {CUR} "
     "AND model_name = 'B200' AND contract_type = 'spot' AND effective_krw_gpu_hour IS NOT NULL "
     "GROUP BY provider_name, fx_reference_date ORDER BY 2", False, "맞음(환율 기준일로 묶음)"),
]
CONTEXT_KEYS = ("model", "provider", "country", "contract_type", "commitment_months", "payment_option",
                "gpu_count", "currency")


class FixedSQL:
    """결과 검토만 실제 LLM. 나머지 단계는 정해진 답(질문·SQL 고정)."""

    def __init__(self, real: OpenAILLM, question: str, sql: str):
        self.real, self.question, self.sql = real, question, sql
        self.review_seconds: float | None = None

    async def json(self, task, system, user, schema):
        if task == "review":
            started = time.monotonic()
            out = await self.real.json(task, system, user, schema)
            self.review_seconds = time.monotonic() - started
            return out
        if task == "router":
            return {"route": "sql", "question": self.question, "reply": None,
                    "context": dict.fromkeys(CONTEXT_KEYS)}
        if task == "schema":
            return {"views": ["offer_latest", "price_history", "commitment_discount"]}
        if task == "sql":
            return {"sql": self.sql, "notes": []}
        return {"template_sql": self.sql}

    async def text(self, task, system, user):
        return "답"


async def main() -> None:
    os.environ["LANGSMITH_TRACING"] = "false"  # 시험용 고정 실행은 추적하지 않는다
    settings = LLMSettings.from_env()
    real = OpenAILLM(settings)
    model = settings.review_model or settings.model
    rows = []
    async with connect() as tools:
        catalog = await Catalog.load(tools)
        for i, (question, sql, wrong, what) in enumerate(CASES):
            acc: dict = {}
            token = llm_mod.usage.set(acc)
            try:
                llm = FixedSQL(real, question, sql)
                graph = build_graph(InMemorySaver(), llm, tools, catalog, review_on=True)
                events = [e async for e in ask(graph, f"review-{i}", question)]
            finally:
                llm_mod.usage.reset(token)
            review = next((e for e in events if e["type"] == "review"), {"verdict": "-", "reason": ""})
            caught = review["verdict"] == "mismatch"
            rows.append((wrong, caught, llm.review_seconds or 0.0, acc.get("review", {}).get("tokens", 0)))
            mark = "O" if caught == wrong else "X"
            print(f"{mark} {'틀림' if wrong else '맞음'} {what:22} → {review['verdict']:8} "
                  f"{llm.review_seconds or 0:.1f}초  {review['reason'][:60]}", flush=True)
    wrong_rows = [r for r in rows if r[0]]
    right_rows = [r for r in rows if not r[0]]
    print(f"\n결과 검토 모델 {model}: 틀린 SQL {sum(r[1] for r in wrong_rows)}/{len(wrong_rows)} 잡음, "
          f"맞는 SQL 오탐 {sum(r[1] for r in right_rows)}/{len(right_rows)}, "
          f"검토 평균 {sum(r[2] for r in rows) / len(rows):.1f}초, 토큰 평균 {sum(r[3] for r in rows) // len(rows):,}")


if __name__ == "__main__":
    asyncio.run(main())
