"""한 장 승인 보고서 HTML과 근거서 시트 (설계 §4B-4)."""
import io

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app.agent.report import build_report
from app.agent.report_html import VERDICT_REQUEST, build_report_html, formal
from app.agent.verify import risks
from app.config import Settings
from app.main import create_app
from tests.test_agent import assumptions, real_backend
from tests.test_verify import done_session


def test_html_has_sections_and_numbers_from_session(tmp_path, detailed_doc):
    _, s = done_session(tmp_path, detailed_doc("bill_r1_kr_metered_krw.xlsx"))
    h = build_report_html(s)
    cand = float(s.simulation["candidatePrice"])
    assert h.startswith("<!DOCTYPE html>") and "요금(안) 승인 요청" in h
    assert f"<b>{VERDICT_REQUEST[s.approval.verdict]}</b>" in h and f"${cand:.2f}" in h
    assert all(f"${t.price:.2f}" in h for t in s.terms)
    assert "자동 검증 7/7 통과" in h and all(formal(r) in h for r in risks(s))
    assert "원가 구성" in h and "결론을 바꿀 수 있는 가정" in h and "@media print" in h
    head = h.split("<body", 1)[0]
    assert "http://" not in head and "https://" not in head  # 외부 리소스 없음 (글꼴·로고는 data: URI)
    assert "data:font/woff2;base64," in head and "data:image/png;base64," in h


def test_html_escapes_bill_text(tmp_path, detailed_doc):
    _, s = done_session(tmp_path, detailed_doc("bill_r1_kr_metered_krw.xlsx"))
    s.draft.file_name = "<script>alert(1)</script>.xlsx"
    h = build_report_html(s)
    assert "<script>alert" not in h and "&lt;script&gt;" in h


def test_html_has_pdf_button_hidden_in_print(tmp_path, detailed_doc):
    _, s = done_session(tmp_path, detailed_doc("bill_r1_kr_metered_krw.xlsx"))
    h = build_report_html(s)
    assert "PDF로 저장" in h and "window.print()" in h and "get('print')==='1'" in h
    assert ".tools{display:none}" in h.split("@media print", 1)[1]


def test_html_marks_finding_levels(tmp_path, detailed_doc):
    from app.agent.models import Finding
    _, s = done_session(tmp_path, detailed_doc("bill_r1_kr_metered_krw.xlsx"))
    s.approval.findings = [Finding(code="TERM_BELOW_COST", level="재검토", message="5년 계약가가 원가보다 낮아요"),
                           Finding(code="MARKET_LOW", level="조건부", message="시장 최저가보다 낮아요")]
    h = build_report_html(s)
    assert "<small>재검토 사유: 5년 계약가가 원가보다 낮습니다</small>" in h      # 근거 문장은 합니다체
    assert "<small>근거: 시장 최저가보다 낮습니다</small>" in h
    assert "사유를 확인하고 보고서에 남길 것" in h                                  # 할 일은 개조식


def test_html_omits_breakdown_when_mismatch(tmp_path, detailed_doc):
    _, s = done_session(tmp_path, detailed_doc("bill_r1_kr_metered_krw.xlsx"))
    s.approval.breakdown_ok = False
    assert "원가 서버 결과와 맞지 않아" in build_report_html(s)


def test_html_endpoint_409_before_ready(tmp_path, samples):
    backend, _ = real_backend()
    settings = Settings(openai_api_key=None, openai_model="x", openai_base_url=None, llm_mask=True, mapper="rules",
                        spring_url="http://be", template_dir=str(tmp_path / "t"), max_upload_bytes=1 << 20)
    c = TestClient(create_app(settings, backend=backend))
    with open(samples["a"], "rb") as f:
        s = c.post("/v1/agent/sessions", files={"file": ("a.xlsx", f)}, data={"model_id": "29", "gpu_count": "8"}).json()
    assert c.get(f"/v1/agent/sessions/{s['id']}/report.html").status_code == 409
    s = c.post(f"/v1/agent/sessions/{s['id']}/answer", json={"question_id": s["question"]["id"],
                                                             "values": assumptions(gpu_count=8)}).json()
    while s["question"]:
        q = s["question"]
        vals = {f["name"]: "확인" for f in q["fields"] if f["name"].startswith("reason:")}
        body = {"question_id": q["id"], "values": vals}
        if q["options"]:
            body["choice"] = q["options"][0]["value"]
        s = c.post(f"/v1/agent/sessions/{s['id']}/answer", json=body).json()
    r = c.get(f"/v1/agent/sessions/{s['id']}/report.html")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")


