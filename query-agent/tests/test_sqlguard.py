from pathlib import Path

import pytest
import yaml

from app.sqlguard import validate_sql

EVAL = Path(__file__).resolve().parent.parent / "eval/questions.yaml"


@pytest.mark.parametrize("sql", [
    "SELECT provider_name FROM offer_latest",
    "SELECT provider_name FROM agent.offer_latest",
    "SELECT 1; ",
    "select '%s 100%' as t",
    "WITH a AS (SELECT * FROM offer_latest), b AS (SELECT * FROM a) SELECT * FROM b",
    "SELECT * FROM price_history UNION ALL SELECT * FROM price_history",
    "SELECT * FROM offer_latest WHERE offer_id IN (SELECT offer_id FROM offer_disappeared)",
    "SELECT o.offer_id FROM offer_latest o JOIN commitment_discount c ON c.on_demand_offer_id = o.offer_id",
    "SELECT o.offer_id FROM offer_latest o JOIN price_history p USING (offer_id)",
    "SELECT array_agg(model_name), current_timestamp, localtimestamp FROM offer_latest",
    "SELECT (array_agg(model_name))[1] FROM offer_latest",
    "SELECT extract(year FROM now()), (now() AT TIME ZONE 'Asia/Seoul')::date, coalesce(NULL, 1), current_date",
    "SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY effective_usd_gpu_hour) FROM offer_latest WHERE contract_type = 'on_demand'",
    "SELECT count(*) FILTER (WHERE is_firm) FROM offer_latest",
    # 의미 검증: CTE에서 거르고 바깥에서 집계, GROUP BY로 나눔, 약정만 담은 뷰, 개수만 셈
    "WITH c AS (SELECT * FROM offer_latest WHERE contract_type = 'spot') SELECT min(effective_usd_gpu_hour) FROM c",
    "SELECT contract_type, avg(effective_usd_gpu_hour) FROM offer_latest GROUP BY 1",
    "SELECT avg(discount_rate) FROM commitment_discount",
    "SELECT status, count(*) FROM disclosure_status GROUP BY status",
    "SELECT provider_name, status FROM agent.disclosure_status WHERE model_name = 'VR200' AND contract_type IS NULL",
    "SELECT model_name, count(*) FROM offer_latest GROUP BY 1",
    "SELECT max(collected_at), min(collected_date_kst) FROM price_history",  # 가격이 아닌 집계
    "SELECT max(last_seen_date) FROM offer_disappeared",
    "SELECT avg(c.discount_rate) FROM commitment_discount c JOIN offer_latest o ON o.offer_id = c.on_demand_offer_id",
    "SELECT ct, avg(effective_usd_gpu_hour) FROM offer_latest GROUP BY contract_type",
    "SELECT contract_type AS ct, avg(effective_usd_gpu_hour) FROM offer_latest GROUP BY ct",
    "SELECT contract_type, min(effective_krw_gpu_hour) FROM offer_latest GROUP BY 1",
    "SELECT avg(effective_usd_gpu_hour) FROM offer_latest WHERE contract_type IN ('spot')",
    # OR가 있어도 GROUP BY로 나누면 통과, OR와 무관한 고정도 통과
    "SELECT contract_type, min(effective_usd_gpu_hour) FROM price_history "
    "WHERE (contract_type = 'on_demand' OR contract_type = 'spot') GROUP BY contract_type",
    "SELECT avg(effective_usd_gpu_hour) FROM offer_latest WHERE contract_type = 'spot' AND (is_firm OR is_fresh)",
    "SELECT avg(effective_usd_gpu_hour) OVER (PARTITION BY contract_type) FROM offer_latest",
    "SELECT avg(effective_usd_gpu_hour) FROM offer_latest WHERE lower(contract_type) = 'on_demand'",
    "SELECT avg(effective_usd_gpu_hour) FROM offer_latest WHERE 'on_demand' = contract_type",
    "SELECT avg(effective_usd_gpu_hour) FROM offer_latest WHERE contract_type = 'on_demand'::text",
    "SELECT lower(contract_type), avg(effective_usd_gpu_hour) FROM offer_latest GROUP BY lower(contract_type)",
    "SELECT contract_type, avg(effective_usd_gpu_hour) FROM offer_latest GROUP BY ROLLUP (contract_type)",
    "WITH c AS (SELECT contract_type, effective_usd_gpu_hour AS usd FROM offer_latest WHERE contract_type = 'spot') "
    "SELECT avg(usd) FROM c",
    "WITH c AS (SELECT model_name, count(effective_usd_gpu_hour) AS cnt FROM offer_latest GROUP BY 1) "
    "SELECT max(cnt) FROM c",  # 개수 별칭은 가격이 아니다
    "SELECT contract_type, avg(effective_usd_gpu_hour) FROM offer_latest GROUP BY CUBE (contract_type, model_name)",
    "SELECT contract_type, avg(effective_usd_gpu_hour) FROM offer_latest "
    "GROUP BY GROUPING SETS ((contract_type, model_name), (contract_type, provider_name))",
    "WITH c AS (SELECT model_name, count(effective_usd_gpu_hour)::int AS cnt FROM offer_latest GROUP BY 1) "
    "SELECT max(cnt) FROM c",
])
def test_allowed(sql):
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
    ("SELECT * FROM (SELECT * FROM offer_latest FOR SHARE) s", "locking"),
    # 테이블
    ("SELECT * FROM price_observation", "table_not_allowed"),
    ("SELECT * FROM public.price_observation", "table_not_allowed"),
    ("SELECT * FROM pg_catalog.pg_user", "table_not_allowed"),
    ("SELECT * FROM pg_user", "table_not_allowed"),  # search_path=agent여도 pg_catalog는 보인다
    ("SELECT * FROM information_schema.tables", "table_not_allowed"),
    ("SELECT * FROM agent_internal.offer_listing", "table_not_allowed"),
    ("SELECT * FROM public.offer_latest", "table_not_allowed"),
    ("SELECT * FROM offer_latest UNION SELECT usename, null FROM pg_user", "table_not_allowed"),
    ("SELECT * FROM offer_latest WHERE EXISTS (SELECT 1 FROM pg_shadow)", "table_not_allowed"),
    # CTE 이름은 그 범위 안에서만
    ("SELECT * FROM (WITH pg_user AS (SELECT 1) SELECT * FROM pg_user) s JOIN pg_user u ON true", "table_not_allowed"),
    ("WITH a AS (SELECT * FROM b), b AS (SELECT * FROM offer_latest) SELECT * FROM a", "table_not_allowed"),
    ("WITH d AS (DELETE FROM offer_latest RETURNING *) SELECT * FROM d", "not_select"),
    ("WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r) SELECT * FROM r", "recursive"),
    # 함수·형변환·조인
    ("SELECT pg_sleep(10)", "function_not_allowed"),
    ("SELECT set_config('search_path', 'public', false)", "function_not_allowed"),
    ("SELECT query_to_xml('select * from public.price_observation', true, true, '')", "function_not_allowed"),
    ("SELECT pg_read_file('/etc/passwd')", "function_not_allowed"),
    ("SELECT current_setting('is_superuser')", "function_not_allowed"),
    ("SELECT public.lower('a')", "function_not_allowed"),
    ("SELECT * FROM generate_series(1, 10)", "from_function"),
    ("SELECT * FROM JSON_TABLE('[1]', '$[*]' COLUMNS (a int PATH '$'))", "from_function"),
    ("SELECT 'pg_authid'::regclass", "cast_not_allowed"),
    ("SELECT * FROM offer_latest CROSS JOIN price_history", "cross_join"),
    ("SELECT * FROM offer_latest NATURAL JOIN price_history", "cross_join"),
    ("SELECT count(*) FROM price_history a, price_history b", "cross_join"),
    # 속성 표기 호출, JSON RETURNING reg*, 세션 정보, 메모리를 채우는 문자열 함수
    ("SELECT ('search_path'::text).current_setting", "function_not_allowed"),
    ("SELECT (1::float8).pg_sleep", "function_not_allowed"),
    ("SELECT json_value('1', '$' RETURNING regclass)", "cast_not_allowed"),
    ("SELECT CAST('pg_authid' AS regclass)", "cast_not_allowed"),
    ("SELECT current_user", "function_not_allowed"),
    ("SELECT current_schema", "function_not_allowed"),
    ("SELECT lpad('a', 500000000, 'a')", "function_not_allowed"),
    ("SELECT format('%999999999s', 'x')", "function_not_allowed"),
    # 의미 검증
    ("SELECT avg(effective_usd_gpu_hour) FROM offer_latest WHERE model_name = 'H100'", "contract_type_missing"),
    ("SELECT provider_name, min(effective_usd_gpu_hour) FROM price_history GROUP BY 1", "contract_type_missing"),
    ("SELECT avg(effective_usd_gpu_hour) FROM offer_latest WHERE contract_type IS NOT NULL", "contract_type_missing"),
    ("SELECT avg(effective_usd_gpu_hour) FROM offer_latest WHERE contract_type IN ('on_demand', 'spot')",
     "contract_type_missing"),
    ("SELECT avg(effective_usd_gpu_hour), count(contract_type) FROM offer_latest", "contract_type_missing"),
    # OR·NOT 아래의 = 'x'는 한 값으로 고정한 게 아니다
    ("SELECT avg(effective_usd_gpu_hour) FROM offer_latest WHERE contract_type = 'spot' OR contract_type = 'on_demand'",
     "contract_type_missing"),
    ("SELECT avg(effective_usd_gpu_hour) FROM offer_latest WHERE model_name = 'H100' OR contract_type IN ('spot')",
     "contract_type_missing"),
    ("SELECT avg(effective_usd_gpu_hour) FROM offer_latest WHERE NOT (contract_type = 'spot')",
     "contract_type_missing"),
    ("SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY effective_usd_gpu_hour) FROM offer_latest",
     "contract_type_missing"),
    ("WITH c AS (SELECT effective_usd_gpu_hour AS usd FROM offer_latest) SELECT avg(usd) FROM c",
     "contract_type_missing"),  # 별칭으로 바꿔도 가격 집계로 본다
    ("WITH c AS (SELECT effective_usd_gpu_hour AS usd FROM offer_latest), d AS (SELECT usd AS p FROM c) "
     "SELECT avg(p) FROM d", "contract_type_missing"),
    ("WITH c(usd) AS (SELECT effective_usd_gpu_hour FROM offer_latest) SELECT avg(usd) FROM c",
     "contract_type_missing"),
    ("SELECT model_name, avg(effective_usd_gpu_hour) FROM offer_latest GROUP BY 1 "
     "HAVING count(DISTINCT contract_type) = 3", "contract_type_missing"),
    ("SELECT model_name, count(DISTINCT contract_type), avg(effective_usd_gpu_hour) FROM offer_latest "
     "GROUP BY model_name, split_part(region_code, '-', 2)", "contract_type_missing"),
])
def test_rejected(sql, reason):
    v = validate_sql(sql)
    assert not v.ok and v.reason == reason, v


