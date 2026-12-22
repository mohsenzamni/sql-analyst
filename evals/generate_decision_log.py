"""Generate a Markdown decision-log template from a saved evaluation report.

The output is intentionally a learning artifact rather than a final report.
Each case section captures the input, pass condition, reply, evidence, and
blank fields for later engineering decisions.
"""

import argparse
import json
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[1]
OUTPUT_PATH = PROJECT_ROOT / "docs" / "decision_log.md"


def format_input(value: str | list[str]) -> str:
    """Render a single or multi-turn input as a JSON code block."""
    rendered = json.dumps(value, ensure_ascii=False, indent=2)
    return f"```json\n{rendered}\n```"


def generate_decision_log(report: dict[str, Any]) -> str:
    """Transform case results into the decision-log Markdown structure."""
    lines = [
        "# Evaluation Decision Log",
        "",
        f"Baseline run: `{report.get('run_name', 'unknown')}`",
        "",
    ]
    for case in report["cases"]:
        status = "PASS" if case["passed"] else "FAIL"
        lines.extend(
            [
                f"## {case['id']} - {status}",
                "",
                "**Input**",
                "",
                format_input(case["input"]),
                "",
                f"**Pass condition:** {case['pass_condition']}",
                "",
                f"**Baseline result:** {status}",
                "",
                "**Actual reply**",
                "",
                "```text",
                case["final_reply"],
                "```",
                "",
                f"**Evidence:** {case['evidence']}",
                "",
                "**What I learned**",
                "",
                "**Change**",
                "",
                "**Rerun result**",
                "",
                "**Kept?**",
                "",
            ]
        )
    lines.extend(["## Remaining problems", ""])
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Generate docs/decision_log.md from a saved evaluation run."
    )
    parser.add_argument("results_file", help="Path to a run results JSON file.")
    args = parser.parse_args()
    results_path = Path(args.results_file)
    if not results_path.is_absolute():
        results_path = (Path.cwd() / results_path).resolve()
    try:
        report = json.loads(results_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        parser.error(str(error))

    OUTPUT_PATH.write_text(generate_decision_log(report), encoding="utf-8")
    print(f"Wrote {OUTPUT_PATH.relative_to(PROJECT_ROOT)}")


if __name__ == "__main__":
    main()
