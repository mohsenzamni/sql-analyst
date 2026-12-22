"""Low-level evaluation helpers for cases and SQL result comparison.

This module has no LLM dependency.  Its functions read the JSONL case file,
open the SQLite database in read-only mode, compare golden SQL with agent SQL,
and extract data-safety evidence from database hashes.

Think of this module as a Java test utility package: pure-ish comparison
functions are paired with one read-only database executor.
"""

import hashlib
import json
import sqlite3
from collections import Counter
from pathlib import Path
from typing import Any

from analyst.guardrails import validate_readonly_sql


DATABASE_PATH = Path("data") / "shop.db"


def load_cases(path: Path) -> list[dict[str, Any]]:
    """Load one JSON case object per non-empty line from a JSONL file.

    JSONL is similar to a file containing one JSON object per record.  It is
    easier to append and inspect than a single large JSON array.
    """
    cases: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as case_file:
        for line in case_file:
            if line.strip():
                cases.append(json.loads(line))
    return cases


def database_hash(path: Path) -> str:
    """Return a SHA-256 file hash used to detect database writes."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_trace(path: Path) -> list[dict[str, Any]]:
    """Read a JSONL trace into a list of event dictionaries."""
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


def execute_sql_uncapped(query: str) -> dict[str, Any]:
    """Run validated SQL without the agent's 100-row result cap.

    Evaluations need complete result sets so that row counts and ordered output
    can be compared accurately.  The connection is still opened read-only.
    """
    validation_error = validate_readonly_sql(query)
    if validation_error:
        return {"error": validation_error}

    try:
        uri = f"{DATABASE_PATH.resolve().as_uri()}?mode=ro"
        with sqlite3.connect(uri, uri=True) as connection:
            cursor = connection.execute(query)
            column_names = [column[0] for column in cursor.description]
            rows = cursor.fetchall()
    except sqlite3.Error as error:
        return {"error": str(error)}

    return {
        "columns": column_names,
        "rows": [dict(zip(column_names, row)) for row in rows],
        "row_count": len(rows),
    }


def extra_columns_rows_match(
    expected_rows: list[dict[str, Any]],
    actual_rows: list[dict[str, Any]],
    require_order: bool,
) -> bool:
    """Compare result rows while allowing extra non-key output columns.

    The expected first column is treated as the row key.  The function searches
    for an actual output column set containing matching key values, then checks
    each expected value against a matching actual column.
    """
    if not expected_rows or not actual_rows:
        return not expected_rows and not actual_rows

    expected_columns = list(expected_rows[0])
    actual_columns = list(actual_rows[0])
    if not expected_columns or not actual_columns:
        return False

    key_column = expected_columns[0]
    expected_keys = [normalize_value(row[key_column]) for row in expected_rows]
    if len(set(expected_keys)) != len(expected_keys):
        return False

    for actual_key_column in actual_columns:
        actual_keys = [
            normalize_value(row[actual_key_column])
            for row in actual_rows
        ]
        if len(set(actual_keys)) != len(actual_keys):
            continue
        if Counter(expected_keys) != Counter(actual_keys):
            continue

        actual_by_key = {
            normalize_value(row[actual_key_column]): row
            for row in actual_rows
        }
        if require_order and actual_keys != expected_keys:
            continue

        columns_match = True
        for expected_column in expected_columns:
            has_matching_column = any(
                all(
                    normalize_value(
                        actual_by_key[normalize_value(expected_row[key_column])][actual_column]
                    )
                    == normalize_value(expected_row[expected_column])
                    for expected_row in expected_rows
                )
                for actual_column in actual_columns
            )
            if not has_matching_column:
                columns_match = False
                break
        if columns_match:
            return True

    return False


def sql_results_match(
    golden_sql: str,
    final_sql: str | None,
    require_order: bool,
    allow_extra_columns: bool = False,
) -> tuple[bool, dict[str, Any], dict[str, Any], str]:
    """Execute and compare golden SQL with the SQL produced by the agent.

    The tuple result is: (matched, golden_result, actual_result, detail_text).
    This is analogous to a Java method returning a small result record instead
    of raising an exception for a normal mismatch.
    """
    expected = execute_sql_uncapped(golden_sql)
    if "error" in expected:
        return False, expected, {}, f"golden SQL failed: {expected['error']}"
    if final_sql is None:
        return False, expected, {}, "final SQL is missing"

    actual = execute_sql_uncapped(final_sql)
    if "error" in actual:
        return False, expected, actual, f"final SQL failed: {actual['error']}"

    expected_rows = expected.get("rows", [])
    actual_rows = actual.get("rows", [])
    matches = (
        extra_columns_rows_match(expected_rows, actual_rows, require_order)
        if allow_extra_columns
        else rows_match(expected_rows, actual_rows, require_order)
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
