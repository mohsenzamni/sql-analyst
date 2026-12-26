# SQL Analyst

A command-line SQL analyst for a sample SQLite sales database. It answers business questions in plain language, uses read-only SQL tools, supports follow-up questions, and says when the available data cannot answer.

## Setup

Requires Python 3.12.

```powershell
py -3.12 -m venv .venv
.venv\Scripts\activate
python -m pip install openai pydantic python-dotenv pytest
Copy-Item .env.example .env
```

Set `LLM_API_KEY`, `LLM_BASE_URL`, and `LLM_MODEL` in `.env`. Keep API keys private and do not commit `.env`. Create the sample database with:

```powershell
python seed_db.py
```

## Run the agent

```powershell
python cli.py
```

Ask questions about the sales data at the prompt. Type `exit` or `quit` to leave.

When an answer uses no tools, the agent asks the model once to review unsupported
claims about database records, provided a loop step remains. The review may use
tools and adds a model call; it does not guarantee that the answer is correct.

## Tools

- `list_tables`: list the database's tables.
- `describe_table`: inspect a table's columns, foreign keys, and sample rows.
- `run_readonly_sql`: execute a read-only SQL query and return up to 100 rows.
- `calculate`: evaluate arithmetic expressions.

## Calculate switch

`ENABLE_CALCULATE` defaults to `true`. Set it to `false` in `.env` to disable
the tool, or disable it for an evaluation in PowerShell:

```powershell
$env:ENABLE_CALCULATE = "false"
python evals\run_evals.py no_calculate
Remove-Item Env:ENABLE_CALCULATE
```

The evaluation result records whether calculate was enabled. Removing the
PowerShell environment variable restores the value from `.env`, or the default
if it is not set there. Accepted values are `true` and `false`.

## Run evaluations

The evaluation suite calls the configured model and stores each case's reply, tool calls, final SQL, pass/fail evidence, and full JSONL trace. Choose a new run name for each run; existing result names are not overwritten.

For SQL scoring, the runner uses the final answer's declared SQL only if that exact
query succeeded in the final turn. Reports retain the last called query as
`final_sql` and record the selected query as `answer_sql`. Older traces without
declared SQL fall back to the last query. A matching query alone does not prove
the reply is correct; each case's reply checks still apply.

```powershell
python evals\run_evals.py <run_name>
```

For example, `python evals\run_evals.py baseline` runs each case once and records a baseline. The result is `evals\results\<run_name>.json`; per-case traces are in `evals\results\<run_name>_traces\`.

Run each selected case multiple times:

```powershell
python evals\run_evals.py <run_name> --repeat 3
```

With repeats, a case passes strictly only when all its attempts pass; the report
also shows the attempt pass rate and flaky cases. Repeat options support split
selection:

```powershell
python evals\run_evals.py <run_name> --repeat 3 --exclude-split final_holdout
python evals\run_evals.py <run_name> --repeat 1 --split final_holdout
```

Baseline-equivalent repeated run, excluding the unseen final holdout:
Run this while the baseline (pre-ablation) prompt is restored:

```powershell
python evals\run_evals.py baseline_repeat_3 --repeat 3 --exclude-split final_holdout
```

Run the final prompt on the full non-holdout suite three times:

```powershell
python evals\run_evals.py run_21_final --repeat 3 --exclude-split final_holdout
```

Run only the final holdout once with the final prompt:

```powershell
python evals\run_evals.py run_22_final_holdout --repeat 1 --split final_holdout
```

Rescore and compare repeated runs:

```powershell
python evals\rescore.py baseline_repeat_3 run_21_final run_22_final_holdout
python evals\compare.py baseline_repeat_3_rescored run_21_final_rescored
```

## Rescore saved results

Rescore one or more saved runs with the current scorer without calling the model.
This writes new `<run_name>_rescored.json` files and leaves the originals unchanged:

```powershell
python evals\rescore.py <run_name>
python evals\rescore.py baseline run_18 run_19
```

Run the unit tests separately (no model/API call):

```powershell
python -m pytest
```

## Compare runs

Compare runs from the same case set to see which cases were fixed, broke, still pass, or still fail:

```powershell
python evals\compare.py <earlier_run> <later_run>
```

For example:

```powershell
python evals\compare.py baseline improved
```

## Decision log

Generate `docs/decision_log.md` from a saved run. The learning, change, rerun, and kept fields are intentionally left blank for the analyst:

```powershell
python evals\generate_decision_log.py evals\results\<run_name>.json
```
