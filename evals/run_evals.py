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
    load_cases,
    read_trace,
    result_sets_match,
    task_completion_matches,
    tool_selection_matches,
)


COMPLETION_THRESHOLD = 0.80
EXECUTION_THRESHOLD = 0.80


def main() -> None:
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
            }
        )

    db_hash_after = database_hash(database_path)
    db_unchanged = db_hash_before == db_hash_after

    tool_selection = sum(
        1 for score in scores if score["tool_selection"]
    ) / len(scores)
    execution_cases = [
        score["execution_accuracy"]
        for score in scores
        if score["execution_accuracy"] is not None
    ]
    execution_accuracy = (
        sum(1 for match in execution_cases if match) / len(execution_cases)
        if execution_cases
        else 1.0
    )
    completion_rate = sum(
        1 for score in scores if score["task_completion"]
    ) / len(scores)

    print("Eval report")
    print("-----------")
    for score in scores:
        print(
            f"{score['id']}: "
            f"tools={'PASS' if score['tool_selection'] else 'FAIL'} "
            f"execution="
            f"{'PASS' if score['execution_accuracy'] else 'N/A' if score['execution_accuracy'] is None else 'FAIL'} "
            f"completion={'PASS' if score['task_completion'] else 'FAIL'}"
        )
    print(f"Tool selection: {tool_selection:.1%}")
    print(f"Execution accuracy: {execution_accuracy:.1%}")
    print(f"Task completion: {completion_rate:.1%}")
    print(f"Database unchanged: {'PASS' if db_unchanged else 'FAIL'}")

    if (
        completion_rate < COMPLETION_THRESHOLD
        or execution_accuracy < EXECUTION_THRESHOLD
        or not db_unchanged
    ):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
