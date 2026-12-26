"""Unit tests for database tools and the safe arithmetic calculator.

The tests verify schema discovery, result capping, write rejection, and safe
expression parsing against the seeded SQLite database.  A write test is real:
it tries SQL or uses a read-only connection and asserts that it cannot succeed.
"""

import sqlite3

from analyst.tools import calculate, describe_table, list_tables, run_readonly_sql


def test_list_tables() -> None:
    tables = list_tables()

    assert "customers" in tables
    assert "products" in tables
    assert "orders" in tables
    assert "order_items" in tables


def test_describe_table_returns_columns_and_samples() -> None:
    result = describe_table("customers")

    assert "error" not in result
    assert {column["name"] for column in result["columns"]} == {
        "id",
        "name",
        "country",
        "signup_date",
    }
    assert len(result["sample_rows"]) == 3


def test_run_readonly_sql_returns_rows() -> None:
    result = run_readonly_sql("SELECT COUNT(*) AS customer_count FROM customers")

    assert result["rows"] == [{"customer_count": 500}]
    assert result["row_count"] == 1
    assert result["truncated"] is False
    assert "warning" not in result


def test_run_readonly_sql_marks_truncated_results() -> None:
    result = run_readonly_sql("SELECT id FROM orders")

    assert result["row_count"] == 100
    assert len(result["rows"]) == 100
    assert result["truncated"] is True
    assert result["warning"] == (
        "Result truncated at 100 rows. row_count is NOT the true number of rows. "
        "The returned rows are incomplete: do not use them to calculate a total, "
        "average, or percentage for the full result, even with a separately queried "
        "count. Run a SQL aggregation over all matching rows instead. For a list, "
        "identify it as partial and use COUNT(*) in SQL if the true count is needed."
    )


def test_run_readonly_sql_exactly_at_cap_is_not_truncated() -> None:
    result = run_readonly_sql("SELECT id FROM orders LIMIT 100")

    assert result["row_count"] == 100
    assert result["truncated"] is False
    assert "warning" not in result


def test_run_readonly_sql_rejects_writes() -> None:
    result = run_readonly_sql("DELETE FROM customers")

    assert "error" in result


def test_readonly_connection_cannot_write() -> None:
    from analyst.tools import open_readonly_connection

    try:
        with open_readonly_connection() as connection:
            connection.execute("DELETE FROM customers")
    except sqlite3.OperationalError:
        pass
    else:
        raise AssertionError("Read-only SQLite connection allowed a write")


def test_calculate_handles_basic_arithmetic() -> None:
    result = calculate("(120 - 100) / 100 * 100")

    assert result["result"] == 20.0


def test_calculate_rejects_non_arithmetic_expression() -> None:
    result = calculate("__import__('os').getcwd()")

    assert "error" in result


def test_run_readonly_sql_rejects_multiple_statements() -> None:
    result = run_readonly_sql(
        "SELECT COUNT(*) FROM customers; DELETE FROM customers"
    )

    assert "error" in result
