import sqlite3
import ast
import operator
import os
from pathlib import Path
from typing import Any

from analyst.guardrails import validate_readonly_sql


DB_PATH = Path("data") / "shop.db"
MAX_ROWS = 100


def calculate_enabled() -> bool:
    value = os.getenv("ENABLE_CALCULATE", "true").strip().lower()
    if value not in {"true", "false"}:
        raise ValueError("ENABLE_CALCULATE must be true or false.")
    return value == "true"


CALCULATOR_OPERATORS: dict[type[ast.operator], Any] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
CALCULATOR_UNARY_OPERATORS: dict[type[ast.unaryop], Any] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}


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
    validation_error = validate_readonly_sql(query)
    if validation_error:
        return {"error": validation_error}

    try:
        with open_readonly_connection() as connection:
            cursor = connection.execute(query)
            column_names = [column[0] for column in cursor.description]
            rows = cursor.fetchmany(MAX_ROWS + 1)
    except sqlite3.Error as error:
        return {"error": str(error)}

    # Fetching one extra row tells us whether the cap actually cut anything off.
    truncated = len(rows) > MAX_ROWS
    rows = rows[:MAX_ROWS]
    result = {
        "columns": column_names,
        "rows": [dict(zip(column_names, row)) for row in rows],
        "row_count": len(rows),
        "truncated": truncated,
    }
    if truncated:
        result["warning"] = (
            f"Result truncated at {MAX_ROWS} rows. row_count is NOT the true "
            "number of rows. Do not report row_count as a count. Use COUNT(*) "
            "in SQL to count."
        )
    return result


def calculate(expression: str) -> dict[str, Any]:
    def evaluate(node: ast.AST) -> float | int:
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            if isinstance(node.value, float) and node.value != node.value:
                raise ValueError("Expression cannot contain NaN.")
            return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in CALCULATOR_OPERATORS:
            left = evaluate(node.left)
            right = evaluate(node.right)
            try:
                return CALCULATOR_OPERATORS[type(node.op)](left, right)
            except ZeroDivisionError as error:
                raise ValueError("Division by zero.") from error
        if isinstance(node, ast.UnaryOp) and type(node.op) in CALCULATOR_UNARY_OPERATORS:
            return CALCULATOR_UNARY_OPERATORS[type(node.op)](evaluate(node.operand))
        raise ValueError("Expression must contain only numbers and basic arithmetic.")

    try:
        result = evaluate(ast.parse(expression, mode="eval").body)
    except (SyntaxError, TypeError, ValueError, OverflowError) as error:
        return {"error": str(error)}
    return {"expression": expression, "result": result}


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
    {
        "type": "function",
        "function": {
            "name": "calculate",
            "description": "Calculate arithmetic across numbers, such as growth or percentage differences.",
            "parameters": {
                "type": "object",
                "properties": {
                    "expression": {
                        "type": "string",
                        "description": "A numeric expression using +, -, *, /, //, %, or **.",
                    }
                },
                "required": ["expression"],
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
    "calculate": lambda arguments: calculate(
        arguments["expression"]
    ),
}
