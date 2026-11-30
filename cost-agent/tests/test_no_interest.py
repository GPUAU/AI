"""금리(금융비용)는 원가에 넣지 않는다 (2026-11-30 결정).

BE로 보내지 않고, 담당자에게 묻지 않고, 판정·리스크·보고서에서 '미반영'으로 걸지 않는다.
"""

from app.agent import verify as V
from app.agent.models import Goal, Step
from app.agent.orchestrator import CostAgent
from app.agent.report_html import build_report_html
from app.mapping.rules import RulesMapper
from app.mapping.templates import TemplateStore
from app.models import ItemType, SimulationInput
from app.service import BillService
from tests.test_agent import real_backend, suggested
from tests.test_verify import done_session

R1 = "bill_r1_kr_metered_krw.xlsx"


def test_request_never_carries_interest(tmp_path, detailed_doc):
    _, s = done_session(tmp_path, detailed_doc(R1))
    a = s.request["assumptions"]
    assert "interestRateType" not in a and "annualInterestRate" not in a
    assert all(i["itemType"] != "FINANCING" for i in s.request["items"])
    assert "FINANCING" not in ItemType.__members__
    assert "interest_rate_type" not in SimulationInput.model_fields


def test_assumption_card_does_not_ask_for_interest(tmp_path, detailed_doc):
    backend, _ = real_backend()
    agent = CostAgent(BillService(RulesMapper(), TemplateStore(tmp_path)), backend)
    s = agent.start(detailed_doc(R1), Goal(model_id="29", gpu_count=504))
    for _ in range(8):
        if s.question is None or s.question.step == Step.ASSUMPTIONS:
            break
        s = agent.answer(s.id, suggested(s.question))
    assert s.question and s.question.step == Step.ASSUMPTIONS
    names = {f.name for f in s.question.fields}
    assert not names & {"interest_rate_type", "annual_interest_rate"}


def test_no_financing_finding_risk_or_sensitivity(tmp_path, detailed_doc):
    _, s = done_session(tmp_path, detailed_doc(R1))
    ap = s.approval
    assert all(f.code != "NO_FINANCING" for f in ap.findings)
    assert all(r.group != "금융비용" for r in ap.breakdown)
    assert all(not x["key"].startswith("interest") for x in ap.sensitivity)
    assert not any("금융비용" in r or "이자" in r for r in V.risks(s))


def test_report_states_policy_instead_of_a_missing_cost(tmp_path, detailed_doc):
    _, s = done_session(tmp_path, detailed_doc(R1))
    html = build_report_html(s, polish=False)
    assert "조달 금리" not in html and "금리 0%" not in html
    assert "포함되지 않아 실제 이익률은 이보다 낮을 수 있습니다" not in html
    assert "금리(금융비용)는 원가에 넣지 않습니다" in html
