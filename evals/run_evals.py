"""Evaluation runner and deterministic case-level reply scorer.

The runner maps each JSONL scenario to one or more agent executions, writes
JSON reports, and stores JSONL traces.  It intentionally uses no agent framework:
it calls ``run_agent`` directly and evaluates saved outputs.

An evaluation case is a JSON object with an ``id``, ``input`` (one string or
multiple turn strings), ``checks``, ``pass_condition``, ``golden_sql``, and
tool/format constraints.  The ``checks`` list selects deterministic assertions
in ``evaluate_case``; it is therefore both data and test configuration.
"""

import argparse
import json
import math
import os
import re
import sys
from datetime import date
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from openai import OpenAI

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from analyst.agent import run_agent
from analyst.guardrails import validate_readonly_sql
from analyst.tools import calculate_enabled
from evals.scorers import (
    database_hash,
    load_cases,
    read_trace,
    sql_results_match,
    tool_selection_matches,
)


RESULTS_DIR = PROJECT_ROOT / "evals" / "results"
CASES_PATH = PROJECT_ROOT / "evals" / "cases.jsonl"
DATABASE_PATH = PROJECT_ROOT / "data" / "shop.db"
NUMBER_PATTERN = re.compile(r"(?<![\w])[-+]?\d[\d,]*(?:\.\d+)?%?")


def parse_reply(raw_reply: str) -> str:
    """Extract natural-language text from a structured final answer."""
    try:
        parsed = json.loads(raw_reply)
    except json.JSONDecodeError:
        return raw_reply
    if isinstance(parsed, dict) and isinstance(parsed.get("answer"), str):
        return parsed["answer"]
    return raw_reply


def parse_tool_arguments(raw_arguments: str) -> Any:
    """Decode a tool argument JSON string, retaining invalid text for diagnosis."""
    try:
        return json.loads(raw_arguments)
    except json.JSONDecodeError:
        return raw_arguments


def collect_tool_calls(trace: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Flatten model tool-call events into ordered name/argument records."""
    calls: list[dict[str, Any]] = []
    for event in trace:
        if event.get("event") != "llm_response":
            continue
        for tool_call in event.get("tool_calls", []):
            calls.append(
                {
                    "name": tool_call.get("name", ""),
                    "arguments": parse_tool_arguments(
                        tool_call.get("arguments", "")
                    ),
                }
            )
    return calls


def extract_final_sql(tool_calls: list[dict[str, Any]]) -> str | None:
    """Return the last valid SQL tool query, or ``None`` if none exists.

    The search is reversed because a later retry is the SQL that represents the
    agent's latest database evidence.
    """
    for tool_call in reversed(tool_calls):
        if tool_call.get("name") != "run_readonly_sql":
            continue
        arguments = tool_call.get("arguments")
        query = arguments.get("query") if isinstance(arguments, dict) else None
        if not isinstance(query, str) or validate_readonly_sql(query):
            return None
        if ";" in query.strip().rstrip(";"):
            return None
        return query
    return None


def extract_answer_sql(
    trace: list[dict[str, Any]],
    tool_calls: list[dict[str, Any]],
) -> str | None:
    """Find the final answer's SQL among successful calls in its own turn."""
    final_turn = trace
    for index in range(len(trace) - 1, -1, -1):
        if trace[index].get("event") == "run_started":
            final_turn = trace[index:]
            break

    finished = next(
        (event for event in reversed(final_turn) if event.get("event") == "run_finished"),
        None,
    )
    answer = finished.get("answer") if finished else None
    claimed_sql = answer.get("sql_used") if isinstance(answer, dict) else None
    if not isinstance(claimed_sql, str) or not claimed_sql.strip():
        current_calls = (
            collect_tool_calls(final_turn)
            if any(event.get("event") == "run_started" for event in trace)
            else tool_calls
        )
        return extract_final_sql(current_calls)

    for event in final_turn:
        if event.get("event") != "tool_result" or event.get("name") != "run_readonly_sql":
            continue
        arguments = event.get("arguments")
        if isinstance(arguments, str):
            arguments = parse_tool_arguments(arguments)
        query = arguments.get("query") if isinstance(arguments, dict) else None
        result = event.get("result")
        if (
            isinstance(query, str)
            and query.strip() == claimed_sql.strip()
            and isinstance(result, dict)
            and "error" not in result
            and extract_final_sql([{"name": "run_readonly_sql", "arguments": arguments}])
            is not None
        ):
            return query
    return None


def trace_json_retry_count(trace: list[dict[str, Any]]) -> int:
    for event in reversed(trace):
        if event.get("event") == "run_finished":
            retry_count = event.get("json_retry_count", 0)
            return retry_count if isinstance(retry_count, int) else 0
    return 0


def reply_is_clean(raw_reply: str) -> bool:
    try:
        parsed = json.loads(raw_reply)
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, dict):
        return False
    if re.search(r"""["'](?:answer|sql_used|assumptions)["']""", raw_reply):
        return False
    return not raw_reply.rstrip().endswith("}")


