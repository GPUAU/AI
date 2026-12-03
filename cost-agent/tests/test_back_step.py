"""이전 단계로 돌아가기: 보고서 루프까지 가지 않고 바로 앞에서 답한 단계로 돌아가 고친다. 넣었던 값은 채워 둔다.
'돌아가서 고치기'로 간 단계에는 왜 왔는지와 할 일(fix_context)이 남는다."""

import pytest

from app.agent.models import Answer, Goal, Step
from app.agent.orchestrator import BACK, AgentError
from app.mapping.rules import RulesMapper
from app.mapping.templates import TemplateStore
from app.service import BillService
from tests.test_agent import Agent, assumptions, real_backend, suggested, to_review  # noqa: F401


def _to(agent, s, step):
    for _ in range(12):
        if s.question is None or s.question.step == step:
            return s
        q = s.question
        s = agent.answer(s.id, Answer(question_id=q.id, values=assumptions(gpu_count=256)) if q.step == Step.ASSUMPTIONS
                         else suggested(q))
    return s


def _start(Agent, tmp_path, detailed_doc):
    backend, _ = real_backend()
    agent = Agent(BillService(RulesMapper(), TemplateStore(tmp_path)), backend)
    return agent, agent.start(detailed_doc("bill_r1_kr_metered_krw.xlsx"), Goal(model_id="29", gpu_count=256))


def test_back_from_terms_reopens_assumptions_with_previous_values(Agent, tmp_path, detailed_doc):
    agent, s = _start(Agent, tmp_path, detailed_doc)
    s = _to(agent, s, Step.TERMS)
    assert agent.back_target(s, Step.TERMS) == Step.ASSUMPTIONS
    s = agent.answer(s.id, Answer(question_id=s.question.id, choice=BACK))
    assert s.question.step == Step.ASSUMPTIONS
    f = {x.name: x.value for x in s.question.fields}
    assert f["gpu_count"] == 256  # 넣었던 값을 채워 둔다
    s = agent.answer(s.id, Answer(question_id=s.question.id, values=assumptions(gpu_count=300)))
    s = _to(agent, s, Step.TERMS)
    assert s.question.step == Step.TERMS and s.assumptions["gpu_count"] == 300


def test_back_from_review_keeps_entered_discounts(Agent, tmp_path, detailed_doc):
    agent, s = _start(Agent, tmp_path, detailed_doc)
    s = _to(agent, s, Step.TERMS)
    s = agent.answer(s.id, Answer(question_id=s.question.id, values={f.name: 20 for f in s.question.fields}))
    s = _to(agent, s, Step.REVIEW)
    assert s.question.step == Step.REVIEW
    s = agent.answer(s.id, Answer(question_id=s.question.id, choice=BACK))
    assert s.question.step == Step.TERMS and all(f.value == 20 for f in s.question.fields)


def test_no_back_from_first_question(Agent, tmp_path, detailed_doc):
    agent, s = _start(Agent, tmp_path, detailed_doc)
    s = _to(agent, s, Step.ASSUMPTIONS)
    first = s.question
    assert agent.back_target(s, first.step) in (None, Step.MISSING)
    if agent.back_target(s, first.step) is None:
        with pytest.raises(AgentError):
            agent.answer(s.id, Answer(question_id=first.id, choice=BACK))
        assert agent.get(s.id).question.id == first.id  # 질문은 그대로


def test_fix_from_review_says_why_and_what(Agent, tmp_path, detailed_doc):
    agent, s, _ = to_review(Agent, tmp_path, detailed_doc("bill_r1_kr_metered_krw.xlsx"), gpus=256)
    meta = next(f.meta for f in s.question.fields if f.name == "finding:THIN_BREAKEVEN")
    assert "할인율을 낮추" in meta["todo"]
    vals = {"finding:THIN_BREAKEVEN": "fix"}
    s = agent.answer(s.id, Answer(question_id=s.question.id, values=vals))
    assert s.question.step == Step.TERMS
    ctx = s.fix_context[0]
    assert ctx["code"] == "THIN_BREAKEVEN" and ctx["step"] == "TERMS" and ctx["step_title"] == "기간별 가격" and "할인율" in ctx["todo"]
    s = agent.answer(s.id, Answer(question_id=s.question.id, values={f.name: 0 for f in s.question.fields}))
    s = _to(agent, s, Step.REVIEW)
    assert s.fix_context == []  # 다시 검토하면 지운다
