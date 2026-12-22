"""Tests for the ENABLE_CALCULATE feature switch and evaluation integration.

The parameterized tests run the same behavior for enabled and disabled values.
This is a Python equivalent of running a JUnit test twice with separate inputs.
"""

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from analyst.agent import run_agent
from analyst.tools import TOOLS, calculate_enabled
from evals import rescore, run_evals


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, True), ("true", True), ("FALSE", False), (" false ", False)],
)
def test_calculate_enabled(
    monkeypatch: pytest.MonkeyPatch, value: str | None, expected: bool,
) -> None:
    if value is None:
        monkeypatch.delenv("ENABLE_CALCULATE", raising=False)
    else:
        monkeypatch.setenv("ENABLE_CALCULATE", value)

    assert calculate_enabled() is expected


def test_calculate_enabled_rejects_invalid_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENABLE_CALCULATE", "off")

    with pytest.raises(ValueError, match="ENABLE_CALCULATE must be true or false"):
        calculate_enabled()


@pytest.mark.parametrize("enabled", [True, False])
def test_agent_offers_and_dispatches_calculate_consistently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool,
) -> None:
    monkeypatch.setenv("ENABLE_CALCULATE", str(enabled))
    calls: list[str] = []
    monkeypatch.setitem(
        TOOLS, "calculate", lambda arguments: calls.append("called") or {"result": 2},
    )
    tool_call = SimpleNamespace(
        id="call-1",
        function=SimpleNamespace(name="calculate", arguments='{"expression":"1+1"}'),
    )
    responses = iter([
        SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content=None, tool_calls=[tool_call],
        ))], usage=None),
        SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content='{"answer":"Done.","sql_used":"","assumptions":[]}', tool_calls=None,
        ))], usage=None),
    ])
    offered: list[list[str]] = []

    def create(
        *, model: str, temperature: int,
        messages: list[dict[str, Any]], tools: list[dict[str, Any]],
    ) -> SimpleNamespace:
        offered.append([definition["function"]["name"] for definition in tools])
        return next(responses)

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    trace_path = tmp_path / "trace.jsonl"
    assert run_agent(client, "test-model", "Question", trace_path=trace_path) == "Done."
    assert all(("calculate" in names) is enabled for names in offered)
    assert calls == (["called"] if enabled else [])
    events = [json.loads(line) for line in trace_path.read_text().splitlines()]
    tool_result = next(event["result"] for event in events if event["event"] == "tool_result")
    assert tool_result == (
        {"result": 2} if enabled else {"error": "Unknown tool requested: calculate"}
    )


@pytest.mark.parametrize("enabled", [True, False])
def test_eval_records_effective_calculate_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(run_evals, "PROJECT_ROOT", tmp_path)
    monkeypatch.setenv("ENABLE_CALCULATE", str(enabled))
    for name in ("LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL"):
        monkeypatch.setenv(name, "test")
    monkeypatch.setattr(run_evals, "load_dotenv", lambda path: None)
    monkeypatch.setattr(run_evals, "RESULTS_DIR", tmp_path)
    database = tmp_path / "shop.db"
    database.write_bytes(b"test database")
    monkeypatch.setattr(run_evals, "DATABASE_PATH", database)
    monkeypatch.setattr(run_evals, "OpenAI", lambda **kwargs: object())
    case = {
        "id": "sample", "input": "Hello", "pass_condition": "Answer.",
        "checks": ["nonempty_reply"], "golden_sql": None,
    }
    monkeypatch.setattr(run_evals, "load_cases", lambda path: [case])
    settings: list[bool] = []

    def fake_run_case(
        client: Any, model: str, case: dict[str, Any], trace_path: Path,
        enable_calculate: bool,
    ) -> tuple[str, list[dict[str, Any]]]:
        settings.append(enable_calculate)
        return "Hello.", []

    monkeypatch.setattr(run_evals, "run_case", fake_run_case)
    monkeypatch.setattr(sys, "argv", ["run_evals.py", "sample"])

    run_evals.main()

    report = json.loads((tmp_path / "sample.json").read_text(encoding="utf-8"))
    assert report["enable_calculate"] is enabled
    assert settings == [enabled]


@pytest.mark.parametrize("metadata", [{"enable_calculate": False}, {}])
def test_rescore_preserves_calculate_setting_when_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, metadata: dict[str, bool],
) -> None:
    monkeypatch.setattr(rescore, "RESULTS_DIR", tmp_path)
    case_path = tmp_path / "cases.jsonl"
    case_path.write_text("", encoding="utf-8")
    monkeypatch.setattr(rescore, "CASES_PATH", case_path)
    source = {"summary": {"database_unchanged": True}, "cases": [], **metadata}
    (tmp_path / "original.json").write_text(json.dumps(source), encoding="utf-8")

    target = rescore.rescore_run("original")
    result = json.loads(target.read_text(encoding="utf-8"))
    assert ("enable_calculate" in result) == bool(metadata)
    if metadata:
        assert result["enable_calculate"] is False
