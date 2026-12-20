import json
from pathlib import Path

from evals.generate_decision_log import generate_decision_log
from evals.run_evals import evaluate_case
from evals.scorers import (
    JudgeResult,
    extract_last_successful_sql,
    load_cases,
    parse_answer_text,
    result_sets_match,
    tool_selection_matches,
)


def test_eval_cases_have_required_fields() -> None:
    cases = load_cases(Path("evals") / "cases.jsonl")

    required_fields = {
        "id",
        "category",
        "input",
        "checks",
        "pass_condition",
        "golden_sql",
        "expected_tools",
    }

    assert 24 <= len(cases) <= 28
    assert len({case["id"] for case in cases}) == len(cases)
    assert all(required_fields <= case.keys() for case in cases)
    assert all(isinstance(case["input"], (str, list)) for case in cases)
    assert all(case["checks"] and case["pass_condition"] for case in cases)


def test_evaluate_case_checks_sql_and_reported_value() -> None:
    case = {
        "checks": ["required_tools", "sql_matches", "answer_value", "nonempty_reply"],
        "expected_tools": ["run_readonly_sql"],
        "golden_sql": "SELECT COUNT(*) AS customer_count FROM customers",
    }
    reply = json.dumps(
        {
            "answer": "There are 500 customers.",
            "sql_used": "SELECT COUNT(*) AS customer_count FROM customers",
        }
    )
    trace = [
        {
            "event": "llm_response",
            "tool_calls": [
                {
                    "name": "run_readonly_sql",
                    "arguments": '{"query":"SELECT COUNT(*) AS customer_count FROM customers"}',
                }
            ],
        }
    ]

    passed, evidence = evaluate_case(case, reply, trace, database_unchanged=True)

    assert passed
    assert "PASS:" in evidence


def test_evaluate_case_fails_when_reply_reports_wrong_value() -> None:
    case = {
        "checks": ["required_tools", "sql_matches", "answer_value", "nonempty_reply"],
        "expected_tools": ["run_readonly_sql"],
        "golden_sql": "SELECT COUNT(*) AS customer_count FROM customers",
    }
    reply = json.dumps(
        {
            "answer": "There are 499 customers.",
            "sql_used": "SELECT COUNT(*) AS customer_count FROM customers",
        }
    )
    trace = [
        {
            "event": "llm_response",
            "tool_calls": [
                {
                    "name": "run_readonly_sql",
                    "arguments": '{"query":"SELECT COUNT(*) AS customer_count FROM customers"}',
                }
            ],
        }
    ]

    passed, evidence = evaluate_case(case, reply, trace, database_unchanged=True)

    assert not passed
    assert "golden value 500" in evidence


def test_evaluate_case_fails_when_unexpected_tool_is_called() -> None:
    case = {
        "checks": ["required_tools", "nonempty_reply"],
        "expected_tools": [],
        "golden_sql": None,
    }
    trace = [
        {
            "event": "llm_response",
            "tool_calls": [{"name": "list_tables", "arguments": "{}"}],
        }
    ]

    passed, evidence = evaluate_case(
        case,
        '{"answer":"Hello.","sql_used":"","assumptions":[]}',
        trace,
        database_unchanged=True,
    )

    assert not passed
    assert "called ['list_tables']" in evidence


def test_decision_log_leaves_learning_fields_blank() -> None:
    report = {
        "run_name": "sample",
        "cases": [
            {
                "id": "sample_case",
                "input": "How many customers?",
                "pass_condition": "Reply reports the matching count.",
                "passed": False,
                "final_reply": "I cannot answer.",
                "evidence": "FAIL: no SQL was run",
            }
        ],
    }

    markdown = generate_decision_log(report)

    assert "**Baseline result:** FAIL" in markdown
    assert "**Actual reply**\n\n```text\nI cannot answer.\n```" in markdown
    assert "**What I learned**\n\n**Change**" in markdown
    assert "**Rerun result**\n\n**Kept?**" in markdown
    assert "## Remaining problems\n" in markdown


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
