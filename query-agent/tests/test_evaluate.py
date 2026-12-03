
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


# ── 계측(요약 지표·회차 차이·LangSmith) ─────────────────────────────────────

from app import eval_langsmith  # noqa: E402
from app.eval_diff import diff  # noqa: E402
from app.evaluate import summarize  # noqa: E402

RESULTS = [
    {"id": "a", "status": "통과", "route": "sql", "route_ok": True, "sql_ok": True, "sql_weak": True, "answer_ok": True,
     "view_source": "llm", "views_first": ["offer_latest", "price_history"], "gold_views": ["offer_latest"],
     "view_recall_first": True, "view_recall_final": True, "view_extra": 1, "sources_ok": True, "retries": 0,
     "seconds": 10.0, "first_token": 8.0, "usage": {"router": {"tokens": 100}, "judge": {"tokens": 50}},
     "template_hits": [], "warnings": []},
    {"id": "b", "status": "실패", "route": "sql", "route_ok": True, "sql_ok": False, "answer_ok": True,
     "view_source": "template", "views_first": ["offer_latest"], "gold_views": ["commitment_discount"],
     "view_recall_first": False, "view_recall_final": False, "view_extra": 1, "sources_ok": False, "retries": 2,
     "seconds": 30.0, "first_token": 20.0, "usage": {"router": {"tokens": 200}, "sql": {"tokens": 300}},
     "template_hits": [7], "warnings": ["주의: 추정가가 포함될 수 있음"]},
    {"id": "c", "status": "보류", "route": "clarify", "route_ok": True, "retries": 0, "seconds": 2.0, "usage": {}},
]


def test_summarize_splits_view_recall_by_source_and_counts_weak_and_template_misses():
    s = summarize(RESULTS)
    assert (s["count_pass"], s["count_fail"], s["count_pending"]) == (1, 1, 1)
    assert s["view_recall_first"] == 1.0 and s["view_recall_template"] == 0.0  # LLM 선택과 템플릿 경로를 나눈다
    assert s["view_extra_avg"] == 1.0 and s["sql_weak"] == 1 and s["template_wrong_hits"] == 1
    assert s["sources_ok"] == 0.5 and s["warning_items"] == 1 and s["retries"] == 2
    assert s["latency_avg"] == 20.0 and s["first_token_avg"] == 14.0
    assert s["tokens_total"] == 600 and s["tokens_judge"] == 50  # 합계는 심사 제외


def test_summarize_drops_missing_metrics():
    s = summarize([RESULTS[2]])
    assert "sql_acc" not in s and "view_recall_first" not in s and "latency_avg" not in s


def test_diff_reports_changed_items_only():
    before = {r["id"]: r for r in RESULTS}
    after = {**before, "b": {**before["b"], "status": "통과", "sql_ok": True}}
    del after["c"]
    rows = diff(before, after)
    assert ("b", "status", "실패", "통과") in rows and ("b", "sql_ok", "False", "True") in rows
    assert ("c", "문항", "있음", "없음") in rows and not [r for r in rows if r[0] == "a"]


def test_empty_gold_only_for_no_rows_or_blank_aggregate():
    from app.evaluate import empty_gold
    assert empty_gold({"columns": ["n"], "rows": []}, "SELECT x FROM offer_latest")
    assert empty_gold({"columns": ["lo", "hi"], "rows": [[None, None]]}, "SELECT min(a), max(a) FROM offer_latest")
    # 실제 행의 NULL(Oracle은 국가 없음)은 0건이 아니다
    assert not empty_gold({"columns": ["region", "country"], "rows": [[None, None]]},
                          "SELECT DISTINCT region_code, country_code FROM offer_latest")


def test_sources_expected_only_for_listed_current_offers():
    from app.evaluate import expects_sources
    rows = {"columns": ["provider_name"], "rows": [["AWS"]]}
    listed = "SELECT provider_name FROM offer_latest WHERE listing_status = 'listed' AND is_fresh"
    assert expects_sources(listed, rows)
    assert not expects_sources("SELECT provider_name FROM offer_latest WHERE listing_status = 'disappeared'", rows)
    assert not expects_sources("SELECT provider_name FROM price_history", rows)
    assert expects_sources("SELECT provider_name FROM commitment_discount", rows)
    assert not expects_sources(listed, {"columns": ["n"], "rows": [[0]]})  # 데이터 없음


def test_example_fields_split_mentor_and_keep_expectations():
    f = eval_langsmith.example_fields({"id": "q01", "faq": 1, "question": "H100 시장가 얼마야?", "route": "sql",
                                       "answer_must": ["a"], "note": "무시"})
    assert f["inputs"] == {"id": "q01", "turns": ["H100 시장가 얼마야?"]} and f["split"] == "mentor"
    assert f["outputs"] == {"route": "sql", "answer_must": ["a"]} and f["metadata"] == {"id": "q01", "faq": 1}
    two = eval_langsmith.example_fields({"id": "q46", "turns": [{"question": "a"}, {"question": "b"}], "route": "sql"})
    assert two["inputs"]["turns"] == ["a", "b"] and two["split"] == "base"


