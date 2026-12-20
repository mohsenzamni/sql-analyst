import sqlite3

from analyst.tools import describe_table, list_tables, run_readonly_sql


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
