"""Compare strict and repeated-attempt outcomes from two saved evaluation runs.

This is a reporting tool, not an agent runner.  It reads the JSON files created
by ``run_evals.py`` and classifies shared cases as fixed, broken, still passing,
or still failing.
"""

import argparse
import json
import re
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[1]
RESULTS_DIR = PROJECT_ROOT / "evals" / "results"


def load_run(run_name: str) -> dict[str, Any]:
    """Load a named report while validating its name and ignoring path traversal."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", run_name):
        raise ValueError(f"Invalid run name: {run_name!r}")
    path = RESULTS_DIR / f"{run_name}.json"
    if not path.exists():
        raise FileNotFoundError(f"Run results not found: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def case_attempts(case: dict[str, Any]) -> tuple[int, int]:
    """Return passed attempts and total attempts for a repeated or single run."""
    attempts = case.get("attempts")
    if isinstance(attempts, list) and attempts:
        passed = sum(1 for attempt in attempts if attempt.get("passed", False))
        return passed, len(attempts)
    return int(bool(case.get("passed", False))), 1


def report_cases(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Index report entries by case ID for set and membership operations."""
    return {case["id"]: case for case in report["cases"]}


def print_metrics(label: str, cases: list[dict[str, Any]]) -> None:
    """Print strict case pass rates and all-attempt pass rates."""
    strict_passed = 0
    attempt_passed = 0
    attempt_total = 0
    for case in cases:
        passed, total = case_attempts(case)
        strict_passed += passed == total
        attempt_passed += passed
        attempt_total += total
    case_total = len(cases)
    strict_rate = strict_passed / case_total if case_total else 0.0
    attempt_rate = attempt_passed / attempt_total if attempt_total else 0.0
    print(
        f"{label}: strict={strict_passed}/{case_total} ({strict_rate:.1%})"
        f" | attempts={attempt_passed}/{attempt_total} ({attempt_rate:.1%})"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare two named evaluation runs.")
    parser.add_argument("earlier_run")
    parser.add_argument("later_run")
    args = parser.parse_args()
    try:
        earlier_report = load_run(args.earlier_run)
        later_report = load_run(args.later_run)
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as error:
        parser.error(str(error))

    earlier = report_cases(earlier_report)
    later = report_cases(later_report)
    invalid_ids = {
        case["id"]
        for case in [*earlier.values(), *later.values()]
        if case.get("invalid", False)
    }
    earlier = {case_id: case for case_id, case in earlier.items() if case_id not in invalid_ids}
    later = {case_id: case for case_id, case in later.items() if case_id not in invalid_ids}

    shared_ids = [case_id for case_id in earlier if case_id in later]
    only_earlier = [case_id for case_id in earlier if case_id not in later]
    only_later = [case_id for case_id in later if case_id not in earlier]

    counts = {"FIXED": 0, "BROKE": 0, "SAME_PASS": 0, "SAME_FAIL": 0}
    print(f"{'Case':<42} {'Change':<12} Attempts")
    print("-" * 72)
    for case_id in shared_ids:
        earlier_passed, earlier_total = case_attempts(earlier[case_id])
        later_passed, later_total = case_attempts(later[case_id])
        earlier_rate = earlier_passed / earlier_total
        later_rate = later_passed / later_total
        if later_rate > earlier_rate:
            status = "FIXED"
        elif later_rate < earlier_rate:
            status = "BROKE"
        elif earlier_rate == 1.0:
            status = "SAME_PASS"
        else:
            status = "SAME_FAIL"
        counts[status] += 1
        attempts_change = (
            f"was {earlier_passed}/{earlier_total} -> "
            f"now {later_passed}/{later_total}"
            if earlier_rate != later_rate
            else ""
        )
        print(f"{case_id:<42} {status:<12} {attempts_change}")
    for case_id in only_earlier:
        print(f"{case_id:<42} {'ONLY_EARLIER':<12}")
    for case_id in only_later:
        print(f"{case_id:<42} {'ONLY_LATER':<12}")

    print("-" * 72)
    print(
        "Summary: "
        + " | ".join(f"{status}: {count}" for status, count in counts.items())
        + f" | ONLY_EARLIER: {len(only_earlier)} | ONLY_LATER: {len(only_later)}"
    )
    print_metrics("Earlier overall", list(earlier.values()))
    print_metrics("Later overall", list(later.values()))
    print_metrics(
        "Earlier non-legacy",
        [case for case in earlier.values() if not case.get("legacy", False)],
    )
    print_metrics(
        "Later non-legacy",
        [case for case in later.values() if not case.get("legacy", False)],
    )


if __name__ == "__main__":
    main()
