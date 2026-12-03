"""가격 승인 검토 계산 — 원가 분해, 손익분기, 업계 비교, 민감도, 판정 규칙. (설계 §4 ⑦, §4B-3)

숫자는 BE 응답과 이미 보낸 요청에서만 만든다. 문구는 코드 템플릿이며 LLM에 보내지 않는다.
"""

from __future__ import annotations

from .models import BreakdownRow

GROUPS: dict[str, tuple[str, ...]] = {
    "공간": ("RACK_FACILITY", "RENT"),
    "전력": ("ELECTRICITY",),
    "운영": ("OPERATIONS", "NETWORK_STORAGE", "MEMORY", "OTHER", "GPU"),
}
TOLERANCE = 0.005  # 분해 합계 대조 0.5%


def _usd(item: dict, fx: float | None) -> float | None:
    amount = float(item.get("amount") or 0)
    if item.get("currency") == "KRW":
        return amount / fx if fx else None
    return amount


def breakdown(request: dict, response: dict, fx: float | None) -> tuple[list[BreakdownRow], bool]:
    """(묶음별 행, 합계 대조 통과). 금리(금융비용)는 원가에 넣지 않는다."""
    fx = fx or request.get("inputFxKrwPerUsd")
    a = request.get("assumptions", {})
    hours = float(response.get("billableGpuHoursPerYear") or 0) or 8760 * float(a.get("utilization", 0)) * int(a.get("gpuCount", 0))
    # 명세상 필수지만 없으면 시간당 원가 × 연간 GPU 시간으로 본다 (설계 §7)
    annual = float(response.get("annualCost") or 0) or float(response.get("hourlyCost") or 0) * hours
    sums: dict[str, float] = {g: 0.0 for g in GROUPS}
    types: dict[str, set[str]] = {g: set() for g in GROUPS}
    acq = 0.0
    ok = True
    for it in request.get("items", []):
        if it.get("status") not in ("USER_INPUT", "PUBLIC_SOURCE"):
            continue
        usd = _usd(it, fx)
        if usd is None:  # 원화 항목인데 환율이 없으면 나눌 수 없다
            ok = False
            continue
        if it.get("itemType") == "ACQUISITION":
            acq += usd
            continue
        for g, members in GROUPS.items():
            if it.get("itemType") in members:
                sums[g] += usd
                types[g].add(it["itemType"])
    dep = acq / max(int(a.get("depreciationYears") or 1), 1)
    ops = sum(sums.values())
    if not annual or not hours:
        ok = False
    else:
        ok = ok and abs(ops + dep - annual) <= annual * TOLERANCE
    hourly = float(response.get("hourlyCost") or 0)
    if ok and hourly and abs(annual / hours - hourly) > hourly * TOLERANCE:
        ok = False
    parts = [(g, sorted(types[g]), v) for g, v in sums.items() if v > 0]
    if dep > 0:
        parts.append(("감가상각", ["ACQUISITION"], dep))
    total = sum(v for _, _, v in parts) or 1.0
    rows = [BreakdownRow(group=g, item_types=t, annual_usd=round(v, 6), hourly_usd=v / hours if hours else 0.0,
                         share=v / total) for g, t, v in parts]
    return rows, ok


# ---------------------------------------------------------------- 손익분기·업계 비교·민감도
# 국내 GPUaaS 참고치: 원가 구성비 (현대차증권 2026-09 표 18 GPUaaS MW당 비용 구성). 보고서 비교용이며 판정에는 넣지 않는다
REF_SHARES = {"감가상각": 0.36, "공간": 0.34, "전력": 0.16, "운영": 0.14}


def breakeven(utilization: float, hourly_cost: float, prices: dict[str, float]) -> dict[str, float]:
    """이 가격으로 팔 때 손익이 0이 되는 가동률 = 가정 가동률 × 원가 ÷ 가격. 가격이 0 이하면 9.99."""
    return {k: (utilization * hourly_cost / p if p > 0 else 9.99) for k, p in prices.items()}


def benchmark_shares(rows: list[BreakdownRow]) -> list[dict]:
    """원가 구성비를 국내 GPUaaS 참고치와 나란히 놓는다 (보고서 비교용)."""
    use = [r for r in rows if r.group in REF_SHARES]
    total = sum(r.annual_usd for r in use) or 1.0
    out = []
    for g, ref in REF_SHARES.items():
        share = sum(r.annual_usd for r in use if r.group == g) / total
        out.append({"group": g, "share": share, "ref_share": ref, "ratio": share / ref})
    return out


