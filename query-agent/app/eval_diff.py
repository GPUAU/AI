"""두 평가 실행의 문항별 차이. LangSmith 실험 비교는 지표 중심이고, 이건 어느 문항이 바뀌었는지.

    uv run python -m app.eval_diff 20261203-101500 20261203-113000   # eval/results의 실행 id 또는 json 경로
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .evaluate import RESULTS

KEYS = ("status", "route_ok", "sql_ok", "answer_ok", "view_recall_first", "sources_ok")


def load(ref: str) -> dict[str, dict]:
    path = Path(ref) if ref.endswith(".json") else RESULTS / f"{ref}.json"
    return {r["id"]: r for r in json.loads(path.read_text(encoding="utf-8"))["results"]}


def diff(a: dict[str, dict], b: dict[str, dict]) -> list[tuple[str, str, str, str]]:
    """(문항, 항목, 이전, 이후). 둘 중 한쪽에만 있는 문항은 '없음'."""
    out = []
    for qid in sorted(a.keys() | b.keys()):
        ra, rb = a.get(qid), b.get(qid)
        if ra is None or rb is None:
            out.append((qid, "문항", "없음" if ra is None else "있음", "없음" if rb is None else "있음"))
            continue
        out += [(qid, k, str(ra.get(k, "-")), str(rb.get(k, "-"))) for k in KEYS if ra.get(k) != rb.get(k)]
    return out


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("before")
    p.add_argument("after")
    args = p.parse_args()
    a, b = load(args.before), load(args.after)
    rows = diff(a, b)
    flips = {q for q, k, *_ in rows if k == "status"}
    print(f"문항 {len(a.keys() & b.keys())}개 중 상태가 바뀐 문항 {len(flips)}개")
    for q, k, x, y in rows:
        print(f"{q:6} {k:18} {x} → {y}")


if __name__ == "__main__":
    main()
