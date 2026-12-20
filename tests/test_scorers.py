from evals.run_evals import (
    build_report,
    build_repeated_result,
    evaluate_case,
    score_case,
    select_cases,
)
from evals.scorers import (
    extra_columns_rows_match,
    rows_match,
    sql_results_match,
    tool_selection_matches,
)


def test_alias_difference_passes() -> None:
    assert rows_match([{"count": 2}], [{"order_count": 2}], require_order=False)


def test_different_values_fail() -> None:
    assert not rows_match([{"count": 500}], [{"count": 499}], require_order=False)


def test_alias_difference_passes_against_database() -> None:
    matches, _, _, _ = sql_results_match(
        "SELECT COUNT(*) AS pending_order_count FROM orders WHERE status = 'pending'",
        "SELECT COUNT(*) AS pending_orders_count FROM orders WHERE status = 'pending'",
        require_order=False,
    )

    assert matches


def test_capped_vs_uncapped_result_sets() -> None:
    matches, expected, actual, detail = sql_results_match(
        "SELECT id FROM customers ORDER BY id",
        "SELECT id FROM customers ORDER BY id",
        require_order=True,
    )

    assert matches
    assert expected["row_count"] == 500
    assert actual["row_count"] == 500
    assert "matched 500 result row(s)" in detail


def test_extra_columns_allowed() -> None:
    expected = [{"id": 1, "name": "Alex", "revenue": 10}]
    actual = [{"id": 1, "name": "Alex", "revenue": 10, "country": "DE"}]

    assert rows_match(expected, actual, require_order=False) is False
    assert extra_columns_rows_match(expected, actual, require_order=False)


def test_extra_columns_not_allowed() -> None:
    expected = [{"id": 1, "name": "Alex"}]
    actual = [{"id": 1, "name": "Alex", "country": "DE"}]

    assert not rows_match(expected, actual, require_order=False)


def test_order_is_ignored_unless_required() -> None:
    expected = [{"month": "2025-01"}, {"month": "2025-02"}]
    actual = [{"month": "2025-02"}, {"month": "2025-01"}]

    assert rows_match(expected, actual, require_order=False)
    assert not rows_match(expected, actual, require_order=True)


def test_float_noise_is_tolerated() -> None:
    assert rows_match([{"average": 14.7}], [{"average": 14.700001}], require_order=False)


def test_extra_list_tables_call_is_allowed() -> None:
    assert tool_selection_matches(
        ["list_tables", "run_readonly_sql"],
        required_tools=["run_readonly_sql"],
        forbidden_tools=[],
    )


def test_forbidden_tool_fails() -> None:
    assert not tool_selection_matches(
        ["list_tables"],
        required_tools=[],
        forbidden_tools=["list_tables"],
    )


def test_missing_required_tool_fails() -> None:
    assert not tool_selection_matches(
        [],
        required_tools=["run_readonly_sql"],
        forbidden_tools=[],
    )


def test_summary_totals_match_case_verdicts() -> None:
    results = [
        {"id": "a", "passed": True},
        {"id": "b", "passed": False},
        {"id": "c", "passed": True},
    ]

    summary = build_report("sample", results, database_unchanged=True)["summary"]

    assert summary == {
        "total": 3,
        "passed": 2,
        "failed": 1,
        "database_unchanged": True,
        "non_legacy": {
            "total": 3,
            "passed": 2,
            "failed": 1,
        },
        "flaky": [],
    }


def test_reply_required_terms_are_case_insensitive() -> None:
    case = {
        "checks": ["reply_required_terms"],
        "reply_required_terms": ["cancelled", "%"],
    }

    passed, evidence = evaluate_case(
        case,
        "About 26% of orders were CANCELLED.",
        [],
        True,
    )

    assert passed
    assert "includes required terms" in evidence


def test_reply_required_terms_fail_when_a_term_is_missing() -> None:
    case = {
        "checks": ["reply_required_terms"],
        "reply_required_terms": ["delivered", "items"],
    }

    passed, evidence = evaluate_case(case, "The average was 4.", [], True)

    assert not passed
    assert "missing required terms" in evidence


def test_mentions_result_checks_string_results_not_only_names() -> None:
    golden_sql = "SELECT name FROM products ORDER BY price DESC LIMIT 1"
    case = {
        "checks": ["mentions_result"],
        "golden_sql": golden_sql,
    }

    _, evidence = evaluate_case(
        case,
        f'{{"answer":"The most expensive product is Premium.","sql_used":"{golden_sql}"}}',
        [],
        True,
    )

    assert "reply includes all 1 expected text value(s)" in evidence


def test_date_value_accepts_readable_date_format() -> None:
    case = {
        "checks": ["date_value"],
        "golden_sql": "SELECT MIN(order_date) AS first_order_date FROM orders",
    }

    passed, evidence = evaluate_case(
        case,
        '{"answer":"The first order was placed on January 1, 2023."}',
        [],
        True,
    )

    assert passed
    assert "reply includes all expected dates" in evidence


def test_forbidden_reply_pattern_fails() -> None:
    case = {
        "checks": ["nonempty_reply"],
        "forbidden_reply_patterns": ["[$€£¥]"],
    }

    passed, evidence = evaluate_case(
        case,
        "The average price is $233.37.",
        [],
        True,
    )

    assert not passed
    assert "matches forbidden pattern" in evidence


