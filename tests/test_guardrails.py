"""Unit tests for the two inexpensive guardrail functions.

These tests use no LLM or network.  They verify that natural-language writes
are refused and that SQL contains only one read-only SELECT/ WITH statement.
"""

from analyst.guardrails import check_user_input, validate_readonly_sql


def test_check_user_input_rejects_write_request() -> None:
    assert "cannot" in (check_user_input("Delete all customers") or "").lower()


def test_check_user_input_accepts_question() -> None:
    assert check_user_input("How many customers are there?") is None


def test_validate_readonly_sql_accepts_select() -> None:
    assert validate_readonly_sql("SELECT COUNT(*) FROM customers") is None


def test_validate_readonly_sql_rejects_write() -> None:
    assert "read-only" in (validate_readonly_sql("DROP TABLE customers") or "")
