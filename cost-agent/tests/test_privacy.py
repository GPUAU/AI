import json

from app.mapping.llm import LLMMapper, build_user_prompt
from app.mapping.templates import TemplateStore
from app.privacy import mask_text
from app.service import BillService


def test_mask_text_hides_numbers_identifiers_and_terms(monkeypatch):
    monkeypatch.setenv("SENSITIVE_TERMS", "GPU AU, 가상IDC A")
    t = mask_text("가상IDC A 계약전력 40kW × 720h × 175원 문의 ops@idc.example https://idc.example/bill 고객 GPU AU")
    assert "40" not in t and "175" not in t and "720" not in t
    assert "[이메일]" in t and "[URL]" in t
    assert "GPU AU" not in t and "가상IDC A" not in t and t.count("[가림]") == 2
    assert "계약전력 #kW" in t


def test_prompt_contains_no_amounts_or_file_name(doc):
    d = doc("c")
    prompt = build_user_prompt(d)
    assert d.file_name not in prompt
    for row in d.rows:
        for value in row.numbers.values():
            if abs(value) < 1000:  # No·수량 같은 작은 수는 number_cols 번호와 겹칠 수 있어 금액만 본다
                continue
            assert f"{int(abs(value)):,}" not in prompt and str(int(abs(value))) not in prompt
    first = json.loads(prompt.splitlines()[1])
    assert "number_cols" in first
    assert "#NUM" in prompt and "동력비" in prompt


def test_unmasked_mode_sends_original(doc):
    d = doc("a")
    assert "5184000" in build_user_prompt(d, mask=False)


def test_draft_discloses_what_was_sent_and_missing_items(tmp_path, doc):
    from tests.test_llm_mapper import B_ROWS, fake_llm  # 같은 가짜 LLM 재사용
    s = BillService(LLMMapper(fake_llm(B_ROWS), destination="OpenAI (test)"), TemplateStore(tmp_path))
    draft = s.ingest(doc("b"))
    assert draft.llm.masked is True and draft.llm.destination == "OpenAI (test)"
    assert "18500" not in draft.llm.sent and "#NUM" in draft.llm.sent
    rules = BillService(__import__("app.mapping.rules", fromlist=["RulesMapper"]).RulesMapper(), TemplateStore(tmp_path / "r"))
    c = rules.ingest(doc("c"))
    assert c.llm is None
    assert [t.value for t in c.missing_items] == ["OPERATIONS"]


def test_period_comes_from_original_text_not_llm(tmp_path, doc):
    import json as _json

    def says_year(system, user, schema):
        return _json.dumps({"vendor": None, "currency": "KRW", "default_period": "YEAR", "rows": []})
    from app.models import Period
    s = BillService(LLMMapper(says_year), TemplateStore(tmp_path))
    assert s.ingest(doc("c")).period == Period.MONTH   # "2026년 10월분"
    assert s.ingest(doc("b")).period == Period.MONTH   # "Oct 2026"
    assert s.ingest(doc("a")).period == Period.MONTH   # "2026-10"


def test_company_written_with_legal_form_is_masked_everywhere():
    # bill_i처럼 '주식회사 OO'가 있고, 같은 이름이 다른 줄에 법인 표기 없이 다시 나오는 경우 (결함 BUG-09)
    from app.models import ExtractedDocument, SheetRow
    sheet = "한빛데이터_청구서"
    rows = [SheetRow(ref=f"{sheet}!2", sheet=sheet, row=2, cells=["고객사", "주식회사 한빛데이터", "담당", "kim@hanbit.example"]),
            SheetRow(ref=f"{sheet}!7", sheet=sheet, row=7, cells=["공간", "케이지 임대 (한빛데이터 전용)", "1,200,000"], numbers={2: 1200000}),
            SheetRow(ref=f"{sheet}!8", sheet=sheet, row=8, cells=["보안", "관제 서비스 ㈜세이프넷", "300,000"], numbers={2: 300000})]
    d = ExtractedDocument(file_name="청구서.xlsx", sheets=[sheet], rows=rows)
    prompt = build_user_prompt(d)
    for leaked in ("한빛데이터", "세이프넷", "kim@hanbit.example", sheet, "1200000", "1,200,000"):
        assert leaked not in prompt, leaked
    assert "고객사" in prompt and "케이지 임대" in prompt   # 회사명이 아닌 말은 남긴다
    ids = [json.loads(line)["id"] for line in prompt.splitlines()[1:]]
    assert ids == ["L0", "L1", "L2"]


def test_llm_answers_with_line_ids_and_feedback_hides_sheet(doc):
    from app.models import ExtractedDocument, SheetRow
    sheet = "한빛데이터_청구서"
    rows = [SheetRow(ref=f"{sheet}!7", sheet=sheet, row=7, cells=["케이지 임대", "1,200,000"], numbers={1: 1200000})]
    d = ExtractedDocument(file_name="x.xlsx", sheets=[sheet], rows=rows)
    seen = []

    def complete(system, user, schema):
        seen.append(user)
        return json.dumps({"vendor": None, "currency": "KRW", "default_period": "MONTH", "rows": [
            {"ref": "L0", "role": "COST", "item_type": "RENT", "amount_col": 1, "included_items": [],
             "period": None, "confidence": 0.9, "reason": "t"}]})
    m = LLMMapper(complete).map(d, feedback=f"- {sheet}!7: COST/RENT")
    assert [r.ref for r in m.rows] == [f"{sheet}!7"]          # 원래 줄로 되돌린다
    assert sheet not in seen[0] and "- L0: COST/RENT" in seen[0]
