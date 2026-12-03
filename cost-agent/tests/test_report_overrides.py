"""담당자가 가정값 확인에서 문서 값을 고치면 근거서(엑셀)·승인 보고서(HTML) 기준표에도 고친 값이 빨간 글씨로 남는다."""

import io

from openpyxl import load_workbook

from app.agent.models import Answer, Goal, Step
from app.agent.orchestrator import CostAgent
from app.costsheet import sheet_overrides
from app.mapping.rules import RulesMapper
from app.mapping.templates import TemplateStore
from app.service import BillService
from tests.test_agent import fake_backend, suggested


def _run(dept_docs, tmp_path, gpu_count=None):
    agent = CostAgent(BillService(RulesMapper(), TemplateStore(tmp_path)), fake_backend()[0])
    s = agent.start_many(list(dept_docs.values()), Goal(terms_years=[3]))
    for _ in range(15):
        if s.question is None:
            break
        q = s.question
        if q.step == Step.ASSUMPTIONS:
            vals = {f.name: f.value for f in q.fields}
            if gpu_count is not None:
                vals["gpu_count"] = gpu_count
            s = agent.answer(s.id, Answer(question_id=q.id, values=vals))
        else:
            s = agent.answer(s.id, suggested(q))
    return s


def test_changed_gpu_count_is_red_in_excel_and_html(dept_docs, tmp_path):
    from app.agent.report import build_report
    from app.agent.report_html import build_report_html
    s = _run(dept_docs, tmp_path, gpu_count=64)
    assert s.assumptions["gpu_count"] == 64
    assert sheet_overrides(s.sheet, s.assumptions)["gpu_count"] == (32, 64)

    ws = load_workbook(io.BytesIO(build_report(s)))["원가 근거"]
    rows = {}
    for r in ws.iter_rows(min_row=6):
        rows.setdefault(r[0].value, r)
    g = rows["GPU 수"]
    assert g[1].value == 64 and g[3].value == "담당자 수정" and g[6].value == "예"
    assert g[1].font.color.rgb.endswith("C0122F") and "담당자 수정: 문서 값 32장 → 64장." in g[7].value
    note = rows["담당자 수정"]
    assert "GPU 수 32장 → 64장" in note[1].value

    html = build_report_html(s)
    assert '<tr class="changed"><td>GPU 수</td><td class="n"><b class="neg">64장</b>' in html
    assert "문서 값 32장 (02 인프라운영팀, 01 구매팀)" in html  # GPU 수는 인프라운영팀이 맡은 칸이라 먼저 and "담당자가 부서 문서 값을 고친 가정" in html


def test_unchanged_values_show_no_override(dept_docs, tmp_path):
    from app.agent.report_html import build_report_html
    s = _run(dept_docs, tmp_path)
    over = sheet_overrides(s.sheet, s.assumptions)
    assert "gpu_count" not in over and set(over) <= {"target_rate"}  # 시장 비교에서 마진을 올린 것만 (테스트 흐름의 제안 답)
    assert '<tr class="changed"><td>GPU 수</td>' not in build_report_html(s)
