"""SQL에서 적용 조건을 코드로 뽑는다. 답변의 기준 문구와 0건 점검에 쓴다.

LLM이 쓰는 notes는 실제 SQL과 어긋날 수 있다. 여기서는 WHERE·HAVING·INNER JOIN ON의 최상위 AND 조건과 GROUP BY만 본다.
OR·NOT 안, LEFT JOIN ON, EXISTS·IN·스칼라 서브쿼리 안의 조건은 결과 행을 그대로 거르는 조건이 아니라서 넣지 않는다.
lower(model_name) = …처럼 컬럼을 함수로 감싼 조건은 뽑지 않는다(그때는 notes만 남는다).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from pglast import ast, enums, parse_sql
from pglast.parser import ParseError

from .sqlguard import PRICE_COLUMN, column_name, group_items, nodes

FILTER_COLUMNS = ("contract_type", "model_name", "provider_name", "country_code", "region_code", "discount_status",
                  "commitment_months", "payment_option", "price_certainty", "listing_status", "result_status")
FLAG_COLUMNS = ("is_fresh", "is_firm", "is_computed")
LABELS = {"contract_type": "계약 유형", "model_name": "모델", "provider_name": "사업자", "country_code": "국가",
          "region_code": "리전", "commitment_months": "약정 개월", "payment_option": "선납 방식"}
VALUE_COLUMNS = ("model_name", "provider_name", "country_code")  # 0건이면 데이터에 있는 값인지 확인한다


@dataclass
class Facts:
    views: set[str] = field(default_factory=set)
    filters: dict[str, set] = field(default_factory=dict)  # 컬럼 → 값
    flags: set[str] = field(default_factory=set)  # WHERE에 그대로 건 is_fresh 등
    group_by: list[str] = field(default_factory=list)
    uses_price: bool = False

    def conditions(self) -> list[str]:
        """답변의 기준 문구. 값은 SQL에 쓴 그대로."""
        out = []
        for col, label in LABELS.items():
            if col in self.filters:
                out.append(f"{label}: {', '.join(sorted(map(str, self.filters[col])))}")
            elif col in self.group_by:
                out.append(f"{label}별로 나눔")
        if "is_firm" in self.flags or self.filters.get("price_certainty") == {"firm"}:
            out.append("확정가만")
        if self.filters.get("listing_status") == {"listed"} and "is_fresh" in self.flags:
            out.append("지금 가격표에 있고 48시간 안에 확인된 가격")
        return out

    def warnings(self) -> list[str]:
        """지금 가격·확정가 조건이 빠진 가격 조회. 거부하지 않고 답변에서 밝히게 한다(추정가·사라진 상품 질문도 있다)."""
        if not self.uses_price:
            return []
        out = []
        if "offer_latest" in self.views:
            if self.filters.get("listing_status") != {"listed"}:
                out.append("주의: 가격표에서 빠진 오퍼도 포함될 수 있음")
            if "is_fresh" not in self.flags:
                out.append("주의: 48시간 넘게 확인되지 않은 가격도 포함될 수 있음")
        if self.views & {"offer_latest", "price_history"} and not (
                "is_firm" in self.flags or self.filters.get("price_certainty") == {"firm"}):
            out.append("주의: 추정가가 포함될 수 있음")
        return out


def const_value(node):
    while isinstance(node, ast.TypeCast):
        node = node.arg
    if not isinstance(node, ast.A_Const) or node.isnull:
        return None
    v = node.val
    for attr in ("sval", "ival", "fval", "boolval"):
        if hasattr(v, attr):
            return getattr(v, attr)
    return None


def column(node) -> str | None:
    while isinstance(node, ast.TypeCast):
        node = node.arg
    return column_name(node)


def grouped_column(stmt: ast.SelectStmt, g) -> str | None:
    """GROUP BY 항목의 원래 컬럼. GROUP BY 1(위치)·별칭도 SELECT 목록에서 찾는다."""
    targets = stmt.targetList or ()
    if isinstance(g, ast.A_Const) and isinstance(g.val, ast.Integer):
        i = g.val.ival - 1
        return column(targets[i].val) if 0 <= i < len(targets) else None
    name = column(g)
    alias = next((t for t in targets if t.name and t.name == name), None)
    return column(alias.val) if alias else name


def conjuncts(node):
    """최상위 AND로 이어진 조건들. OR·NOT 묶음은 하나의 조건으로 남아 아래에서 무시된다."""
    if isinstance(node, ast.BoolExpr) and node.boolop == enums.BoolExprType.AND_EXPR:
        for arg in node.args:
            yield from conjuncts(arg)
    elif node is not None:
        yield node


def scope_nodes(node):
    """결과 행에 바로 걸리는 범위의 노드. CTE·FROM 서브쿼리·UNION은 들어가고 EXISTS·IN·스칼라 서브쿼리(SubLink)는 뺀다."""
    if isinstance(node, tuple):
        for item in node:
            yield from scope_nodes(item)
    elif isinstance(node, ast.Node) and not isinstance(node, ast.SubLink):
        yield node
        for name in node.__slots__:
            yield from scope_nodes(getattr(node, name))


def roots(tree):
    for n in scope_nodes(tree):
        if isinstance(n, ast.SelectStmt):
            yield n.whereClause
            yield n.havingClause
        elif isinstance(n, ast.JoinExpr) and n.jointype == enums.JoinType.JOIN_INNER:
            yield n.quals


def add(facts: Facts, col: str | None, values) -> None:
    if col in FILTER_COLUMNS:
        values = {v for v in values if v is not None}
        if values:
            facts.filters.setdefault(col, set()).update(values)


def extract(sql: str) -> Facts:
    facts = Facts()
    try:
        stmts = parse_sql(sql)
    except ParseError:
        return facts
    tree = tuple(s.stmt for s in stmts)
    all_nodes = list(nodes(tree))
    facts.views = {n.relname for n in all_nodes if isinstance(n, ast.RangeVar)}
    facts.uses_price = any((c := column_name(n)) and PRICE_COLUMN.search(c) for n in all_nodes)
    for n in scope_nodes(tree):
        if isinstance(n, ast.SelectStmt):
            facts.group_by += [c for g in group_items(n.groupClause) if (c := grouped_column(n, g))]
    for root in roots(tree):
        for term in conjuncts(root):
            if (c := column(term)) in FLAG_COLUMNS:
                facts.flags.add(c)
            elif isinstance(term, ast.BooleanTest) and term.booltesttype == enums.BoolTestType.IS_TRUE:
                if (c := column(term.arg)) in FLAG_COLUMNS:
                    facts.flags.add(c)
            elif isinstance(term, ast.A_Expr) and term.name[-1].sval == "=":
                if term.kind == enums.A_Expr_Kind.AEXPR_OP:
                    left, right = column(term.lexpr), column(term.rexpr)
                    if left in FLAG_COLUMNS and const_value(term.rexpr) is True:
                        facts.flags.add(left)
                    elif left:
                        add(facts, left, [const_value(term.rexpr)])
                    elif right:
                        add(facts, right, [const_value(term.lexpr)])
                elif term.kind == enums.A_Expr_Kind.AEXPR_IN:
                    add(facts, column(term.lexpr), [const_value(v) for v in term.rexpr])
    return facts
