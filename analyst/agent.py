import json
from pathlib import Path
from typing import Any

from openai import OpenAI
from pydantic import BaseModel, Field, ValidationError

from analyst.guardrails import check_user_input
from analyst.prompts import SYSTEM_PROMPT
from analyst.tools import TOOL_DEFINITIONS, TOOLS


MAX_STEPS = 8
TRACE_PATH = Path("traces") / "agent.jsonl"
MAX_HISTORY_MESSAGES = 12


class FinalAnswer(BaseModel):
    answer: str
    sql_used: str = ""
    assumptions: list[str] = Field(default_factory=list)


def parse_final_answer(content: str | None, sql_used: str | None) -> FinalAnswer:
    if content:
        try:
            stripped = content.strip()
            if stripped.startswith("```"):
                stripped = stripped.strip("`")
                if stripped.lower().startswith("json"):
                    stripped = stripped[4:].strip()
            parsed = json.loads(stripped)
            if not isinstance(parsed, dict):
                raise ValueError("Final answer must be a JSON object.")
            if not isinstance(parsed.get("answer"), str):
                parsed["answer"] = json.dumps(
                    parsed.get("answer"),
                    ensure_ascii=False,
                )
            return FinalAnswer.model_validate(parsed)
        except (json.JSONDecodeError, ValidationError, ValueError):
            pass
    return FinalAnswer(
        answer=content or "I could not produce an answer.",
        sql_used=sql_used or "",
        assumptions=[],
    )


def usage_as_dict(usage: Any) -> dict[str, Any]:
    if usage is None:
        return {}
    if isinstance(usage, dict):
        return usage
    return {
        key: getattr(usage, key)
        for key in ("prompt_tokens", "completion_tokens", "total_tokens")
        if getattr(usage, key, None) is not None
    }


def append_trace(event: dict[str, Any], trace_path: Path = TRACE_PATH) -> None:
    trace_path.parent.mkdir(parents=True, exist_ok=True)
    with trace_path.open("a", encoding="utf-8") as trace_file:
        trace_file.write(json.dumps(event) + "\n")


def run_agent(
    client: OpenAI,
    model: str,
    question: str,
    max_steps: int = MAX_STEPS,
    trace_path: Path = TRACE_PATH,
    history: list[dict[str, str]] | None = None,
) -> str:
    guardrail_error = check_user_input(question)
    if guardrail_error:
        final_answer = FinalAnswer(answer=guardrail_error, sql_used="", assumptions=[])
        answer_json = final_answer.model_dump_json()
        append_trace(
            {"event": "run_started", "question": question, "max_steps": max_steps},
            trace_path,
        )
        append_trace(
            {"event": "run_finished", "answer": final_answer.model_dump()},
            trace_path,
        )
        if history is not None:
            history.extend(
                [
                    {"role": "user", "content": question},
                    {"role": "assistant", "content": answer_json},
                ]
            )
        return answer_json

    if history is None:
        history_messages: list[dict[str, str]] = []
    else:
        history_messages = history

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        *history_messages[-MAX_HISTORY_MESSAGES:],
        {"role": "user", "content": question},
    ]

    append_trace(
        {"event": "run_started", "question": question, "max_steps": max_steps},
        trace_path,
    )
    successful_sql: str | None = None

    for step in range(max_steps):
        response = client.chat.completions.create(
            model=model,
            temperature=0,
            messages=messages,
            tools=TOOL_DEFINITIONS,
        )
        message = response.choices[0].message
        tool_calls = message.tool_calls or []
        accepted_tool_calls: list[Any] = []
        sql_call_accepted = False
        for tool_call in tool_calls:
            if tool_call.function.name == "run_readonly_sql":
                if sql_call_accepted:
                    continue
                sql_call_accepted = True
            accepted_tool_calls.append(tool_call)
        tool_calls = accepted_tool_calls

        append_trace(
            {
                "event": "llm_response",
                "step": step + 1,
                "content": message.content,
                "tool_calls": [
                    {
                        "id": tool_call.id,
                        "name": tool_call.function.name,
                        "arguments": tool_call.function.arguments,
                    }
                    for tool_call in tool_calls
                ],
                "usage": usage_as_dict(getattr(response, "usage", None)),
            },
            trace_path,
        )

        if not tool_calls:
            final_answer = parse_final_answer(message.content, successful_sql)
            if not final_answer.sql_used:
                final_answer.sql_used = successful_sql or ""
            answer_json = final_answer.model_dump_json()
            append_trace(
                {"event": "run_finished", "answer": final_answer.model_dump()},
                trace_path,
            )
            if history is not None:
                history.extend(
                    [
                        {"role": "user", "content": question},
                        {"role": "assistant", "content": answer_json},
                    ]
                )
            return answer_json

        assistant_tool_calls = [
            {
                "id": tool_call.id,
                "type": "function",
                "function": {
                    "name": tool_call.function.name,
                    "arguments": tool_call.function.arguments,
                },
            }
            for tool_call in tool_calls
        ]
        messages.append(
            {
                "role": "assistant",
                "content": message.content,
                "tool_calls": assistant_tool_calls,
            }
        )

        for tool_call in tool_calls:
            tool_name = tool_call.function.name
            try:
                arguments = json.loads(tool_call.function.arguments)
            except json.JSONDecodeError as error:
                tool_result: dict[str, Any] = {
                    "error": f"Invalid tool arguments: {error}"
                }
            else:
                tool = TOOLS.get(tool_name)
                if tool is None:
                    tool_result = {"error": f"Unknown tool requested: {tool_name}"}
                else:
                    try:
                        tool_result = tool(arguments)
                    except (KeyError, TypeError, ValueError) as error:
                        tool_result = {"error": f"Invalid tool arguments: {error}"}
                    if tool_name == "run_readonly_sql" and "error" not in tool_result:
                        successful_sql = arguments.get("query")

            append_trace(
                {
                    "event": "tool_result",
                    "step": step + 1,
                    "tool_call_id": tool_call.id,
                    "name": tool_name,
                    "arguments": tool_call.function.arguments,
                    "result": tool_result,
                },
                trace_path,
            )
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tool_call.id,
                    "content": json.dumps(tool_result),
                }
            )

    append_trace(
        {"event": "step_limit_reached", "max_steps": max_steps},
        trace_path,
    )
    final_answer = FinalAnswer(
        answer="I could not complete the answer within the step limit.",
        sql_used=successful_sql or "",
        assumptions=[],
    )
    answer_json = final_answer.model_dump_json()
    if history is not None:
        history.extend(
            [
                {"role": "user", "content": question},
                {"role": "assistant", "content": answer_json},
            ]
        )
    return answer_json
