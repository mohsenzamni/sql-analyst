"""Cheap safety checks for user input and generated SQL.

These checks are the first and last text-based guardrails.  The database
connection in ``tools.py`` provides the stronger guarantee: it is opened with
SQLite's read-only mode, so a write cannot succeed even if a check is bypassed.
"""

import re


WRITE_WORDS = (
    # These words cover common write/destructive operations in natural-language
    # input.  The regular-expression check below treats them as whole words.
    "delete",
    "drop",
    "insert",
    "update",
    "truncate",
    "alter",
    "create",
)


def check_user_input(question: str) -> str | None:
    """Reject empty or destructive questions before the agent calls the model.

    Returns ``None`` when the input is allowed and an explanation string when
    it should be refused.  This is similar to a Java method that returns an
    optional error message instead of throwing an exception.
    """
    normalized = question.strip().lower()
    if not normalized:
        return "Please enter a question."
    if any(re.search(rf"\b{word}\b", normalized) for word in WRITE_WORDS):
        return "I cannot perform write or destructive database operations."
    return None


def validate_readonly_sql(query: str) -> str | None:
    """Validate that SQL is one read-only ``SELECT`` or ``WITH`` statement.

    This is defense in depth: it blocks malformed or write statements before
    they reach SQLite.  The database connection's ``mode=ro`` setting remains
    the final, non-bypassable safety boundary.
    """
    stripped = query.strip()
    if not stripped:
        return "SQL query cannot be empty."
    if ";" in stripped.rstrip(";").strip():
        return "Only a single SQL statement is allowed."

    normalized = " ".join(stripped.rstrip(";").split()).lower()
    if re.search(r"\b(delete|drop|insert|update|truncate|alter|create)\b", normalized):
        return "Only read-only SELECT statements are allowed."
    if not (
        normalized.startswith("select ")
        or normalized.startswith("with ")
    ):
        return "Only a single SELECT statement is allowed."
    return None
