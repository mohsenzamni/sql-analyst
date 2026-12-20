import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any

from analyst.tools import run_readonly_sql


def load_cases(path: Path) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as case_file:
        for line in case_file:
            if line.strip():
                cases.append(json.loads(line))
    return cases


def database_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_trace(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def tool_selection_matches(
    called_tools: list[str],
    required_tools: list[str],
    forbidden_tools: list[str],
) -> bool:
    # Extra helpful calls (for example list_tables before a query) are allowed
    # unless a case explicitly forbids them.
    called = set(called_tools)
    return set(required_tools) <= called and not called & set(forbidden_tools)


def normalize_value(value: Any) -> Any:
    # Rounding stops float noise from AVG or SUM results causing false failures.
    if isinstance(value, float):
        return round(value, 2)
    return value


def rows_match(
    expected_rows: list[dict[str, Any]],
    actual_rows: list[dict[str, Any]],
    require_order: bool,
) -> bool:
    # Column names and aliases are ignored on purpose: only returned values count.
    expected = [tuple(normalize_value(value) for value in row.values()) for row in expected_rows]
    actual = [tuple(normalize_value(value) for value in row.values()) for row in actual_rows]
    if require_order:
        return expected == actual
    return Counter(expected) == Counter(actual)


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
    matches = rows_match(expected_rows, actual_rows, require_order)
    detail = (
        f"matched {len(actual_rows)} result row(s)"
        if matches
        else (
            f"result mismatch: expected {len(expected_rows)} row(s), "
            f"received {len(actual_rows)}"
        )
    )
    return matches, expected, actual, detail