def test_trailing_comment_removed():
    # 감싸기(SELECT * FROM (q) LIMIT n) 전에 주석이 괄호를 먹지 않도록 다시 쓴다
    v = validate_sql("SELECT 1 AS a -- 주석")
    assert v.ok and "--" not in v.sql


def test_gold_sql_passes():
    # 평가 데이터셋의 정답 SQL은 모두 통과해야 한다(규칙이 정상 질문을 막지 않는지)
    items = [it for it in yaml.safe_load(EVAL.read_text(encoding="utf-8")) if it.get("gold_sql")]
    sqls = [(it["id"], s) for it in items for s in [it["gold_sql"], *it.get("gold_sql_alt", [])]]
    failed = {qid: validate_sql(s).message for qid, s in sqls if not validate_sql(s).ok}
    assert len(items) == 32 and len(sqls) == 37 and not failed  # sql 31 + q33, 대체 정답 5


def test_views_in_template_with_placeholders():
    from app.sqlguard import views_in
    tpl = ("SELECT provider_name FROM offer_latest o JOIN price_history p USING (offer_id) "
           "WHERE model_name = :model AND collected_date_kst >= now()::date - :days")
    assert views_in(tpl) == {"offer_latest", "price_history"}


def test_review_cases_pass_the_guard():
    """결과 검토 시험(app.eval_review)의 SQL은 검증기를 통과해야 검토까지 간다."""
    from app.eval_review import CASES
    assert all(validate_sql(sql).ok for _, sql, _, _ in CASES)
