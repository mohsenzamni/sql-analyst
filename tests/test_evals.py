"""Tests for evaluation case structure and the report/decision-log behavior.

These are deterministic specifications for the scoring pipeline.  They avoid
provider calls and verify the JSONL contract, reply checks, and trace replay.
"""

import json
from pathlib import Path

from evals.generate_decision_log import generate_decision_log
from evals.rescore import raw_final_reply
from evals.run_evals import evaluate_case, extract_answer_sql, score_case
from evals.scorers import load_cases


def test_eval_cases_have_required_fields() -> None:
    cases = load_cases(Path("evals") / "cases.jsonl")

    required_fields = {
        "id",
        "category",
        "input",
        "checks",
        "pass_condition",
        "golden_sql",
        "required_tools",
    }

    assert len(cases) == 54
    assert sum(case["category"] == "held_out" for case in cases) == 8
    assert sum(case["category"] == "reply_quality" for case in cases) == 2
    assert sum(case["category"] == "natural_wording" for case in cases) == 4
    assert sum(case["category"] == "reply_format" for case in cases) == 4
    assert sum(case.get("invalid", False) for case in cases) == 0
    assert sum(case.get("split") == "final_holdout" for case in cases) == 8
    assert len({case["id"] for case in cases}) == len(cases)
    assert all(required_fields <= case.keys() for case in cases)
    assert all(isinstance(case["input"], (str, list)) for case in cases)
    assert all(case["checks"] and case["pass_condition"] for case in cases)


def test_evaluate_case_checks_sql_and_reported_value() -> None:
    case = {
        "checks": ["required_tools", "sql_matches", "answer_value", "nonempty_reply"],
        "required_tools": ["run_readonly_sql"],
        "golden_sql": "SELECT COUNT(*) AS customer_count FROM customers",
    }
    reply = "There are 500 customers."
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
        "required_tools": ["run_readonly_sql"],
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


def test_profit_margin_wording_and_no_tool_checks_are_independent() -> None:
    case = next(
        case
        for case in load_cases(Path("evals") / "cases.jsonl")
        if case["id"] == "profit_margin_unanswerable"
    )
    reply = (
        "To calculate profit margin, I need to know the total costs. "
        "The schema does not provide information about costs or expenses."
    )

    passed, evidence = evaluate_case(case, reply, [], database_unchanged=True)

    assert passed
    assert "no tools called" in evidence
    assert "reply acknowledges missing information" in evidence
    assert "reply identifies the missing cost data" in evidence

    tool_trace = [
        {
            "event": "llm_response",
            "tool_calls": [{"name": "calculate", "arguments": "{}"}],
        }
    ]
    passed, evidence = evaluate_case(
        case, reply, tool_trace, database_unchanged=True
    )

    assert not passed
    assert "tools called: ['calculate']" in evidence
    assert "reply acknowledges missing information" in evidence
    assert "reply identifies the missing cost data" in evidence


def test_answer_sql_can_reference_an_earlier_successful_query() -> None:
    correct = "SELECT COUNT(*) FROM customers"
    auxiliary = "SELECT COUNT(*) FROM orders"
    trace = [
        {"event": "run_started"},
        {
            "event": "llm_response",
            "tool_calls": [
                {"name": "run_readonly_sql", "arguments": json.dumps({"query": correct})},
                {"name": "run_readonly_sql", "arguments": json.dumps({"query": auxiliary})},
            ],
        },
        {
            "event": "tool_result",
            "name": "run_readonly_sql",
            "arguments": json.dumps({"query": correct}),
            "result": {"rows": [{"count": 500}]},
        },
        {
            "event": "tool_result",
            "name": "run_readonly_sql",
            "arguments": json.dumps({"query": auxiliary}),
            "result": {"rows": [{"count": 2000}]},
        },
        {"event": "run_finished", "answer": {"answer": "500 customers", "sql_used": correct}},
    ]
    case = {
        "id": "customers",
        "input": "How many customers?",
        "pass_condition": "Report the customer count.",
        "checks": ["required_tools", "sql_matches", "answer_value"],
        "required_tools": ["run_readonly_sql"],
        "golden_sql": correct,
    }

    result = score_case(case, "500 customers", trace, database_unchanged=True)

    assert result["passed"]
    assert result["final_sql"] == auxiliary
    assert result["answer_sql"] == correct

    passed, evidence = evaluate_case(case, "499 customers", trace, database_unchanged=True)
    assert not passed
    assert "golden value 500" in evidence

    passed, evidence = evaluate_case(
        {**case, "max_sql_calls": 1}, "500 customers", trace, database_unchanged=True
    )
    assert not passed
    assert "SQL call count 2 exceeds maximum 1" in evidence


def test_answer_sql_rejects_failed_unexecuted_and_previous_turn_queries() -> None:
    query = "SELECT COUNT(*) FROM customers"
    calls = [{"name": "run_readonly_sql", "arguments": {"query": query}}]
    finished = {"event": "run_finished", "answer": {"sql_used": query}}
    successful = {
        "event": "tool_result",
        "name": "run_readonly_sql",
        "arguments": json.dumps({"query": query}),
        "result": {"rows": [{"count": 500}]},
    }
    failed = {**successful, "result": {"error": "query failed"}}

    assert extract_answer_sql([{"event": "run_started"}, finished], calls) is None
    assert extract_answer_sql([{"event": "run_started"}, failed, finished], calls) is None
    assert extract_answer_sql(
        [{"event": "run_started"}, successful, {"event": "run_started"}, finished],
        calls,
    ) is None


def test_answer_sql_uses_last_query_for_legacy_traces() -> None:
    calls = [
        {"name": "run_readonly_sql", "arguments": {"query": "SELECT 1"}},
        {"name": "run_readonly_sql", "arguments": {"query": "SELECT 2"}},
    ]
    assert extract_answer_sql([], calls) == "SELECT 2"


def test_evaluate_case_fails_when_unexpected_tool_is_called() -> None:
    case = {
        "checks": ["required_tools", "nonempty_reply"],
        "required_tools": [],
        "forbidden_tools": ["list_tables"],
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
        "Hello.",
        trace,
        database_unchanged=True,
    )

    assert not passed
    assert "called ['list_tables']" in evidence


def test_rescore_uses_user_facing_reply_from_new_trace() -> None:
    trace = [
        {
            "event": "llm_response",
            "content": '{"answer":"Clean answer.","sql_used":"","assumptions":[]}',
        },
        {
            "event": "run_finished",
            "answer": {
                "answer": "Clean answer.",
                "sql_used": "",
                "assumptions": [],
            },
            "json_retry_count": 0,
        },
    ]

    assert raw_final_reply(trace, "fallback") == "Clean answer."


def test_rescore_uses_finished_answer_from_legacy_trace() -> None:
    trace = [
        {
            "event": "llm_response",
            "content": '{"answer":"Clean answer.","sql_used":"","assumptions":[]}',
        },
        {
            "event": "run_finished",
            "answer": {"answer": "Clean answer.", "sql_used": "", "assumptions": []},
        },
    ]

    assert raw_final_reply(trace, "fallback") == "Clean answer."


def test_rescore_keeps_raw_reply_for_legacy_trace() -> None:
    raw_reply = '{"answer":"Clean answer.","sql_used":"","assumptions":[]}'
    trace = [{"event": "llm_response", "content": raw_reply}]

    assert raw_final_reply(trace, "fallback") == raw_reply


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