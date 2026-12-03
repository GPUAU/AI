"""키워드 규칙 매퍼.

LLM 키가 없을 때의 대체 수단이자 테스트 기준선이다. 처음 보는 양식에서는 놓치는 항목이 생길 수 있어
confidence를 낮게 주고, 담당자 확인을 거쳐 템플릿으로 저장하게 한다.
"""

from __future__ import annotations

import re

from ..models import (
    DocumentMapping,
    ExtractedDocument,
    ItemType,
    LineRole,
    Period,
    RowMapping,
    SheetRow,
)

# 위에서부터 먼저 맞는 항목을 쓴다. (묶음 표기 "전력 포함"은 included 처리에서 따로 본다)
ITEM_KEYWORDS: list[tuple[ItemType, list[str]]] = [
    (ItemType.ELECTRICITY, ["전력", "전기", "동력", "kwh", "power", "electric"]),
    (ItemType.RACK_FACILITY, ["상면", "랙", "rack", "cabinet", "시설"]),
    (ItemType.RENT, ["임대", "공간", "층 사용", "colocation", "colo", "cage", "suite", "space"]),
    (
        ItemType.NETWORK_STORAGE,
        ["회선", "대역폭", "네트워크", "인터넷", "ix", "트래픽", "스토리지", "백업",
         "bandwidth", "transit", "cross connect", "cross-connect", "network", "storage", "backup", "ip"],
    ),
    (
        ItemType.OPERATIONS,
        ["운영", "관리", "기술지원", "유지보수", "보안관제", "관제", "모니터링", "remote hands",
         "smart hands", "support", "maintenance", "management", "monitoring"],
    ),
    (ItemType.MEMORY, ["메모리", "memory", "ram 증설"]),
    (ItemType.ACQUISITION, ["구매", "취득", "설치비", "구축비", "setup", "installation", "purchase"]),
]

ROLE_KEYWORDS: list[tuple[LineRole, list[str]]] = [
    (LineRole.TAX, ["부가세", "부가가치세", "세액", "vat", "tax"]),
    (LineRole.SUBTOTAL, ["소계", "공급가액", "subtotal", "sub-total", "sub total"]),
    (LineRole.TOTAL, ["합계", "총액", "총 청구", "청구금액", "청구 금액", "납부", "수납액", "수납 금액", "total", "amount due", "balance due",
                      "grand total"]),
    (LineRole.DISCOUNT, ["할인", "감면", "discount", "credit", "rebate"]),
]

AMOUNT_HEADERS = ["금액", "청구액", "청구금액", "amount", "charge", "total"]
ONE_TIME_WORDS = ["1회", "일회", "one-time", "one time", "setup", "설치비", "구축비"]
INCLUDED_WORDS = ["포함", "incl", "included", "including"]


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.lower()).strip()


GPU_LEASE_WORDS = ["임차", "리스", "대여", "lease", "rental", "rent"]
MAINTENANCE_WORDS = ["유지보수", "maintenance"]
# 공간 표현이 있고 kWh가 없으면 '전력'이 들어 있어도 전기 사용료가 아니다 ('전력용량 기반 상면 이용료', 'Space & Power Capacity')
SPACE_WORDS = ["상면", "랙", "rack", "cabinet", "space", "suite", "cage", "colocation", "colo"]
DATE_LABEL = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _find_item(text: str) -> ItemType | None:
    # 'GPU 서버 임차료'처럼 GPU와 임차 표현이 함께 있으면 GPU 임차
    if re.search(r"(?<![a-z])gpu(?![a-z])", text) and any(w in text for w in GPU_LEASE_WORDS):
        return ItemType.GPU
    if any(w in text for w in MAINTENANCE_WORDS):
        return ItemType.OPERATIONS
    if "kwh" not in text and any(_word_in(w, text) for w in SPACE_WORDS):
        for item, words in ITEM_KEYWORDS:
            if item in (ItemType.RACK_FACILITY, ItemType.RENT) and any(_word_in(w, text) for w in words):
                return item
    for item, words in ITEM_KEYWORDS:
        if any(_word_in(w, text) for w in words):
            return item
    return None


