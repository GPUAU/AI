"""보고서 1쪽(검토보고서 표지): 작성부서·작성자·제안사·추진 일정은 승인 전 확인 카드에서 받고, 비우면 기입 칸으로 남긴다."""

import json
from pathlib import Path

import pytest

from app.agent.models import Answer, Goal, Step
from app.agent.orchestrator import AgentError, CostAgent
from app.agent.report_html import build_report_html
from app.mapping.rules import RulesMapper
from app.mapping.templates import TemplateStore
from app.parsing import extract
from app.service import BillService
from tests.test_agent import real_backend, suggested

DIR = Path(__file__).resolve().parent.parent / "samples-baseline"
KEY = json.loads((DIR / "answer_key.json").read_text(encoding="utf-8"))
META = {"report_doc_no": "제 2026-123 호", "report_dept": "사업기획팀", "report_author": "매니저 김가람",
        "proposer_org": "누리클라우드(가상)", "proposer_contact": "이하늘 / 02-000-0000",
        "schedule_start": "2027-01-01", "schedule_end": "2027-12-31"}


def to_review(tmp_path):
    """발견 사항이 없는 정상 시나리오(단일 청구서)로 승인 전 확인 카드까지 간다."""
    agent = CostAgent(BillService(RulesMapper(), TemplateStore(tmp_path)), real_backend()[0])
    p = DIR / "단일청구서" / KEY["bill"]["file"]
    c, a = KEY["cells"], KEY["assumptions"]
    s = agent.start(extract(p.name, p.read_bytes()), Goal(model_id="4", gpu_count=c["gpu_count"]))
    vals = {"model_id": "4", "gpu_count": c["gpu_count"], "acquisition_amount": c["acquisition"], "acquisition_currency": "KRW",
            "depreciation_years": c["depreciation_years"], "utilization": c["utilization"] * 100,
            "pricing_method": "REVENUE_MARGIN", "target_rate": c["target_rate"] * 100, "fx_krw_per_usd": c["fx_krw_per_usd"],
            "inhouse_annual": c["operations"]}
    for _ in range(14):
        q = s.question
        if q is None or q.step == Step.REVIEW:
            break
        if q.step == Step.ASSUMPTIONS:
            ans = Answer(question_id=q.id, values=vals)
        elif q.step == Step.TERMS:
            ans = Answer(question_id=q.id, values={"discount_3": a["discount_3"] * 100, "discount_5": a["discount_5"] * 100})
        else:
            ans = suggested(q)
        s = agent.answer(s.id, ans)
    return agent, s


def test_review_card_asks_report_info_even_without_findings(tmp_path):
    _, s = to_review(tmp_path)
    assert s.question is not None and s.question.step == Step.REVIEW and s.approval.findings == []
    f = {x.name: x for x in s.question.fields}
    assert set(META) <= set(f) and all(not f[k].required and f[k].type == "text" for k in META)


def test_entered_info_fills_the_cover(tmp_path):
    agent, s = to_review(tmp_path)
    s = agent.answer(s.id, Answer(question_id=s.question.id, values=META))
    assert s.step == Step.DONE and s.report_meta["report_author"] == "매니저 김가람"
    h = build_report_html(s, polish=False)
    for v in ("제 2026-123 호", "사업기획팀", "매니저 김가람", "누리클라우드(가상)", "이하늘 / 02-000-0000",
              "2027. 01. 01 ~ 2027. 12. 31 (총 12개월)"):
        assert v in h, v
    for section in ("1. 검토 개요", "2. 제안 주요 내용", "검토 의견: 승인", "2쪽 참조"):
        assert section in h, section
    assert "[부서명]" not in h


def test_blank_info_stays_as_fill_in_blanks(tmp_path):
    agent, s = to_review(tmp_path)
    s = agent.answer(s.id, suggested(s.question))
    h = build_report_html(s, polish=False)
    for blank in ("[부서명]", "[직급 성명]", "[제안 기업 또는 기관명]", "[성명 / 연락처]", "2026. 00. 00 ~ 2026. 00. 00"):
        assert f'<span class="fill">{blank}' in h, blank


def test_bad_schedule_date_is_rejected(tmp_path):
    agent, s = to_review(tmp_path)
    with pytest.raises(AgentError):
        agent.answer(s.id, Answer(question_id=s.question.id, values={**META, "schedule_end": "내년 말"}))


def test_cover_has_approval_box_right_under_title(tmp_path):
    agent, s = to_review(tmp_path)
    s = agent.answer(s.id, Answer(question_id=s.question.id, values=META))
    h = build_report_html(s, polish=False)
    cover = h.split('<section class="page cover">', 1)[1].split("</section>", 1)[0]
    title, rest = cover.split("</h1>", 1)
    assert rest.index('<td class="side" rowspan="2">결재</td>') < rest.index("문서번호")  # 제목 바로 아래, 문서정보 표보다 위
    assert all(f"<th>{x}</th>" in rest for x in ("담당", "팀장", "본부장"))
