"""Phase 2 demo: one round of OpenAI-compatible tool calling.

This script performs one model call, executes at most one tool requested by the
model, sends that result back once, and prints the final text.  It is not the
full agent loop: repeated tool calls and step limits are added in ``agent.py``.
"""

import json
import os
import sys

from dotenv import load_dotenv
from openai import OpenAI

from analyst.prompts import SYSTEM_PROMPT
from analyst.tools import TOOL_DEFINITIONS, TOOLS


def main() -> None:
    """Load configuration, make one tool round, and print the model's final reply."""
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

    if len(sys.argv) < 2:
        print('Usage: python phase2.py "Your question"', file=sys.stderr)
        raise SystemExit(1)

    question = " ".join(sys.argv[1:])
    client = OpenAI(api_key=api_key, base_url=base_url)
    messages: list[dict[str, object]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": question},
    ]

    response = client.chat.completions.create(
        model=model,
        temperature=0,
        messages=messages,
        tools=TOOL_DEFINITIONS,
    )
    message = response.choices[0].message

    if not message.tool_calls:
        print(message.content or "")
        return

    tool_call = message.tool_calls[0]
    tool_name = tool_call.function.name
    arguments = json.loads(tool_call.function.arguments)

    if tool_name not in TOOLS:
        print(f"Unknown tool requested: {tool_name}", file=sys.stderr)
        return

    tool_result = TOOLS[tool_name](arguments)

    messages.append(
        {
            "role": "assistant",
            "content": message.content,
            "tool_calls": [
                {
                    "id": tool_call.id,
                    "type": "function",
                    "function": {
                        "name": tool_name,
                        "arguments": tool_call.function.arguments,
                    },
                }
            ],
        }
    )
    messages.append(
        {
            "role": "tool",
            "tool_call_id": tool_call.id,
            "content": json.dumps(tool_result),
        }
    )

    final_response = client.chat.completions.create(
        model=model,
        temperature=0,
        messages=messages,
    )
    print(final_response.choices[0].message.content or "")


if __name__ == "__main__":
    main()
