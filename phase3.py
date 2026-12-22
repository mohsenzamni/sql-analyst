"""Phase 3 demo entry point for the bounded, hand-written agent loop.

This thin executable loads environment configuration and delegates the question
to ``run_agent``.  The loop, tools, memory, and tracing live in ``analyst``.
"""

import os
import sys

from dotenv import load_dotenv
from openai import OpenAI

from analyst.agent import run_agent


def main() -> None:
    """Load configuration and print one complete run from the agent loop."""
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
        print('Usage: python phase3.py "Your question"', file=sys.stderr)
        raise SystemExit(1)

    question = " ".join(sys.argv[1:])
    client = OpenAI(api_key=api_key, base_url=base_url)
    print(run_agent(client, model, question))


if __name__ == "__main__":
    main()
