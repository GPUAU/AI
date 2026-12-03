"""평가를 LangSmith 실험(Experiment)으로 기록한다. LangSmith 키가 있으면 evaluate.py가 이 경로로 돈다.

- 데이터셋: eval/questions.yaml이 원본이다. 실행할 때마다 LangSmith 데이터셋(query-agent-eval)을 yaml에 맞춘다
  (바뀐 문항만 고치고, 없어진 문항은 지운다). 멘토 예시 질문(faq 번호가 있는 문항)은 split "mentor".
- 실행: aevaluate가 문항마다 target(그래프 실행 + 채점)을 부른다. 문항의 실행 추적이 실험에 붙어
  화면에서 문항 → 프롬프트·SQL·토큰으로 바로 간다. 평가 추적은 운영 프로젝트(gpuau-query-agent)에 섞이지 않는다.
- 점수: 문항별 feedback(pass·경로·SQL·답변·뷰·출처·약한 통과), 실험 요약(summarize의 숫자).
"""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable

DATASET = os.getenv("EVAL_DATASET") or "query-agent-eval"
OUTPUT_KEYS = ("route", "route_alt", "gold_sql", "gold_sql_alt", "compare", "answer_must", "answer_must_not")
FEEDBACK_KEYS = ("route_ok", "sql_ok", "answer_ok", "view_recall_first", "sources_ok", "sql_weak", "first_sql_ok",
                 "review_retry", "review_warning")


def example_fields(item: dict) -> dict:
    """yaml 문항 → LangSmith 예제. inputs는 실행에, outputs는 기대값(채점 기준)."""
    turns = [t["question"] for t in item["turns"]] if "turns" in item else [item["question"]]
    return {"inputs": {"id": item["id"], "turns": turns},
            "outputs": {k: item[k] for k in OUTPUT_KEYS if k in item},
            "metadata": {"id": item["id"], "faq": item.get("faq")},
            "split": "mentor" if item.get("faq") else "base"}


def sync_dataset(client, items: list[dict]) -> dict[str, object]:
    """데이터셋을 yaml 전체에 맞추고 문항 id → 예제를 돌려준다. 같은 문항은 그대로 둔다(버전이 늘지 않게)."""
    if not client.has_dataset(dataset_name=DATASET):
        client.create_dataset(DATASET, description="query-agent 평가 문항(원본: query-agent/eval/questions.yaml)")
    dataset = client.read_dataset(dataset_name=DATASET)
    existing = {(e.metadata or {}).get("id"): e for e in client.list_examples(dataset_id=dataset.id)}
    for item in items:
        want = example_fields(item)
        e = existing.pop(item["id"], None)
        if e is None:
            client.create_example(dataset_id=dataset.id, **want)
        elif (e.inputs != want["inputs"] or (e.outputs or {}) != want["outputs"]
              or {k: (e.metadata or {}).get(k) for k in want["metadata"]} != want["metadata"]
              or (e.metadata or {}).get("dataset_split") != [want["split"]]):
            client.update_example(e.id, **want)
    for e in existing.values():  # yaml에서 지운 문항
        client.delete_example(e.id)
    return {(e.metadata or {}).get("id"): e for e in client.list_examples(dataset_id=dataset.id)}


def feedback(run, example) -> dict:
    """문항별 점수. 계산은 target이 이미 했고 여기서는 옮기기만 한다. 없는 항목은 내지 않는다."""
    out = run.outputs or {}
    why = [c["text"][:60] for c in out.get("checks", []) if not c["pass"]]
    results = [{"key": "pass", "score": int(out.get("status") == "통과"),
                "comment": out.get("status", "오류") + (f" — {out['sql_detail']}" if out.get("sql_detail") else "")
                + (f" / 답변: {'; '.join(why)}" if why else "")}]
    results += [{"key": k, "score": int(bool(out[k]))} for k in FEEDBACK_KEYS if out.get(k) is not None]
    return {"results": results}


def summary_scores(metrics: dict) -> list[dict]:
    """LangSmith 점수는 ±99999까지라 토큰은 천 단위(ktokens_)로 낸다. 하나라도 넘으면 요약 전체가 빠진다."""
    return [{"key": "k" + k, "score": round(v / 1000, 1)} if k.startswith("tokens_") else {"key": k, "score": v}
            for k, v in metrics.items()]


def summary(summarize: Callable[[list], dict]):
    def evaluator(runs, examples) -> dict:
        return {"results": summary_scores(summarize([r.outputs or {} for r in runs]))}
    return evaluator


def backfill_summary(client, experiment: str, results: list, summarize: Callable[[list], dict]) -> int:
    """요약 기록이 실패한 실험에 결과 파일로 요약 점수를 다시 붙인다."""
    project = client.read_project(project_name=experiment)
    scores = summary_scores(summarize(results))
    for s in scores:
        client.create_feedback(run_id=None, project_id=project.id, key=s["key"], score=s["score"])
    return len(scores)


async def run_experiment(client, every: list[dict], items: list[dict], target: Callable[[dict], Awaitable[dict]],
                         summarize: Callable[[list], dict], meta: dict, concurrency: int) -> tuple[list[dict], str]:
    """데이터셋을 yaml 전체(every)에 맞추고 items만 실험으로 돌린다. (문항별 결과, 실험 이름). 결과 순서는 items 순서."""
    from langsmith import aevaluate

    examples = sync_dataset(client, every)
    data = [examples[it["id"]] for it in items]
    exp = await aevaluate(target, data=data, evaluators=[feedback], summary_evaluators=[summary(summarize)],
                          experiment_prefix=meta.get("label") or "eval", metadata=meta,
                          description=f"git {meta.get('git_sha')} · {meta.get('database')}",
                          max_concurrency=concurrency, client=client)
    by_id = {}
    async for row in exp:
        out = row["run"].outputs or {"id": row["example"].inputs["id"], "status": "오류", "error": "출력 없음"}
        by_id[out["id"]] = out
    return [by_id.get(it["id"], {"id": it["id"], "status": "오류", "error": "실행 안 됨"}) for it in items], \
        exp.experiment_name
