import pytest

from app.sqlguard import validate_sql


@pytest.mark.parametrize("sql", [
    "SELECT provider, gpu_model FROM offer_latest",
    "WITH x AS (SELECT 1 AS a) SELECT a FROM x",
    "SELECT 1; ",
    "select '%s 100%' as t",
])
def test_select_passes(sql):
    v = validate_sql(sql)
    assert v.ok, v
    assert ";" not in v.sql


@pytest.mark.parametrize("sql,reason", [
    ("", "empty"),
    ("SELEC 1", "syntax"),
    ("SELECT 1; SELECT 2", "multiple_statements"),
    ("DELETE FROM offer_latest", "not_select"),
    ("SET search_path = public", "not_select"),
    ("SELECT * INTO t FROM offer_latest", "select_into"),
    ("SELECT * FROM offer_latest FOR UPDATE", "locking"),
])
def test_rejected(sql, reason):
    v = validate_sql(sql)
    assert not v.ok and v.reason == reason


def test_trailing_comment_removed():
    # 감싸기(SELECT * FROM (q) LIMIT n) 전에 주석이 괄호를 먹지 않도록 다시 쓴다
    v = validate_sql("SELECT 1 AS a -- 주석")
    assert v.ok and "--" not in v.sql
