"""템플릿 관리(개발용). 승인은 사람이 결과를 확인한 뒤에 한다.

    uv run python -m app.template_admin init             # 스키마·테이블 만들기(로컬)
    uv run python -m app.template_admin views            # agent 뷰 다시 만들기(스키마 설명서 옆 agent_views.sql)
    uv run python -m app.template_admin list [--status pending]
    uv run python -m app.template_admin show 3
    uv run python -m app.template_admin approve 3 4      # reject도 같은 형식
    uv run python -m app.template_admin reembed          # EMBEDDING_MODEL을 바꾼 뒤 다시 임베딩
    uv run python -m app.template_admin approve-from-eval eval/results/<run>.json
                                                         # 평가에서 통과한 문항이 저장한 템플릿만 승인
"""

from __future__ import annotations

import argparse
import asyncio

import psycopg

from .config import ROOT, Settings
from .templates import Embedder, to_vector

DDL = ROOT / "sql/query_agent.sql"


def connect(settings: Settings) -> psycopg.Connection:
    return psycopg.connect(settings.database_url, autocommit=True)


def init(settings: Settings) -> None:
    with connect(settings) as conn:
        conn.execute(DDL.read_text(encoding="utf-8"))
    print("query_agent.sql_template 준비됨")


def views(settings: Settings) -> None:
    """agent_views.sql을 한 트랜잭션으로 적용한다. 뷰를 지우고 다시 만드는 동안 조회는 기다린다(빈 틈이 없다)."""
    path = settings.schema_doc.parent / "agent_views.sql"
    with psycopg.connect(settings.database_url) as conn, conn.transaction():
        conn.execute("SET LOCAL lock_timeout = '10s'")  # 긴 조회가 잡고 있으면 기다리다 포기한다
        conn.execute(path.read_text(encoding="utf-8"))
    print(f"agent 뷰 적용: {path.name}")


def list_templates(settings: Settings, status: str | None) -> None:
    sql = "SELECT id, status, embedding_model, question_masked FROM query_agent.sql_template"
    with connect(settings) as conn:
        rows = conn.execute(sql + (" WHERE status = %s" if status else "") + " ORDER BY id",
                            (status,) if status else ()).fetchall()
    for r in rows:
        print(f"{r[0]:>4} {r[1]:<8} {r[2]:<24} {r[3]}")
    print(f"{len(rows)}개")


def show(settings: Settings, tid: int) -> None:
    with connect(settings) as conn:
        r = conn.execute("""SELECT id, status, question, question_masked, key_conditions, views, sql_template,
                                   example_sql FROM query_agent.sql_template WHERE id = %s""", (tid,)).fetchone()
    if not r:
        print("없음")
        return
    for k, v in zip(["id", "status", "question", "question_masked", "key_conditions", "views"], r[:6]):
        print(f"{k}: {v}")
    print(f"\n템플릿:\n{r[6]}\n\n실제 실행된 SQL:\n{r[7]}")


def review(settings: Settings, ids: list[int], status: str) -> None:
    with connect(settings) as conn:
        n = conn.execute("UPDATE query_agent.sql_template SET status = %s, reviewed_at = now() WHERE id = ANY(%s)",
                         (status, ids)).rowcount
    print(f"{n}개 → {status}")


async def reembed(settings: Settings) -> None:
    if not (settings.embedding_model and settings.openai_api_key):
        raise SystemExit("EMBEDDING_MODEL·OPENAI_API_KEY가 필요합니다")
    embedder = Embedder(settings.openai_api_key, settings.embedding_model)
    with connect(settings) as conn:
        rows = conn.execute("SELECT id, question_masked FROM query_agent.sql_template WHERE embedding_model <> %s",
                            (embedder.model,)).fetchall()
        for tid, masked in rows:
            vector, _ = await embedder.embed(masked)
            conn.execute("UPDATE query_agent.sql_template SET embedding = %s::vector, embedding_model = %s WHERE id = %s",
                         (to_vector(vector), embedder.model, tid))
    print(f"{len(rows)}개 다시 임베딩({embedder.model})")


def approve_from_eval(settings: Settings, path: str) -> None:
    """정답 SQL과 결과가 맞은(통과) 문항이 저장한 템플릿만 승인한다. 사람이 결과를 확인한 것과 같은 근거."""
    import json
    results = json.loads(open(path, encoding="utf-8").read())["results"]
    ids = [i for r in results if r.get("status") == "통과" and r.get("sql_ok") for i in r.get("saved_templates", [])]
    if ids:
        review(settings, ids, "approved")
    else:
        print("승인할 템플릿 없음")


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init")
    sub.add_parser("views")
    p = sub.add_parser("list")
    p.add_argument("--status", choices=["pending", "approved", "rejected"])
    sub.add_parser("show").add_argument("id", type=int)
    for name in ("approve", "reject"):
        sub.add_parser(name).add_argument("ids", type=int, nargs="+")
    sub.add_parser("reembed")
    sub.add_parser("approve-from-eval").add_argument("path")
    args = parser.parse_args()
    settings = Settings.from_env()
    if args.cmd == "init":
        init(settings)
    elif args.cmd == "views":
        views(settings)
    elif args.cmd == "list":
        list_templates(settings, args.status)
    elif args.cmd == "show":
        show(settings, args.id)
    elif args.cmd in ("approve", "reject"):
        review(settings, args.ids, "approved" if args.cmd == "approve" else "rejected")
    elif args.cmd == "approve-from-eval":
        approve_from_eval(settings, args.path)
    else:
        asyncio.run(reembed(settings))


if __name__ == "__main__":
    main()
