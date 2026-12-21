import json
from pathlib import Path
from types import SimpleNamespace

from analyst.agent import parse_final_answer, run_agent


class FakeCompletions:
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
        self.messages.append(messages)
        response = self.responses[self.calls]
        self.calls += 1
        return response


class FakeClient:
    def __init__(self, responses: list[SimpleNamespace]) -> None:
        self.chat = SimpleNamespace(
            completions=FakeCompletions(responses)
        )


def tool_response(
    name: str,
    arguments: str,
) -> SimpleNamespace:
    tool_call = SimpleNamespace(
        id="call-1",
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
            final_response('{"answer":"There are 500 customers.","sql_used":"","assumptions":[]}'),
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
    assert trace_events[-1]["event"] == "step_limit_reached"


def test_agent_executes_only_one_sql_call_per_response(
    tmp_path: Path,
    monkeypatch,
) -> None:
    combined_call = SimpleNamespace(
        id="call-combined",
        function=SimpleNamespace(
            name="run_readonly_sql",
            arguments='{"query":"SELECT COUNT(DISTINCT customer_id) AS total_customers FROM orders"}',
        ),
    )
    duplicate_call = SimpleNamespace(
        id="call-duplicate",
        function=SimpleNamespace(
            name="run_readonly_sql",
            arguments='{"query":"SELECT COUNT(DISTINCT customer_id) AS total_customers FROM orders WHERE status != 2"}',
        ),
    )
    multi_sql_response = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content=None,
                    tool_calls=[combined_call, duplicate_call],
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
                '{"answer":"336 customers, 52 from Germany.","sql_used":"","assumptions":[]}'
            ),
        ]
    )
    calls: list[str] = []

    def fake_sql(arguments: dict[str, object]) -> dict[str, object]:
        calls.append(str(arguments["query"]))
        return {
            "columns": ["total_customers"],
            "rows": [{"total_customers": 336}],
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
        "How many distinct customers ordered and how many were German?",
        trace_path=tmp_path / "agent.jsonl",
    )

    assert len(calls) == 1
    assert "status" not in calls[0]
    trace_events = [
        json.loads(line)
        for line in (tmp_path / "agent.jsonl").read_text().splitlines()
    ]
    llm_event = next(
        event for event in trace_events
        if event["event"] == "llm_response"
    )
    assert len(llm_event["tool_calls"]) == 1
    assert answer == "336 customers, 52 from Germany."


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
        ]
    )

    answer = run_agent(
        client,
        "test-model",
        "What is the answer?",
        trace_path=tmp_path / "agent.jsonl",
    )

    assert answer == "The answer is 42."
    assert client.chat.completions.calls == 2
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
