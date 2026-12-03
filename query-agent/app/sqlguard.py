"""SQL 검증. 검증 노드와 run_query가 같은 함수를 쓴다.

AST 전체를 재귀로 본다: CTE·UNION 양쪽·서브쿼리 안까지.
- SELECT 한 문장만. SELECT INTO, FOR UPDATE/SHARE, 데이터 변경 CTE, WITH RECURSIVE 차단
- 테이블은 agent 공개 뷰(VIEWS)와 범위 안의 CTE 이름만 (pg_catalog는 search_path와 상관없이 보이므로 이름으로 막는다)
- 조인은 JOIN … ON/USING만 (CROSS·NATURAL·쉼표 조인 차단), FROM 절 함수 차단
- 함수는 허용 목록만. 속성 표기 호출((x).func), reg* 형(형변환·JSON RETURNING), 세션 정보 함수도 막는다
- 의미 검증: 계약 유형이 섞인 뷰의 가격을 집계하면 contract_type을 한 값으로 고정하거나 GROUP BY로 나눠야 한다
DB 쪽 방어(읽기 전용 트랜잭션, statement_timeout)는 db.py가 따로 건다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from pglast import ast, enums, parse_sql
from pglast.parser import ParseError
from pglast.stream import RawStream

VIEWS = frozenset({"offer_latest", "price_history", "offer_disappeared", "commitment_discount", "disclosure_status"})

FUNCTIONS = frozenset({
    # 집계
    "count", "sum", "avg", "min", "max", "percentile_cont", "percentile_disc", "mode",
    "stddev", "stddev_samp", "stddev_pop", "variance", "var_samp", "var_pop",
    "bool_and", "bool_or", "every", "array_agg", "string_agg",
    # 윈도
    "row_number", "rank", "dense_rank", "percent_rank", "cume_dist", "ntile",
    "lag", "lead", "first_value", "last_value", "nth_value",
    # 숫자
    "round", "trunc", "floor", "ceil", "ceiling", "abs", "sign", "mod", "div", "power", "sqrt", "ln", "log", "exp",
    # 문자 (lpad·rpad·format·repeat은 큰 문자열로 메모리를 채울 수 있어 뺀다)
    "lower", "upper", "initcap", "length", "char_length", "concat", "concat_ws", "substring", "substr",
    "left", "right", "replace", "btrim", "ltrim", "rtrim", "position", "strpos", "split_part", "to_char",
    # 날짜 (EXTRACT·AT TIME ZONE은 pg_catalog.extract·timezone으로 파싱된다)
    "now", "date_trunc", "date_part", "extract", "timezone", "age", "make_date", "make_interval",
    "to_date", "to_timestamp", "date_bin", "isfinite",
})

SVF = enums.SQLValueFunctionOp
TIME_VALUE_FUNCTIONS = frozenset({  # current_user·current_schema 같은 세션 정보는 막는다
    SVF.SVFOP_CURRENT_DATE, SVF.SVFOP_CURRENT_TIME, SVF.SVFOP_CURRENT_TIME_N,
    SVF.SVFOP_CURRENT_TIMESTAMP, SVF.SVFOP_CURRENT_TIMESTAMP_N,
    SVF.SVFOP_LOCALTIME, SVF.SVFOP_LOCALTIME_N, SVF.SVFOP_LOCALTIMESTAMP, SVF.SVFOP_LOCALTIMESTAMP_N,
})

# 계약 유형(온디맨드·스팟·약정)이 섞여 있는 뷰. commitment_discount는 약정만이라 빠진다
MIXED_CONTRACT_VIEWS = frozenset({"offer_latest", "price_history", "offer_disappeared"})
VALUE_AGGREGATES = frozenset({"avg", "sum", "min", "max", "percentile_cont", "percentile_disc", "mode",
                              "stddev", "stddev_samp", "stddev_pop", "variance", "var_samp", "var_pop"})
PRICE_COLUMN = re.compile(r"_(usd|krw)_")  # effective_usd_gpu_hour, nominal_krw_gpu_hour 등
PLACEHOLDER = re.compile(r"(?<![:\w]):([A-Za-z_]\w*)")  # 템플릿의 :model 같은 자리표시자(::형변환은 그대로)


@dataclass(frozen=True)
class Verdict:
    ok: bool
    reason: str | None = None  # 실패 이유 코드
    message: str | None = None  # LLM이 고칠 수 있게 붙이는 설명
    sql: str | None = None  # 통과하면 파서가 다시 쓴 SQL (주석·세미콜론 제거)

    def to_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if v is not None}


class Rejected(Exception):
    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason, self.message = reason, message


def validate_sql(sql: str) -> Verdict:
    if not sql or not sql.strip():
        return Verdict(False, "empty", "SQL이 비어 있습니다")
    try:
        stmts = parse_sql(sql)
    except ParseError as e:
        return Verdict(False, "syntax", f"구문 오류: {e}")
    if len(stmts) != 1:
        return Verdict(False, "multiple_statements", "한 번에 SELECT 한 문장만 보낼 수 있습니다")
    stmt = stmts[0].stmt
    if not isinstance(stmt, ast.SelectStmt):
        return Verdict(False, "not_select", "SELECT만 허용합니다")
    try:
        check(stmt, frozenset())
        check_contract_type(stmt)
        return Verdict(True, sql=RawStream()(stmt))
    except Rejected as e:
        return Verdict(False, e.reason, e.message)


def check(node, ctes: frozenset[str]) -> None:
    """node 아래를 모두 검사한다. ctes는 지금 위치에서 보이는 CTE 이름."""
    if isinstance(node, tuple):
        for item in node:
            check(item, ctes)
        return
    if not isinstance(node, ast.Node):
        return

    if isinstance(node, ast.SelectStmt):
        check_select(node, ctes)
        return
    if isinstance(node, ast.RangeVar):
        check_table(node, ctes)
    elif isinstance(node, ast.FuncCall):
        check_function(node)
    elif isinstance(node, ast.TypeName):
        check_type(node)
    elif isinstance(node, ast.SQLValueFunction) and node.op not in TIME_VALUE_FUNCTIONS:
        raise Rejected("function_not_allowed", "세션 정보 함수는 허용하지 않습니다. 날짜·시각만 쓸 수 있습니다")
    elif isinstance(node, ast.A_Indirection) and any(not isinstance(i, ast.A_Indices) for i in node.indirection):
        # (x).func 는 func(x) 호출과 같아서 함수 허용 목록을 우회한다
        raise Rejected("function_not_allowed", "(식).이름 형태는 허용하지 않습니다. 함수는 이름(인자)로 부르세요")
    elif isinstance(node, ast.JoinExpr) and (node.isNatural or (node.quals is None and not node.usingClause)):
        raise Rejected("cross_join", "CROSS JOIN·NATURAL JOIN은 허용하지 않습니다. JOIN … ON 조건을 쓰세요")
    elif isinstance(node, (ast.RangeFunction, ast.RangeTableFunc, ast.RangeTableSample, ast.JsonTable)):
        raise Rejected("from_function", "FROM 절에는 공개 뷰와 서브쿼리만 쓸 수 있습니다")

    for name in node.__slots__:
        check(getattr(node, name), ctes)


def check_select(stmt: ast.SelectStmt, ctes: frozenset[str]) -> None:
    if stmt.intoClause is not None:
        raise Rejected("select_into", "SELECT INTO는 허용하지 않습니다")
    if stmt.lockingClause:
        raise Rejected("locking", "FOR UPDATE/SHARE는 허용하지 않습니다")
    if stmt.fromClause and len(stmt.fromClause) > 1:
        raise Rejected("cross_join", "FROM a, b 형태는 허용하지 않습니다. JOIN … ON 조건을 쓰세요")

    if stmt.withClause is not None:
        if stmt.withClause.recursive:
            raise Rejected("recursive", "WITH RECURSIVE는 허용하지 않습니다")
        for cte in stmt.withClause.ctes:
            if not isinstance(cte.ctequery, ast.SelectStmt):
                raise Rejected("not_select", "WITH 안에는 SELECT만 쓸 수 있습니다")
            check(cte.ctequery, ctes)  # 앞에 정의한 CTE까지 보인다
            ctes = ctes | {cte.ctename}

    for name in stmt.__slots__:
        if name != "withClause":
            check(getattr(stmt, name), ctes)


def check_table(rv: ast.RangeVar, ctes: frozenset[str]) -> None:
    if rv.catalogname is None and rv.schemaname is None and rv.relname in ctes:
        return
    if rv.catalogname is None and rv.schemaname in (None, "agent") and rv.relname in VIEWS:
        return
    name = ".".join(p for p in (rv.catalogname, rv.schemaname, rv.relname) if p)
    raise Rejected("table_not_allowed",
                   f"조회할 수 없는 테이블입니다: {name}. 공개 뷰만 쓸 수 있습니다: {', '.join(sorted(VIEWS))}")


def check_function(fc: ast.FuncCall) -> None:
    parts = [p.sval for p in fc.funcname]
    name = parts[-1]
    if (len(parts) == 1 or parts[:-1] == ["pg_catalog"]) and name in FUNCTIONS:
        return
    raise Rejected("function_not_allowed", f"허용하지 않는 함수입니다: {'.'.join(parts)}")


def check_type(tn: ast.TypeName) -> None:
    # regclass·regproc 등은 카탈로그를 조회한다(::regclass, CAST, JSON_VALUE … RETURNING 모두 TypeName)
    name = tn.names[-1].sval if tn.names else ""
    if name.startswith("reg"):
        raise Rejected("cast_not_allowed", f"허용하지 않는 형입니다: {name}")


# ── 의미 검증 ──────────────────────────────────────────────────────────────

def nodes(node):
    """node 아래 모든 노드."""
    if isinstance(node, tuple):
        for item in node:
            yield from nodes(item)
    elif isinstance(node, ast.Node):
        yield node
        for name in node.__slots__:
            yield from nodes(getattr(node, name))


def column_name(node) -> str | None:
    if isinstance(node, ast.ColumnRef) and isinstance(node.fields[-1], ast.String):
        return node.fields[-1].sval
    return None


def price_names(all_nodes: list) -> set[str]:
    """가격 컬럼 이름 + CTE·서브쿼리에서 가격 컬럼에 붙인 별칭(usd AS …)을 끝까지 따라간 이름."""
    names = {c for n in all_nodes if (c := column_name(n)) and PRICE_COLUMN.search(c)}
    pairs = [(t.name, t.val) for t in all_nodes if isinstance(t, ast.ResTarget) and t.name]
    for cte in (n for n in all_nodes if isinstance(n, ast.CommonTableExpr) and n.aliascolnames):  # WITH c(usd) AS
        targets = cte.ctequery.targetList or () if isinstance(cte.ctequery, ast.SelectStmt) else ()
        pairs += [(a.sval, t.val) for a, t in zip(cte.aliascolnames, targets)]
    pairs = [(name, val) for name, val in pairs if not is_count(val)]  # 개수는 가격이 아니다
    while True:
        more = {name for name, val in pairs if name not in names and any(column_name(c) in names for c in nodes(val))}
        if not more:
            return names
        names |= more


def is_count(node) -> bool:
    while isinstance(node, ast.TypeCast):
        node = node.arg
    return isinstance(node, ast.FuncCall) and node.funcname[-1].sval == "count"


def aggregates_price(fc: ast.FuncCall, prices: set[str]) -> bool:
    if fc.funcname[-1].sval not in VALUE_AGGREGATES:
        return False
    inner = list(nodes(fc.args)) + list(nodes(fc.agg_order))  # percentile_cont는 WITHIN GROUP(ORDER BY) 안
    return any(column_name(n) in prices for n in inner)


WRAPPERS = frozenset({"lower", "upper", "btrim", "ltrim", "rtrim"})


def is_contract(node) -> bool:
    """contract_type 그 자체이거나 lower(contract_type)·contract_type::text처럼 그것만 감싼 식."""
    while True:
        if isinstance(node, ast.TypeCast):
            node = node.arg
        elif isinstance(node, ast.FuncCall) and node.funcname[-1].sval in WRAPPERS and len(node.args or ()) == 1:
            node = node.args[0]
        else:
            return column_name(node) == "contract_type"


def is_const(node) -> bool:
    while isinstance(node, ast.TypeCast):
        node = node.arg
    return isinstance(node, ast.A_Const)


def nodes_with_branch(node, branched: bool = False):
    """(노드, OR·NOT 아래인지). OR·NOT 아래의 조건은 반드시 걸리지 않는다."""
    if isinstance(node, tuple):
        for item in node:
            yield from nodes_with_branch(item, branched)
    elif isinstance(node, ast.Node):
        yield node, branched
        if isinstance(node, ast.BoolExpr) and node.boolop != enums.BoolExprType.AND_EXPR:
            branched = True
        for name in node.__slots__:
            yield from nodes_with_branch(getattr(node, name), branched)


def fixes_contract_type(stmt: ast.SelectStmt) -> bool:
    """contract_type을 한 값으로 고르거나(= 'x', IN ('x')), GROUP BY·PARTITION BY로 나누는 곳이 있는가.
    OR·NOT 아래의 = 'x'는 고정이 아니다(contract_type = 'spot' OR contract_type = 'on_demand')."""
    for n, branched in nodes_with_branch(stmt):
        if isinstance(n, ast.A_Expr) and not branched and n.name[-1].sval == "=":
            if n.kind == enums.A_Expr_Kind.AEXPR_OP and (
                    (is_contract(n.lexpr) and is_const(n.rexpr)) or (is_contract(n.rexpr) and is_const(n.lexpr))):
                return True
            if n.kind == enums.A_Expr_Kind.AEXPR_IN and is_contract(n.lexpr) and len(n.rexpr) == 1:
                return True
        if isinstance(n, ast.SelectStmt) and n.groupClause and splits_by_contract(n):
            return True
        if isinstance(n, ast.WindowDef) and any(is_contract(p) for p in n.partitionClause or ()):
            return True
    return False


def splits_by_contract(stmt: ast.SelectStmt) -> bool:
    targets = stmt.targetList or ()
    for g in group_items(stmt.groupClause):
        if isinstance(g, ast.A_Const) and isinstance(g.val, ast.Integer):  # GROUP BY 1
            i = g.val.ival - 1
            if 0 <= i < len(targets) and is_contract(targets[i].val):
                return True
        elif is_contract(g):
            return True
        elif isinstance(g, ast.ColumnRef) and any(t.name == column_name(g) and is_contract(t.val) for t in targets):
            return True  # 별칭
    return False


def group_items(items):
    """GROUP BY 항목. ROLLUP·CUBE·GROUPING SETS는 펼치고 식 안으로는 들어가지 않는다."""
    for g in items or ():
        if isinstance(g, ast.GroupingSet):
            yield from group_items(g.content)
        elif isinstance(g, ast.RowExpr):  # GROUPING SETS ((a, b), (a, c))
            yield from group_items(g.args)
        elif isinstance(g, (list, tuple)):
            yield from group_items(g)
        else:
            yield g


def check_contract_type(stmt: ast.SelectStmt) -> None:
    """LLM 실수(계약 유형 혼합 평균)를 잡는 규칙. 보안 경계가 아니라 CTE별 흐름까지는 따지지 않는다."""
    all_nodes = list(nodes(stmt))
    tables = {n.relname for n in all_nodes if isinstance(n, ast.RangeVar)}
    if not tables & MIXED_CONTRACT_VIEWS:
        return
    prices = price_names(all_nodes)
    if not any(isinstance(n, ast.FuncCall) and aggregates_price(n, prices) for n in all_nodes):
        return
    if not fixes_contract_type(stmt):
        raise Rejected("contract_type_missing",
                       "온디맨드·스팟·약정 가격이 섞여 집계됩니다. "
                       "contract_type = '…'로 하나를 고르거나 GROUP BY contract_type으로 나누세요")


def views_in(sql: str) -> set[str]:
    """SQL이 쓰는 공개 뷰 이름. 템플릿의 뷰를 코드로 뽑거나, 고르지 않은 뷰를 썼는지 볼 때 쓴다."""
    sql = PLACEHOLDER.sub("NULL", sql)
    try:
        stmts = parse_sql(sql)
    except ParseError:
        return set()
    return {n.relname for n in nodes(tuple(s.stmt for s in stmts)) if isinstance(n, ast.RangeVar)} & VIEWS