def test_xlsx_sheet_order(tmp_path, detailed_doc):
    _, s = done_session(tmp_path, detailed_doc("bill_r1_kr_metered_krw.xlsx"))
    wb = load_workbook(io.BytesIO(build_report(s)))
    assert wb.sheetnames == ["요약", "원가 근거", "원가 구성·민감도", "시장 비교", "부록"]
    heads = [[c.value for c in r] for r in wb["원가 근거"].iter_rows() if r[0].value == "가정"]
    assert heads and "출처 등급" in heads[0]


def test_xlsx_summary_is_readable(tmp_path, detailed_doc):
    """첫 시트에 권고·제안 요금·확인할 점이 있고, 코드값 대신 한글·서식이 나온다."""
    from app.agent.models import Finding
    _, s = done_session(tmp_path, detailed_doc("bill_r1_kr_metered_krw.xlsx"))
    s.approval.findings = [Finding(code="PRICE_BELOW_COST", level="재검토", message="5년가: 원가보다 낮아 손실이에요",
                                   fix_step="TERMS", reason="전략 가격")]
    s.approval.verdict = "재검토"
    wb = load_workbook(io.BytesIO(build_report(s)))
    ws = wb["요약"]
    cells = {c.coordinate: c for r in ws.iter_rows() for c in r if c.value is not None}
    text = [str(c.value) for c in cells.values()]
    assert cells["B4"].value == "재검토" and cells["B4"].fill.fgColor.rgb.endswith("FDECEE")
    assert abs(cells["B8"].value - float(s.simulation["hourlyCost"])) < 1e-9 and cells["B8"].number_format.startswith('"$"')
    assert cells["C9"].value.startswith("=IF($B$8=0")                      # 원가 대비는 수식
    row = next(c.row for c in cells.values() if c.value == "5년가: 원가보다 낮아 손실이에요")
    assert ws.cell(row, 1).value == "재검토" and ws.cell(row, 3).value == "기간별 가격" and ws.cell(row, 4).value == "전략 가격"
    assert not any(code in t for t in text for code in ("REVENUE_MARGIN", "USER_INPUT", "candidate"))
    assert ws.oddHeader.right.text == "내부용 · 대외 반출 금지"
    ev = [[c.value for c in r] for r in wb["원가 근거"].iter_rows()]
    assert not any(v in ("USER_INPUT", "NOT_INCLUDED", "REVENUE_MARGIN") for r in ev for v in r)
    util = next(r for r in wb["원가 근거"].iter_rows() if r[0].value == "유료 가동률")
    assert util[1].number_format.startswith("0%")


def test_xlsx_summary_shows_decisions_and_applied_fixes(tmp_path, detailed_doc):
    """승인 검토 카드의 결정(참고 확인·그대로 진행)과 '제안대로 고치기'로 바꾼 것이 요약의 확인할 점에 남는다."""
    from app.agent.models import Finding
    _, s = done_session(tmp_path, detailed_doc("bill_r1_kr_metered_krw.xlsx"))
    s.approval.findings = [Finding(code="NO_FINANCING", level="조건부", message="금융비용(이자)이 원가에 반영되지 않았어요",
                                   fix_step="ASSUMPTIONS", decision="ack", reason="참고 확인")]
    s.approval.applied = [{"code": "PRICE_BELOW_COST", "message": "5년가: 원가보다 낮아 손실이에요",
                           "label": "5년 할인 25% → 20%", "effect": "5년가 $3.20 ≥ 원가 $1.90"}]
    ws = load_workbook(io.BytesIO(build_report(s)))["요약"]
    rows = {r[1].value: r for r in ws.iter_rows() if r[1].value}
    fixed = rows["5년가: 원가보다 낮아 손실이에요"]
    assert fixed[0].value == "고침" and fixed[3].value == "제안대로 고침: 5년 할인 25% → 20% → 5년가 $3.20 ≥ 원가 $1.90"
    assert rows["금융비용(이자)이 원가에 반영되지 않았어요"][3].value == "참고 확인"