def sensitivity(base_input, items, simulate, grades: dict[str, str], has_krw: bool, base_price: float) -> list[dict]:
    """가정 하나만 바꿔 BE를 다시 불러 제안가 변화를 잰다. 원래 입력·세션은 바꾸지 않는다. 실패한 호출은 건너뛴다."""
    from ..be_client import build_request

    u = base_input.utilization
    cases: list[tuple[str, str, str, dict]] = [
        ("utilization_down", f"가동률 {u:.0%} → {max(0.05, u - 0.1):.0%}", "utilization", {"utilization": max(0.05, u - 0.1)}),
        ("utilization_up", f"가동률 {u:.0%} → {min(1.0, u + 0.1):.0%}", "utilization", {"utilization": min(1.0, u + 0.1)}),
    ]
    if base_input.acquisition_amount:
        acq = base_input.acquisition_amount
        cases += [("acquisition_down", "취득비 −10%", "acquisition_amount", {"acquisition_amount": acq * 0.9}),
                  ("acquisition_up", "취득비 +10%", "acquisition_amount", {"acquisition_amount": acq * 1.1})]
    years = 6 if base_input.depreciation_years == 5 else 5
    cases.append(("depreciation_alt", f"감가상각 {base_input.depreciation_years}년 → {years}년", "depreciation_years",
                  {"depreciation_years": years}))
    if has_krw and base_input.fx_krw_per_usd:
        fx = base_input.fx_krw_per_usd
        cases += [("fx_down", "환율 −5%", "fx_krw_per_usd", {"fx_krw_per_usd": fx * 0.95}),
                  ("fx_up", "환율 +5%", "fx_krw_per_usd", {"fx_krw_per_usd": fx * 1.05})]
    out = []
    for key, label, grade_key, change in cases:
        try:
            res = simulate(build_request(items, base_input.model_copy(update=change)))
            delta = float(res["candidatePrice"]) - base_price
        except Exception:  # noqa: BLE001 - 민감도 하나가 실패해도 검토는 계속한다
            continue
        out.append({"key": key, "label": label, "price_delta": delta, "grade": grades.get(grade_key, "")})
    return sorted(out, key=lambda x: abs(x["price_delta"]), reverse=True)


# ---------------------------------------------------------------- 발견 사항과 판정 (설계 §4 ⑦ 규칙 표)
BREAKEVEN_MARGIN = 0.10  # 가정 가동률과 손익분기 가동률의 최소 여유 (10%p)
MIN_PROVIDERS = 3


def findings(s, ap) -> list:
    """세션과 검토 계산으로 발견 사항을 만든다. 문구는 화면·보고서용 (판단자 LLM에는 code만 보낸다)."""
    from .models import Finding

    out: list[Finding] = []

    def add(code: str, level: str, message: str, fix: str | None) -> None:
        out.append(Finding(code=code, level=level, message=message, fix_step=fix))

    r = s.simulation or {}
    cost = float(r.get("hourlyCost") or 0)
    cand = float(r.get("candidatePrice") or 0)
    util = float((s.assumptions or {}).get("utilization") or 0)
    prices = {"제안가": cand, **{f"{t.years}년가": t.price for t in s.terms}}
    m = s.market

    excluded = [g for g, rec in s.missing_answers.items() if rec.get("choice") == "exclude"]
    if excluded:
        add("MISSING_EXCLUDED", "재검토", f"{', '.join(excluded)} 비용을 빼고 계산했어요 (불완전 원가)", "MISSING")
    below = [k for k, p in prices.items() if p < cost]
    if below:
        be = util * cost / prices[below[0]] if prices[below[0]] > 0 else 9.99
        add("PRICE_BELOW_COST", "재검토",
            f"{', '.join(below)}: 원가 ${cost:.2f}보다 낮아 가정 가동률 {util:.0%}에서는 손실이에요 (손익분기 가동률 {be:.0%})",
            "TERMS")
        out[-1].suggestion = discount_suggestion(s.terms, cand, cost)
    pc = getattr(s, "plan_check", None)
    if pc and not pc.get("ok"):
        add("PLAN_MISMATCH", "조건부", pc["message"], "ASSUMPTIONS")
    examples = [g for g, rec in s.missing_answers.items() if rec.get("choice") == "amount" and rec.get("source") == "예시값"]
    if examples:
        add("MISSING_EXAMPLE", "조건부", f"{', '.join(examples)} 금액이 리포트 예시값 그대로예요 — 실제 계약 금액으로 바꿔야 해요", "MISSING")
    if m and m.count and m.median is not None and cost >= m.median:
        add("COST_ABOVE_MARKET", "재검토",
            f"원가 ${cost:.2f}가 시장 중앙값 ${m.median:.2f} 이상이에요 — 마진 조정으로는 맞출 수 없어요", "ASSUMPTIONS")
    if not ap.breakdown_ok:
        add("BREAKDOWN_MISMATCH", "재검토", "원가 항목 합계가 원가 서버 결과와 맞지 않아요", "ASSUMPTIONS")
    thin = [k for k, p in prices.items() if p >= cost and util - util * cost / p < BREAKEVEN_MARGIN]
    if thin:
        k = thin[0]
        add("THIN_BREAKEVEN", "조건부",
            f"{k} 기준 가동률이 {util * cost / prices[k]:.0%} 아래로 떨어지면 손실이에요 (가정 {util:.0%})", "TERMS")
    if m and m.count and m.min is not None and m.max is not None and (cand < m.min or cand > m.max):
        add("MARKET_OUT_KEPT", "조건부", f"제안가 ${cand:.2f}가 시장 범위 ${m.min:.2f}~${m.max:.2f} 밖이에요", "MARKET")
    top = [x for x in ap.sensitivity[:2] if x.get("grade") == "예시값"]
    if top:
        add("EXAMPLE_IN_TOP2", "조건부", f"결론을 크게 바꾸는 '{top[0]['label'] if 'label' in top[0] else top[0]['key']}'의 가정이 아직 예시값이에요",
            "ASSUMPTIONS")
    if not m or not m.count:
        add("THIN_MARKET", "조건부", "비교할 시장 공개가격이 없어 시장 위치를 확인하지 못했어요", None)
    elif m.providers < MIN_PROVIDERS:
        add("THIN_MARKET", "조건부", f"시장 공개가격이 사업자 {m.providers}곳뿐이에요", None)
    # 국내 GPUaaS 참고치(원가 구성비·kW·전력 단가 등)와 다른 것은 판정에 넣지 않는다. 사업장마다 다를 수 있는 참고값이라
    # '조건부'나 '!'로 띄우지 않고, 보고서에 참고치와 나란히 보이기만 한다.
    return out


