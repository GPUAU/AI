"""평가 실행을 MLflow에 기록한다. MLFLOW_TRACKING_URI가 없으면 아무것도 하지 않는다(mlflow를 불러오지도 않음).

    uv sync --extra eval
    MLFLOW_TRACKING_URI=sqlite:///eval/mlflow.db uv run python -m app.evaluate --label "P2 전"
    uv run mlflow ui --backend-store-uri sqlite:///eval/mlflow.db --port 5055
    uv run python -m app.eval_tracking eval/results/20261203-095757.json   # 이미 있는 결과를 기록

평가 실행 1번 = MLflow run 1건. params는 설정(모델·코드·프롬프트·데이터), metrics는 summarize()의 숫자,
artifacts는 문항별 표(questions.json)와 결과 json·md. 문항의 eval_run·eval_id로 LangSmith 추적을 찾는다.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path

from .config import ROOT

log = logging.getLogger("query-agent")

EXPERIMENT = "query-agent-eval"
LOCAL_ARTIFACTS = ROOT / "eval/mlartifacts"  # 로컬(서버 없음)일 때 결과 파일 위치. 없으면 MLflow가 실행 폴더에 mlruns/를 만든다
PARAMS = ("label", "model", "router_model", "judge_model", "templates", "embedding_model", "count", "only",
          "concurrency", "git_sha", "git_dirty", "prompts_hash", "schema_doc_hash", "dataset_hash", "database",
          "fresh_offers", "data_checked_at")
COLUMNS = ("id", "status", "route", "route_ok", "sql_ok", "sql_weak", "answer_ok", "view_source", "views_first",
           "gold_views", "view_recall_first", "sources_ok", "retries", "seconds", "first_token", "template_hits")


def enabled() -> bool:
    return bool(os.getenv("MLFLOW_TRACKING_URI"))


def table(results: list, run_id: str) -> dict[str, list]:
    """문항별 표. 목록 값은 문자열로(표에서 보기 쉽게), 없는 값은 None."""
    def cell(v):
        return ", ".join(map(str, v)) if isinstance(v, list) else v
    out = {c: [cell(r.get(c)) for r in results] for c in COLUMNS}
    out["eval_run"] = [run_id] * len(results)  # LangSmith metadata로 이 문항의 추적을 찾는다
    out["failed_checks"] = ["; ".join(c["text"][:40] for c in r.get("checks", []) if not c["pass"]) or None
                            for r in results]
    return out


def log_run(meta: dict, metrics: dict, results: list, files: list[Path]) -> str | None:
    """MLflow run id. 꺼져 있으면 None. 기록 실패는 평가 결과(json·md)를 막지 않는다."""
    if not enabled():
        return None
    try:
        import mlflow  # 평가에서만 쓴다(운영 이미지에는 없음)

        name = os.getenv("MLFLOW_EXPERIMENT_NAME") or EXPERIMENT
        if mlflow.get_experiment_by_name(name) is None and not os.environ["MLFLOW_TRACKING_URI"].startswith("http"):
            where = Path(os.getenv("MLFLOW_ARTIFACT_LOCATION") or LOCAL_ARTIFACTS)  # 서버면 서버가 정한다(S3 등)
            mlflow.create_experiment(name, artifact_location=where.resolve().as_uri())
        mlflow.set_experiment(name)
        with mlflow.start_run(run_name=meta.get("label") or meta["run_id"]) as run:
            mlflow.log_params({k: "" if meta.get(k) is None else str(meta[k]) for k in PARAMS})
            mlflow.set_tags({"eval_run": meta["run_id"]})
            mlflow.log_metrics({k: float(v) for k, v in metrics.items()})
            mlflow.log_table(data=table(results, meta["run_id"]), artifact_file="questions.json")
            for f in files:
                mlflow.log_artifact(str(f))
            return run.info.run_id
    except Exception:  # noqa: BLE001 - 기록은 부가 기능
        log.warning("MLflow 기록 실패", exc_info=True)
        return None


if __name__ == "__main__":  # 이미 있는 결과 json을 기록한다(다시 돌리지 않고)
    from .evaluate import summarize

    path = Path(sys.argv[1])
    data = json.loads(path.read_text(encoding="utf-8"))
    files = [f for f in (path, path.with_suffix(".md")) if f.exists()]
    print(log_run(data["meta"], summarize(data["results"]), data["results"], files) or "기록 안 함(MLFLOW_TRACKING_URI 확인)")