def test_html_is_company_report_with_cost_derivation(tmp_path, detailed_doc):
    """사내 보고서 형식: SKT 로고·Pretendard·결재란·4쪽, 원가 계산 단계를 이번 숫자로 보여 준다."""
    _, s = done_session(tmp_path, detailed_doc("bill_r1_kr_metered_krw.xlsx"))
    h = build_report_html(s)
    assert 'font-family:"Pretendard"' in h and 'alt="SK telecom"' in h
    assert h.count('<section class="page">') == 4 and '<td class="side" rowspan="2">결재</td>' in h
    assert "내부용 · 대외 반출 금지" in h and "counter(pages)" in h
    for step in ("연간 운영비", "연간 자본회수액", "연간 원가", "연간 유료 GPU 시간", "GPU·시간당 원가", "제안가"):
        assert f"<b>{step}" in h
    cost = float(s.simulation["hourlyCost"])
    assert f"${cost:,.4f}" in h                                                       # 원가 단계 결과 = 원가 서버 값
    assert all(x in h for x in ("1. 검토 결과", "2. 기간별 요금", "3. 승인 조건", "<b>붙임</b>"))


def test_formal_turns_screen_sentences_into_report_tone():
    assert formal("금융비용(이자)이 원가에 반영되지 않았어요 — 마진이 실제보다 높게 보일 수 있어요") == \
        "금융비용(이자)이 원가에 반영되지 않았습니다 — 마진이 실제보다 높게 보일 수 있습니다"
    assert formal("시장 범위 $3.99~$10.00 밖이에요") == "시장 범위 $3.99~$10.00 밖입니다"
    assert formal("5년가: 원가 $2.12보다 낮아요") == "5년가: 원가 $2.12보다 낮습니다"


def test_report_sentences_read_as_formal_prose(tmp_path, detailed_doc):
    """윤문(humanize-korean) 반영: 명사형 종결·대시 덧붙임·조사 오류 없이 합니다체 문장으로."""
    _, s = done_session(tmp_path, detailed_doc("bill_r1_kr_metered_krw.xlsx"))
    h = build_report_html(s)
    assert "’을 권고" not in h and "권고합니다" not in h
    assert any(f"<b>{v}</b>" in h for v in VERDICT_REQUEST.values())
    assert "다시 확인<" not in h and "투자금 이자." not in h
    assert "제안하는 것을" not in h and "— 일치" not in h and "높게 보일 수 있습니다" in h


def test_position_sentence():
    from app.agent.report_html import position_sentence
    assert position_sentence("사업자 중앙값 수준 · 사업자 5곳 중 2곳보다 비쌈") == "사업자 중앙값 수준이며 사업자 5곳 중 2곳보다 비쌉니다"
    assert position_sentence("사업자 중앙값 대비 +12% · 사업자 5곳 중 4곳보다 비쌈") == "사업자 중앙값보다 12% 높고 사업자 5곳 중 4곳보다 비쌉니다"
    assert position_sentence("사업자 중앙값 대비 -8% · 사업자 5곳 중 1곳보다 비쌈") == "사업자 중앙값보다 8% 낮고 사업자 5곳 중 1곳보다 비쌉니다"
    assert position_sentence("시장 최저가보다 낮음") == "시장 최저가보다 낮습니다"


def test_first_page_is_company_summary(tmp_path, detailed_doc):
    """1쪽: 요약 3줄 + 번호 절(개조식). 화면용 장식·파일명·에이전트 표기·같은 결론 반복이 없다."""
    _, s = done_session(tmp_path, detailed_doc("bill_r1_kr_metered_krw.xlsx"))
    h = build_report_html(s)
    p1 = h.split('<section class="page">')[1]
    assert '<table class="sum keep"><tr><th>요약</th>' in p1 and 2 <= p1.count("<p>□ ") <= 3
    assert "보고 요지" not in p1 and "badge" not in p1 and "의사결정 요청" not in p1
    assert s.draft.file_name not in p1 and "원가 에이전트" not in p1 and "주황" not in p1
    assert "청구서 1건" in p1 and "프라이싱 담당" in p1
    cost = float(s.simulation["hourlyCost"])
    assert f"${cost:,.2f}" in p1 and f"${cost:,.3f}" not in p1                       # 1쪽은 센트까지
    assert p1.count("정하고자 함") == 1                                              # 결론은 한 번만
