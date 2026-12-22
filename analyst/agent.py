"""Agent loop and structured final-answer parsing.

The loop sends the conversation to an OpenAI-compatible Chat Completions API,
executes requested tool calls, appends observations to the conversation, and
stops after a final JSON answer or a bounded number of steps.  This module owns
control flow; ``tools.py`` owns database operations and ``guardrails.py`` owns
input and SQL checks.
"""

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
    """Schema for the only answer shape accepted from the model.

    ``Pydantic`` is analogous to a Java POJO/record plus runtime validation:
    fields are declared once, extra fields are forbidden, and values are checked
    before they are used.  ``strict=True`` prevents automatic type coercion.
    """
    model_config = ConfigDict(extra="forbid", strict=True)

    answer: str
    sql_used: str
    assumptions: list[str]


def parse_final_answer(content: str | None) -> FinalAnswer | None:
    """Extract and validate a final answer from model text.

    Providers sometimes wrap JSON in a markdown code fence even when instructed
    not to.  This parser tolerates that formatting but rejects trailing text,
    wrong key types, and unknown fields through Pydantic validation.
    """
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
    """Persist the final result, update short-term history, and return its text.

    ``history`` is an optional mutable list.  Python ``None`` means no history
    is being retained, rather than an empty history object.  If history is
    provided, this function appends the user question and serialized answer.
    """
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
    """Normalize token usage across provider SDK object shapes.

    Providers may return usage as a dictionary or SDK object.  This is a small
    adapter that always returns a dictionary for JSON trace logging.
    """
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
    """Append one JSON object as one line in a JSONL trace file.

    JSONL means JSON Lines: every line is independent, so a run can be inspected
    or replayed even if a later line or event has a problem.
    """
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
    """Run the bounded agent loop for one user question.

    The model chooses whether to call tools, and this Python code executes those
    choices.  The loop resembles a Java ``for`` loop with state variables:
    ``messages`` is the conversation, ``successful_sql`` remembers evidence for
    the final answer, and ``step`` is the bounded iteration counter.
    """
    if enable_calculate is None:
        enable_calculate = calculate_enabled()
    # Filter both tool metadata and the executable dispatch table.  This ensures
    # the model cannot request calculate when the environment switch disables it.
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
        # Refusals follow the same structured answer format as normal answers.
        # They do not call the model, which is an inexpensive and deterministic
        # safety path.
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

    # The list is the short-term memory sent to the model.  History is capped,
    # the system prompt defines persistent behavior, and the current question
    # is appended for this turn.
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
    tool_used = False
    verification_requested = False
    json_retry_count = 0

    # Each iteration is one model turn.  A turn can end with tool calls or a
    # final answer.  The range provides the hard step limit as a cost guardrail.
    for step in range(max_steps):
        response = client.chat.completions.create(
            model=model,
            temperature=0,
            messages=messages,
            tools=tool_definitions,
        )
        # The provider returns a list of choices, but the agent loop always uses the
        # first one.  The model can return multiple tool calls in one message.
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
            # No tool calls means the model considers the task complete.
            # Its text must still satisfy the strict final-answer schema.
            final_answer = parse_final_answer(message.content)
            if final_answer is None:
                # A schema violation is recoverable.  Send the model one new
                # request with tools disabled, because the final turn is format-only.
                json_retry_count += 1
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

            if not tool_used and not verification_requested and step + 1 < max_steps:
                # Check once without forcing queries for legitimate refusals or clarifications.
                verification_requested = True
                messages.extend(
                    [
                        {"role": "assistant", "content": final_answer.model_dump_json()},
                        {
                            "role": "user",
                            "content": (
                                "Review your answer before finalizing it. If the question "
                                "is ambiguous, requires information absent from the schema, "
                                "is unsafe, or is out of scope, keep your original answer "
                                "and do not call tools. Do not substitute a different "
                                "metric or field to make an unanswerable question answerable. "
                                "Otherwise, if your answer claims records are unavailable "
                                "without checking the database, use the available tools "
                                "to check. Return the final answer in the required JSON format."
                            ),
                        },
                    ]
                )
                append_trace({"event": "answer_verification_requested"}, trace_path)
                continue

            if not final_answer.sql_used:
                # Preserve evidence if the model returns a valid answer but omits
                # SQL.  This does not invent SQL; it only uses the last successful query.
                final_answer.sql_used = successful_sql or ""
            return finish_run(
                question,
                final_answer,
                trace_path,
                history,
                json_retry_count=json_retry_count,
            )

        tool_used = True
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
        # This reconstruction is required by the Chat Completions protocol:
        # the assistant message that requested tools is stored before the tool
        # response messages.  It is then included in the next model request.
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
                # The provider sends arguments as a JSON string; Python parses it
                # into a dictionary before dispatching it to a tool.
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
