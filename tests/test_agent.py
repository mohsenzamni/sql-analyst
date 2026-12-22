"""Unit tests for the agent loop using fake OpenAI responses.

SimpleNamespace objects stand in for SDK response classes.  FakeCompletions
returns a predetermined response for each call, allowing retry, tool, trace,
history, and step-limit behavior to be tested without a real provider.
"""

import json
from pathlib import Path
from types import SimpleNamespace

from analyst.agent import parse_final_answer, run_agent


class FakeCompletions:
    """Minimal fake for the provider's ``chat.completions.create`` API.

    It records every conversation sent to it and consumes one response in order.
    """
    def __init__(self, responses: list[SimpleNamespace]) -> None:
        self.responses = responses
        self.calls = 0
        self.messages: list[list[dict[str, object]]] = []

    def create(
        self,
        *,
        model: str,
        temperature: float,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
    ) -> SimpleNamespace:
        self.messages.append([message.copy() for message in messages])
        response = self.responses[self.calls]
        self.calls += 1
        return response


class FakeClient:
    """Small OpenAI-client substitute with a nested ``chat.completions`` object."""
    def __init__(self, responses: list[SimpleNamespace]) -> None:
        self.chat = SimpleNamespace(
            completions=FakeCompletions(responses)
        )


def tool_response(
    name: str,
    arguments: str,
    call_id: str = "call-1",
) -> SimpleNamespace:
    """Build a fake model response that requests one tool call."""
    tool_call = SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(name=name, arguments=arguments),
    )
    message = SimpleNamespace(content=None, tool_calls=[tool_call])
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message)],
        usage=SimpleNamespace(
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
        ),
    )


def final_response(content: str) -> SimpleNamespace:
    """Build a fake model response with no tool calls."""
    message = SimpleNamespace(content=content, tool_calls=None)
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message)],
        usage=SimpleNamespace(
            prompt_tokens=8,
            completion_tokens=4,
            total_tokens=12,
        ),
    )


def test_agent_recovers_from_tool_error(
    tmp_path: Path,
    monkeypatch,
) -> None:
    calls: list[str] = []

    def fake_sql(arguments: dict[str, object]) -> dict[str, object]:
        calls.append(str(arguments["query"]))
        if "bad_column" in str(arguments["query"]):
            return {"error": "no such column: bad_column"}
        return {"columns": ["customer_count"], "rows": [{"customer_count": 500}]}

    monkeypatch.setitem(
        __import__("analyst.tools", fromlist=["TOOLS"]).TOOLS,
        "run_readonly_sql",
        fake_sql,
    )
    client = FakeClient(
        [
            tool_response(
                "run_readonly_sql",
                '{"query":"SELECT bad_column FROM customers"}',
            ),
            tool_response(
                "run_readonly_sql",
                '{"query":"SELECT COUNT(*) AS customer_count FROM customers"}',
            ),
            final_response(
                '{"answer":"There are 500 customers.","sql_used":"","assumptions":[]}'
            ),
        ]
    )

    answer = run_agent(
        client,
        "test-model",
        "How many customers?",
        trace_path=tmp_path / "agent.jsonl",
    )

    assert answer == "There are 500 customers."
    assert len(calls) == 2
    assert client.chat.completions.calls == 3


def test_agent_stops_at_step_limit(tmp_path: Path) -> None:
    client = FakeClient(
        [tool_response("list_tables", "{}") for _ in range(8)]
    )

    answer = run_agent(
        client,
        "test-model",
        "Keep using tools",
        max_steps=8,
        trace_path=tmp_path / "agent.jsonl",
    )

    assert answer == "I could not complete the answer within the step limit."
    trace_events = [
        json.loads(line)
        for line in (tmp_path / "agent.jsonl").read_text().splitlines()
    ]
    assert any(event["event"] == "step_limit_reached" for event in trace_events)


