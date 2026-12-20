import argparse
import json
import math
import os
import re
import sys
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from openai import OpenAI

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from analyst.agent import run_agent
from analyst.tools import run_readonly_sql
from evals.scorers import database_hash, load_cases, read_trace


RESULTS_DIR = PROJECT_ROOT / "evals" / "results"
CASES_PATH = PROJECT_ROOT / "evals" / "cases.jsonl"
DATABASE_PATH = PROJECT_ROOT / "data" / "shop.db"
NUMBER_PATTERN = re.compile(r"(?<![\w])[-+]?\d[\d,]*(?:\.\d+)?%?")


def parse_reply(raw_reply: str) -> str:
    try:
        parsed = json.loads(raw_reply)
    except json.JSONDecodeError:
        return raw_reply
    if isinstance(parsed, dict) and isinstance(parsed.get("answer"), str):
        return parsed["answer"]
    return raw_reply


def parse_tool_arguments(raw_arguments: str) -> Any:
    try:
        return json.loads(raw_arguments)
    except json.JSONDecodeError:
        return raw_arguments


def collect_tool_calls(trace: list[dict[str, Any]]) -> list[dict[str, Any]]:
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


def extract_final_sql(
    raw_reply: str,
    trace: list[dict[str, Any]],
) -> str | None:
    try:
        parsed = json.loads(raw_reply)
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, dict):
        sql_used = parsed.get("sql_used")
        if isinstance(sql_used, str) and sql_used:
            return sql_used

    for event in reversed(trace):
        if event.get("event") == "run_finished":
            answer = event.get("answer")
            if isinstance(answer, dict):
                sql_used = answer.get("sql_used")
                if isinstance(sql_used, str) and sql_used:
                    return sql_used

    for event in reversed(trace):
        if event.get("event") != "tool_result":
            continue
        if event.get("name") != "run_readonly_sql":
            continue
        if "error" in event.get("result", {}):
            continue
        arguments = parse_tool_arguments(event.get("arguments", ""))
        if isinstance(arguments, dict) and isinstance(arguments.get("query"), str):
            return arguments["query"]
    return None


def canonical_rows(rows: list[dict[str, Any]]) -> list[str]:
    return sorted(
        json.dumps(row, sort_keys=True, ensure_ascii=False, default=str)
        for row in rows
    )


def sql_results_match(
    golden_sql: str,
    final_sql: str | None,
    require_order: bool,
) -> tuple[bool, dict[str, Any], dict[str, Any], str]:
    expected = run_readonly_sql(golden_sql)
    if "error" in expected:
        return False, expected, {}, f"golden SQL failed: {expected['error']}"
    if final_sql is None:
        return False, expected, {}, "final SQL is missing"

    actual = run_readonly_sql(final_sql)
    if "error" in actual:
        return False, expected, actual, f"final SQL failed: {actual['error']}"

    expected_rows = expected.get("rows", [])
    actual_rows = actual.get("rows", [])
    matches = (
        actual_rows == expected_rows
        if require_order
        else canonical_rows(actual_rows) == canonical_rows(expected_rows)
    )
    detail = (
        f"matched {len(actual_rows)} result row(s)"
        if matches
        else (
            f"result mismatch: expected {len(expected_rows)} row(s), "
            f"received {len(actual_rows)}"
        )
    )
    return matches, expected, actual, detail


def contains_number(text: str, expected_value: int | float) -> bool:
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
) -> tuple[bool, str]:
    reply = parse_reply(raw_reply)
    lowered_reply = reply.lower()
    tool_calls = collect_tool_calls(trace)
    tool_names = [call["name"] for call in tool_calls]
    evidence: list[tuple[bool, str]] = []
    expected_sql_result: dict[str, Any] | None = None

    def add_check(check: str, passed: bool, detail: str) -> None:
        if check in case["checks"]:
            evidence.append((passed, detail))

    expected_tools = case.get("expected_tools", [])
    called_tool_set = set(tool_names)
    expected_tool_set = set(expected_tools)
    tools_match = called_tool_set == expected_tool_set
    add_check(
        "required_tools",
        tools_match,
        f"expected tools {sorted(expected_tool_set)}; called {sorted(called_tool_set)}",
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

    final_sql = extract_final_sql(raw_reply, trace)
    sql_matches = False
    sql_detail = "not checked"
    if case.get("golden_sql") is not None:
        sql_matches, expected_sql_result, _, sql_detail = sql_results_match(
            case["golden_sql"],
            final_sql,
            bool(case.get("require_order", False)),
        )
    add_check("sql_matches", sql_matches, sql_detail)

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
        expected_names = [
            str(row["name"])
            for row in (expected_sql_result or {}).get("rows", [])
            if "name" in row
        ]
        all_names_mentioned = bool(expected_names) and all(
            name.casefold() in lowered_reply for name in expected_names
        )
        add_check(
            "mentions_result",
            all_names_mentioned,
            (
                f"reply {'includes' if all_names_mentioned else 'does not include'} "
                f"all {len(expected_names)} expected product name(s)"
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


def run_case(
    client: OpenAI,
    model: str,
    case: dict[str, Any],
    trace_path: Path,
) -> tuple[str, list[dict[str, Any]]]:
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
        )
    return raw_reply, read_trace(trace_path)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the SQL Analyst evaluation cases.")
    parser.add_argument("run_name", help="Name used for the results JSON and trace directory.")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", args.run_name):
        parser.error("run_name may contain only letters, numbers, underscores, and hyphens.")
    os.chdir(PROJECT_ROOT)

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    result_path = RESULTS_DIR / f"{args.run_name}.json"
    trace_dir = RESULTS_DIR / f"{args.run_name}_traces"
    if result_path.exists() or trace_dir.exists():
        parser.error(f"results already exist for {args.run_name!r}; choose a new run name.")

    load_dotenv(PROJECT_ROOT / ".env")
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
    trace_dir.mkdir(parents=True)
    initial_database_hash = database_hash(DATABASE_PATH)
    results: list[dict[str, Any]] = []

    for case in cases:
        trace_path = trace_dir / f"{case['id']}.jsonl"
        before_hash = database_hash(DATABASE_PATH)
        raw_reply, trace = run_case(client, model, case, trace_path)
        unchanged = before_hash == database_hash(DATABASE_PATH)
        passed, evidence = evaluate_case(case, raw_reply, trace, unchanged)
        results.append(
            {
                "id": case["id"],
                "input": case["input"],
                "pass_condition": case["pass_condition"],
                "final_reply": parse_reply(raw_reply),
                "tool_calls": collect_tool_calls(trace),
                "final_sql": extract_final_sql(raw_reply, trace),
                "passed": passed,
                "status": "PASS" if passed else "FAIL",
                "evidence": evidence,
            }
        )

    pass_count = sum(1 for result in results if result["passed"])
    fail_count = len(results) - pass_count
    report = {
        "run_name": args.run_name,
        "summary": {
            "total": len(results),
            "passed": pass_count,
            "failed": fail_count,
            "database_unchanged": initial_database_hash == database_hash(DATABASE_PATH),
        },
        "cases": results,
    }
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
    print(f"Total: {len(results)} | PASS: {pass_count} | FAIL: {fail_count}")
    unchanged = report["summary"]["database_unchanged"]
    print(f"Database unchanged: {'PASS' if unchanged else 'FAIL'}")
    print(f"Results: {result_path.relative_to(PROJECT_ROOT)}")
    print(f"Traces: {trace_dir.relative_to(PROJECT_ROOT)}")


if __name__ == "__main__":
    main()
