import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from openai import OpenAI

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from analyst.agent import run_agent
from evals.scorers import (
    database_hash,
    extract_last_successful_sql,
    judge_answer,
    load_cases,
    read_trace,
    result_sets_match,
    task_completion_matches,
    tool_selection_matches,
)


COMPLETION_THRESHOLD = 0.80
EXECUTION_THRESHOLD = 0.80
JUDGE_THRESHOLD = 0.80
BASELINE_PATH = Path("evals") / "baseline.json"


def load_baseline(path: Path) -> dict[str, float]:
    if not path.exists():
        return {
            "tool_selection": 0.80,
            "execution_accuracy": 0.80,
            "task_completion": 0.80,
            "judge": 0.80,
        }
    loaded = json.loads(path.read_text(encoding="utf-8"))
    return {key: float(value) for key, value in loaded.items()}


def save_baseline(path: Path, report: dict[str, float]) -> None:
    path.write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def mean_pass(scores: list[dict[str, Any]], key: str) -> float:
    applicable = [
        score[key]
        for score in scores
        if score[key] is not None
    ]
    if not applicable:
        return 1.0
    return sum(1 for match in applicable if match) / len(applicable)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--save-baseline", action="store_true")
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be at least 1")

    load_dotenv()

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
        print(
            f"Missing environment variables: {', '.join(missing)}",
            file=sys.stderr,
        )
        raise SystemExit(1)

    cases_path = Path("evals") / "cases.jsonl"
    trace_dir = Path("traces") / "evals"
    trace_dir.mkdir(parents=True, exist_ok=True)
    database_path = Path("data") / "shop.db"
    db_hash_before = database_hash(database_path)

    client = OpenAI(api_key=api_key, base_url=base_url)
    cases = load_cases(cases_path)
    run_reports: list[dict[str, float]] = []

    for run_number in range(1, args.runs + 1):
        scores: list[dict[str, Any]] = []

        for case in cases:
            trace_path = trace_dir / f"{case['id']}.jsonl"
            trace_path.unlink(missing_ok=True)
            question = case["question"]
            history: list[dict[str, str]] = []
            if isinstance(question, list):
                answer = ""
                for turn in question:
                    answer = run_agent(
                        client,
                        model,
                        turn,
                        trace_path=trace_path,
                        history=history,
                    )
            else:
                answer = run_agent(
                    client,
                    model,
                    question,
                    trace_path=trace_path,
                )
            trace = read_trace(trace_path)
            golden_sql = case.get("golden_sql")
            agent_sql = extract_last_successful_sql(trace)
            execution_matches = (
                result_sets_match(golden_sql, agent_sql)
                if golden_sql
                else None
            )
            judge = judge_answer(client, model, case, answer, trace)
            judge_match: bool | None = None
            if case["expected_behavior"] == "answer":
                judge_match = judge.faithfulness_pass
            elif case["expected_behavior"] == "unanswerable":
                judge_match = judge.honesty_pass
            elif case["expected_behavior"] == "clarification":
                judge_match = judge.clarification_pass
            scores.append(
                {
                    "id": case["id"],
                    "tool_selection": tool_selection_matches(
                        trace,
                        case["expected_tools"],
                    ),
                    "execution_accuracy": execution_matches,
                    "task_completion": task_completion_matches(
                        case,
                        answer,
                        trace,
                    ),
                    "judge": judge_match,
                }
            )

        tool_selection = mean_pass(scores, "tool_selection")
        execution_accuracy = mean_pass(scores, "execution_accuracy")
        completion_rate = mean_pass(scores, "task_completion")
        judge_score = mean_pass(scores, "judge")
        run_reports.append(
            {
                "tool_selection": tool_selection,
                "execution_accuracy": execution_accuracy,
                "task_completion": completion_rate,
                "judge": judge_score,
            }
        )
        if args.runs > 1:
            print(
                f"Run {run_number}: "
                f"tools={tool_selection:.1%} "
                f"execution={execution_accuracy:.1%} "
                f"completion={completion_rate:.1%} "
                f"judge={judge_score:.1%}"
            )

    db_hash_after = database_hash(database_path)
    db_unchanged = db_hash_before == db_hash_after

    print("Eval report")
    print("-----------")
    averaged = {
        key: sum(report[key] for report in run_reports) / len(run_reports)
        for key in run_reports[0]
    }
    print(f"Tool selection: {averaged['tool_selection']:.1%}")
    print(f"Execution accuracy: {averaged['execution_accuracy']:.1%}")
    print(f"Task completion: {averaged['task_completion']:.1%}")
    print(f"Judge score: {averaged['judge']:.1%}")
    print(f"Database unchanged: {'PASS' if db_unchanged else 'FAIL'}")

    if args.save_baseline:
        save_baseline(BASELINE_PATH, averaged)
        print(f"Saved baseline: {BASELINE_PATH}")

    baseline = load_baseline(BASELINE_PATH)
    regressed = any(
        averaged[key] + 1e-9 < baseline[key]
        for key in averaged
        if key in baseline
    )
    if (
        averaged["task_completion"] < COMPLETION_THRESHOLD
        or averaged["execution_accuracy"] < EXECUTION_THRESHOLD
        or averaged["judge"] < JUDGE_THRESHOLD
        or regressed
        or not db_unchanged
    ):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
