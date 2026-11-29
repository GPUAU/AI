"""검증용 묶음(samples-bundles/) 채점 — 정상 묶음은 정답대로 채우는지, 오류 묶음은 넣은 실수를 모두 잡는지.

    python scripts/verify_bundles.py                    # 문서 단계(기준표·교차 확인·총액 대조)만
    SPRING_URL=http://127.0.0.1:8080 python scripts/verify_bundles.py --e2e
        # + 에이전트를 끝까지 돌린다 (원가 서버 실제 호출, 질문에는 제안값으로 답하고 빈칸은 정해진 값을 넣는다)

LLM 키가 있으면 분류·판단에 LLM을 쓰고, 없거나 호출이 실패하면 규칙 분류·기본 순서로 돈다. 어느 쪽이었는지 결과에 적는다.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from app.docs import DocKind, classify_doc, extract_fields  # noqa: E402
from app.mapping.rules import RulesMapper  # noqa: E402
from app.mapping.templates import TemplateStore  # noqa: E402
from app.parsing import extract  # noqa: E402
from app.service import BillService  # noqa: E402
from app.sheetmerge import build_sheet, cross_checks  # noqa: E402
from score_dept_docs import leaks, score  # noqa: E402

DIR = ROOT / "samples-bundles"
TRUE_HOURLY = 2550.42  # 정상 묶음 기준 시간당 원가(원) — 오류 묶음의 검산 비교에 쓴다
FILL = {"fx_krw_per_usd": 1380}  # 문서가 없어 빈칸일 때 담당자가 넣는다고 가정하는 값


def load(folder: Path):
    return [extract(p.name, p.read_bytes()) for p in sorted(folder.glob("*.pdf"))]


def doc_stage(docs, workdir: Path) -> dict:
    svc = BillService(RulesMapper(), TemplateStore(workdir))
    hits, bills = [], []
    for d in docs:
        kind, _ = classify_doc(d)
        hits += extract_fields(d, kind, d.file_name)
        if kind == DocKind.BILL:
            bills.append((d.file_name, svc.ingest(d)))
    sheet = build_sheet(hits, bills)
    return {"sheet": sheet, "bills": bills, "cross": cross_checks(sheet)}


def detect(check: dict, st: dict, plan_hourly: float | None) -> tuple[bool, str]:
    c = st["sheet"].cells
    if "conflict" in check:
        k = check["conflict"]
        vals = [f"{x.get('doc', '')[:2]} {x.get('value'):,.0f}" if isinstance(x.get("value"), (int, float)) else str(x)
                for x in c[k].candidates] or [x.text for x in c[k].sources]
        return c[k].status == "conflict", f"{k}: {c[k].status} ({' / '.join(vals)})"
    if "bill_mismatch" in check:
        recs = [(n, d.reconciliation) for n, d in st["bills"]]
        bad = [n for n, r in recs if r.matched is False]
        return bool(bad), f"총액 대조 불일치 {len(bad)}건" + (f" (차이 {recs[0][1].difference:,.0f}원)" if bad else "")
    if "cross_mismatch" in check:
        line = next((x for x in st["cross"] if x.startswith(check["cross_mismatch"])), "")
        return line.endswith("불일치"), line or "교차 확인 없음"
    if "prose_mismatch" in check:
        k = check["prose_mismatch"]
        return "문장 교차 확인 불일치" in (c[k].note or ""), f"{k}: {c[k].value:.0%} · {c[k].note or '문장 확인 없음'}"
    if "empty" in check:
        k = check["empty"]
        return c[k].status not in ("filled", "included"), f"{k}: {c[k].status}"
    if "plan_mismatch" in check:
        ok = plan_hourly is not None and abs(plan_hourly - TRUE_HOURLY) > 0.01 * TRUE_HOURLY
        return ok, f"사업기획팀 검산 {plan_hourly:,.0f}원 · 정상 {TRUE_HOURLY:,.0f}원"
    if "supply_or_conflict" in check:
        line = next((x for x in st["cross"] if x.startswith("공급 가능 시간")), "")
        return line.endswith("불일치") or c["gpu_count"].status == "conflict", line or "GPU 수 충돌로 교차 확인 생략"
    return False, "알 수 없는 검사"


# ---------------------------------------------------------------- 에이전트 끝까지
def answer_for(q, catalog_id: str):
    from app.agent.models import Answer, Step
    from tests.test_agent import suggested  # 테스트와 같은 '제안대로' 규칙
    if q.step == Step.ASSUMPTIONS:
        vals = {f.name: f.value for f in q.fields if f.value not in (None, "")}
        vals.setdefault("model_id", catalog_id)
        for k, v in FILL.items():
            if any(f.name == k for f in q.fields) and vals.get(k) in (None, ""):
                vals[k] = v
        return Answer(question_id=q.id, values=vals)
    if q.step == Step.REVIEW:
        vals = {}
        for f in q.fields:
            opts = [o.value for o in f.options or []]
            if f.name.startswith("finding:"):
                vals[f.name] = "apply" if "apply" in opts else ("ack" if "ack" in opts else (f.value or (opts[0] if opts else "")))
            elif f.name.startswith("reason:"):
                vals[f.name] = "검증 실행: 제안대로 진행"
        return Answer(question_id=q.id, values=vals)
    if q.step == Step.MARKET:
        return Answer(question_id=q.id, choice="keep" if any(o.value == "keep" for o in q.options) else q.options[0].value)
    if q.fields and not q.options:  # 기준표 확인 같은 입력 카드: 제안값, 빈칸은 정해진 값
        vals = {f.name: f.value for f in q.fields if f.value not in (None, "")}
        for f in q.fields:
            if f.options and f.name not in vals:
                vals[f.name] = f.options[0].value
            for k, v in FILL.items():
                if f.name.endswith(k) and vals.get(f.name) in (None, ""):
                    vals[f.name] = v
        return Answer(question_id=q.id, values=vals)
    return suggested(q)


def e2e(docs, workdir: Path) -> dict:
    from app.agent.graph import GraphCostAgent, openai_controller
    from app.agent.models import Goal
    from app.be_client import BackendClient
    from app.config import Settings
    from app.main import build_service

    st = Settings.from_env()
    backend = BackendClient(os.environ["SPRING_URL"])
    use_llm = bool(st.openai_api_key or st.openai_base_url)
    calls, oks = [], []
    ctl = None
    if use_llm:
        base = openai_controller(st.openai_api_key or "", st.controller_model or st.openai_model, base_url=st.openai_base_url)

        def ctl(m, t):
            calls.append(1)
            out = base(m, t)
            oks.append(out is not None)
            return out
    os.environ.setdefault("TEMPLATE_DIR", str(workdir))
    svc = build_service(st) if use_llm else BillService(RulesMapper(), TemplateStore(workdir))
    agent = GraphCostAgent(svc, backend, controller=ctl)
    catalog = backend.catalog() if hasattr(backend, "catalog") else []
    model = next((str(m.get("id")) for m in catalog if "H200" in str(m.get("name"))), "29")
    s = agent.start_many(docs, Goal(terms_years=[3, 5]))
    asked = []
    while s.question and len(asked) < 25:
        asked.append(f"{s.question.step.value}: {s.question.title}")
        s = agent.answer(s.id, answer_for(s.question, model))
    ap = s.approval
    return {"asked": asked, "step": s.step.value, "mapper": s.draft.mapper if s.draft else "-",
            "llm": f"{sum(oks)}/{len(calls)}" if use_llm else "키 없음",
            "hourly_usd": float(s.simulation["hourlyCost"]) if s.simulation else None,
            "price_usd": float(s.simulation["candidatePrice"]) if s.simulation else None,
            "verdict": ap.verdict if ap else None, "findings": [f"{f.code}({f.level})" for f in ap.findings] if ap else [],
            "checks": (s.checks_passed, s.checks_failed),
            "warns": [e.message for e in s.events if e.kind == "warn"]}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--e2e", action="store_true")
    args = ap.parse_args()
    tmp = Path(tempfile.mkdtemp())
    out = {}

    a_docs = load(DIR / "A_정상_H200_16장")
    key = json.loads((DIR / "A_정상_H200_16장" / "answer_key.json").read_text(encoding="utf-8"))
    r = score(a_docs, key, tmp / "a")
    st = doc_stage(a_docs, tmp / "a2")
    print("## A. 정상 묶음 (8개 부서 문서)\n")
    print(f"- 기준표 칸 정확도 {r['accuracy']:.0%} ({len(key['cells']) - len(r['wrong'])}/{len(key['cells'])})"
          + (f" — 틀림 {r['wrong']}" if r["wrong"] else ""))
    print(f"- 시간당 원가 검산 {r['plan_hourly_krw']:,.2f}원 · 사업기획팀 {key['plan']['plan_hourly_cost']:,}원 — {'일치' if r['plan_ok'] else '차이'}")
    print(f"- 청구서 총액 대조: {', '.join(d.reconciliation.basis or str(d.reconciliation.matched) for _, d in st['bills'])}")
    print(f"- 교차 확인: {sum(x.endswith('일치') and not x.endswith('불일치') for x in st['cross'])}/{len(st['cross'])} 일치")
    for x in st["cross"]:
        print(f"  - {x}")
    print(f"- LLM 전송 내용 마스킹 누출 {len(r['leaks'])}건")
    out["A"] = r

    b_dir = DIR / "B_오류_H200_16장"
    b_docs = load(b_dir)
    exp = json.loads((b_dir / "expected_errors.json").read_text(encoding="utf-8"))
    rb = score(b_docs, key, tmp / "b")
    stb = doc_stage(b_docs, tmp / "b2")
    plan = stb["sheet"].cells.get("plan_hourly_cost")
    plan_v = float(plan.value) if plan is not None and plan.status == "filled" else None
    print("\n## B. 오류 묶음 (7개 문서, 부서별 실수 7건)\n")
    print("| # | 문서 | 넣은 실수 | 기대 반응 | 잡았나 | 근거 |")
    print("|---|---|---|---|---|---|")
    caught = 0
    for e in exp["errors"]:
        ok, why = detect(e["check"], stb, plan_v)
        caught += ok
        print(f"| {e['id']} | {e['doc']} | {e['mistake']} | {e['expect']} | {'O' if ok else 'X'} | {why} |")
    print(f"\n잡은 실수 {caught}/{len(exp['errors'])} · 마스킹 누출 {len(rb['leaks'])}건")
    out["B"] = {"caught": caught, "total": len(exp["errors"])}

    if args.e2e:
        for name, docs in (("A", a_docs), ("B", b_docs)):
            res = e2e(docs, tmp / f"e2e-{name}")
            out[f"e2e_{name}"] = res
            print(f"\n## 에이전트 끝까지 · {name}\n")
            print(f"- 분류 {res['mapper']} · 판단자 LLM 성공/호출 {res['llm']} · 마지막 단계 {res['step']}")
            print(f"- 담당자 질문 {len(res['asked'])}회:")
            for q in res["asked"]:
                print(f"  - {q}")
            if res["hourly_usd"] is not None:
                print(f"- 원가 ${res['hourly_usd']:.4f}/GPU·h · 제안가 ${res['price_usd']:.4f}")
            print(f"- 승인 판정 {res['verdict']} · 발견 {', '.join(res['findings']) or '없음'}")
            print(f"- 자동 검증 통과 {len(res['checks'][0])}/7" + (f" · 실패 {res['checks'][1]}" if res["checks"][1] else ""))
            if res["warns"]:
                print("- 경고·실행 불가 기록:")
                for w in res["warns"]:
                    print(f"  - {w}")
    (tmp / "result.json").write_text(json.dumps(out, ensure_ascii=False, default=str, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
