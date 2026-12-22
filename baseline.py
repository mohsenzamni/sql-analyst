"""Phase 1 demo: ask an OpenAI-compatible model to generate SQL directly.

There is deliberately no database execution or tool loop here.  It demonstrates
why a plain LLM call can invent table or column names: the model receives only
the question and schema text.
"""

import os
import sys

from dotenv import load_dotenv
from openai import OpenAI


SCHEMA = """
customers(id, name, country, signup_date)
products(id, name, category, price)
orders(id, customer_id, order_date, status)
order_items(id, order_id, product_id, quantity, unit_price)

Revenue is sum(quantity * unit_price) over order_items joined to orders,
excluding orders whose status is 'cancelled'.
Dates are ISO strings (YYYY-MM-DD). Use SQLite SQL.
"""


def main() -> None:
    """Load configuration, join command-line words into a question, and print SQL."""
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
        print('Usage: python baseline.py "Your question"', file=sys.stderr)
        raise SystemExit(1)

    question = " ".join(sys.argv[1:])
    client = OpenAI(api_key=api_key, base_url=base_url)
    response = client.chat.completions.create(
        model=model,
        temperature=0,
        messages=[
            {
                "role": "system",
                "content": (
                    "Write one SQLite SELECT statement answering the user's "
                    "question.\n"
                    f"Database schema:\n{SCHEMA}\n"
                    "Return only the SQL, with no markdown or explanation."
                ),
            },
            {"role": "user", "content": question},
        ],
    )

    sql = response.choices[0].message.content
    print(sql or "")


if __name__ == "__main__":
    main()