def _word_in(word: str, text: str) -> bool:
    if re.fullmatch(r"[a-z]{1,3}", word):  # ix, ip 같은 짧은 영문은 단어 경계로
        return re.search(rf"(?<![a-z]){word}(?![a-z])", text) is not None
    return word in text


def split_included(text: str) -> tuple[str, str]:
    """항목명을 '주 항목' 부분과 '포함 표기' 부분으로 나눈다.

    '상면 임대료 (전력 10kW 포함)' → ('상면 임대료', '전력 10kw 포함')
    'colocation - power 40kw included' → ('colocation', 'power 40kw included')
    """
    included: list[str] = []

    def take(m: re.Match) -> str:
        if any(w in m.group(1) for w in INCLUDED_WORDS):
            included.append(m.group(1))
            return " "
        return m.group(0)

    main = re.sub(r"\(([^)]*)\)", take, text)
    parts = re.split(r"\s+[-/,]\s+|,\s*", main)
    keep = []
    for part in parts:
        (included if any(w in part for w in INCLUDED_WORDS) else keep).append(part)
    return _norm(" ".join(keep)), _norm(" ".join(included))


def _included_items(included_text: str, main: ItemType | None) -> list[ItemType]:
    found: list[ItemType] = []
    for item, words in ITEM_KEYWORDS:
        if item != main and any(_word_in(w, included_text) for w in words) and item not in found:
            found.append(item)
    return found


def amount_columns(doc: ExtractedDocument) -> dict[str, int]:
    """시트별 '금액' 머리글 열 번호."""
    result: dict[str, int] = {}
    for row in doc.rows:
        if row.sheet in result:
            continue
        for i, cell in enumerate(row.cells):
            c = _norm(cell)
            if c and any(h == c or c.startswith(h) or c.endswith(h) for h in AMOUNT_HEADERS) and i not in row.numbers:
                result[row.sheet] = i
                break
    return result


def pick_amount_col(row: SheetRow, preferred: int | None) -> int | None:
    if not row.numbers:
        return None
    if preferred is not None and preferred in row.numbers:
        return preferred
    return max(row.numbers)  # 가장 오른쪽 숫자 칸


def map_row(row: SheetRow, preferred_col: int | None) -> RowMapping:
    text = _norm(" ".join(row.cells))
    label = _norm(row.label)
    col = pick_amount_col(row, preferred_col)
    if col is None:
        return RowMapping(ref=row.ref, role=LineRole.IGNORE, confidence=0.9, reason="금액 칸이 없는 줄")
    if DATE_LABEL.match(label):
        return RowMapping(ref=row.ref, role=LineRole.IGNORE, confidence=0.9, reason="날짜 줄 — 사용량 표")
    for role, words in ROLE_KEYWORDS:
        if any(_word_in(w, label) for w in words):
            return RowMapping(ref=row.ref, role=role, amount_col=col, confidence=0.8, reason=f"'{role.value}' 표현")
    main_text, included_text = split_included(label)
    item = _find_item(main_text)
    period = Period.ONE_TIME if any(w in text.replace("회선", "") for w in ONE_TIME_WORDS) else None  # '1회선'은 1회성 아님
    if item is None:
        if not label:
            return RowMapping(ref=row.ref, role=LineRole.IGNORE, confidence=0.6, reason="항목명이 없는 숫자 줄")
        return RowMapping(
            ref=row.ref, role=LineRole.COST, item_type=ItemType.OTHER, amount_col=col, period=period,
            confidence=0.4, reason="알려진 키워드가 없어 기타로 분류",
        )
    return RowMapping(
        ref=row.ref,
        role=LineRole.COST,
        item_type=item,
        amount_col=col,
        included_items=_included_items(included_text, item),
        period=period,
        confidence=0.7,
        reason="키워드 일치",
    )


YEAR_WORDS = ["연간", "년간", "연 청구", "annual", "yearly", "per year", "/yr"]
MONTH_WORDS = ["월분", "월 청구", "월간", "월 이용", "매월", "monthly", "per month", "/mo", "invoice period"]


