"""정상 시나리오 세트(samples-baseline): 문서끼리 맞고, 업계 구성비에 가깝고, 제안가가 경쟁사 범위 안이며, 끝까지 '승인 권고'."""

import json
import sys
from pathlib import Path

import pytest

from app.agent.models import Answer, Goal, Step
from app.agent.orchestrator import CostAgent
from app.mapping.rules import RulesMapper
from app.mapping.templates import TemplateStore
from app.parsing import extract
from app.service import BillService
from tests.test_agent import real_backend, suggested

DIR = Path(__file__).resolve().parent.parent / "samples-baseline"
KEY = json.loads((DIR / "answer_key.json").read_text(encoding="utf-8"))
sys.path.insert(0, str(DIR.parent / "scripts"))


def test_documents_fill_the_sheet_and_agree(tmp_path):
    from score_dept_docs import score
    docs = [extract(p.name, p.read_bytes()) for p in sorted(DIR.glob("*.pdf"))]
    r = score(docs, KEY, tmp_path)
    assert r["accuracy"] == 1.0, r["wrong"]
    assert r["plan_ok"] and r["leaks"] == []
    assert r["cross_checks"] and all("일치" in c for c in r["cross_checks"]), r["cross_checks"]


def test_numbers_match_industry_mix_and_market():
    e = KEY["expected"]
    for g, ref in e["ref_shares"].items():
        assert 0.8 <= e["shares"][g] / ref <= 1.25, (g, e["shares"][g], ref)
    m = e["market"]
    assert m["min"] <= e["price_usd"] <= m["median"]          # 범위 안, 중앙값보다 낮게
    assert KEY["cells"]["utilization"] - e["breakeven_utilization"] >= 0.10  # 손익분기 여유 10%p 이상
    a = KEY["assumptions"]
    assert e["price_usd"] * (1 - a["discount_5"]) > e["hourly_cost_usd"]    # 5년가도 원가보다 높다


def test_single_bill_reads_annual_facility_costs(tmp_path):
    p = DIR / "단일청구서" / KEY["bill"]["file"]
    draft = BillService(RulesMapper(), TemplateStore(tmp_path)).ingest(extract(p.name, p.read_bytes()))
    got = {c.item_type.value: c.amount for c in draft.cost_items if c.amount}
    want = KEY["bill"]["annual"]
    assert got["ELECTRICITY"] == pytest.approx(want["electricity"])
    assert got["RACK_FACILITY"] == pytest.approx(want["rack"])
    assert got["NETWORK_STORAGE"] == pytest.approx(want["network"])


def test_single_bill_runs_to_approval(tmp_path):
    backend, seen = real_backend()
    agent = CostAgent(BillService(RulesMapper(), TemplateStore(tmp_path)), backend)
    p = DIR / "단일청구서" / KEY["bill"]["file"]
    c, a = KEY["cells"], KEY["assumptions"]
    s = agent.start(extract(p.name, p.read_bytes()), Goal(model_id="4", gpu_count=c["gpu_count"]))
    vals = {"model_id": "4", "gpu_count": c["gpu_count"], "acquisition_amount": c["acquisition"], "acquisition_currency": "KRW",
            "depreciation_years": c["depreciation_years"], "utilization": c["utilization"] * 100,
            "pricing_method": "REVENUE_MARGIN", "target_rate": c["target_rate"] * 100, "fx_krw_per_usd": c["fx_krw_per_usd"],
            "inhouse_annual": c["operations"]}
    for _ in range(14):
        if s.question is None:
            break
        q = s.question
        if q.step == Step.ASSUMPTIONS:
            ans = Answer(question_id=q.id, values=vals)
        elif q.step == Step.TERMS:
            ans = Answer(question_id=q.id, values={"discount_3": a["discount_3"] * 100, "discount_5": a["discount_5"] * 100})
        else:
            ans = suggested(q)
        s = agent.answer(s.id, ans)
    assert s.step == Step.DONE and s.report_ready and s.checks_failed == []
    assert float(s.simulation["hourlyCost"]) == pytest.approx(KEY["expected"]["hourly_cost_usd"], rel=1e-3)
    assert s.approval.verdict == "승인 권고", [(f.code, f.message) for f in s.approval.findings]
    assert "FINANCING" not in json.dumps(seen[-1])
