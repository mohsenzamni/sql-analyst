import json
from pathlib import Path
from typing import Any

from openai import OpenAI

from analyst.prompts import SYSTEM_PROMPT
from analyst.tools import TOOL_DEFINITIONS, TOOLS


MAX_STEPS = 8
TRACE_PATH = Path("traces") / "agent.jsonl"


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
) -> str:
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": question},
    ]

    append_trace(
        {"event": "run_started", "question": question, "max_steps": max_steps},
        trace_path,
    )

    for step in range(max_steps):
        response = client.chat.completions.create(
            model=model,
            temperature=0,
            messages=messages,
            tools=TOOL_DEFINITIONS,
        )
        message = response.choices[0].message
        tool_calls = message.tool_calls or []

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
            append_trace(
                {"event": "run_finished", "answer": message.content},
                trace_path,
            )
            return message.content or ""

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
    return "I could not complete the answer within the step limit."
