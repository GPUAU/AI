"""LLM용 스키마 설명서(agent_views.md)를 Resource로 내보낸다."""

from __future__ import annotations

import re
from pathlib import Path

VIEWS = ("offer_latest", "price_history", "offer_disappeared", "commitment_discount", "disclosure_status")


def sections(text: str) -> dict[str, str]:
    """'## 제목' 단위로 나눈다. 첫 제목 앞은 '' 키."""
    parts = re.split(r"(?m)^## ", text)
    out = {"": parts[0]}
    for part in parts[1:]:
        title, _, _ = part.partition("\n")
        out[title.strip()] = "## " + part
    return out


def view_doc(path: Path, name: str) -> str:
    """뷰 하나의 절 + 공통 규칙. 뷰만 보면 공통 규칙(최신가 조건 등)을 놓친다."""
    if name not in VIEWS:
        raise ValueError(f"없는 뷰입니다: {name}. 공개 뷰: {', '.join(VIEWS)}")
    s = sections(path.read_text(encoding="utf-8"))
    return "\n".join(s[k] for k in ("공통 규칙", f"agent.{name}") if k in s)
