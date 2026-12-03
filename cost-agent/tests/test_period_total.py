"""청구 기간: 표의 합계 줄 이름('월 합계'·'분기 합계')이 표 아래 설명 문장('연간 시설비는 …')보다 먼저다.

평가셋 E09·E13(분기 시설비)·F03(제목 없는 월 정산서)에서 '연간' 글자를 보고 연간 청구서로 읽어,
분기·월 금액이 그대로 연간 값이 되던 결함(원가 4~12배 과소, E13은 경고 없는 조용한 오류)의 회귀 테스트.
"""

import tempfile
from pathlib import Path

from app.mapping.rules import RulesMapper, detect_period, total_period_label
from app.mapping.templates import TemplateStore
from app.models import ItemType, Period
from app.positions import place, table_spans
from app.service import BillService
from tests.conftest import doc_from_rows


def _bill(total_label: str, note: str, title: str = "시설비 명세"):
    return doc_from_rows([
        [title], ["제출 시설운영팀", "수신 사업기획팀"],
        ["항목", "계산 근거", "공급가액(원)"],
        ["전력·냉각", "kWh × 단가", 19_065_000], ["상면 임차", "랙 3개", 11_250_000], ["전용 회선", "1회선", 3_000_000],
        [total_label, "", 33_315_000], ["부가세", "", 3_331_500], ["수납액", "", 36_646_500],
        [note],
    ])


def _annual(doc) -> dict:
    d = BillService(RulesMapper(), TemplateStore(Path(tempfile.mkdtemp()))).ingest(doc)
    return {c.item_type: c.amount for c in d.cost_items if c.amount is not None}


def test_quarter_total_annualizes_times_four_despite_annual_note():
    doc = _bill("분기 합계", "연간 계약 기준으로 분기마다 정산하는 청구서입니다.")
    assert total_period_label(doc)[0] == "분기" and detect_period(doc) == Period.MONTH
    assert _annual(doc)[ItemType.ELECTRICITY] == 19_065_000 * 4


def test_month_total_beats_annual_sentence_below_table():
    doc = _bill("월 합계", "연간 시설비는 월 공급가액 × 12개월인 399,780,000원입니다.", title="시설 사용료 정산서")
    assert detect_period(doc) == Period.MONTH
    assert _annual(doc)[ItemType.RACK_FACILITY] == 11_250_000 * 12


def test_annual_total_stays_annual():
    doc = _bill("연간 합계", "")
    assert detect_period(doc) == Period.YEAR
    assert _annual(doc)[ItemType.NETWORK_STORAGE] == 3_000_000


def test_pdf_table_rows_count_from_header():
    from app.models import ExtractedDocument, SheetRow
    rows = [SheetRow(ref=f"1쪽!{i}", sheet="1쪽", row=i, cells=c, numbers=n) for i, (c, n) in enumerate([
        (["울산 데이터센터", "가상 시나리오"], {}), (["장비 도입 견적 명세"], {}), (["제출 구매팀", "수신 사업기획팀"], {}),
        (["안내 문장입니다."], {}), (["품목", "수량", "공급가액(원)"], {}),
        (["H200 서버", "2대", "840,000,000"], {2: 840_000_000.0}), (["공급가액 합계", "", "844,500,000"], {2: 844_500_000.0}),
        (["공급가액은 844,500,000원입니다."], {})], start=1)]
    sp = {"a.pdf": table_spans(ExtractedDocument(file_name="a.pdf", sheets=["1쪽"], rows=rows))}
    assert sp["a.pdf"]["1쪽"]["start"] == 5  # 머리 띠·작성자 줄(칸 2개짜리 한 줄)은 표가 아니다
    assert place(sp, "a.pdf", "1쪽", 7, 2) == "1쪽 표 2행 · '공급가액(원)' 열"
    assert place(sp, "a.pdf", "1쪽", 8, 0) == "1쪽 표 아래 문장"
    assert place(sp, "b.xlsx", "Sheet1", 7, 2) == "Sheet1 7행 · 3열"  # 엑셀은 시트 행 번호 그대로


def test_source_order_is_owner_then_document_number():
    from app.costsheet import Source
    from app.sheetmerge import source_order
    srcs = [Source(doc="04_재무회계팀_취득.pdf", row=6), Source(doc="02_인프라운영팀_GPU.pdf", row=7), Source(doc="01_구매팀_견적.pdf", row=10)]
    assert [x.doc[:2] for x in source_order(srcs, "인프라운영팀")] == ["02", "01", "04"]          # 맡은 부서 먼저
    assert [x.doc[:2] for x in source_order(srcs, "구매팀·재무회계팀")] == ["01", "04", "02"]     # 맡은 부서 순서대로
    assert [x.doc[:2] for x in source_order(list(reversed(srcs)), "")] == ["01", "02", "04"]     # 올린 순서와 상관없이 문서 번호