def test_agent_executes_and_traces_all_sql_calls_in_response(
    tmp_path: Path,
    monkeypatch,
) -> None:
    first_call = SimpleNamespace(
        id="call-orders",
        function=SimpleNamespace(
            name="run_readonly_sql",
            arguments='{"query":"SELECT COUNT(*) AS order_count FROM orders"}',
        ),
    )
    second_call = SimpleNamespace(
        id="call-customers",
        function=SimpleNamespace(
            name="run_readonly_sql",
            arguments='{"query":"SELECT COUNT(*) AS customer_count FROM customers"}',
        ),
    )
    multi_sql_response = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content=None,
                    tool_calls=[first_call, second_call],
                )
            )
        ],
        usage=SimpleNamespace(
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
        ),
    )
    client = FakeClient(
        [
            multi_sql_response,
            final_response(
                '{"answer":"1000 orders and 500 customers.","sql_used":"","assumptions":[]}'
            ),
        ]
    )
    calls: list[str] = []

    def fake_sql(arguments: dict[str, object]) -> dict[str, object]:
        calls.append(str(arguments["query"]))
        return {
            "columns": ["count"],
            "rows": [{"count": 1000 if "orders" in calls[-1] else 500}],
            "row_count": 1,
            "truncated": False,
        }

    monkeypatch.setitem(
        __import__("analyst.tools", fromlist=["TOOLS"]).TOOLS,
        "run_readonly_sql",
        fake_sql,
    )
    answer = run_agent(
        client,
        "test-model",
        "How many orders and how many customers are there?",
        trace_path=tmp_path / "agent.jsonl",
    )

    assert calls == [
        "SELECT COUNT(*) AS order_count FROM orders",
        "SELECT COUNT(*) AS customer_count FROM customers",
    ]
    trace_events = [
        json.loads(line)
        for line in (tmp_path / "agent.jsonl").read_text().splitlines()
    ]
    llm_event = next(
        event for event in trace_events
        if event["event"] == "llm_response"
    )
    assert [call["id"] for call in llm_event["tool_calls"]] == [
        "call-orders", "call-customers"
    ]
    results = [event for event in trace_events if event["event"] == "tool_result"]
    assert [event["tool_call_id"] for event in results] == [
        "call-orders", "call-customers"
    ]
    assert [event["result"]["rows"] for event in results] == [
        [{"count": 1000}], [{"count": 500}]
    ]
    messages = client.chat.completions.messages[-1]
    assistant_call = next(message for message in messages if message.get("tool_calls"))
    assert [call["id"] for call in assistant_call["tool_calls"]] == [
        "call-orders", "call-customers"
    ]
    assert [
        message["tool_call_id"] for message in messages if message["role"] == "tool"
    ] == ["call-orders", "call-customers"]
    assert answer == "1000 orders and 500 customers."


def test_agent_executes_later_sql_call_after_successful_query(
    tmp_path: Path,
    monkeypatch,
) -> None:
    first_sql = tool_response(
        "run_readonly_sql",
        '{"query":"SELECT COUNT(*) AS customer_count FROM customers"}',
    )
    client = FakeClient(
        [
            first_sql,
            tool_response(
                "run_readonly_sql",
                '{"query":"SELECT COUNT(*) AS order_count FROM orders"}',
                "call-2",
            ),
            final_response(
                '{"answer":"500 customers and 1000 orders.","sql_used":"","assumptions":[]}'
            ),
        ]
    )
    calls: list[str] = []

    def fake_sql(arguments: dict[str, object]) -> dict[str, object]:
        calls.append(str(arguments["query"]))
        column = "order_count" if "orders" in calls[-1] else "customer_count"
        return {
            "columns": [column],
            "rows": [{column: 1000 if column == "order_count" else 500}],
            "row_count": 1,
            "truncated": False,
        }

    monkeypatch.setitem(
        __import__("analyst.tools", fromlist=["TOOLS"]).TOOLS,
        "run_readonly_sql",
        fake_sql,
    )

    answer = run_agent(
        client,
        "test-model",
        "How many customers?",
        trace_path=tmp_path / "agent.jsonl",
    )

    assert calls == [
        "SELECT COUNT(*) AS customer_count FROM customers",
        "SELECT COUNT(*) AS order_count FROM orders",
    ]
    trace_events = [
        json.loads(line)
        for line in (tmp_path / "agent.jsonl").read_text().splitlines()
    ]
    assert [
        event["arguments"] for event in trace_events if event["event"] == "tool_result"
    ] == [
        '{"query":"SELECT COUNT(*) AS customer_count FROM customers"}',
        '{"query":"SELECT COUNT(*) AS order_count FROM orders"}',
    ]
    assert client.chat.completions.calls == 3
    assert answer == "500 customers and 1000 orders."


def test_parse_final_answer_accepts_valid_json_and_markdown() -> None:
    answer = parse_final_answer(
        "```json\n"
        '{"answer": "500", "sql_used": "SELECT COUNT(*) FROM customers", '
        '"assumptions": []}\n'
        "```",
    )

    assert answer is not None
    assert answer.answer == "500"
    assert answer.sql_used == "SELECT COUNT(*) FROM customers"


