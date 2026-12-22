"""Connectivity and tool-call capability probe for an OpenAI-compatible provider.

This script requests a dummy function call and prints only whether tool_calls
was returned.  It does not query the database or expose API-key values.
"""

import os
import sys

from dotenv import load_dotenv
from openai import OpenAI


def main() -> None:
    """Load provider settings and verify that the endpoint supports required tool calls."""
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
        print(f"Missing environment variables: {', '.join(missing)}", file=sys.stderr)
        raise SystemExit(1)

    client = OpenAI(api_key=api_key, base_url=base_url)
    response = client.chat.completions.create(
        model=model,
        messages=[
            {
                "role": "user",
                "content": "Use the dummy tool.",
            }
        ],
        tools=[
            {
                "type": "function",
                "function": {
                    "name": "dummy",
                    "description": "A dummy tool used to verify tool calling.",
                    "parameters": {
                        "type": "object",
                        "properties": {},
                        "additionalProperties": False,
                    },
                },
            }
        ],
        tool_choice="required",
    )

    message = response.choices[0].message
    print(f"Response contains tool_calls: {bool(message.tool_calls)}")


if __name__ == "__main__":
    main()
