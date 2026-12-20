import sqlite3
from pathlib import Path
from typing import Any


DB_PATH = Path("data") / "shop.db"
MAX_ROWS = 100


def open_readonly_connection() -> sqlite3.Connection:
    uri = f"{DB_PATH.resolve().as_uri()}?mode=ro"
    return sqlite3.connect(uri, uri=True)


def list_tables() -> list[str]:
    with open_readonly_connection() as connection:
        rows = connection.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
            "ORDER BY name"
        ).fetchall()
    return [row[0] for row in rows]


def describe_table(name: str) -> dict[str, Any]:
    if not name.isidentifier():
        return {"error": "Invalid table name."}

    with open_readonly_connection() as connection:
        table_exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (name,),
        ).fetchone()
        if table_exists is None:
            return {"error": f"Unknown table: {name}"}

        columns = [
            {"name": row[1], "type": row[2], "not_null": bool(row[3]), "pk": bool(row[5])}
            for row in connection.execute(f'PRAGMA table_info("{name}")')
        ]
        foreign_keys = [
            {"from": row[3], "to_table": row[2], "to_column": row[4]}
            for row in connection.execute(f'PRAGMA foreign_key_list("{name}")')
        ]
        sample_rows = [
            dict(zip((column["name"] for column in columns), row))
            for row in connection.execute(f'SELECT * FROM "{name}" LIMIT 3')
        ]

    return {
        "columns": columns,
        "foreign_keys": foreign_keys,
        "sample_rows": sample_rows,
    }


def run_readonly_sql(query: str) -> dict[str, Any]:
    normalized = " ".join(query.strip().rstrip(";").split()).lower()
    if not (
        normalized.startswith("select ")
        or normalized.startswith("with ")
    ):
        return {"error": "Only a single SELECT statement is allowed."}

    try:
        with open_readonly_connection() as connection:
            cursor = connection.execute(query)
            column_names = [column[0] for column in cursor.description]
            rows = cursor.fetchmany(MAX_ROWS)
    except sqlite3.Error as error:
        return {"error": str(error)}

    return {
        "columns": column_names,
        "rows": [dict(zip(column_names, row)) for row in rows],
        "row_count": len(rows),
        "capped": len(rows) == MAX_ROWS,
    }


TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_tables",
            "description": "List the table names in the SQLite database.",
            "parameters": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "describe_table",
            "description": "Describe a table's columns, foreign keys, and sample rows.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "The exact SQLite table name.",
                    }
                },
                "required": ["name"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_readonly_sql",
            "description": "Run one read-only SQLite SELECT query and return at most 100 rows.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "A single SQLite SELECT statement.",
                    }
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
]


TOOLS = {
    "list_tables": lambda arguments: list_tables(),
    "describe_table": lambda arguments: describe_table(
        arguments["name"]
    ),
    "run_readonly_sql": lambda arguments: run_readonly_sql(
        arguments["query"]
    ),
}
