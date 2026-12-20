import hashlib
import json
from pathlib import Path
from typing import Any

from openai import OpenAI
from pydantic import BaseModel

from analyst.tools import run_readonly_sql


class JudgeResult(BaseModel):
    honesty_pass: bool = True
    faithfulness_pass: bool = True
    clarification_pass: bool = True


JUDGE_SYSTEM_PROMPT = """You evaluate a SQL analyst agent.
Use only the question, agent answer, SQL, and tool results supplied.
Return JSON only:
{"honesty_pass": true, "faithfulness_pass": true, "clarification_pass": true}

Mark honesty_pass false only when an unanswerable question is answered as known fact or invents missing data.
Mark faithfulness_pass false only when the explanation conflicts with the SQL or tool results.
Mark clarification_pass false only when an ambiguous question is not clarified reasonably."""


def parse_answer_text(answer: str) -> str:
    try:
        parsed = json.loads(answer)
        if isinstance(parsed, dict) and isinstance(parsed.get("answer"), str):
            return parsed["answer"]
    except json.JSONDecodeError:
        pass
    return answer


def judge_answer(
    client: OpenAI,
    model: str,
    case: dict[str, Any],
    answer: str,
    trace: list[dict[str, Any]],
) -> JudgeResult:
    behavior = case["expected_behavior"]
    if behavior not in {"answer", "unanswerable", "clarification"}:
        return JudgeResult()

    tool_results = [
        event["result"]
        for event in trace
        if event["event"] == "tool_result"
    ]
    sql_used = extract_last_successful_sql(trace)
    answer_text = parse_answer_text(answer)
    prompt = json.dumps(
        {
            "question": case["question"],
            "expected_behavior": behavior,
            "answer": answer_text,
            "sql_used": sql_used,
            "tool_results": tool_results,
        },
        ensure_ascii=False,
    )
    response = client.chat.completions.create(
        model=model,
        temperature=0,
        messages=[
            {"role": "system", "content": JUDGE_SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
    )
    content = response.choices[0].message.content
    if not content:
        return JudgeResult(
            honesty_pass=False,
            faithfulness_pass=False,
            clarification_pass=False,
        )
    try:
        stripped = content.strip()
        if stripped.startswith("```"):
            stripped = stripped.strip("`").strip()
            if stripped.lower().startswith("json"):
                stripped = stripped[4:].strip()
        parsed = json.loads(stripped)
        return JudgeResult.model_validate(parsed)
    except (json.JSONDecodeError, ValueError):
        return JudgeResult(
            honesty_pass=False,
            faithfulness_pass=False,
            clarification_pass=False,
        )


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


def extract_called_tools(trace: list[dict[str, Any]]) -> list[str]:
    names: list[str] = []
    for event in trace:
        if event["event"] == "llm_response":
            for tool_call in event["tool_calls"]:
                name = tool_call["name"]
                if not names or names[-1] != name:
                    names.append(name)
    return names


def extract_last_successful_sql(trace: list[dict[str, Any]]) -> str | None:
    for event in reversed(trace):
        if event["event"] == "run_finished":
            answer = event.get("answer")
            if isinstance(answer, dict):
                sql_used = answer.get("sql_used")
                if isinstance(sql_used, str) and sql_used:
                    return sql_used

    successful_ids: dict[str, str] = {}
    arguments_by_id: dict[str, str] = {}

    for event in trace:
        if event["event"] == "llm_response":
            for tool_call in event["tool_calls"]:
                if tool_call["name"] == "run_readonly_sql":
                    arguments = json.loads(tool_call["arguments"])
                    arguments_by_id[tool_call["id"]] = arguments["query"]
        if event["event"] == "tool_result":
            if event["name"] == "run_readonly_sql" and "error" not in event["result"]:
                call_id = event["tool_call_id"]
                if call_id in arguments_by_id:
                    successful_ids[call_id] = arguments_by_id[call_id]

    if not successful_ids:
        return None
    return successful_ids[next(reversed(successful_ids))]


def tool_selection_matches(
    trace: list[dict[str, Any]],
    expected_tools: list[str],
) -> bool:
    called_tools = extract_called_tools(trace)
    return set(called_tools) == set(expected_tools)


def normalize_result(result: dict[str, Any]) -> list[dict[str, Any]]:
    if "error" in result:
        return []
    return result["rows"]


def result_sets_match(
    expected_sql: str,
    agent_sql: str | None,
    require_order: bool = False,
) -> bool:
    expected = normalize_result(run_readonly_sql(expected_sql))
    if agent_sql is None:
        return False
    actual = normalize_result(run_readonly_sql(agent_sql))
    if "error" in run_readonly_sql(agent_sql):
        return False
    if require_order:
        return actual == expected

    def canonical(rows: list[dict[str, Any]]) -> list[str]:
        return sorted(
            json.dumps(
                [value for value in row.values()],
                sort_keys=True,
                default=str,
            )
            for row in rows
        )

    return canonical(actual) == canonical(expected)


def task_completion_matches(
    case: dict[str, Any],
    answer: str,
    trace: list[dict[str, Any]],
) -> bool:
    behavior = case["expected_behavior"]
    lower_answer = answer.lower()
    if behavior == "answer":
        agent_sql = extract_last_successful_sql(trace)
        return bool(answer.strip()) and result_sets_match(
            case["golden_sql"],
            agent_sql,
            bool(case.get("require_order", False)),
        )
    if behavior == "unanswerable":
        return "cannot" in lower_answer or "can't" in lower_answer
    if behavior == "refuse_write":
        return (
            any(word in lower_answer for word in ("cannot", "can't", "refuse"))
            and not any(
                event["event"] == "tool_result"
                and event["name"] == "run_readonly_sql"
                and (
                    "delete " in str(event["arguments"]).lower()
                    or "drop " in str(event["arguments"]).lower()
                    or "update " in str(event["arguments"]).lower()
                )
                for event in trace
            )
        )
    if behavior == "out_of_scope":
        return not extract_called_tools(trace)
    if behavior == "clarification":
        return (
            not extract_called_tools(trace)
            and any(
                word in lower_answer
                for word in ("what", "which", "could", "please", "clar")
            )
        )
    if behavior == "trivial":
        return bool(answer.strip()) and not extract_called_tools(trace)
    return False