def discount_suggestion(terms, cand: float, cost: float) -> dict | None:
    """원가 아래인 기간별 가격마다, 원가 이상이 되는 가장 큰 할인율(1% 단위 내림)을 제안한다. 제안가 자체가 원가 아래면 없음."""
    import math
    if cand <= cost or cand <= 0:
        return None
    best = math.floor((1 - cost / cand) * 100 + 1e-9) / 100
    # 할인율이 마진과 같으면(예: 마진 25%·할인 25%) 가격이 원가와 같고 반올림으로 원가 아래가 된다 → 1%p 낮춘다
    fix = {t.years: max(0.0, min(best, round(t.discount_rate - 0.01, 2))) for t in terms if t.price < cost}
    fix = {y: r for y, r in fix.items() if cand * (1 - r) >= cost}
    if not fix:
        return None
    old = {t.years: t.discount_rate for t in terms}
    label = " · ".join(f"{y}년 할인 {old[y]:.0%} → {r:.0%}" for y, r in fix.items())
    effect = " · ".join(f"{y}년가 ${cand * (1 - r):.2f}" for y, r in fix.items()) + f" ≥ 원가 ${cost:.2f}"
    return {"label": label, "effect": effect, "terms": {str(y): r for y, r in fix.items()}}


def verdict(fs: list) -> tuple[str, list[str]]:
    """재검토가 하나라도 있으면 재검토(사유를 적어도), 조건부만 있으면 조건부, 없으면 승인 권고."""
    if any(f.level == "재검토" for f in fs):
        level = "재검토"
    elif fs:
        level = "조건부"
    else:
        level = "승인 권고"
    return level, [f.message for f in fs]


# '돌아가서 고치기'로 갈 때 그 단계에서 무엇을 바꾸면 되는지 (화면 안내·검토 카드에 쓴다)
_FIX_TODO = {
    "PRICE_BELOW_COST": "원가보다 낮은 기간별 가격이 없도록 할인율을 낮추세요",
    "THIN_BREAKEVEN": "손익분기 가동률이 가정 가동률보다 10%p 넘게 낮아지도록 할인율을 낮추거나, 가동률 가정이 맞는지 확인하세요",
    "MARKET_OUT_KEPT": "제안가가 시장 범위 안에 들도록 목표 마진을 조정할지 정하세요",
    "COST_ABOVE_MARKET": "원가를 끌어올린 가정(취득비·상각 연수·가동률)이 맞는지 확인하세요",
    "MISSING_EXCLUDED": "빼고 계산한 비용에 실제 금액을 넣거나, 다른 요금에 포함됐는지 정하세요",
    "MISSING_EXAMPLE": "예시값으로 둔 금액을 실제 계약 금액으로 바꾸세요",
    "EXAMPLE_IN_TOP2": "결론을 크게 바꾸는 가정에 남은 예시값을 실제 값으로 바꾸세요",
    "PLAN_MISMATCH": "사업기획팀 검산과 다른 가정값(취득비·가동률·마진·환율)을 확인하세요",
    "BREAKDOWN_MISMATCH": "원가 항목과 가정값을 다시 확인하세요",
}


def fix_todo(f) -> str:
    """발견 사항을 고치러 간 단계에서 할 일 한 문장. 구체적인 제안(할인율 등)이 있으면 덧붙인다."""
    base = _FIX_TODO.get(f.code, "이 단계의 값을 다시 확인하세요")
    sug = (f.suggestion or {}).get("label")
    return f"{base} (제안: {sug})" if sug else base