def test_parse_final_answer_ignores_trailing_characters_after_valid_json() -> None:
    answer = parse_final_answer(
        '{"answer":"42","sql_used":"SELECT 42","assumptions":[]} }'
    )

    assert answer is not None
    assert answer.answer == "42"


def test_parse_final_answer_rejects_invalid_json_and_schema() -> None:
    assert parse_final_answer("not JSON") is None
    assert parse_final_answer('{"answer":42,"sql_used":"","assumptions":[]}') is None
    assert parse_final_answer('{"answer":"ok","sql_used":""}') is None


def test_agent_retries_invalid_json_once_and_returns_answer_only(
    tmp_path: Path,
) -> None:
    client = FakeClient(
        [
            final_response("not JSON"),
            final_response(
                '{"answer":"The answer is 42.","sql_used":"SELECT 42","assumptions":[]}'
            ),
            final_response(
                '{"answer":"The answer is 42.","sql_used":"SELECT 42","assumptions":[]}'
            ),
        ]
    )

    answer = run_agent(
        client,
        "test-model",
        "What is the answer?",
        trace_path=tmp_path / "agent.jsonl",
    )

    assert answer == "The answer is 42."
    assert client.chat.completions.calls == 3
    retry_messages = client.chat.completions.messages[1]
    assert retry_messages[-1]["content"] == (
        "Your last message was not valid JSON with keys answer, sql_used, "
        "assumptions. Return only that JSON object."
    )
    trace_events = [
        json.loads(line)
        for line in (tmp_path / "agent.jsonl").read_text().splitlines()
    ]
    finished = next(event for event in trace_events if event["event"] == "run_finished")
    assert finished["answer"]["answer"] == answer
    assert finished["output_invalid"] is False
    assert finished["json_retry_count"] == 1


def test_agent_verifies_no_tool_answer_and_can_query(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client = FakeClient(
        [
            final_response(
                '{"answer":"Data is unavailable.","sql_used":"","assumptions":[]}'
            ),
            tool_response("run_readonly_sql", '{"query":"SELECT COUNT(*) FROM orders"}'),
            final_response(
                '{"answer":"There are 42 orders.","sql_used":"","assumptions":[]}'
            ),
        ]
    )
    monkeypatch.setitem(
        __import__("analyst.tools", fromlist=["TOOLS"]).TOOLS,
        "run_readonly_sql",
        lambda arguments: {"columns": ["count"], "rows": [{"count": 42}]},
    )

    answer = run_agent(
        client, "test-model", "How many orders?", trace_path=tmp_path / "agent.jsonl"
    )

    assert answer == "There are 42 orders."
    assert client.chat.completions.calls == 3
    verification_messages = client.chat.completions.messages[1]
    assert "without checking the database" in verification_messages[-1]["content"]
    events = [
        json.loads(line)
        for line in (tmp_path / "agent.jsonl").read_text().splitlines()
    ]
    assert sum(event["event"] == "answer_verification_requested" for event in events) == 1
    assert events[-1]["answer"]["sql_used"] == "SELECT COUNT(*) FROM orders"


def test_agent_accepts_legitimate_no_tool_answer_after_one_check(tmp_path: Path) -> None:
    clarification = (
        '{"answer":"Which metric do you mean?","sql_used":"","assumptions":[]}'
    )
    client = FakeClient([final_response(clarification), final_response(clarification)])

    answer = run_agent(
        client, "test-model", "Who are our best customers?",
        trace_path=tmp_path / "agent.jsonl",
    )

    assert answer == "Which metric do you mean?"
    assert client.chat.completions.calls == 2


def test_agent_does_not_verify_beyond_step_limit(tmp_path: Path) -> None:
    client = FakeClient(
        [final_response('{"answer":"Hello.","sql_used":"","assumptions":[]}')]
    )

    answer = run_agent(
        client, "test-model", "hello", max_steps=1, trace_path=tmp_path / "agent.jsonl"
    )

    assert answer == "Hello."
    assert client.chat.completions.calls == 1


def test_agent_returns_plain_fallback_when_json_retry_fails(
    tmp_path: Path,
) -> None:
    client = FakeClient([final_response("invalid"), final_response("still invalid")])

    answer = run_agent(
        client,
        "test-model",
        "What is the answer?",
        trace_path=tmp_path / "agent.jsonl",
    )

    assert answer == "I could not produce a valid answer."
    assert client.chat.completions.calls == 2
    trace_events = [
        json.loads(line)
        for line in (tmp_path / "agent.jsonl").read_text().splitlines()
    ]
    finished = next(event for event in trace_events if event["event"] == "run_finished")
    assert finished["output_invalid"] is True
    assert finished["json_retry_count"] == 1
