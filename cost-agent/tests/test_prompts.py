"""프롬프트 회귀 검사 — 프롬프트 안의 예시가 응답 스키마·코드 검사와 어긋나지 않는지, 구조와 안전 규칙이 빠지지 않았는지.

LLM을 부르지 않는다. 실제 모델로 비교하려면 scripts/eval_agent.py, scripts/score_detailed_samples.py --llm.
"""

from __future__ import annotations

import re

import pytest

from app.agent import graph, polish
from app.costsheet import SPEC
from app.mapping import fields_llm, llm
from app.models import LineRole, RowMapping

PROMPTS = {
    "bill": llm.SYSTEM_PROMPT,
    "fields": fields_llm.SYSTEM_PROMPT,
    "controller": graph.SYSTEM_PROMPT,
    "polish": polish._GUIDE,
}
BANNED = ["솔빛컴퓨팅", "SIM-261126-02", "울산", "SK텔레콤"]  # 예시에 실제·시나리오 식별자를 넣지 않는다


@pytest.mark.parametrize("name", PROMPTS)
def test_prompt_has_role_and_rules_sections(name):
    p = PROMPTS[name]
    for tag in ("role", "rules"):
        assert f"<{tag}>" in p and f"</{tag}>" in p, f"{name}: <{tag}> 없음"
    assert "데이터" in p or "내용일 뿐" in p, f"{name}: 입력 속 지시문을 따르지 않는다는 규칙 없음"
    assert not any(b in p for b in BANNED)
    assert not re.search(r"\{[A-Za-z_][\w()]*\}", p), f"{name}: 채우지 않은 자리표가 남음"


def test_bill_prompt_examples_match_schema_and_checks():
    roles = set(llm.RESPONSE_SCHEMA["properties"]["rows"]["items"]["properties"]["role"]["enum"])
    items = set(llm.RESPONSE_SCHEMA["properties"]["rows"]["items"]["properties"]["item_type"]["enum"])
    seen = set()
    for inp, out in llm.EXAMPLE_ROWS:
        m = RowMapping.model_validate(out)
        assert m.ref == inp["id"]
        assert set(out) == set(llm.RESPONSE_SCHEMA["properties"]["rows"]["items"]["required"])
        assert out["role"] in roles and out["item_type"] in items
        assert (m.role == LineRole.COST) == (m.item_type is not None)
        if m.amount_col is not None:  # 코드는 숫자 없는 칸을 금액 칸으로 고르면 무효 처리한다
            assert m.amount_col in inp["number_cols"]
        assert not re.search(r"\d{3,}", m.reason), "예시 이유에 금액을 쓰지 않는다"
        seen.add(m.role)
    assert {LineRole.COST, LineRole.SUBTOTAL, LineRole.TAX, LineRole.IGNORE} <= seen
    assert any(o["confidence"] < llm.LOW_CONFIDENCE for _, o in llm.EXAMPLE_ROWS), "애매한 줄 예시가 있어야 한다"


def test_fields_prompt_example_survives_code_filter():
    q, a = fields_llm.EXAMPLE_FIELDS
    lines = {r["id"]: r for r in q["줄"]}
    asked = {f["key"] for f in q["찾을 칸"]}
    for f in a["fields"]:
        assert f["key"] in asked and f["key"] in SPEC
        r = lines[f["ref"]]
        assert 0 <= f["col"] < len(r["cells"]) and f["col"] in r["number_cols"]
        assert "부가세" not in r["cells"][0]


def test_polish_example_passes_guard():
    src, out = polish.EXAMPLE
    assert polish.guard(src["text"], out["text"])


def test_controller_prompt_names_real_tools_and_limits():
    p = graph.SYSTEM_PROMPT
    for tool in re.findall(r"\b(analyze_bill|remap_bill|ask_user|simulate_cost|compare_market|review_price|finish)\b", p):
        assert tool in graph.TOOL_NAMES
    for kind in re.findall(r"ask_user\((\w+)\)", p):
        assert kind in graph.ASK_STEP
    assert f"최대 {graph.MAX_REMAP}회" in p
    assert "<procedure>" in p and "좋은 예" in p and "나쁜 예" in p