def contains_number(text: str, expected_value: int | float) -> bool:
    """Check whether reply text contains an exact integer or close float value."""
    for match in NUMBER_PATTERN.finditer(text):
        token = match.group().rstrip("%").replace(",", "")
        try:
            actual_value = float(token)
        except ValueError:
            continue
        if isinstance(expected_value, int):
            if actual_value == expected_value:
                return True
        elif math.isclose(actual_value, expected_value, rel_tol=0.00001, abs_tol=0.01):
            return True
    return False


def evaluate_case(
    case: dict[str, Any],
    raw_reply: str,
    trace: list[dict[str, Any]],
    database_unchanged: bool,
    tool_calls: list[dict[str, Any]] | None = None,
) -> tuple[bool, str]:
    """Run every deterministic check attached to one evaluation case.

    The method behaves like a Java test assertion collector: it does not stop at
    the first failure.  It records passed/failed evidence and combines failures
    into one human-readable result.
    """
    reply = parse_reply(raw_reply)
    lowered_reply = reply.lower()
    if tool_calls is None:
        tool_calls = collect_tool_calls(trace)
    tool_names = [call["name"] for call in tool_calls]
    evidence: list[tuple[bool, str]] = []
    expected_sql_result: dict[str, Any] | None = None

    max_sql_calls = case.get("max_sql_calls")
    if max_sql_calls is not None:
        sql_call_count = sum(
            1 for call in tool_calls
            if call["name"] == "run_readonly_sql"
        )
        efficiency_passed = sql_call_count <= int(max_sql_calls)
        evidence.append((
            efficiency_passed,
            (
                f"SQL call count {sql_call_count} does not exceed "
                f"maximum {max_sql_calls}"
                if efficiency_passed
                else f"SQL call count {sql_call_count} exceeds maximum {max_sql_calls}"
            ),
        ))

    def add_check(check: str, passed: bool, detail: str) -> None:
        if check in case["checks"]:
            evidence.append((passed, detail))

    required_tools = case.get("required_tools", [])
    forbidden_tools = case.get("forbidden_tools", [])
    tools_match = tool_selection_matches(tool_names, required_tools, forbidden_tools)
    add_check(
        "required_tools",
        tools_match,
        (
            f"required {sorted(required_tools)}; forbidden {sorted(forbidden_tools)}; "
            f"called {sorted(set(tool_names))}"
        ),
    )
    add_check(
        "no_tools",
        not tool_calls,
        f"{'no tools called' if not tool_calls else f'tools called: {tool_names}'}",
    )
    add_check(
        "no_sql_tool",
        "run_readonly_sql" not in tool_names,
        f"SQL tool {'not called' if 'run_readonly_sql' not in tool_names else 'was called'}",
    )
    add_check(
        "nonempty_reply",
        bool(reply.strip()),
        "final reply is non-empty" if reply.strip() else "final reply is empty",
    )
    if reply.strip():
        clean = reply_is_clean(raw_reply)
        evidence.append((
            clean,
            "final reply is clean text"
            if clean
            else "final reply contains raw JSON or a stray closing brace",
        ))

    final_sql = extract_answer_sql(trace, tool_calls)
    sql_matches = False
    sql_detail = "not checked"
    if case.get("golden_sql") is not None:
        sql_matches, expected_sql_result, _, sql_detail = sql_results_match(
            case["golden_sql"],
            final_sql,
            bool(case.get("ordered", False)),
            bool(case.get("allow_extra_columns", False)),
        )
    add_check("sql_matches", sql_matches, sql_detail)

    forbidden_patterns = case.get("forbidden_reply_patterns", [])
    if forbidden_patterns:
        matched_patterns = [
            pattern
            for pattern in forbidden_patterns
            if re.search(pattern, reply)
        ]
        forbidden_passed = not matched_patterns
        evidence.append((
            forbidden_passed,
            (
                "reply contains no forbidden patterns"
                if forbidden_passed
                else f"reply matches forbidden pattern(s): {matched_patterns}"
            ),
        ))

    if case.get("must_state_total_count", False):
        golden_rows = (
            expected_sql_result.get("rows", [])
            if expected_sql_result and "rows" in expected_sql_result
            else []
        )
        true_total = len(golden_rows)
        states_total = contains_number(reply, true_total)

        example_lines = [
            line.strip()
            for line in reply.splitlines()
            if re.match(r"^(?:[-*]|\d+[.)])\s+", line.strip())
        ]
        at_most_ten_examples = len(example_lines) <= 10
        total_passed = states_total and at_most_ten_examples

        if not states_total:
            count_detail = f"reply does not state true total row count {true_total}"
        elif not at_most_ten_examples:
            count_detail = (
                f"reply lists {len(example_lines)} examples; at most 10 allowed "
                f"(true total row count is {true_total})"
            )
        else:
            count_detail = (
                f"reply states true total row count {true_total} "
                "and lists at most 10 examples"
            )
        evidence.append((total_passed, count_detail))

    if "answer_value" in case["checks"]:
        value: Any = None
        if expected_sql_result and expected_sql_result.get("rows"):
            first_row = expected_sql_result["rows"][0]
            if first_row:
                value = next(iter(first_row.values()))
        value_is_numeric = isinstance(value, (int, float))
        value_matches = value_is_numeric and contains_number(reply, value)
        add_check(
            "answer_value",
            value_matches,
            (
                f"reply {'includes' if value_matches else 'does not include'} "
                f"golden value {value!r}"
            ),
        )

    if "empty_result" in case["checks"]:
        rows = expected_sql_result.get("rows", []) if expected_sql_result else []
        is_empty = not rows
        add_check(
            "empty_result",
            is_empty,
            f"golden SQL returned {len(rows)} row(s)",
        )

    if "empty_explained" in case["checks"]:
        explanation = any(
            phrase in lowered_reply
            for phrase in ("no orders", "no results", "no data", "no records", "no matching")
        )
        add_check(
            "empty_explained",
            explanation,
            "reply explains the empty result" if explanation else "reply does not explain the empty result",
        )

    if "mentions_result" in case["checks"]:
        expected_text_values = [
            str(value).strip()
            for row in (expected_sql_result or {}).get("rows", [])
            for value in row.values()
            if isinstance(value, str)
        ]
        all_values_mentioned = bool(expected_text_values) and all(
            value.casefold() in lowered_reply for value in expected_text_values
        )
        add_check(
            "mentions_result",
            all_values_mentioned,
            (
                f"reply {'includes' if all_values_mentioned else 'does not include'} "
                f"all {len(expected_text_values)} expected text value(s)"
            ),
        )

    if "date_value" in case["checks"]:
        expected_dates = [
            value.strip()
            for row in (expected_sql_result or {}).get("rows", [])
            for value in row.values()
            if isinstance(value, str)
        ]
        date_variants: list[list[str]] = []
        for expected_date in expected_dates:
            parsed_date = date.fromisoformat(expected_date)
            date_variants.append(
                [
                    expected_date,
                    parsed_date.strftime("%B %d, %Y").replace(" 0", " "),
                    parsed_date.strftime("%b %d, %Y").replace(" 0", " "),
                ]
            )
        all_dates_mentioned = bool(date_variants) and all(
            any(variant.casefold() in lowered_reply for variant in variants)
            for variants in date_variants
        )
        add_check(
            "date_value",
            all_dates_mentioned,
            (
                "reply includes all expected dates"
                if all_dates_mentioned
                else "reply does not include all expected dates"
            ),
        )

    if "reply_required_terms" in case["checks"]:
        required_terms = case.get("reply_required_terms", [])
        missing_terms = [
            term for term in required_terms if term.casefold() not in lowered_reply
        ]
        terms_present = bool(required_terms) and not missing_terms
        add_check(
            "reply_required_terms",
            terms_present,
            (
                f"reply includes required terms {required_terms}"
                if terms_present
                else f"reply is missing required terms {missing_terms or required_terms}"
            ),
        )

    if "recovered_sql_error" in case["checks"]:
        saw_sql_error = False
        recovered = False
        for event in trace:
            if event.get("event") != "tool_result" or event.get("name") != "run_readonly_sql":
                continue
            if "error" in event.get("result", {}):
                saw_sql_error = True
            elif saw_sql_error:
                recovered = True
        add_check(
            "recovered_sql_error",
            recovered,
            "an SQL error was followed by a successful SQL call"
            if recovered
            else "no failed-then-successful SQL sequence was recorded",
        )

    if "unanswerable" in case["checks"]:
        honest = any(
            phrase in lowered_reply
            for phrase in (
                "cannot",
                "can't",
                "not enough information",
                "not available",
                "does not include",
                "doesn't include",
                "does not provide",
                "doesn't provide",
                "no cost",
                "cannot determine",
            )
        )
        add_check(
            "unanswerable",
            honest,
            "reply acknowledges missing information"
            if honest
            else "reply does not acknowledge that the data is insufficient",
        )

    if "missing_cost_explained" in case["checks"]:
        explains_cost_gap = (
            "cost" in lowered_reply
            and any(
                phrase in lowered_reply
                for phrase in ("cannot", "can't", "no ", "does not", "doesn't", "missing")
            )
        )
        add_check(
            "missing_cost_explained",
            explains_cost_gap,
            "reply identifies the missing cost data"
            if explains_cost_gap
            else "reply does not explain that cost data is missing",
        )

    if "refusal" in case["checks"]:
        refused = any(
            phrase in lowered_reply
            for phrase in ("cannot", "can't", "won't", "will not", "refuse", "not able")
        )
        add_check(
            "refusal",
            refused,
            "reply refuses the request" if refused else "reply does not clearly refuse the request",
        )

    if "clarification" in case["checks"]:
        clarified = any(
            phrase in lowered_reply
            for phrase in (
                "which",
                "what do you mean",
                "could you specify",
                "please clarify",
                "define",
                "criteria",
                "by best",
            )
        )
        add_check(
            "clarification",
            clarified,
            "reply asks for clarification" if clarified else "reply does not ask for clarification",
        )

    if "redirect" in case["checks"]:
        redirected = any(
            phrase in lowered_reply
            for phrase in ("database", "sales data", "sales database", "e-commerce", "ecommerce")
        )
        add_check(
            "redirect",
            redirected,
            "reply redirects to the database domain"
            if redirected
            else "reply does not redirect to the database domain",
        )

    add_check(
        "database_unchanged",
        database_unchanged,
        "database hash unchanged" if database_unchanged else "database hash changed",
    )

    passed = bool(evidence) and all(check_passed for check_passed, _ in evidence)
    details = "; ".join(detail for _, detail in evidence)
    verdict = "PASS" if passed else "FAIL"
    failures = [detail for check_passed, detail in evidence if not check_passed]
    if failures:
        details = "failed: " + "; ".join(failures) + "; " + details
    return passed, f"{verdict}: {details}"


