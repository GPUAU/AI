"""정상 시나리오 샘플 세트 — 업계 구성비에 맞고 제안가가 경쟁사 범위 안에 드는 H100 32장 사업.

    PRETENDARD_DIR=/path/to/fonts python scripts/make_baseline_samples.py
      → samples-baseline/*.pdf (부서 문서 8종), samples-baseline/단일청구서/*.xlsx, answer_key.json

samples-depts/는 충돌·함정 시연용으로 그대로 두고, 이 세트는 '문제없이 승인 권고까지 가는' 기준 사례다.
모든 숫자는 아래 가정값 표(P) 하나에서 계산해 문서끼리 서로 맞는다. 금리(금융비용)는 원가에 넣지 않는다.

근거
- 비용 단가: 현대차증권 인터넷/SW 산업분석(2026-09-28) 표 18 GPUaaS MW당 비용
  (GPU 단가 $38,000, GPU당 2kW, 상면 kW당 월 약 35.8만원, PUE 1.3, 전기 183원/kWh, 감가상각 6년, 가동률 80%)
- 환율: 한국수출입은행 매매기준율 2026-11-23 1,337.3원
- 경쟁사 범위: 로컬 시장 DB 2026-11-28, H100 8장 온디맨드 사업자별 대표값 최저 $3.20 · 중앙 $5.24 · 최고 $15.98
사업자·견적번호·금액은 모두 가상이다.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

import make_dept_samples as mds

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "samples-baseline"

# ------------------------------------------------------------------ 가정값 표 (이 값만 바꾸면 모든 문서가 같이 바뀐다)
P = {
    "gpu_model": "H100 80GB", "servers": 4, "gpus_per_server": 8,
    "server_unit_krw": 400_000_000, "rail_unit_krw": 250_000, "install_unit_krw": 6_000_000,  # GPU당 약 $37,970
    "depreciation_years": 6,
    "kw_per_gpu": 2.0, "rack_krw_per_kw_month": 358_000, "pue": 1.3, "tariff_krw_per_kwh": 183, "hours_per_month": 730,
    "network_krw_month": 3_600_000,
    "labor_krw": 80_000_000, "labor_share": 0.60, "overhead_krw": 120_000_000, "overhead_share": 0.20,
    "long_term_share": 0.55, "short_term_share": 0.25,  # 유료 가동률 80%
    "fx": 1337.3, "target_rate": 0.25, "discount_3": 0.08, "discount_5": 0.12,
    "market": {"min": 3.20, "median": 5.24, "max": 15.98, "as_of": "2026-11-28"},
}
REF_SHARES = {"감가상각": 0.36, "공간": 0.34, "전력": 0.16, "운영": 0.14}  # 현대차증권 표 18


def derive(p: dict) -> dict:
    gpus = p["servers"] * p["gpus_per_server"]
    kw = gpus * p["kw_per_gpu"]
    acq = p["servers"] * (p["server_unit_krw"] + p["rail_unit_krw"] + p["install_unit_krw"])
    kwh = round(kw * p["hours_per_month"] * p["pue"])
    month = {"electricity": kwh * p["tariff_krw_per_kwh"], "rack": round(kw * p["rack_krw_per_kw_month"]),
             "network": p["network_krw_month"]}
    month_total = sum(month.values())
    vat = math.floor(month_total * 0.1)
    labor, overhead = round(p["labor_krw"] * p["labor_share"]), round(p["overhead_krw"] * p["overhead_share"])
    annual = {k: v * 12 for k, v in month.items()}
    dep = acq / p["depreciation_years"]
    operations = labor + overhead
    supply = gpus * 8760
    util = p["long_term_share"] + p["short_term_share"]
    paid = round(supply * util)
    annual_cost = dep + sum(annual.values()) + operations
    hourly = annual_cost / paid
    price = hourly / (1 - p["target_rate"])
    groups = {"감가상각": dep, "공간": annual["rack"], "전력": annual["electricity"], "운영": annual["network"] + operations}
    return {"gpus": gpus, "kw": kw, "acq": acq, "acq_vat": acq // 10, "kwh": kwh, "month": month, "month_total": month_total,
            "vat": vat, "labor": labor, "overhead": overhead, "operations": operations, "annual": annual, "dep": dep,
            "supply": supply, "util": util, "paid": paid, "long": round(supply * p["long_term_share"]),
            "short": round(supply * p["short_term_share"]), "annual_cost": annual_cost, "hourly": hourly, "price": price,
            "hourly_usd": hourly / p["fx"], "price_usd": price / p["fx"],
            "shares": {g: v / annual_cost for g, v in groups.items()}}


def won(v: float) -> str:
    return f"{round(v):,}"


def docs(p: dict, d: dict) -> list[dict]:
    g, s = d["gpus"], p["servers"]
    quote, receipt = "SIM-261130-01", "SIM-OPS-1130"
    m, a = d["month"], d["annual"]
    dep_txt = won(d["dep"])
    return [
        {"file": "01_구매팀_장비 도입 견적 명세.pdf", "dept": "구매팀", "title": "장비 도입 견적 명세",
         "intro": [f"솔빛컴퓨팅(가상 업체)의 견적 {quote}를 기준으로 H100 서버 {s}대의 구매 금액을 제출합니다."],
         "head": ["품목", "수량", "단가(원)", "공급가액(원)"], "widths": [0.40, 0.14, 0.22, 0.24], "num_cols": [2, 3],
         "rows": [[f"H100 80GB × {p['gpus_per_server']}장 서버", f"{s}대", won(p["server_unit_krw"]), won(s * p["server_unit_krw"])],
                  ["장착용 레일 키트", f"{s}세트", won(p["rail_unit_krw"]), won(s * p["rail_unit_krw"])],
                  ["설치 및 시운전", f"{s}대", won(p["install_unit_krw"]), won(s * p["install_unit_krw"])],
                  ["공급가액 합계", "", "", won(d["acq"])], ["부가세", "", "", won(d["acq_vat"])],
                  ["부가세 포함 합계", "", "", won(d["acq"] + d["acq_vat"])]], "bold": [3, 5],
         "notes": ["견적일 2026.11.30 · 유효 기한 2026.12.14. 발주 후 8주 이내 납품하며, 계약금 30%와 검수 후",
                   "잔금 70% 조건입니다.", f"취득비 통화는 KRW, 공급가액은 {won(d['acq'])}원입니다."]},
        {"file": "02_인프라운영팀_GPU 구성 및 공급 용량 명세.pdf", "dept": "인프라운영팀", "title": "GPU 구성 및 공급 용량 명세",
         "intro": ["구매팀의 H100 도입 견적을 기준으로 서비스에 투입할 장비 구성과 연간 공급 가능 시간을 산정했습니다."],
         "head": ["항목", "산출 근거", "제출값"], "widths": [0.30, 0.40, 0.30], "num_cols": [2],
         "rows": [["GPU 모델", f"견적 {quote}", p["gpu_model"]], ["서버 구성", f"{s}대 × 대당 GPU {p['gpus_per_server']}장", f"GPU {g}장"],
                  ["계약 전력", f"GPU {g}장 × 장당 {p['kw_per_gpu']:g}kW", f"{d['kw']:g}kW"],
                  ["연간 공급 가능 시간", f"{g}장 × 365일 × 24시간", f"{d['supply']:,} GPU·시간"]], "bold": [],
         "notes": ["전체 서버가 1년간 설치·가동된다는 계획 가정입니다.",
                   f"GPU 모델과 GPU 수 입력란에 {p['gpu_model']}와 {g}장을 적용합니다."]},
        {"file": "03_시설운영팀_월 시설비 명세 및 모의 수납 영수증.pdf", "dept": "시설운영팀", "title": "월 시설비 명세 및 모의 수납 영수증",
         "intro": [f"계약 전력 {d['kw']:g}kW 전용 구역의 2026년 11월 정산을 가정해 시설비 산정 근거를 제출합니다."],
         "head": ["항목", "계산 근거", "공급가액(원)"], "widths": [0.30, 0.40, 0.30], "num_cols": [2],
         "rows": [["전력·냉각", f"{d['kwh']:,} kWh × {p['tariff_krw_per_kwh']}원", won(m["electricity"])],
                  ["상면 임차", f"계약 전력 {d['kw']:g}kW × {won(p['rack_krw_per_kw_month'])}원", won(m["rack"])],
                  ["전용 회선", "2회선 월 정액", won(m["network"])], ["월 합계", "", won(d["month_total"])],
                  ["부가세", "", won(d["vat"])], ["수납액", "", won(d["month_total"] + d["vat"])]], "bold": [3, 5],
         "notes": [f"모의 영수증 {receipt} · 수납처 울산시설서비스(가상) · 납부 부서 시설운영팀 · 2026.12.10",
                   f"전력량은 계약 전력 {d['kw']:g}kW × 월 {p['hours_per_month']}시간 × PUE {p['pue']:g} 기준입니다.",
                   f"연간 시설비는 월 공급가액 × 12개월인 {won(sum(a.values()))}원입니다. 청구서 항목에 한 번만 반영합니다."]},
        {"file": "04_재무회계팀_장비 취득비 및 감가상각 명세.pdf", "dept": "재무회계팀", "title": "장비 취득비 및 감가상각 명세",
         "intro": [f"사업 원가 검토에 사용할 H100 서버 {s}대의 감가상각 가정을 제출합니다."],
         "head": ["항목", "산정 기준", "제출값"], "widths": [0.30, 0.40, 0.30], "num_cols": [2],
         "rows": [["취득비", "장비·레일·설치비 공급가액", f"{won(d['acq'])}원"], ["상각 방식", "잔존가치 0원 가정", "정액법"],
                  ["내용연수", "GPU 서버 경제적 수명 가정", f"{p['depreciation_years']}년"],
                  ["연간 감가상각비", f"취득비 ÷ {p['depreciation_years']}년", f"{dep_txt}원"]], "bold": [],
         "notes": [f"취득비는 구매팀의 모의 견적 {quote}를 기준으로 했습니다. 금리(금융비용)는 원가에 넣지 않습니다.",
                   "화면에 취득비와 상각 연수를 입력하면 연간 감가상각비가 원가에 반영됩니다."]},
        {"file": "05_관리회계팀_사내 인건비 및 판관비 배부 명세.pdf", "dept": "관리회계팀", "title": "사내 인건비 및 판관비 배부 명세",
         "intro": [f"H100 장비군 {g}장에 귀속할 연간 사내 비용을 운영 인력 투입률과 공통비 배부율로 산정했습니다."],
         "head": ["항목", "배부 기준", "연간 배부액"], "widths": [0.30, 0.40, 0.30], "num_cols": [2],
         "rows": [["운영 인건비", f"{won(p['labor_krw'])}원 × 투입률 {p['labor_share']:.0%}", f"{won(d['labor'])}원"],
                  ["영업·관리 공통비", f"{won(p['overhead_krw'])}원 × 배부율 {p['overhead_share']:.0%}", f"{won(d['overhead'])}원"],
                  ["합계", "", f"{won(d['operations'])}원"]], "bold": [2],
         "notes": ["인건비 총액과 투입률, 공통비와 배부율은 모의 예산 기준입니다.",
                   f"사내 인건비·판관비(연간)에 {won(d['operations'])}원을 입력합니다. 시설 청구 비용은 별도 집계합니다."]},
        {"file": "06_영업팀_유료 사용시간 및 가동률 계획.pdf", "dept": "영업팀", "title": "유료 사용시간 및 가동률 계획",
         "intro": ["계약 및 단기 판매 예상 물량을 연간 GPU 공급 가능 시간 대비 비율로 제출합니다."],
         "head": ["항목", "산출 근거", "연간 GPU·시간"], "widths": [0.30, 0.40, 0.30], "num_cols": [2],
         "rows": [["공급 가능 시간", f"{g}장 × 365일 × 24시간", f"{d['supply']:,}"],
                  ["장기계약 예상", f"공급 가능 시간 × {p['long_term_share']:.0%}", f"{d['long']:,}"],
                  ["단기 판매 예상", f"공급 가능 시간 × {p['short_term_share']:.0%}", f"{d['short']:,}"],
                  ["합계 유료 판매 예상", "장기계약 + 단기 판매", f"{d['paid']:,}"]], "bold": [3],
         "notes": ["판매 비중은 향후 1년 계획에 대한 가정입니다.",
                   f"유료 가동률은 {d['paid']:,} ÷ {d['supply']:,} = {d['util']:.0%}입니다."]},
        {"file": "07_자금팀_가격 검토용 환율 기준.pdf", "dept": "자금팀", "title": "가격 검토용 환율 기준",
         "intro": ["원화로 제출된 H100 원가와 판매가를 달러로 환산하기 위한 환율을 제출합니다."],
         "head": ["항목", "제출 기준"], "widths": [0.30, 0.70], "num_cols": [],
         "rows": [["통화쌍", "미국 달러 / 대한민국 원"], ["계획 환율", f"1 USD = {p['fx']:,} KRW"],
                  ["적용 방식", f"원화 금액 ÷ {p['fx']:,} = 달러 금액"]], "bold": [],
         "notes": ["한국수출입은행 매매기준율(2026.11.23)을 가격 검토 환율로 씁니다.",
                   f"환율(원/달러) 입력란에 {p['fx']:,}을 적용하고, 실제 견적 발행 시 적용 환율을 다시 확인합니다."]},
        {"file": "08_사업기획팀_목표 마진 및 판매가 검토안.pdf", "dept": "사업기획팀", "title": "목표 마진 및 판매가 검토안", "to": "프라이싱 담당",
         "intro": ["프라이싱 담당자에게 H100 서비스의 목표 이익률과 부서 제출값을 반영한 시간당 판매가 검산 결과를",
                   "전달합니다."],
         "head": ["항목", "계산 근거", "결과"], "widths": [0.26, 0.46, 0.28], "num_cols": [2],
         "rows": [["연간 원가", "감가상각 + 시설 + 사내비", f"{won(d['annual_cost'])}원"],
                  ["유료 판매시간", f"GPU {g}장 × 8,760시간 × {d['util']:.0%}", f"{d['paid']:,} GPU·시간"],
                  ["시간당 원가", "연간 원가 ÷ 유료 판매시간", f"약 {won(d['hourly'])}원"],
                  ["목표 마진", "매출 기준 이익률", f"{p['target_rate']:.0%}"],
                  ["시간당 목표 판매가", f"반올림 전 시간당 원가 ÷ {1 - p['target_rate']:g}", f"약 {won(d['price'])}원"],
                  ["달러 표시 판매가", f"반올림 전 판매가 ÷ {p['fx']:,}", f"약 {d['price_usd']:.2f} USD"]], "bold": [4],
         "notes": ["부가세 별도, GPU 1장·1시간 기준입니다. 금리(금융비용)는 원가에 넣지 않습니다.",
                   f"마진 방식은 매출 기준 이익률, 목표 마진은 {p['target_rate']:.0%}를 적용합니다.",
                   f"약정 할인은 3년 {p['discount_3']:.0%}, 5년 {p['discount_5']:.0%}를 제안합니다 (5년가도 원가보다 높게)."]},
    ]


# ------------------------------------------------------------------ 단일 IDC 청구서 (엑셀, 03과 같은 숫자)
BOLD, TITLE = Font(bold=True), Font(bold=True, size=14)
HEAD = PatternFill("solid", fgColor="E7ECF2")
THIN = Side(style="thin", color="B7C0CC")
BOX = Border(top=THIN, bottom=THIN, left=THIN, right=THIN)


def bill_xlsx(p: dict, d: dict, path: Path) -> list[dict]:
    wb = Workbook()
    ws = wb.active
    ws.title = "청구서"
    ws.append(["울산시설서비스(가상) — 데이터센터 서비스 이용요금 청구서"])
    ws["A1"].font = TITLE
    ws.append([])
    for k, v in [("청구월", "2026년 11월분"), ("이용기간", "2026.11.01 ~ 2026.11.30"), ("계약전력", f"{d['kw']:g}kW"),
                 ("금액 단위", "원 (부가세 별도 표기)")]:
        ws.append([k, v])
    ws.append([])
    head = ["구분", "청구항목", "산정기준", "공급가액"]
    ws.append(head)
    hr = ws.max_row
    for c in range(1, 5):
        cell = ws.cell(row=hr, column=c)
        cell.font, cell.fill, cell.border = BOLD, HEAD, BOX
        cell.alignment = Alignment(horizontal="center")
    m = d["month"]
    lines = [("전력", "전력·냉각 사용료", f"{d['kwh']:,} kWh × {p['tariff_krw_per_kwh']}원", m["electricity"], "ELECTRICITY"),
             ("상면", "상면 임차료", f"계약전력 {d['kw']:g}kW × {p['rack_krw_per_kw_month']:,}원", m["rack"], "RACK_FACILITY"),
             ("네트워크", "전용 회선", "2회선 월 정액", m["network"], "NETWORK_STORAGE")]
    key = []
    for grp, label, basis, amt, item in lines:
        ws.append([grp, label, basis, amt])
        key.append({"label": label, "role": "COST", "item_type": item, "period": "MONTH", "amount": amt})
    for label, amt, role in [("공급가액 합계", d["month_total"], "SUBTOTAL"), ("부가세", d["vat"], "TAX"),
                             ("당월 청구금액", d["month_total"] + d["vat"], "TOTAL")]:
        ws.append(["", label, "", amt])
        ws.cell(row=ws.max_row, column=2).font = BOLD
        key.append({"label": label, "role": role, "item_type": None, "period": None, "amount": amt})
    for r in ws.iter_rows(min_row=hr + 1, max_row=ws.max_row):
        r[3].number_format = "#,##0"
    ws.append([])
    ws.append(["납부기한 2026.12.10 · 문의 시설운영팀"])
    for col, w in zip("ABCD", (12, 22, 32, 16)):
        ws.column_dimensions[col].width = w
    wb.save(path)
    return key


def main() -> None:
    d = derive(P)
    mds.register_fonts()
    mds.LOGO, mds.DATE = None, "2026.11.30"
    mds.REVIEW = "GPU 사업 원가 검토 · 정상 시나리오(가상)"
    OUT.mkdir(exist_ok=True)
    (OUT / "단일청구서").mkdir(exist_ok=True)
    for doc in docs(P, d):
        mds.draw_doc(doc, OUT / doc["file"])
        print("wrote", doc["file"])
    bill = OUT / "단일청구서" / "bill_baseline_h100_32_krw.xlsx"
    lines = bill_xlsx(P, d, bill)
    print("wrote", bill.relative_to(OUT))
    a = d["annual"]
    key = {
        "_note": "정상 시나리오(가상) 기준표 칸 정답과 기대 결과. 금액은 원(KRW), 달러 값은 USD/GPU·시간. 금리는 원가에 넣지 않음.",
        "assumptions": P,
        "cells": {"acquisition": d["acq"], "gpu_model": P["gpu_model"], "gpu_count": d["gpus"],
                  "electricity": a["electricity"], "rack": a["rack"], "network": a["network"],
                  "depreciation_years": P["depreciation_years"], "operations": d["operations"], "utilization": d["util"],
                  "fx_krw_per_usd": P["fx"], "target_rate": P["target_rate"], "pricing_method": "REVENUE_MARGIN"},
        "plan": {"plan_annual_cost": round(d["annual_cost"]), "plan_hourly_cost": round(d["hourly"]),
                 "plan_price": round(d["price"]), "plan_price_usd": round(d["price_usd"], 2)},
        "expected": {"hourly_cost_usd": round(d["hourly_usd"], 4), "price_usd": round(d["price_usd"], 4),
                     "shares": {g: round(v, 4) for g, v in d["shares"].items()}, "ref_shares": REF_SHARES,
                     "market": P["market"], "breakeven_utilization": round(d["util"] * (1 - P["target_rate"]), 4)},
        "bill": {"file": bill.name, "lines": lines, "annual": {k: v for k, v in a.items()}},
        "banned": ["솔빛컴퓨팅", "울산시설서비스", "SIM-261130-01", "SIM-OPS-1130", "울산"],
    }
    (OUT / "answer_key.json").write_text(json.dumps(key, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"원가 ${d['hourly_usd']:.3f} · 제안가 ${d['price_usd']:.3f} (시장 ${P['market']['min']}~{P['market']['max']}, "
          f"중앙 ${P['market']['median']}) · 구성비 " + ", ".join(f"{g} {v:.1%}" for g, v in d["shares"].items()))


if __name__ == "__main__":
    main()
