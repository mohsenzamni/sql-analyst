"""Re-score a saved evaluation run without calling the LLM again.

This utility is useful after changing scorer logic: old reply and trace files
can be read, re-evaluated, and written under a new run name while the database
and model provider remain untouched.
"""

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from evals.run_evals import build_report, build_repeated_result, score_case
from evals.scorers import load_cases, read_trace


RESULTS_DIR = PROJECT_ROOT / "evals" / "results"
CASES_PATH = PROJECT_ROOT / "evals" / "cases.jsonl"


def raw_final_reply(trace: list[dict[str, Any]], fallback: str) -> str:
    """Recover the natural-language answer from a trace, with a saved fallback."""
    for event in reversed(trace):
        if event.get("event") != "run_finished":
            continue
        answer = event.get("answer")
        if isinstance(answer, dict) and isinstance(answer.get("answer"), str):
            return answer["answer"]
        break

    for event in reversed(trace):
        if event.get("event") == "llm_response":
            content = event.get("content")
            if isinstance(content, str):
                return content
            break
    return fallback


def rescore_run(run_name: str, output_name: str | None = None) -> Path:
    # Re-scores saved replies and traces only; the LLM is never called. The
    # original result file is read, never written.
    source = json.loads((RESULTS_DIR / f"{run_name}.json").read_text(encoding="utf-8"))
    database_unchanged = bool(source["summary"]["database_unchanged"])
    cases = {case["id"]: case for case in load_cases(CASES_PATH)}
    trace_dir = RESULTS_DIR / f"{run_name}_traces"

    results: list[dict[str, Any]] = []
    for stored in source["cases"]:
        if "attempts" in stored:
            attempts: list[dict[str, Any]] = []
            for stored_attempt in stored["attempts"]:
                attempt_number = stored_attempt["attempt"]
                trace = read_trace(
                    trace_dir / f"{stored['id']}_attempt_{attempt_number}.jsonl"
                )
                attempt_result = score_case(
                    cases[stored["id"]],
                    raw_final_reply(trace, stored_attempt["final_reply"]),
                    trace,
                    database_unchanged,
                    stored_attempt.get("tool_calls", []),
                )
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
            results.append(build_repeated_result(cases[stored["id"]], attempts))
        else:
            trace = read_trace(trace_dir / f"{stored['id']}.jsonl")
            results.append(
                score_case(
                    cases[stored["id"]],
                    raw_final_reply(trace, stored["final_reply"]),
                    trace,
                    database_unchanged,
                    stored.get("tool_calls", []),
                )
            )

    result_name = output_name or f"{run_name}_rescored"
    report = build_report(result_name, results, database_unchanged)
    if "enable_calculate" in source:
        report["enable_calculate"] = source["enable_calculate"]
    target = RESULTS_DIR / f"{result_name}.json"
    if target.exists():
        raise FileExistsError(f"Rescored results already exist: {target}")
    target.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return target


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Re-score saved runs with the current scorer, without calling the LLM."
    )
    parser.add_argument("run_names", nargs="+", help="Existing run names, e.g. baseline run_8")
    parser.add_argument("--output", help="Output run name (only with one input run).")
    args = parser.parse_args()
    if args.output and len(args.run_names) != 1:
        parser.error("--output can only be used with one input run.")
    if args.output and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", args.output):
        parser.error(f"invalid output run name: {args.output!r}")
    for run_name in args.run_names:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", run_name):
            parser.error(f"invalid run name: {run_name!r}")
        target = rescore_run(run_name, args.output)
        print(f"Wrote {target.relative_to(PROJECT_ROOT)}")


if __name__ == "__main__":
    main()
