"""PDF로 읽은 청구서의 숫자 오류가 기존 파이프라인에서 어떻게 드러나는가."""
from tests.conftest import doc_from_rows

ROWS = [["청구월", "2026년 10월분"], ["항목", "금액(원)"], ["전력 사용료", "1,000,000"], ["상면 사용료", "2,000,000"],
        ["회선료", "500,000"], ["운영관리비", "300,000"], ["합계", "3,800,000"]]


def pdf_doc(rows=ROWS):
    d = doc_from_rows(rows)
    return d.model_copy(update={"source_kind": "pdf-text", "page_of": {r.ref: 1 for r in d.rows}})


def test_clean_pdf_reconciles(service):
    d = service.ingest(pdf_doc())
    assert d.reconciliation.matched is not False


def test_misread_number_surfaces_as_mismatch(service):  # 쉼표 대신 마침표로 적힌 금액 → 합계 불일치로 드러남
    rows = [r[:] for r in ROWS]
    rows[3][1] = "2.000.000"
    d = service.ingest(pdf_doc(rows))
    assert d.reconciliation.matched is False