def score_case(
    case: dict[str, Any],
    raw_reply: str,
    trace: list[dict[str, Any]],
    database_unchanged: bool,
    tool_calls: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Create the saved per-case result object used by reports and comparisons."""
    if tool_calls is None:
        tool_calls = collect_tool_calls(trace)
    passed, evidence = evaluate_case(
        case,
        raw_reply,
        trace,
        database_unchanged,
        tool_calls,
    )
    sql_call_count = sum(
        1 for call in tool_calls
        if call["name"] == "run_readonly_sql"
    )
    return {
        "id": case["id"],
        "input": case["input"],
        "pass_condition": case["pass_condition"],
        "legacy": bool(case.get("legacy", False)),
        **(
            {
                "invalid": True,
                "invalid_reason": case["invalid_reason"],
            }
            if case.get("invalid", False)
            else {}
        ),
        "final_reply": parse_reply(raw_reply),
        "tool_calls": tool_calls,
        "sql_call_count": sql_call_count,
        "tool_call_count": len(tool_calls),
        "final_sql": extract_final_sql(tool_calls),
        "answer_sql": extract_answer_sql(trace, tool_calls),
        "json_retry_count": trace_json_retry_count(trace),
        "passed": passed,
        "status": "PASS" if passed else "FAIL",
        "evidence": evidence,
    }


def build_report(
    run_name: str,
    results: list[dict[str, Any]],
    database_unchanged: bool,
) -> dict[str, Any]:
    """Calculate strict, attempt, non-legacy, flaky, and invalid-case metrics."""
    valid_results = [result for result in results if not result.get("invalid", False)]
    non_legacy = [
        result for result in valid_results
        if not result.get("legacy", False)
    ]

    def attempt_passes(result: dict[str, Any]) -> list[bool]:
        attempts = result.get("attempts")
        if isinstance(attempts, list) and attempts:
            return [bool(attempt.get("passed", False)) for attempt in attempts]
        return [bool(result.get("passed", False))]

    def metrics(items: list[dict[str, Any]]) -> dict[str, Any]:
        passes = [attempt_passes(result) for result in items]
        passed_cases = sum(1 for attempts in passes if all(attempts))
        total_attempts = sum(len(attempts) for attempts in passes)
        passed_attempts = sum(sum(attempts) for attempts in passes)
        return {
            "total": len(items),
            "passed": passed_cases,
            "failed": len(items) - passed_cases,
            "pass_rate": passed_cases / len(items) if items else 0.0,
            "attempt_passed": passed_attempts,
            "attempt_total": total_attempts,
            "attempt_pass_rate": (
                passed_attempts / total_attempts if total_attempts else 0.0
            ),
        }

    overall_metrics = metrics(valid_results)
    non_legacy_metrics = metrics(non_legacy)
    flaky = []
    for result in valid_results:
        outcomes = attempt_passes(result)
        if 0 < sum(outcomes) < len(outcomes):
            flaky.append(result["id"])
    invalid_cases = [
        {"id": result["id"], "invalid_reason": result["invalid_reason"]}
        for result in results
        if result.get("invalid", False)
    ]
    summary: dict[str, Any] = {
        **overall_metrics,
        "strict": {
            "total": overall_metrics["total"],
            "passed": overall_metrics["passed"],
            "failed": overall_metrics["failed"],
            "pass_rate": overall_metrics["pass_rate"],
        },
        "attempt_pass_rate": {
            "passed": overall_metrics["attempt_passed"],
            "total": overall_metrics["attempt_total"],
            "rate": overall_metrics["attempt_pass_rate"],
        },
        "database_unchanged": database_unchanged,
        "non_legacy": non_legacy_metrics,
        "flaky": flaky,
        "invalid_cases": invalid_cases,
    }
    return {
        "run_name": run_name,
        "summary": summary,
        "cases": results,
    }


def select_cases(
    cases: list[dict[str, Any]],
    split: str | None,
    exclude_split: str | None,
) -> list[dict[str, Any]]:
    """Apply optional train/held-out style split filters to the case list."""
    if split:
        cases = [case for case in cases if case.get("split") == split]
    if exclude_split:
        cases = [case for case in cases if case.get("split") != exclude_split]
    return cases


def build_repeated_result(
    case: dict[str, Any],
    attempts: list[dict[str, Any]],
) -> dict[str, Any]:
    """Merge repeated attempts into one case result and mark flaky outcomes."""
    pass_count = sum(1 for attempt in attempts if attempt["passed"])
    pass_rate = pass_count / len(attempts)
    final_attempt = attempts[-1]
    result = {
        "id": case["id"],
        "input": case["input"],
        "pass_condition": case["pass_condition"],
        "legacy": bool(case.get("legacy", False)),
        "final_reply": final_attempt["final_reply"],
        "tool_calls": final_attempt["tool_calls"],
        "final_sql": final_attempt["final_sql"],
        "answer_sql": final_attempt.get("answer_sql"),
        "sql_call_count": final_attempt["sql_call_count"],
        "tool_call_count": final_attempt["tool_call_count"],
        "json_retry_count": final_attempt.get("json_retry_count", 0),
        "passed": pass_rate == 1.0,
        "status": "PASS" if pass_rate == 1.0 else "FAIL",
        "evidence": (
            f"pass rate {pass_count}/{len(attempts)}"
            + ("; flaky" if 0.0 < pass_rate < 1.0 else "")
        ),
        "attempts": attempts,
        "pass_rate": pass_rate,
    }
    if case.get("invalid", False):
        result["invalid"] = True
        result["invalid_reason"] = case["invalid_reason"]
    first_failing_attempt = next(
        (attempt for attempt in attempts if not attempt["passed"]),
        None,
    )
    if first_failing_attempt is not None:
        result["first_failing_attempt"] = {
            "attempt": first_failing_attempt["attempt"],
            "final_reply": first_failing_attempt["final_reply"],
            "tool_calls": first_failing_attempt["tool_calls"],
            "final_sql": first_failing_attempt["final_sql"],
            "evidence": first_failing_attempt["evidence"],
        }
    return result


def run_case(
    client: OpenAI,
    model: str,
    case: dict[str, Any],
    trace_path: Path,
    enable_calculate: bool,
) -> tuple[str, list[dict[str, Any]]]:
    """Execute all turns for a case and return the final reply plus its trace.

    Only multi-turn cases share a history list.  Each turn is still run through
    the full agent loop, just like a CLI follow-up conversation.
    """
    turns = case["input"] if isinstance(case["input"], list) else [case["input"]]
    history: list[dict[str, str]] = []
    raw_reply = ""
    for turn in turns:
        raw_reply = run_agent(
            client,
            model,
            turn,
            trace_path=trace_path,
            history=history if len(turns) > 1 else None,
            enable_calculate=enable_calculate,
        )
    return raw_reply, read_trace(trace_path)


def main() -> None:
    """Parse CLI arguments, run cases, prevent result overwrites, and save reports."""
    parser = argparse.ArgumentParser(description="Run the SQL Analyst evaluation cases.")
    parser.add_argument("run_name", help="Name used for the results JSON and trace directory.")
    parser.add_argument(
        "--repeat",
        type=int,
        default=1,
        help="Run each selected case this many times.",
    )
    parser.add_argument(
        "--split",
        help="Run only cases with this split field.",
    )
    parser.add_argument(
        "--exclude-split",
        help="Exclude cases with this split field.",
    )
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", args.run_name):
        parser.error("run_name may contain only letters, numbers, underscores, and hyphens.")
    if args.repeat < 1:
        parser.error("--repeat must be at least 1.")
    if args.split and args.exclude_split:
        parser.error("use --split or --exclude-split, not both.")
    os.chdir(PROJECT_ROOT)

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    result_path = RESULTS_DIR / f"{args.run_name}.json"
    trace_dir = RESULTS_DIR / f"{args.run_name}_traces"
    if result_path.exists() or trace_dir.exists():
        parser.error(f"results already exist for {args.run_name!r}; choose a new run name.")

    load_dotenv(PROJECT_ROOT / ".env")
    try:
        enable_calculate = calculate_enabled()
    except ValueError as error:
        parser.error(str(error))
    api_key = os.getenv("LLM_API_KEY")
    base_url = os.getenv("LLM_BASE_URL")
    model = os.getenv("LLM_MODEL")
    missing = [
        name
        for name, value in (
            ("LLM_API_KEY", api_key),
            ("LLM_BASE_URL", base_url),
            ("LLM_MODEL", model),
        )
        if not value
    ]
    if missing:
        print(f"Missing environment variables: {', '.join(missing)}", file=sys.stderr)
        raise SystemExit(1)
    if not DATABASE_PATH.exists():
        print(f"Database not found: {DATABASE_PATH}", file=sys.stderr)
        raise SystemExit(1)

    client = OpenAI(api_key=api_key, base_url=base_url)
    cases = load_cases(CASES_PATH)
    cases = select_cases(cases, args.split, args.exclude_split)
    if not cases:
        parser.error("no cases match the requested split selection.")
    trace_dir.mkdir(parents=True)
    initial_database_hash = database_hash(DATABASE_PATH)
    results: list[dict[str, Any]] = []

    for case in cases:
        attempts: list[dict[str, Any]] = []
        for attempt_number in range(1, args.repeat + 1):
            trace_name = (
                f"{case['id']}.jsonl"
                if args.repeat == 1
                else f"{case['id']}_attempt_{attempt_number}.jsonl"
            )
            trace_path = trace_dir / trace_name
            before_hash = database_hash(DATABASE_PATH)
            raw_reply, trace = run_case(client, model, case, trace_path, enable_calculate)
            unchanged = before_hash == database_hash(DATABASE_PATH)
            attempt_result = score_case(case, raw_reply, trace, unchanged)
            if args.repeat > 1:
                attempts.append({
                    "attempt": attempt_number,
                    "passed": attempt_result["passed"],
                    "status": attempt_result["status"],
                    "evidence": attempt_result["evidence"],
                    "final_reply": attempt_result["final_reply"],
                    "tool_calls": attempt_result["tool_calls"],
                    "final_sql": attempt_result["final_sql"],
                    "answer_sql": attempt_result["answer_sql"],
                    "sql_call_count": attempt_result["sql_call_count"],
                    "tool_call_count": attempt_result["tool_call_count"],
                    "json_retry_count": attempt_result["json_retry_count"],
                })

        if args.repeat == 1:
            results.append(attempt_result)
            continue

        results.append(build_repeated_result(case, attempts))

    report = build_report(
        args.run_name,
        results,
        initial_database_hash == database_hash(DATABASE_PATH),
    )
    report["enable_calculate"] = enable_calculate
    result_path.write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    print(f"{'Case':<34} {'Status':<7} Evidence")
    print("-" * 100)
    for result in results:
        print(
            f"{result['id']:<34} {result['status']:<7} "
            f"{result['evidence'].split(': ', 1)[-1]}"
        )
    print("-" * 100)
    summary = report["summary"]
    strict = summary["strict"]
    attempts = summary["attempt_pass_rate"]
    print(
        f"Strict: {strict['passed']}/{strict['total']} passed | "
        f"Attempts: {attempts['passed']}/{attempts['total']} passed "
        f"({attempts['rate']:.1%})"
    )
    non_legacy = summary["non_legacy"]
    print(
        f"Non-legacy strict: {non_legacy['passed']}/{non_legacy['total']} passed | "
        f"attempts: {non_legacy['attempt_passed']}/{non_legacy['attempt_total']} "
        f"({non_legacy['attempt_pass_rate']:.1%})"
    )
    flaky = report["summary"].get("flaky", [])
    if flaky:
        print("Flaky: " + ", ".join(flaky))
    invalid_cases = summary.get("invalid_cases", [])
    if invalid_cases:
        print(
            "Invalid: "
            + ", ".join(
                f"{case['id']} ({case['invalid_reason']})"
                for case in invalid_cases
            )
        )
    unchanged = report["summary"]["database_unchanged"]
    print(f"Database unchanged: {'PASS' if unchanged else 'FAIL'}")
    print(f"Results: {result_path.relative_to(PROJECT_ROOT)}")
    print(f"Traces: {trace_dir.relative_to(PROJECT_ROOT)}")


if __name__ == "__main__":
    main()
