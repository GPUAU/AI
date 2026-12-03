"""출처 위치를 사람이 읽는 말로: PDF 표의 행은 문서 첫 줄(제목)이 아니라 표 머리글 다음 줄부터 센다.

PDF에서 읽은 줄 번호(SheetRow.row)는 쪽의 첫 줄(제목·안내 문장)부터 세므로, 표 안의 첫 항목이 '6행'처럼 보인다.
위치 찾기(기준표 칸 → 원문 줄)는 그 번호를 그대로 쓰고, 보고서에 보일 때만 표 기준으로 바꾼다.
엑셀 시트는 시트의 행 번호가 그대로 의미가 있으므로 바꾸지 않는다.
"""

from __future__ import annotations

import re

from .models import ExtractedDocument

_PDF_PAGE = re.compile(r"^\d+쪽$")


def table_spans(doc: ExtractedDocument) -> dict[str, dict]:
    """PDF 쪽마다 표의 {start: 머리글 줄, end: 마지막 줄, head: 머리글 칸}. 칸이 두 개 이상인 줄이 이어지는 첫 구간의 첫 줄이 머리글이다."""
    by_page: dict[str, list] = {}
    for r in doc.rows:
        if _PDF_PAGE.match(r.sheet or ""):
            by_page.setdefault(r.sheet, []).append(r)
    out: dict[str, dict] = {}
    for page, rows in by_page.items():
        rows.sort(key=lambda r: r.row)
        multi = [len([c for c in r.cells if c.strip()]) >= 2 for r in rows]
        # 표 = 칸이 두 개 이상인 줄이 두 줄 넘게 이어지는 첫 구간. 머리 띠·작성자 줄처럼 한 줄만 칸이 나뉜 것은 표가 아니다
        i = 0
        while i < len(rows):
            if multi[i]:
                j = i
                while j + 1 < len(rows) and multi[j + 1]:
                    j += 1
                if j > i:
                    out[page] = {"start": rows[i].row, "end": rows[j].row, "head": [c.strip() for c in rows[i].cells]}
                    break
                i = j + 1
            else:
                i += 1
    return out


def _col_name(head: list[str], col: int) -> str:
    """열 이름: 머리글의 같은 칸. 머리글보다 칸이 많게 읽힌 줄(가운데 빈 칸이 끼는 PDF)은 마지막 머리글(보통 값 열)."""
    if col < len(head) and head[col]:
        return f"'{head[col]}' 열"
    named = [h for h in head if h]
    return f"'{named[-1]}' 열" if named and col >= len(head) else f"{col + 1}열"


def place(spans: dict | None, doc: str, sheet: str | None, row: int, col: int | None = None) -> str:
    """'1쪽 표 3행 · '공급가액(원)' 열' / '1쪽 표 아래 문장' / 엑셀은 '시트 7행'. 표의 행은 머리글 다음 줄이 1행."""
    sp = ((spans or {}).get(doc) or {}).get(sheet or "")
    if sheet and _PDF_PAGE.match(sheet):
        if sp and sp["start"] < row <= sp["end"]:
            return f"{sheet} 표 {row - sp['start']}행" + (f" · {_col_name(sp['head'], col)}" if col is not None and col >= 0 else "")
        if sp and row == sp["start"]:
            return f"{sheet} 표 머리글"
        if sp and row > sp["end"]:
            return f"{sheet} 표 아래 문장"
        return f"{sheet} 표 위 문장" if sp else f"{sheet} {row}번째 줄"
    return f"{sheet + ' ' if sheet else ''}{row}행" + (f" · {col + 1}열" if col is not None and col >= 0 else "")


def ref_place(spans: dict | None, ref: str, default_doc: str = "") -> tuple[str, str]:
    """원가 항목 근거 줄 표기('문서!1쪽!7' · '문서!7' · '시트!7')를 (문서, 위치)로."""
    parts = ref.split("!")
    if len(parts) >= 3:
        doc, sheet, row = parts[0], parts[1], parts[-1]
    elif len(parts) == 2 and parts[0] in (spans or {}):
        doc, sheet, row = parts[0], None, parts[1]
    else:
        doc, sheet, row = default_doc, parts[0] if len(parts) == 2 else None, parts[-1]
    if not row.isdigit():
        return doc, ref
    return doc, place(spans, doc, sheet, int(row))
