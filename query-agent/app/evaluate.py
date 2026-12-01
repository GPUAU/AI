"""평가 실행기. eval/questions.yaml을 그래프로 돌려 채점한다.

    uv run python -m app.evaluate                 # 전체
    uv run python -m app.evaluate --only q02,q30  # 일부
    OPENAI_MODEL=… ROUTER_MODEL=… JUDGE_MODEL=gpt-6.2-sol EMBEDDING_MODEL= uv run python -m app.evaluate
                                                  # 모델 비교: 심사 모델 고정, 템플릿 끔
결과: eval/results/<시각>.json(문항별 상세) + .md(요약). LangSmith에는 metadata eval_run·eval_id로 남는다.

채점
- 경로: route 또는 route_alt. 전용 도구만 정답인 문항은 도구가 생기기 전까지 '보류'
- SQL: 챗봇 SQL 결과와 정답 SQL 결과 비교(rows·subset·count, 숫자 상대 오차 1%, 비율은 소수·퍼센트 둘 다)
- 답변: answer_must·answer_must_not을 LLM이 심사
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import time
from dataclasses import replace
from datetime import datetime
from itertools import permutations
from pathlib import Path

import yaml
from langgraph.checkpoint.memory import InMemorySaver

from . import llm as llm_mod
from . import tracing
from .agent import ask
from .config import ROOT, LLMSettings
from .graph import Background, build_graph
from .llm import OpenAILLM
from .tools import Catalog, connect

DATASET = ROOT / "eval/questions.yaml"
RESULTS = ROOT / "eval/results"
TOL = 0.01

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
- 답변에 없는 내용을 추측해 채우지 않는다. reason은 한 줄."""


def judge_schema(n_must: int, n_not: int) -> dict:
    item = {"type": "object", "additionalProperties": False, "required": ["pass", "reason"],
            "properties": {"pass": {"type": "boolean"}, "reason": {"type": "string"}}}
    arr = lambda n: {"type": "array", "items": item, "minItems": n, "maxItems": n}  # noqa: E731
    return {"type": "object", "additionalProperties": False, "required": ["must", "must_not"],
            "properties": {"must": arr(n_must), "must_not": arr(n_not)}}


