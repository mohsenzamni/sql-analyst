"""Interactive command-line chat for the SQL Analyst.

This is the user-facing read/evaluate/print loop.  It owns no SQL or model logic:
configuration and database operations are delegated to ``run_agent`` and its tools.
"""

import os
import sys

from dotenv import load_dotenv
from openai import OpenAI

from analyst.agent import run_agent
from analyst.guardrails import check_user_input


def main() -> None:
    """Keep an interactive read-print loop and pass follow-ups through shared history."""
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
    # list of dicts (like java: Map<String, String>) with "role" and "content" keys, passed to the model for context.
    history: list[dict[str, str]] = []
    print("SQL Analyst. Type 'exit' or 'quit' to leave.")
    while True:
        try:
            question = input("> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if question.lower() in {"exit", "quit"}:
            break
        guardrail_error = check_user_input(question)
        if guardrail_error:
            print(guardrail_error)
            continue
        print(run_agent(client, model, question, history=history))


if __name__ == "__main__":
    main()
