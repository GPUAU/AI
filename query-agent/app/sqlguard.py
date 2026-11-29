"""SQL 검증. 검증 노드와 run_query가 같은 함수를 쓴다.

지금은 뼈대: SELECT 한 문장만 통과시킨다.
다음 단계(SQL 검증기)에서 AST 재귀 검사(공개 뷰 4개만, 함수 허용 목록, 시스템 카탈로그 차단)를 넣는다.
"""

from __future__ import annotations

from dataclasses import dataclass

from pglast import ast, parse_sql
from pglast.parser import ParseError
from pglast.stream import RawStream


@dataclass(frozen=True)
class Verdict:
    ok: bool
    reason: str | None = None  # 실패 이유 코드
    message: str | None = None  # LLM이 고칠 수 있게 붙이는 설명
    sql: str | None = None  # 통과하면 파서가 다시 쓴 SQL (주석·세미콜론 제거)

    def to_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if v is not None}


def fail(reason: str, message: str) -> Verdict:
    return Verdict(False, reason, message)


def validate_sql(sql: str) -> Verdict:
    if not sql or not sql.strip():
        return fail("empty", "SQL이 비어 있습니다")
    try:
        stmts = parse_sql(sql)
    except ParseError as e:
        return fail("syntax", f"구문 오류: {e}")
    if len(stmts) != 1:
        return fail("multiple_statements", "한 번에 SELECT 한 문장만 보낼 수 있습니다")
    stmt = stmts[0].stmt
    if not isinstance(stmt, ast.SelectStmt):
        return fail("not_select", "SELECT만 허용합니다")
    if stmt.intoClause is not None:
        return fail("select_into", "SELECT INTO는 허용하지 않습니다")
    if stmt.lockingClause:
        return fail("locking", "FOR UPDATE/SHARE는 허용하지 않습니다")
    return Verdict(True, sql=RawStream()(stmt))