async def judge(llm: OpenAILLM, question: str, answer: str, must: list, must_not: list,
                history: str = "") -> list[dict]:
    if not must and not must_not:
        return []
    user = ((f"앞선 대화:\n{history}\n\n" if history else "") + f"마지막 질문: {question}\n\n답변:\n{answer}\n\n"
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

    final = next(e for e in reversed(events) if e["type"] == "answer")
    sql = next((e["sql"] for e in reversed(events) if e["type"] == "sql"), None)
    got = next((e for e in reversed(events) if e["type"] == "result"), None)
    retries = sum(e["type"] == "retry" for e in events)
    route = final["route"]
    expected = [item["route"], *item.get("route_alt", [])]
    pending = item["route"] == "tool" and not item.get("route_alt")  # 전용 도구가 생겨야 채점 가능

    out = {"id": item["id"], "question": turns[-1], "expected_route": expected, "route": route,
           "route_ok": route in expected, "sql": sql, "retries": retries, "answer": final["answer"],
           "seconds": round(elapsed, 1), "first_token": first_token, "usage": acc, "saved_templates": saved_templates,
           "template_hits": template_hits}  # acc는 심사가 끝날 때까지 채워진다

    if item.get("gold_sql") and route == "sql":
        gold = await tools.call("run_query", {"sql": item["gold_sql"]})
        if not gold.get("ok"):
            out["sql_ok"], out["sql_detail"] = False, f"정답 SQL 실행 실패: {gold.get('error')}"
        elif got is None:
            out["sql_ok"], out["sql_detail"] = False, "결과 없음(실행 실패·포기·시간 초과)"
        else:
            out["sql_ok"], out["sql_detail"] = compare(item["compare"], gold, got, item["gold_sql"])
    elif item.get("gold_sql") and item["route"] == "sql":
        out["sql_ok"], out["sql_detail"] = False, f"경로가 {route}라 SQL 없음"

    if not pending:
        history = "\n".join(f"사용자: {q}\n챗봇: {a}" for q, a in zip(turns[:-1], answers[:-1]))
        checks = await judge(llm, turns[-1], final["answer"] or "", item.get("answer_must", []),
                             item.get("answer_must_not", []), history)
        out["checks"] = checks
        out["answer_ok"] = all(c["pass"] for c in checks)
    out["judge_tokens"] = acc.get("judge", {}).get("tokens", 0)

    if pending:
        out["status"] = "보류"
    else:
        ok = out["route_ok"] and out.get("sql_ok", True) and out.get("answer_ok", True)
        out["status"] = "통과" if ok else "실패"
    return out


async def main(only: set[str] | None, concurrency: int) -> Path:
    items = [it for it in yaml.safe_load(DATASET.read_text(encoding="utf-8")) if not only or it["id"] in only]
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
    settings = LLMSettings.from_env()
    llm = OpenAILLM(settings)
    # 답변 심사는 테스트 대상과 따로 고정한다(모델을 바꿔 비교할 때 자기 답을 자기가 채점하지 않게)
    judge_model = os.getenv("JUDGE_MODEL") or settings.model
    judge_llm = OpenAILLM(replace(settings, model=judge_model, router_model=judge_model))
    sem = asyncio.Semaphore(concurrency)
    async with connect() as tools:
        background = Background()
        graph = build_graph(InMemorySaver(), llm, tools, await Catalog.load(tools), background)

        async def one(item):
            async with sem:
                r = await run_item(item, graph, tools, judge_llm, run_id, background)
                print(f"{r['id']} {r['status']:>3} 경로 {r.get('route')}  {r.get('sql_detail', '')}", flush=True)
                return r

        results = await asyncio.gather(*(one(it) for it in items))
        await background.drain()  # 문항 오류로 남은 저장 작업도 MCP를 닫기 전에 끝낸다

    RESULTS.mkdir(parents=True, exist_ok=True)
    base = RESULTS / run_id
    meta = {"run_id": run_id, "model": llm.settings.model, "router_model": llm.settings.router_model,
            "judge_model": judge_model, "templates": bool(os.getenv("EMBEDDING_MODEL")), "count": len(results)}
    base.with_suffix(".json").write_text(json.dumps({"meta": meta, "results": results}, ensure_ascii=False,
                                                    indent=2, default=str), encoding="utf-8")
    base.with_suffix(".md").write_text(report(meta, results), encoding="utf-8")
    return base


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
    lines = [f"# query-agent 평가 {meta['run_id']}", "",
             f"모델 `{meta['model']}` (라우터 `{meta['router_model']}`, 심사 `{meta.get('judge_model', meta['model'])}`), "
             f"{meta['count']}문항", "",
             "| 항목 | 결과 |", "| --- | --- |",
             f"| 종합 | 통과 {by_status['통과']} · 실패 {by_status['실패']} · 보류 {by_status['보류']} · 오류 {by_status['오류']} |",
             f"| 경로 | {rate(done, 'route_ok')} |",
             f"| SQL 결과 | {rate(done, 'sql_ok')} |",
             f"| 답변 기준 | {rate(done, 'answer_ok')} |",
             f"| SQL 질문 지연 | 평균 {sum(secs) / len(secs):.1f}초, 최대 {max(secs):.1f}초 |" if secs else "| SQL 질문 지연 | - |",
             f"| SQL 질문 첫 토큰 | 평균 {sum(ft) / len(ft):.1f}초 |" if ft else "| SQL 질문 첫 토큰 | - |",
             f"| 토큰(심사 제외) | 합계 {sum(tokens):,}, 문항 평균 {sum(tokens) // max(len(tokens), 1):,} |",
             f"| 템플릿 | 적중 {sum(bool(r.get('template_hits')) for r in results)}문항, "
             f"새로 저장 {sum(len(r.get('saved_templates', [])) for r in results)}개 |", "",
             "## 문항별", "", "| id | 상태 | 경로(기대) | SQL | 답변 | 재시도 | 초 |", "| --- | --- | --- | --- | --- | --- | --- |"]
    for r in results:
        if "error" in r:
            lines.append(f"| {r['id']} | 오류 | {r['error'][:60]} | | | | |")
            continue
        sql = "-" if "sql_ok" not in r else ("O" if r["sql_ok"] else "X")
        ans = "-" if "answer_ok" not in r else ("O" if r["answer_ok"] else "X")
        lines.append(f"| {r['id']} | {r['status']} | {r['route']} ({'/'.join(r['expected_route'])}) | {sql} | {ans} "
                     f"| {r['retries']} | {r['seconds']} |")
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
    args = parser.parse_args()
    try:
        path = asyncio.run(main(set(args.only.split(",")) if args.only else None, args.concurrency))
        print(f"\n결과: {path}.md")
    finally:
        tracing.flush()