class FakeRun:
    def __init__(self, outputs):
        self.outputs = outputs


def test_feedback_moves_scores_and_reasons():
    out = {**RESULTS[1], "sql_detail": "행 수 다름", "checks": [{"text": "확정과 추정을 섞음", "pass": False}]}
    fb = {r["key"]: r for r in eval_langsmith.feedback(FakeRun(out), None)["results"]}
    assert fb["pass"]["score"] == 0 and "행 수 다름" in fb["pass"]["comment"] and "확정과 추정" in fb["pass"]["comment"]
    assert fb["sql_ok"]["score"] == 0 and fb["route_ok"]["score"] == 1 and "sql_weak" not in fb


def test_summary_evaluator_reports_summarize():
    res = eval_langsmith.summary(summarize)([FakeRun(r) for r in RESULTS], [])["results"]
    assert {"key": "count_pass", "score": 1} in res and {"key": "ktokens_total", "score": 0.6} in res
    assert all(abs(r["score"]) <= 99999 for r in res)  # LangSmith 점수 범위


class FakeClient:
    """sync_dataset이 부르는 것만."""

    def __init__(self, examples):
        self.examples, self.calls = examples, []

    def has_dataset(self, dataset_name):
        return True

    def read_dataset(self, dataset_name):
        return type("D", (), {"id": "ds"})()

    def list_examples(self, dataset_id):
        return list(self.examples)

    def create_example(self, **kw):
        self.calls.append(("create", kw["inputs"]["id"]))

    def update_example(self, example_id, **kw):
        self.calls.append(("update", kw["inputs"]["id"]))

    def delete_example(self, example_id):
        self.calls.append(("delete", example_id))


def test_sync_dataset_creates_updates_and_deletes_only_changes():
    def ex(eid, item):
        f = eval_langsmith.example_fields(item)
        return type("E", (), {"id": eid, "inputs": f["inputs"], "outputs": f["outputs"],
                              "metadata": {**f["metadata"], "dataset_split": [f["split"]]}})()
    same = {"id": "q01", "question": "a", "route": "sql"}
    old = {"id": "q02", "question": "b", "route": "sql"}
    client = FakeClient([ex("e1", same), ex("e2", old), ex("e3", {"id": "q99", "question": "x", "route": "sql"})])
    eval_langsmith.sync_dataset(client, [same, {**old, "route": "clarify"}, {"id": "q03", "question": "c", "route": "sql"}])
    assert sorted(client.calls) == [("create", "q03"), ("delete", "e3"), ("update", "q02")]


def test_review_metrics_split_catch_false_alarm_and_miss():
    rs = [{"id": "a", "status": "통과", "review_verdicts": ["mismatch", "ok"], "review_retry": True,
           "first_sql_ok": False, "sql_ok": True},  # 잡아냄
          {"id": "b", "status": "통과", "review_verdicts": ["mismatch", "mismatch"], "review_retry": True,
           "review_warning": True, "first_sql_ok": True, "sql_ok": True},  # 오탐
          {"id": "c", "status": "실패", "review_verdicts": ["ok"], "first_sql_ok": False, "sql_ok": False}]  # 놓침
    s = summarize(rs)
    assert (s["review_catch"], s["review_false_alarm"], s["review_miss"]) == (1, 1, 1)
    assert (s["review_mismatch_items"], s["review_retries"], s["review_warnings"]) == (2, 2, 1)


def test_answered_result_skips_result_discarded_by_review():
    from app.evaluate import answered_result
    first, second = {"type": "result", "n": 1}, {"type": "result", "n": 2}
    retry = {"type": "review", "verdict": "mismatch", "retry": True}
    assert answered_result([first, retry, second]) is second
    assert answered_result([first, retry]) is None  # 다시 만든 SQL이 실행되지 못함
    assert answered_result([first, {"type": "review", "verdict": "ok"}]) is first


def test_match_gold_accepts_any_alternative():
    from app.evaluate import match_gold
    main = ("SELECT provider_name, usd", res(["provider_name", "usd"], [["AWS", 1.0], ["Verda", 2.0]]))
    alt = ("SELECT payment_option, n", res(["payment_option", "n"], [["no_upfront", 2]]))
    ok, _, matched = match_gold("subset", [main, alt], res(["p", "cnt"], [["no_upfront", 2]]))
    assert ok and matched == alt
    ok, detail, matched = match_gold("subset", [main, alt], res(["x"], [[9]]))
    assert not ok and matched == main and "행 수" in detail  # 사유는 원래 정답 SQL 기준

