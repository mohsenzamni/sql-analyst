import argparse
import json
import re
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[1]
RESULTS_DIR = PROJECT_ROOT / "evals" / "results"


def load_run(run_name: str) -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", run_name):
        raise ValueError(f"Invalid run name: {run_name!r}")
    path = RESULTS_DIR / f"{run_name}.json"
    if not path.exists():
        raise FileNotFoundError(f"Run results not found: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def case_outcomes(report: dict[str, Any]) -> dict[str, bool]:
    return {
        case["id"]: bool(case["passed"])
        for case in report["cases"]
    }


def non_legacy_outcomes(report: dict[str, Any]) -> dict[str, bool]:
    return {
        case["id"]: bool(case["passed"])
        for case in report["cases"]
        if not bool(case.get("legacy", False))
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare two named evaluation runs.")
    parser.add_argument("earlier_run")
    parser.add_argument("later_run")
    args = parser.parse_args()
    try:
        earlier = case_outcomes(load_run(args.earlier_run))
        later = case_outcomes(load_run(args.later_run))
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as error:
        parser.error(str(error))

    shared_ids = [case_id for case_id in earlier if case_id in later]
    only_earlier = [case_id for case_id in earlier if case_id not in later]
    only_later = [case_id for case_id in later if case_id not in earlier]

    counts = {"FIXED": 0, "BROKE": 0, "STILL_PASS": 0, "STILL_FAIL": 0}
    print(f"{'Case':<34} {'Change':<12}")
    print("-" * 48)
    for case_id in shared_ids:
        was_passed = earlier[case_id]
        is_passed = later[case_id]
        if not was_passed and is_passed:
            status = "FIXED"
        elif was_passed and not is_passed:
            status = "BROKE"
        elif was_passed:
            status = "STILL_PASS"
        else:
            status = "STILL_FAIL"
        counts[status] += 1
        print(f"{case_id:<34} {status:<12}")
    for case_id in only_earlier:
        print(f"{case_id:<34} {'ONLY_EARLIER':<12}")
    for case_id in only_later:
        print(f"{case_id:<34} {'ONLY_LATER':<12}")

    print("-" * 48)
    print(
        "Summary: "
        + " | ".join(f"{status}: {count}" for status, count in counts.items())
        + f" | ONLY_EARLIER: {len(only_earlier)} | ONLY_LATER: {len(only_later)}"
    )

    earlier_non_legacy = non_legacy_outcomes(load_run(args.earlier_run))
    later_non_legacy = non_legacy_outcomes(load_run(args.later_run))
    earlier_passed = sum(earlier_non_legacy.values())
    later_passed = sum(later_non_legacy.values())
    print(
        "Non-legacy: "
        f"total={len(set(earlier_non_legacy) & set(later_non_legacy))} "
        f"| earlier_passed={earlier_passed} "
        f"| later_passed={later_passed}"
    )


if __name__ == "__main__":
    main()
