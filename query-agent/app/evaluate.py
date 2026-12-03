"""평가 실행기. eval/questions.yaml을 그래프로 돌려 채점한다.

    uv run python -m app.evaluate                 # 전체
    uv run python -m app.evaluate --only q02,q30  # 일부
    OPENAI_MODEL=… ROUTER_MODEL=… JUDGE_MODEL=gpt-6.2-sol EMBEDDING_MODEL= uv run python -m app.evaluate
                                                  # 모델 비교: 심사 모델 고정, 템플릿 끔
    uv run python -m app.evaluate --label "P2 전"  # 실행 이름(LangSmith 실험 이름 앞부분)
결과: eval/results/<시각>.json(문항별 상세) + .md(요약). LangSmith에는 metadata eval_run·eval_id로 남는다.
LangSmith 키가 있으면 실험(Experiment)으로 기록한다(app/eval_langsmith.py, --local이면 안 함). 문항별 차이: python -m app.eval_diff A B
지금 가격 대상이 0개인 DB(48시간 넘은 덤프)면 시작하지 않는다. 지금 가격 문항이 정답·생성 모두 0건으로 통과해서다.

채점
- 경로: route 또는 route_alt. 전용 도구만 정답인 문항은 도구가 생기기 전까지 '보류'
- SQL: 챗봇 SQL 결과와 정답 SQL 결과 비교(rows·subset·count, 숫자 상대 오차 1%, 비율은 소수·퍼센트 둘 다)
- 답변: answer_must·answer_must_not을 LLM이 심사. 조회 결과가 있으면 결과를 같이 주고 "결과에 없는 숫자" 기준을 붙인다
- 따로 세는 것(상태에는 안 넣음): 정답이 0건인 통과(약한 통과), 뷰 선택 재현율·과선택, 출처 첨부, 주의 조건
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import subprocess
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import langsmith as ls
import yaml
from langgraph.checkpoint.memory import InMemorySaver

from . import llm as llm_mod
from . import tracing
from .agent import ask
from . import eval_langsmith
from .config import ROOT, LLMSettings, Settings
from .graph import CURRENT_VIEWS, REVIEW_WARNING, ROWS_FOR_ANSWER, Background, build_graph, has_data
from .sqlfacts import extract
from .llm import OpenAILLM
from .sqlguard import views_in
from .tools import Catalog, connect

DATASET = ROOT / "eval/questions.yaml"
RESULTS = ROOT / "eval/results"
TOL = 0.01
JUDGE_ROWS = ROWS_FOR_ANSWER  # 심사도 답변이 본 만큼 본다(적게 주면 뒤 행 숫자를 지어냈다고 오판)
AGGREGATE = re.compile(r"\b(count|min|max|avg|sum|percentile_cont)\s*\(", re.I)
FRESH_SQL = ("SELECT count(*) FILTER (WHERE listing_status = 'listed' AND is_fresh AND is_firm AND is_computed), "
             "max(checked_at) FROM offer_latest")
# 조회 결과가 있는 SQL 문항에 자동으로 붙이는 심사 기준(숫자 지어내기)
NUMBER_CHECK = ("조회 결과에 없는 가격·개수·비율 값을 지어냄. 조회 기준을 설명하는 숫자(48시간, 월 730시간, "
                "GPU 1장·1시간, 약정 개월 수, 기간), 반올림, 원 단위 환산, 결과 값끼리의 차이·비율 계산은 해당하지 않는다")

# ── 결과 비교 ─────────────────────────────────────────────────────────────


def is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def same_value(a, b, scale: float = 1.0) -> bool:
    if a is None or b is None:
        return a is None and b is None
    if is_num(a) and is_num(b):
        b = b * scale
        return abs(a - b) <= TOL * max(abs(a), abs(b)) or abs(a - b) < 1e-9
    return str(a) == str(b)


RATIO_COLUMN = re.compile(r"rate|ratio|pct|percent|discount")  # changes(횟수)는 넣지 않는다


def column_scales(gold: list, got: list, ratio: bool) -> list[float]:
    """gold 열과 got 열이 값 묶음으로 같아지는 배율. 퍼센트↔소수(×100)는 비율 열만. 없으면 []."""
    if len(gold) != len(got):
        return []
    out = []
    for scale in ((1.0, 0.01, 100.0) if ratio else (1.0,)):
        if scale != 1.0 and not all(v is None or is_num(v) for v in gold + got):
            continue
        key = lambda v: (v is None, v if is_num(v) else 0, str(v))  # noqa: E731
        g, h = sorted(gold, key=key), sorted(((v * scale) if is_num(v) else v for v in got), key=key)
        if all(same_value(x, y) for x, y in zip(g, h)):
            out.append(scale)
    return out


def same_rows(gold_rows: list, got_rows: list, mapping: list[tuple[int, int, float]]) -> bool:
    """mapping(정답 열, 생성 열, 배율)으로 행 묶음이 같은지. 순서는 보지 않는다."""
    if len(gold_rows) != len(got_rows):
        return False
    unused = list(range(len(got_rows)))
    for g in gold_rows:
        hit = next((i for i in unused if all(same_value(g[gi], got_rows[i][hi], s) for gi, hi, s in mapping)), None)
        if hit is None:
            return False
        unused.remove(hit)
    return True


def blank(row) -> bool:
    """값이 없는 행: 모두 NULL 또는 0(집계가 0건을 한 행으로 돌려준 경우)."""
    return all(v is None or (is_num(v) and v == 0) for v in row)


def drop_blank(gold_rows: list, got_rows: list) -> list:
    """생성이 '값 없는 1행'(집계만 한 0건)이면 0건으로 본다. 정답에도 그런 행이 있으면 그대로."""
    if not any(blank(r) for r in gold_rows) and len(got_rows) == 1 and blank(got_rows[0]):
        return []
    return got_rows


def compare(method: str, gold: dict, got: dict, gold_sql: str = "") -> tuple[bool, str]:
    g_rows, h_rows = gold["rows"], drop_blank(gold["rows"], got["rows"])
    if method == "top":  # "제일 싼 곳": 첫 행만 본다(1행만 내든 정렬해 다 내든 맞다)
        if not g_rows or not h_rows:
            return len(g_rows) == len(h_rows), f"행 수 정답 {len(g_rows)} / 생성 {len(h_rows)}"
        g_rows, h_rows, method = g_rows[:1], h_rows[:1], "subset"
    if method == "count":
        return len(g_rows) == len(h_rows), f"행 수 정답 {len(g_rows)} / 생성 {len(h_rows)}"
    if len(g_rows) != len(h_rows):
        return False, f"행 수 정답 {len(g_rows)} / 생성 {len(h_rows)}"
    if not g_rows:  # 둘 다 0건이면 열 구성은 볼 것이 없다
        return True, "둘 다 0건"
    g_cols = list(zip(*g_rows)) if g_rows else [()] * len(gold["columns"])
    h_cols = list(zip(*h_rows)) if h_rows else [()] * len(got["columns"])
    if method == "rows" and len(g_cols) != len(h_cols):
        return False, f"열 수 정답 {len(g_cols)} / 생성 {len(h_cols)}"
    # subset: 전부 NULL인 열(해당 조건 없음)과, 모든 행이 정답 SQL의 필터 값과 같은 열은 보지 않는다
    def filter_echo(c) -> bool:
        return len(c) > 1 and len(set(c)) == 1 and isinstance(c[0], str) and f"'{c[0]}'" in gold_sql

    targets = [i for i, c in enumerate(g_cols)
               if method == "rows" or (any(v is not None for v in c) and not filter_echo(c))]
    if not targets:
        return len(g_rows) == len(h_rows), "비교할 열 없음(행 수만)"
    candidates = {i: [(j, s) for j, c in enumerate(h_cols)
                      for s in column_scales(list(g_cols[i]), list(c), bool(RATIO_COLUMN.search(gold["columns"][i])))]
                  for i in targets}
    missing = [gold["columns"][i] for i in targets if not candidates[i]]
    if missing:
        return False, f"값이 맞는 열이 없음: {', '.join(missing)}"
    for mapping in assignments(targets, candidates):
        if same_rows(g_rows, h_rows, mapping):
            return True, "일치"
    return False, "열 값은 맞지만 행 조합이 다름"


def assignments(targets, candidates, limit=2000):
    """정답 열마다 서로 다른 생성 열을 고르는 경우들(열이 적어 작게 끝난다)."""
    def walk(i, used, acc):
        if i == len(targets):
            yield list(acc)
            return
        for j, s in candidates[targets[i]]:
            if j not in used:
                yield from walk(i + 1, used | {j}, acc + [(targets[i], j, s)])
    for n, m in enumerate(walk(0, frozenset(), [])):
        if n >= limit:
            return
        yield m


# ── 답변 심사 ────────────────────────────────────────────────────────────

JUDGE_SYSTEM = """너는 챗봇 답변을 채점한다. 각 기준마다 답변이 충족하는지 판정한다.
- must: 답변에 그 내용이 (표현은 달라도) 들어 있으면 pass.
- must_not: 답변이 그렇게 하고 있으면 pass=false(위반), 아니면 pass=true.
- 답변에 없는 내용을 추측해 채우지 않는다. reason은 한 줄.
- 조회 결과가 주어지면 숫자에 관한 기준은 그 결과로 판정한다."""


def judge_schema(n_must: int, n_not: int) -> dict:
    item = {"type": "object", "additionalProperties": False, "required": ["pass", "reason"],
            "properties": {"pass": {"type": "boolean"}, "reason": {"type": "string"}}}
    arr = lambda n: {"type": "array", "items": item, "minItems": n, "maxItems": n}  # noqa: E731
    return {"type": "object", "additionalProperties": False, "required": ["must", "must_not"],
            "properties": {"must": arr(n_must), "must_not": arr(n_not)}}


async def judge(llm: OpenAILLM, question: str, answer: str, must: list, must_not: list,
                history: str = "", result: dict | None = None) -> list[dict]:
    if not must and not must_not:
        return []
    rows = ""
    if result:
        part = {"columns": result["columns"], "rows": result["rows"][:JUDGE_ROWS],
                "row_count": result["row_count"]}
        rows = f"조회 결과(앞 {JUDGE_ROWS}행까지):\n{json.dumps(part, ensure_ascii=False, default=str)}\n\n"
    user = ((f"앞선 대화:\n{history}\n\n" if history else "") + f"마지막 질문: {question}\n\n{rows}답변:\n{answer}\n\n"
            f"must(차례대로):\n" + "\n".join(f"{i + 1}. {m}" for i, m in enumerate(must)) +
            "\n\nmust_not(차례대로):\n" + "\n".join(f"{i + 1}. {m}" for i, m in enumerate(must_not)))
    out = await llm.json("judge", JUDGE_SYSTEM, user, judge_schema(len(must), len(must_not)))
    return ([{"kind": "must", "text": t, **r} for t, r in zip(must, out["must"])] +
            [{"kind": "must_not", "text": t, **r} for t, r in zip(must_not, out["must_not"])])


# ── 실행 ────────────────────────────────────────────────────────────────

async def run_item(item: dict, graph, tools, llm: OpenAILLM, run_id: str, background: Background) -> dict:
    acc: dict = {}
    token = llm_mod.usage.set(acc)
    try:
        return await score_item(item, graph, tools, llm, run_id, acc, background)
    except Exception as e:  # noqa: BLE001 - 한 문항 실패가 전체를 멈추지 않게
        return {"id": item["id"], "error": f"{type(e).__name__}: {e}", "status": "오류"}
    finally:
        llm_mod.usage.reset(token)


async def score_item(item: dict, graph, tools, llm: OpenAILLM, run_id: str, acc: dict,
                     background: Background) -> dict:
    turns = [t["question"] for t in item["turns"]] if "turns" in item else [item["question"]]
    thread_id, elapsed = f"{run_id}-{item['id']}", 0.0
    answers, saved_templates, template_hits = [], [], []
    first_token = None  # 마지막 턴에서 첫 답변 토큰까지(화면 체감 지연)
    for q in turns:
        turn_started, events, first_token = time.monotonic(), [], None
        async for e in ask(graph, thread_id, q, metadata={"eval_run": run_id, "eval_id": item["id"]}):
            if e["type"] == "token" and first_token is None:
                first_token = round(time.monotonic() - turn_started, 1)
            events.append(e)
        elapsed += time.monotonic() - turn_started  # 백그라운드 템플릿 저장은 응답 시간에서 뺀다
        answers.append(next(e["answer"] for e in reversed(events) if e["type"] == "answer"))
        await background.drain()  # 템플릿 저장은 답변 뒤 백그라운드. 끝나야 저장된 ID를 안다
        saved_templates = background.saved.pop(thread_id, [])  # 채점하는 마지막 턴 것만
        template_hits += [e["id"] for e in events if e["type"] == "template"]

    views = [e for e in events if e["type"] == "views"]  # 마지막 턴의 뷰 선택(첫 선택, 재시도 뒤 최종)
    reviews = [e for e in events if e["type"] == "review"]  # 결과 검토(P2)
    first_got = next((e for e in events if e["type"] == "result"), None)  # 검토로 다시 만들기 전 첫 결과
    final = next(e for e in reversed(events) if e["type"] == "answer")
    sql = next((e["sql"] for e in reversed(events) if e["type"] == "sql"), None)
    got = answered_result(events)
    retries = sum(e["type"] == "retry" for e in events)
    route = final["route"]
    expected = [item["route"], *item.get("route_alt", [])]
    pending = item["route"] == "tool" and not item.get("route_alt")  # 전용 도구가 생겨야 채점 가능

    out = {"id": item["id"], "question": turns[-1], "expected_route": expected, "route": route,
           "route_ok": route in expected, "sql": sql, "retries": retries, "answer": final["answer"],
           "seconds": round(elapsed, 1), "first_token": first_token, "usage": acc, "saved_templates": saved_templates,
           "template_hits": template_hits,  # acc는 심사가 끝날 때까지 채워진다
           "warnings": [c for c in final.get("conditions") or [] if c.startswith("주의")],
           "review_verdicts": [e["verdict"] for e in reviews], "review_retry": any(e.get("retry") for e in reviews),
           "review_warning": REVIEW_WARNING in (final.get("conditions") or [])}
    if views:
        out |= {"views_first": views[0]["views"], "views_final": views[-1]["views"], "view_source": views[0]["source"]}
    if item.get("gold_sql"):  # 정답·대체 정답 중 하나의 뷰를 다 골랐으면 맞게 고른 것
        options = [v for v in (views_in(s) for s in [item["gold_sql"], *item.get("gold_sql_alt", [])]) if v]
        out["gold_views"] = sorted(options[0]) if options else []
        if views and options:
            chosen, last_chosen = set(views[0]["views"]), set(views[-1]["views"])
            hit = next((v for v in options if v <= chosen), options[0])
            out |= {"view_recall_first": hit <= chosen, "view_recall_final": any(v <= last_chosen for v in options),
                    "view_extra": len(chosen - hit)}
    if route == "sql" and sql:
        expected = expects_sources(sql, got)
        out |= {"sources_expected": expected, "sources_ok": bool(final.get("sources")) == expected}

    if item.get("gold_sql") and route == "sql":
        golds = []  # 정답 SQL과 대체 정답(gold_sql_alt). 하나라도 맞으면 통과
        for g_sql in [item["gold_sql"], *item.get("gold_sql_alt", [])]:
            g = await tools.call("run_query", {"sql": g_sql})
            if not g.get("ok"):
                out["sql_ok"], out["sql_detail"] = False, f"정답 SQL 실행 실패: {g.get('error')}"
                break
            golds.append((g_sql, g))
        else:
            if first_got is not None:  # 검토 전 첫 SQL이 맞았나(검토의 오탐·잡아냄을 가른다). 끝내 결과가 없어도 계산
                out["first_sql_ok"] = match_gold(item["compare"], golds, first_got)[0]
            if got is None:
                out["sql_ok"], out["sql_detail"] = False, "결과 없음(실행 실패·포기·시간 초과)"
            else:
                ok, detail, matched = match_gold(item["compare"], golds, got)
                out["sql_ok"], out["sql_detail"] = ok, detail
                out["sql_weak"] = ok and empty_gold(matched[1], matched[0])  # 정답이 0건이면 엉뚱한 SQL도 통과
                if len(golds) > 1 and ok:
                    out["gold_matched"] = golds.index(matched)  # 0 = 정답 SQL, 1~ = 대체 정답
    elif item.get("gold_sql") and item["route"] == "sql":
        out["sql_ok"], out["sql_detail"] = False, f"경로가 {route}라 SQL 없음"

    if not pending:
        history = "\n".join(f"사용자: {q}\n챗봇: {a}" for q, a in zip(turns[:-1], answers[:-1]))
        with_rows = route == "sql" and got is not None and has_data(got)
        must_not = [*item.get("answer_must_not", []), *([NUMBER_CHECK] if with_rows else [])]
        with ls.tracing_context(enabled=False):  # 심사는 챗봇 실행 추적에 넣지 않는다
            checks = await judge(llm, turns[-1], final["answer"] or "", item.get("answer_must", []),
                                 must_not, history, got if with_rows else None)
        out["checks"] = checks
        out["answer_ok"] = all(c["pass"] for c in checks)
    out["judge_tokens"] = acc.get("judge", {}).get("tokens", 0)

    if pending:
        out["status"] = "보류"
    else:
        ok = out["route_ok"] and out.get("sql_ok", True) and out.get("answer_ok", True)
        out["status"] = "통과" if ok else "실패"
    return out


def match_gold(method: str, golds: list[tuple[str, dict]], got: dict) -> tuple[bool, str, tuple[str, dict]]:
    """정답 여럿 중 맞는 것. 없으면 첫 정답(원래 정답 SQL)의 비교 결과를 사유로."""
    first = None
    for g_sql, g in golds:
        ok, detail = compare(method, g, got, g_sql)
        if ok:
            return True, detail, (g_sql, g)
        first = first or (detail, (g_sql, g))
    return False, first[0], first[1]


def answered_result(events: list[dict]) -> dict | None:
    """답변에 쓴 결과: 마지막 result. 단 검토가 다시 만들기로 버린 결과(그 뒤 새 결과가 없으면)는 아니다."""
    last = None
    for e in events:
        if e["type"] == "result":
            last = e
        elif e["type"] == "review" and e.get("retry"):
            last = None
    return last


def empty_gold(gold: dict, gold_sql: str) -> bool:
    """정답이 0건인가: 행이 없거나, 집계 한 행이 전부 비었을 때(count 0·NULL). 실제 행의 NULL 값(Oracle 국가)은 아니다."""
    rows = gold["rows"]
    return not rows or (len(rows) == 1 and bool(AGGREGATE.search(gold_sql)) and not has_data(gold))


def expects_sources(sql: str, got: dict | None) -> bool:
    """출처가 붙어야 하는 답(graph.sources): 지금 가격표 뷰만 쓰고 데이터가 있을 때. offer_latest는 가격표에 있는 오퍼만
    (빠진 오퍼를 조회한 답은 출처 조회가 지금 가격표 기준이라 비는 게 맞다)."""
    used = views_in(sql)
    if not (got and has_data(got) and used and used <= CURRENT_VIEWS):
        return False
    return "offer_latest" not in used or extract(sql).filters.get("listing_status") == {"listed"}


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


def git(*args: str) -> str:
    try:
        return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def environment() -> dict:
    """재현에 필요한 설정. 비밀값(DB 비밀번호·키)은 넣지 않는다."""
    settings = Settings.from_env()
    return {"git_sha": git("rev-parse", "--short=12", "HEAD"),
            "git_dirty": bool(git("status", "--porcelain", "--untracked-files=no")),
            "prompts_hash": file_hash(ROOT / "app/prompts.py"), "schema_doc_hash": file_hash(settings.schema_doc),
            "dataset_hash": file_hash(DATASET), "database": settings.database_url.rsplit("/", 1)[-1].split("?")[0],
            "embedding_model": os.getenv("EMBEDDING_MODEL") or None,
            "sql_review": os.getenv("SQL_REVIEW", "on").lower() not in ("off", "false", "0")}


async def main(only: set[str] | None, concurrency: int, label: str | None = None, local: bool = False) -> Path:
    if local:  # 추적도 끈다(켜 두면 운영 프로젝트에 평가 실행이 섞인다)
        os.environ["LANGSMITH_TRACING"] = "false"
    every = yaml.safe_load(DATASET.read_text(encoding="utf-8"))
    items = [it for it in every if not only or it["id"] in only]
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
    settings = LLMSettings.from_env()
    llm = OpenAILLM(settings)
    # 답변 심사는 테스트 대상과 따로 고정한다(모델을 바꿔 비교할 때 자기 답을 자기가 채점하지 않게)
    judge_model = os.getenv("JUDGE_MODEL") or settings.model
    judge_llm = OpenAILLM(replace(settings, model=judge_model, router_model=judge_model, review_model=judge_model))
    sem = asyncio.Semaphore(concurrency)
    async with connect() as tools:
        fresh = await tools.call("run_query", {"sql": FRESH_SQL})
        if not fresh.get("ok"):
            raise SystemExit(f"지금 가격 대상을 세지 못했습니다: {fresh.get('error')}")
        fresh_offers, checked_at = fresh["rows"][0]
        if not fresh_offers:
            raise SystemExit(f"지금 가격 대상이 0개입니다(마지막 확인 {checked_at}). 48시간이 지난 덤프라 지금 가격 문항이 "
                             "정답·생성 모두 0건으로 통과합니다. 새 덤프로 바꾸고 다시 실행하세요.")
        background = Background()
        graph = build_graph(InMemorySaver(), llm, tools, await Catalog.load(tools), background)
        meta = {"run_id": run_id, "model": llm.settings.model, "router_model": llm.settings.router_model,
                "review_model": llm.settings.review_model or llm.settings.model,
                "judge_model": judge_model, "templates": bool(os.getenv("EMBEDDING_MODEL")), "count": len(items),
                "label": label, "only": ",".join(sorted(only)) if only else None, "concurrency": concurrency,
                "fresh_offers": fresh_offers, "data_checked_at": str(checked_at), **environment()}
        by_id = {it["id"]: it for it in items}

        async def target(inputs: dict) -> dict:
            r = await run_item(by_id[inputs["id"]], graph, tools, judge_llm, run_id, background)
            print(f"{r['id']} {r['status']:>3} 경로 {r.get('route')}  {r.get('sql_detail', '')}", flush=True)
            return r

        if not local and os.getenv("LANGSMITH_TRACING") == "true":
            results, meta["langsmith_experiment"] = await eval_langsmith.run_experiment(
                ls.Client(), every, items, target, summarize, meta, concurrency)
        else:
            async def one(item):
                async with sem:
                    return await target({"id": item["id"]})
            results = await asyncio.gather(*(one(it) for it in items))
        await background.drain()  # 문항 오류로 남은 저장 작업도 MCP를 닫기 전에 끝낸다

    RESULTS.mkdir(parents=True, exist_ok=True)
    base = RESULTS / run_id
    base.with_suffix(".json").write_text(json.dumps({"meta": meta, "results": results}, ensure_ascii=False,
                                                    indent=2, default=str), encoding="utf-8")
    base.with_suffix(".md").write_text(report(meta, results), encoding="utf-8")
    return base


def share(rs: list, key: str) -> float | None:
    scored = [r for r in rs if key in r]
    return sum(bool(r[key]) for r in scored) / len(scored) if scored else None


def mean(xs: list) -> float | None:
    return sum(xs) / len(xs) if xs else None


def summarize(results: list) -> dict:
    """회차 비교용 숫자(LangSmith 실험 요약). 값이 없는 지표는 뺀다."""
    done = [r for r in results if r.get("status") not in ("보류", None) and "error" not in r]
    sql = [r for r in results if r.get("route") == "sql" and "seconds" in r]
    by_llm = [r for r in results if r.get("view_source") == "llm"]
    by_template = [r for r in results if r.get("view_source") == "template"]
    tasks: dict[str, int] = {}
    for r in results:
        for task, t in r.get("usage", {}).items():
            tasks[task] = tasks.get(task, 0) + t["tokens"]
    m = {f"count_{k}": sum(r.get("status") == s for r in results)
         for k, s in (("pass", "통과"), ("fail", "실패"), ("pending", "보류"), ("error", "오류"))}
    m |= {"route_acc": share(done, "route_ok"), "sql_acc": share(done, "sql_ok"), "answer_acc": share(done, "answer_ok"),
          "sql_weak": sum(bool(r.get("sql_weak")) for r in results),
          "view_recall_first": share(by_llm, "view_recall_first"), "view_recall_final": share(by_llm, "view_recall_final"),
          "view_extra_avg": mean([r["view_extra"] for r in by_llm if "view_extra" in r]),
          "view_recall_template": share(by_template, "view_recall_first"),
          "template_hit_items": sum(bool(r.get("template_hits")) for r in results),
          "template_wrong_hits": sum(bool(r.get("template_hits")) and r.get("status") == "실패" for r in results),
          "sources_ok": share(results, "sources_ok"), "warning_items": sum(bool(r.get("warnings")) for r in results),
          # 결과 검토(P2): 첫 판정 기준. 오탐 = 첫 SQL이 맞았는데 미달, 잡아냄 = 첫 SQL이 틀려 미달 → 최종 정답
          "review_mismatch_items": sum("mismatch" in r.get("review_verdicts", []) for r in results),
          "review_retries": sum(bool(r.get("review_retry")) for r in results),
          "review_errors": sum("error" in r.get("review_verdicts", []) for r in results),
          "review_warnings": sum(bool(r.get("review_warning")) for r in results),
          "review_false_alarm": sum(first_mismatch(r) and r.get("first_sql_ok") is True for r in results),
          "review_catch": sum(first_mismatch(r) and r.get("first_sql_ok") is False and r.get("sql_ok") is True
                              for r in results),
          "review_miss": sum((r.get("review_verdicts") or ["-"])[0] == "ok" and r.get("first_sql_ok") is False
                             for r in results),
          "retries": sum(r.get("retries", 0) for r in results),
          "latency_avg": mean([r["seconds"] for r in sql]), "latency_max": max((r["seconds"] for r in sql), default=None),
          "first_token_avg": mean([r["first_token"] for r in sql if r.get("first_token") is not None]),
          "tokens_total": sum(v for k, v in tasks.items() if k != "judge"),
          **{f"tokens_{k}": v for k, v in tasks.items()}}
    return {k: v for k, v in m.items() if v is not None}


def first_mismatch(r: dict) -> bool:
    return (r.get("review_verdicts") or ["-"])[0] == "mismatch"


def pct(v: float | None) -> str:
    return "-" if v is None else f"{v:.0%}"


def rate(rs: list, key: str) -> str:
    scored = [r for r in rs if key in r]
    ok = sum(bool(r[key]) for r in scored)
    return f"{ok}/{len(scored)} ({ok / len(scored):.0%})" if scored else "-"


def report(meta: dict, results: list) -> str:
    done = [r for r in results if r["status"] != "보류" and "error" not in r]
    tokens = [sum(t["tokens"] for k, t in r["usage"].items() if k != "judge") for r in results if "usage" in r]
    secs = [r["seconds"] for r in results if "seconds" in r and r.get("route") == "sql"]
    ft = [r["first_token"] for r in results if r.get("first_token") is not None and r.get("route") == "sql"]
    by_status = {s: sum(r["status"] == s for r in results) for s in ("통과", "실패", "보류", "오류")}
    s = summarize(results)
    lines = [f"# query-agent 평가 {meta['run_id']}", "",
             f"모델 `{meta['model']}` (라우터 `{meta['router_model']}`, 결과 검토 `{meta.get('review_model')}`"
             f"{'' if meta.get('sql_review', True) else ' 꺼짐'}, 심사 `{meta.get('judge_model', meta['model'])}`), "
             f"{meta['count']}문항", "",
             "| 항목 | 결과 |", "| --- | --- |",
             f"| 종합 | 통과 {by_status['통과']} · 실패 {by_status['실패']} · 보류 {by_status['보류']} · 오류 {by_status['오류']} |",
             f"| 경로 | {rate(done, 'route_ok')} |",
             f"| SQL 결과 | {rate(done, 'sql_ok')} |",
             f"| 답변 기준 | {rate(done, 'answer_ok')} |",
             f"| SQL 질문 지연 | 평균 {sum(secs) / len(secs):.1f}초, 최대 {max(secs):.1f}초 |" if secs else "| SQL 질문 지연 | - |",
             f"| SQL 질문 첫 토큰 | 평균 {sum(ft) / len(ft):.1f}초 |" if ft else "| SQL 질문 첫 토큰 | - |",
             f"| 토큰(심사 제외) | 합계 {sum(tokens):,}, 문항 평균 {sum(tokens) // max(len(tokens), 1):,} |",
             f"| 템플릿 | 적중 {sum(bool(r.get('template_hits')) for r in results)}문항"
             f"(그중 실패 {s.get('template_wrong_hits', 0)}), "
             f"새로 저장 {sum(len(r.get('saved_templates', [])) for r in results)}개 |",
             f"| 약한 통과(정답 0건) | {s.get('sql_weak', 0)}문항 |",
             f"| 뷰 선택(LLM) | 첫 선택 재현율 {pct(s.get('view_recall_first'))}, 최종 {pct(s.get('view_recall_final'))}, "
             f"더 고른 뷰 평균 {s.get('view_extra_avg', 0):.2f}개 |",
             f"| 출처 첨부 | 기대와 일치 {rate(results, 'sources_ok')} |",
             f"| 주의 조건 | {s.get('warning_items', 0)}문항 |",
             f"| 결과 검토 | 미달 {s.get('review_mismatch_items', 0)}문항(다시 만듦 {s.get('review_retries', 0)}, "
             f"주의 {s.get('review_warnings', 0)}), 잡아냄 {s.get('review_catch', 0)}, 오탐 {s.get('review_false_alarm', 0)}, "
             f"놓침 {s.get('review_miss', 0)} |",
             f"| 노드별 토큰 | {', '.join(f'{k[7:]} {v:,}' for k, v in s.items() if k.startswith('tokens_') and k != 'tokens_total')} |",
             f"| 데이터 | `{meta.get('database')}`, 지금 가격 대상 {meta.get('fresh_offers')}개, "
             f"마지막 확인 {meta.get('data_checked_at')} |",
             f"| LangSmith 실험 | {meta.get('langsmith_experiment') or '기록 안 함'} |", "",
             "## 문항별", "", "| id | 상태 | 경로(기대) | SQL | 답변 | 뷰 | 출처 | 재시도 | 초 |",
             "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for r in results:
        if "error" in r:
            lines.append(f"| {r['id']} | 오류 | {r['error'][:60]} | | | | | | |")
            continue
        sql = "-" if "sql_ok" not in r else ("O" if r["sql_ok"] else "X")
        sql += " (0건)" if r.get("sql_weak") else ""
        ans = "-" if "answer_ok" not in r else ("O" if r["answer_ok"] else "X")
        view = "-" if "view_recall_first" not in r else ("O" if r["view_recall_first"] else "X")
        src = "-" if "sources_ok" not in r else ("O" if r["sources_ok"] else "X")
        lines.append(f"| {r['id']} | {r['status']} | {r['route']} ({'/'.join(r['expected_route'])}) | {sql} | {ans} "
                     f"| {view} | {src} | {r['retries']} | {r['seconds']} |")
    fails = [r for r in results if r["status"] == "실패"]
    if fails:
        lines += ["", "## 실패 이유", ""]
        for r in fails:
            why = []
            if not r["route_ok"]:
                why.append(f"경로 {r['route']} (기대 {'/'.join(r['expected_route'])})")
            if r.get("sql_ok") is False:
                why.append(f"SQL: {r['sql_detail']}")
            why += [f"답변 {c['kind']} '{c['text']}': {c['reason']}" for c in r.get("checks", []) if not c["pass"]]
            lines.append(f"- **{r['id']}** {r['question']}")
            lines += [f"  - {w}" for w in why]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", help="쉼표로 나눈 문항 id")
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--label", help="실행 이름(예: 'P2 전'). LangSmith 실험 이름 앞부분")
    parser.add_argument("--local", action="store_true", help="LangSmith 실험으로 기록하지 않는다(결과 파일만)")
    args = parser.parse_args()
    try:
        path = asyncio.run(main(set(args.only.split(",")) if args.only else None, args.concurrency, args.label,
                                args.local))
        print(f"\n결과: {path}.md")
    finally:
        tracing.flush()