# 월 단위 문서 표현 ('월 시설비 명세', '월 합계', '월 정액', 'Monthly Invoice') — 본문 문장의 '연간'보다 앞선다
MONTHLY_DOC = re.compile(r"(?:^|\s)월\s*(?:시설비|합계|정액|청구|이용료|사용료)|\bmonthly\b", re.I)
_NOT_MONTHLY = re.compile(r"\d\s*분기|분기|반기|quarter", re.I)


def title_text(doc: ExtractedDocument, head: int = 8) -> str:
    """앞 줄 중 글자 칸이 하나뿐인 첫 줄 (문서 제목)."""
    for r in doc.rows[:head]:
        texts = [c for c in r.cells if str(c).strip()]
        if len(texts) == 1 and not r.numbers:
            return str(texts[0]).strip()
    return ""


def monthly_title(text: str) -> bool:
    """제목이 월 단위 문서인가 ('월 시설비 명세'). 제목에 연간·분기·반기가 함께 있으면 아니다."""
    low = _norm(text)
    return bool(MONTHLY_DOC.search(text)) and not _NOT_MONTHLY.search(text) and not any(w in low for w in YEAR_WORDS)


# 표의 합계 줄 이름이 청구 기간을 가장 확실하게 말한다 ('월 합계'·'분기 합계'·'연간 합계')
_TOTAL_PERIOD = re.compile(r"^\s*(월|분기|반기|연간|년간|연)\s*(?:공급가액\s*)?(?:합계|소계|청구\s*합계)")


def total_period_label(doc: ExtractedDocument) -> tuple[str, str] | None:
    """(기간 낱말, 줄 ref): 금액이 있는 줄 중 이름이 '월 합계'·'분기 합계'처럼 기간+합계인 첫 줄."""
    for r in doc.rows:
        if not r.numbers:
            continue
        label = next((str(c).strip() for c in r.cells if str(c).strip()), "")
        if m := _TOTAL_PERIOD.match(label):
            return m.group(1), r.ref
    return None


def _head_text(doc: ExtractedDocument, limit: int = 20) -> str:
    """표가 시작하기 전(금액이 있는 첫 줄 앞)의 제목·안내 글. 표 아래 설명('연간 시설비는 월 × 12')은 청구 기간이 아니다."""
    out = []
    for r in doc.rows[:limit]:
        if r.numbers and any(i > 0 for i in r.numbers):  # 금액 칸이 있는 줄부터는 표 본문
            break
        out.append(" ".join(r.cells))
    return _norm(" ".join(out))


def detect_period(doc: ExtractedDocument) -> Period | None:
    """청구 기간을 원문(가리기 전)에서 판단한다. 'n월분'·'Oct 2026'처럼 월 단위 표현이 있으면 MONTH.

    순서: 표의 합계 줄 이름('월 합계' → 월, '분기 합계' → 월 단위 청구 + 개월 수 3은 read_meta가) → 제목 → 표 앞의 글.
    표 아래 설명 문장의 '연간 시설비는 …'이나 '연간 계약 기준으로 분기마다 정산'을 보고 연간 청구서로 읽으면
    월·분기 금액이 그대로 연간 값이 되어 원가가 4~12배 작아진다.
    """
    text = _norm(" ".join(" ".join(r.cells) for r in doc.rows[:20])).replace("bimonthly", "")
    total = total_period_label(doc)
    if total:
        return Period.YEAR if total[0] in ("연간", "년간", "연") else Period.MONTH
    if monthly_title(title_text(doc)):  # 제목만 본다 (본문 표·문장의 '월 사용료 × 12개월'은 아님)
        return Period.MONTH
    if any(w in _head_text(doc).replace("bimonthly", "") for w in YEAR_WORDS):
        return Period.YEAR
    if any(w in text for w in MONTH_WORDS) or re.search(r"[0-9]{1,2}\s*월분|(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+20[0-9]{2}|20[0-9]{2}-[01][0-9](?![0-9-])", text):
        return Period.MONTH
    return None


class RulesMapper:
    name = "rules"

    def map(self, doc: ExtractedDocument) -> DocumentMapping:
        cols = amount_columns(doc)
        rows = [map_row(r, cols.get(r.sheet)) for r in doc.rows]
        default_period = detect_period(doc) or Period.MONTH
        return DocumentMapping(currency=doc.currency_hint, default_period=default_period, rows=rows)
