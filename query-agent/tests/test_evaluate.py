from app.evaluate import compare


def res(columns, rows):
    return {"columns": columns, "rows": rows}


GOLD = res(["provider_name", "usd"], [["Hyperstack", 3.2], ["AWS", 6.88]])


def test_rows_ignores_column_names_order_and_row_order():
    got = res(["p", "price"], [[6.88, "AWS"], [3.2, "Hyperstack"]])
    assert compare("rows", GOLD, got)[0]


def test_numbers_within_one_percent():
    got = res(["p", "u"], [["Hyperstack", 3.21], ["AWS", 6.9]])
    assert compare("rows", GOLD, got)[0]
    assert not compare("rows", GOLD, res(["p", "u"], [["Hyperstack", 3.3], ["AWS", 6.88]]))[0]


def test_rows_must_stay_together():
    # 열 값 묶음은 같지만 사업자-가격 짝이 바뀌면 틀림
    got = res(["p", "u"], [["Hyperstack", 6.88], ["AWS", 3.2]])
    ok, why = compare("rows", GOLD, got)
    assert not ok and "행 조합" in why


def test_subset_allows_extra_columns_but_rows_extra_does_not():
    got = res(["p", "u", "n"], [["Hyperstack", 3.2, 1], ["AWS", 6.88, 3]])
    assert compare("subset", GOLD, got)[0] and not compare("rows", GOLD, got)[0]


def test_subset_missing_column_fails():
    ok, why = compare("subset", GOLD, res(["p"], [["Hyperstack"], ["AWS"]]))
    assert not ok and "usd" in why


def test_ratio_as_decimal_or_percent():
    gold = res(["payment_option", "avg_discount"], [["all_upfront", 0.4788], ["no_upfront", 0.4168]])
    assert compare("subset", gold, res(["p", "pct"], [["all_upfront", 47.88], ["no_upfront", 41.68]]))[0]


def test_all_null_gold_column_ignored_in_subset():
    gold = res(["contract_type", "commitment_months", "avg"], [["on_demand", None, 16.2], ["spot", None, 7.2]])
    assert compare("subset", gold, res(["c", "a"], [["spot", 7.2], ["on_demand", 16.2]]))[0]


def test_count_and_empty():
    assert compare("count", res(["a"], []), res(["x", "y"], []))[0]
    assert not compare("count", res(["a"], []), res(["x"], [[1]]))[0]
    assert compare("subset", res(["a"], []), res(["x"], []))[0]


def test_aggregate_row_counts_as_empty_when_gold_is_empty():
    assert compare("count", res(["p", "u"], []), res(["n", "min"], [[0, None]]))[0]
    assert not compare("count", res(["p"], [["AWS"]]), res(["n"], [[0]]))[0]  # 데이터가 있는데 '0건'으로 답하면 틀림


def test_filter_echo_column_ignored_only_when_it_is_a_filter_value():
    gold = res(["status", "months", "rate"], [["scenario", 1, 0.02], ["scenario", 3, 0.03]])
    got = res(["m", "r"], [[3, 0.03], [1, 0.02]])
    assert compare("subset", gold, got, "WHERE discount_status IN ('ok', 'scenario')")[0]
    assert not compare("subset", gold, got, "WHERE commitment_months > 0")[0]  # 필터 값이 아니면 핵심 열


def test_percent_scale_only_for_ratio_columns():
    gold = res(["usd"], [[3.2]])
    assert not compare("subset", gold, res(["x"], [[320.0]]))[0]  # 가격 100배는 틀림
    assert compare("subset", res(["discount_rate"], [[0.25]]), res(["pct"], [[25.0]]))[0]


def test_bool_false_is_not_blank():
    assert not compare("count", res(["a"], []), res(["ok"], [[False]]))[0]


def test_top_compares_first_row_only():
    gold = res(["p", "u"], [["Hyperstack", 3.2]])
    assert compare("top", gold, res(["p", "u"], [["Hyperstack", 3.2], ["AWS", 6.88]]))[0]
    assert not compare("top", gold, res(["p", "u"], [["AWS", 6.88], ["Hyperstack", 3.2]]))[0]


def test_count_column_is_not_ratio():
    assert not compare("subset", res(["changes"], [[50]]), res(["n"], [[5000]]))[0]


def test_blank_rows_dropped_only_for_single_aggregate_row():
    assert not compare("subset", res(["u"], [[3.2]]), res(["u"], [[3.2], [0], [None]]))[0]


def test_both_empty_ignores_columns():
    assert compare("rows", res(["p"], []), res(["a", "b", "c"], []))[0]
