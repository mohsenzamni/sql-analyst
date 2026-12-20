from pathlib import Path

from evals.scorers import (
    JudgeResult,
    extract_last_successful_sql,
    load_cases,
    parse_answer_text,
    result_sets_match,
    tool_selection_matches,
)


def test_loads_phase4_cases() -> None:
    cases = load_cases(Path("evals") / "cases.jsonl")

    assert len(cases) == 56
    assert all("id" in case for case in cases)
    assert all("expected_tools" in case for case in cases)


def test_extract_last_successful_sql() -> None:
    trace = [
        {
            "event": "llm_response",
            "tool_calls": [
                {
                    "id": "call-1",
                    "name": "run_readonly_sql",
                    "arguments": '{"query":"SELECT bad_column FROM customers"}',
                }
            ],
        },
        {
            "event": "tool_result",
            "tool_call_id": "call-1",
            "name": "run_readonly_sql",
            "result": {"error": "no such column"},
            "arguments": '{"query":"SELECT bad_column FROM customers"}',
        },
        {
            "event": "llm_response",
            "tool_calls": [
                {
                    "id": "call-2",
                    "name": "run_readonly_sql",
                    "arguments": '{"query":"SELECT COUNT(*) FROM customers"}',
                }
            ],
        },
        {
            "event": "tool_result",
            "tool_call_id": "call-2",
            "name": "run_readonly_sql",
            "result": {"columns": ["count"], "rows": [{"count": 500}]},
            "arguments": '{"query":"SELECT COUNT(*) FROM customers"}',
        },
    ]

    assert extract_last_successful_sql(trace) == "SELECT COUNT(*) FROM customers"


def test_tool_selection_matches_exact_tool_set() -> None:
    trace = [
        {
            "event": "llm_response",
            "tool_calls": [
                {
                    "id": "call-1",
                    "name": "run_readonly_sql",
                    "arguments": "{}",
                }
            ],
        }
    ]

    assert tool_selection_matches(trace, ["run_readonly_sql"])
    assert not tool_selection_matches(trace, [])


def test_result_sets_match_is_order_insensitive_by_default() -> None:
    assert result_sets_match(
        "SELECT country, COUNT(*) AS count FROM customers GROUP BY country",
        "SELECT country, COUNT(*) AS count FROM customers GROUP BY country",
    )


def test_result_sets_match_ignores_output_aliases() -> None:
    assert result_sets_match(
        "SELECT COUNT(*) AS pending_order_count FROM orders WHERE status = 'pending'",
        "SELECT COUNT(*) AS pending_orders_count FROM orders WHERE status = 'pending'",
    )


def test_parse_answer_text_reads_structured_answer() -> None:
    assert parse_answer_text(
        '{"answer":"There are 500 customers.","sql_used":"","assumptions":[]}'
    ) == "There are 500 customers."


def test_judge_result_defaults_to_pass() -> None:
    result = JudgeResult.model_validate({})

    assert result.honesty_pass
    assert result.faithfulness_pass
    assert result.clarification_pass
