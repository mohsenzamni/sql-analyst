import json
import re
from pathlib import Path
from typing import Any

from openai import OpenAI
from pydantic import BaseModel, ConfigDict, ValidationError

from analyst.guardrails import check_user_input
from analyst.prompts import SYSTEM_PROMPT
from analyst.tools import TOOL_DEFINITIONS, TOOLS, calculate_enabled


MAX_STEPS = 8
TRACE_PATH = Path("traces") / "agent.jsonl"
MAX_HISTORY_MESSAGES = 12


class FinalAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    answer: str
    sql_used: str
    assumptions: list[str]


def parse_final_answer(content: str | None) -> FinalAnswer | None:
    if not content:
        return None

    stripped = content.strip()
    if stripped.startswith("```"):
        opening_fence = re.match(r"```(?:json)?\s*", stripped, re.IGNORECASE)
        if opening_fence is None:
            return None
        stripped = stripped[opening_fence.end():]

    try:
        parsed, _ = json.JSONDecoder().raw_decode(stripped.lstrip())
        if not isinstance(parsed, dict):
            return None
        return FinalAnswer.model_validate(parsed)
    except (json.JSONDecodeError, ValidationError):
        return None


def finish_run(
    question: str,
    final_answer: FinalAnswer,
    trace_path: Path,
    history: list[dict[str, str]] | None,
    output_invalid: bool = False,
    json_retry_count: int = 0,
) -> str:
    answer_json = final_answer.model_dump_json()
    append_trace(
        {
            "event": "run_finished",
            "answer": final_answer.model_dump(),
            "output_invalid": output_invalid,
            "json_retry_count": json_retry_count,
        },
        trace_path,
    )
    if history is not None:
        history.extend(
            [
                {"role": "user", "content": question},
                {"role": "assistant", "content": answer_json},
            ]
        )
    return final_answer.answer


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
    enable_calculate: bool | None = None,
) -> str:
    if enable_calculate is None:
        enable_calculate = calculate_enabled()
    tool_definitions = [
        definition for definition in TOOL_DEFINITIONS
        if enable_calculate or definition["function"]["name"] != "calculate"
    ]
    tools = {
        name: tool for name, tool in TOOLS.items()
        if enable_calculate or name != "calculate"
    }

    guardrail_error = check_user_input(question)
    if guardrail_error:
        final_answer = FinalAnswer(answer=guardrail_error, sql_used="", assumptions=[])
        append_trace(
            {"event": "run_started", "question": question, "max_steps": max_steps},
            trace_path,
        )
        return finish_run(question, final_answer, trace_path, history)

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
            tools=tool_definitions,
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
            final_answer = parse_final_answer(message.content)
            json_retry_count = 0
            if final_answer is None:
                json_retry_count = 1
                retry_messages = [
                    *messages,
                    {"role": "assistant", "content": message.content or ""},
                    {
                        "role": "user",
                        "content": (
                            "Your last message was not valid JSON with keys answer, "
                            "sql_used, assumptions. Return only that JSON object."
                        ),
                    },
                ]
                retry_response = client.chat.completions.create(
                    model=model,
                    temperature=0,
                    messages=retry_messages,
                    tools=[],
                )
                retry_message = retry_response.choices[0].message
                retry_tool_calls = retry_message.tool_calls or []
                append_trace(
                    {
                        "event": "llm_response",
                        "step": step + 2,
                        "content": retry_message.content,
                        "tool_calls": [
                            {
                                "id": tool_call.id,
                                "name": tool_call.function.name,
                                "arguments": tool_call.function.arguments,
                            }
                            for tool_call in retry_tool_calls
                        ],
                        "usage": usage_as_dict(getattr(retry_response, "usage", None)),
                        "json_retry": True,
                    },
                    trace_path,
                )
                final_answer = parse_final_answer(retry_message.content)
                if final_answer is None:
                    fallback = FinalAnswer(
                        answer="I could not produce a valid answer.",
                        sql_used=successful_sql or "",
                        assumptions=[],
                    )
                    return finish_run(
                        question,
                        fallback,
                        trace_path,
                        history,
                        output_invalid=True,
                        json_retry_count=json_retry_count,
                    )

            if not final_answer.sql_used:
                final_answer.sql_used = successful_sql or ""
            return finish_run(
                question,
                final_answer,
                trace_path,
                history,
                json_retry_count=json_retry_count,
            )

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
                tool = tools.get(tool_name)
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
    return finish_run(question, final_answer, trace_path, history)