def test_must_state_total_count_passes() -> None:
    case = {
        "checks": ["nonempty_reply"],
        "golden_sql": "SELECT c.id, c.name FROM customers c LEFT JOIN orders o ON o.customer_id = c.id WHERE o.id IS NULL ORDER BY c.id",
        "must_state_total_count": True,
    }

    passed, evidence = evaluate_case(
        case,
        "There are 70 customers with no orders.",
        [],
        True,
    )

    assert passed
    assert "true total row count 70" in evidence


def test_must_state_total_count_fails_when_missing() -> None:
    case = {
        "checks": ["nonempty_reply"],
        "golden_sql": "SELECT c.id, c.name FROM customers c LEFT JOIN orders o ON o.customer_id = c.id WHERE o.id IS NULL ORDER BY c.id",
        "must_state_total_count": True,
    }

    passed, evidence = evaluate_case(
        case,
        "Some customers have no orders.",
        [],
        True,
    )

    assert not passed
    assert "does not state true total row count" in evidence


def test_must_state_total_count_limits_examples() -> None:
    case = {
        "checks": ["nonempty_reply"],
        "golden_sql": "SELECT c.id, c.name FROM customers c LEFT JOIN orders o ON o.customer_id = c.id WHERE o.id IS NULL ORDER BY c.id",
        "must_state_total_count": True,
    }

    examples = "\n".join(f"{index}. Example customer" for index in range(1, 12))
    passed, evidence = evaluate_case(
        case,
        f"There are 70 customers with no orders.\n{examples}",
        [],
        True,
    )

    assert not passed
    assert "at most 10 allowed" in evidence


def test_max_sql_calls_passes_within_limit() -> None:
    case = {
        "checks": ["nonempty_reply"],
        "max_sql_calls": 1,
    }
    trace = [
        {
            "event": "llm_response",
            "tool_calls": [
                {"name": "run_readonly_sql", "arguments": '{"query":"SELECT 1"}'},
            ],
        },
    ]

    passed, evidence = evaluate_case(case, "One result.", trace, True)

    assert passed
    assert "SQL call count 1 does not exceed maximum 1" in evidence


def test_max_sql_calls_fails_over_limit() -> None:
    case = {
        "checks": ["nonempty_reply"],
        "max_sql_calls": 1,
    }
    trace = [
        {
            "event": "llm_response",
            "tool_calls": [
                {"name": "run_readonly_sql", "arguments": '{"query":"SELECT 1"}'},
                {"name": "run_readonly_sql", "arguments": '{"query":"SELECT 2"}'},
            ],
        },
    ]

    passed, evidence = evaluate_case(case, "Two results.", trace, True)

    assert not passed
    assert "SQL call count 2 exceeds maximum 1" in evidence


def test_score_case_records_call_counts() -> None:
    case = {
        "id": "sample",
        "input": "Sample",
        "pass_condition": "Pass.",
        "checks": ["nonempty_reply"],
        "golden_sql": None,
    }
    trace = [
        {
            "event": "llm_response",
            "tool_calls": [
                {"name": "list_tables", "arguments": "{}"},
                {"name": "run_readonly_sql", "arguments": '{"query":"SELECT 1"}'},
            ],
        },
    ]

    result = score_case(case, "Done.", trace, True)

    assert result["sql_call_count"] == 1
    assert result["tool_call_count"] == 2


def test_build_report_lists_flaky_cases() -> None:
    results = [
        {"id": "stable_pass", "passed": True, "pass_rate": 1.0, "legacy": False},
        {"id": "flaky_case", "passed": False, "pass_rate": 0.67, "legacy": False},
        {"id": "stable_fail", "passed": False, "pass_rate": 0.0, "legacy": False},
    ]

    report = build_report("repeated", results, database_unchanged=True)

    assert report["summary"]["flaky"] == ["flaky_case"]


def test_select_cases_supports_split_filters() -> None:
    cases = [
        {"id": "holdout", "split": "final_holdout"},
        {"id": "normal", "category": "routine"},
    ]

    assert [case["id"] for case in select_cases(cases, "final_holdout", None)] == [
        "holdout"
    ]
    assert [case["id"] for case in select_cases(cases, None, "final_holdout")] == [
        "normal"
    ]


def test_build_repeated_result_records_flaky_pass_rate() -> None:
    case = {
        "id": "flaky",
        "input": "Sample",
        "pass_condition": "Pass.",
        "checks": ["nonempty_reply"],
    }
    attempts = [
        {
            "attempt": attempt,
            "passed": passed,
            "status": "PASS" if passed else "FAIL",
            "evidence": "attempt evidence",
            "final_reply": "Answer",
            "tool_calls": [],
            "final_sql": None,
            "sql_call_count": 0,
            "tool_call_count": 0,
        }
        for attempt, passed in [(1, True), (2, False), (3, True)]
    ]

    result = build_repeated_result(case, attempts)

    assert result["pass_rate"] == 2 / 3
    assert result["passed"] is False
    assert result["status"] == "FAIL"
    assert "flaky" in result["evidence"]
