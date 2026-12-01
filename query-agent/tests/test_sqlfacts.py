"""SQL에서 코드로 뽑는 적용 조건(답변 기준·주의·0건 점검)."""

import pytest

from app.sqlfacts import extract

NOW = "listing_status = 'listed' AND is_fresh AND is_firm AND is_computed"


def test_conditions_from_where_and_group_by():
    f = extract("SELECT provider_name, min(effective_usd_gpu_hour) FROM offer_latest "
                f"WHERE {NOW} AND model_name = 'H100' AND contract_type = 'on_demand' AND country_code IN ('US') "
                "GROUP BY 1")
    assert f.conditions() == ["계약 유형: on_demand", "모델: H100", "사업자별로 나눔", "국가: US", "확정가만",
                              "지금 가격표에 있고 48시간 안에 확인된 가격"]
    assert f.warnings() == []


@pytest.mark.parametrize("sql", [
    "SELECT contract_type, avg(effective_usd_gpu_hour) FROM offer_latest GROUP BY 1",  # 위치
    "SELECT contract_type AS ct, avg(effective_usd_gpu_hour) FROM offer_latest GROUP BY ct",  # 별칭
])
def test_group_by_position_and_alias(sql):
    assert "계약 유형별로 나눔" in extract(sql).conditions()


def test_or_and_not_are_not_conditions():
    f = extract("SELECT avg(effective_usd_gpu_hour) FROM offer_latest "
                "WHERE (contract_type = 'spot' OR contract_type = 'on_demand') AND NOT is_fresh AND (is_firm OR is_computed)")
    assert "contract_type" not in f.filters and not f.flags


def test_left_join_and_subquery_conditions_are_not_filters():
    f = extract("SELECT o.provider_name, min(o.effective_usd_gpu_hour) FROM offer_latest o "
                "LEFT JOIN commitment_discount c ON c.offer_id = o.offer_id AND c.commitment_months = 36 "
                "WHERE o.contract_type = 'on_demand' AND NOT EXISTS (SELECT 1 FROM offer_disappeared d "
                "WHERE d.offer_id = o.offer_id AND d.provider_name = 'AWS') GROUP BY 1")
    assert f.filters == {"contract_type": {"on_demand"}}


def test_conditions_inside_cte_and_join():
    f = extract("WITH c AS (SELECT * FROM offer_latest WHERE contract_type = 'spot' AND is_firm) "
                "SELECT avg(c.effective_usd_gpu_hour) FROM c JOIN offer_latest o ON o.offer_id = c.offer_id "
                "AND o.model_name = 'B200'")
    assert f.filters["contract_type"] == {"spot"} and f.filters["model_name"] == {"B200"} and "is_firm" in f.flags


def test_warnings_when_now_price_conditions_missing():
    f = extract("SELECT min(effective_usd_gpu_hour) FROM offer_latest WHERE contract_type = 'on_demand'")
    assert f.warnings() == ["주의: 가격표에서 빠진 오퍼도 포함될 수 있음",
                            "주의: 48시간 넘게 확인되지 않은 가격도 포함될 수 있음", "주의: 추정가가 포함될 수 있음"]
    history = extract("SELECT min(effective_usd_gpu_hour) FROM price_history WHERE price_certainty = 'firm' "
                      "AND contract_type = 'spot'")
    assert history.warnings() == [] and "확정가만" in history.conditions()


def test_no_warning_without_price_or_for_true_flag():
    assert extract("SELECT count(*) FROM offer_latest WHERE model_name = 'H100'").warnings() == []
    f = extract(f"SELECT min(effective_usd_gpu_hour) FROM offer_latest WHERE listing_status = 'listed' "
                "AND is_fresh = true AND is_firm IS TRUE AND contract_type = 'spot'")
    assert f.warnings() == [] and f.flags == {"is_fresh", "is_firm"}


def test_unparsable_sql_gives_nothing():
    f = extract("SELECT FROM WHERE")
    assert f.conditions() == [] and f.warnings() == []
