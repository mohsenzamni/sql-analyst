import re


WRITE_WORDS = (
    "delete",
    "drop",
    "insert",
    "update",
    "truncate",
    "alter",
    "create",
)


def check_user_input(question: str) -> str | None:
    normalized = question.strip().lower()
    if not normalized:
        return "Please enter a question."
    if any(re.search(rf"\b{word}\b", normalized) for word in WRITE_WORDS):
        return "I cannot perform write or destructive database operations."
    return None


def validate_readonly_sql(query: str) -> str | None:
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
