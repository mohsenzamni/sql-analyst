# Project rules

This is a learning project: a SQL Analyst agent (natural language questions answered by writing SQL over a SQLite e-commerce database). The full design is in `docs/design.md`. Always follow it.

## Constraints
- Python 3.12, type hints everywhere (`list[str]`, `str | None`).
- NO agent or LLM frameworks (no LangChain, LlamaIndex, CrewAI, etc.). The agent loop is hand-written using the `openai` SDK with a custom `base_url`.
- Allowed dependencies: `openai`, `pydantic`, `python-dotenv`, `pytest`. Ask before adding any other.
- Keep it simple and readable: plain functions, no classes unless clearly needed, no abstract base classes, no design patterns without a reason.
- Comments explain WHY, not what.
- The agent must always open SQLite read-only (`mode=ro`).
- Configuration comes from environment variables (`.env`). Never hard-code or print API keys.
- Use the Chat Completions API with tool calling (not the Responses API), because the provider is a third-party OpenAI-compatible endpoint.

## How to work with me
- Work on ONE phase or file at a time. Do not build ahead of the phase I name.
- Before generating code, briefly explain the approach and the simpler alternative you rejected.
- After generating code, explain how it works in a few sentences.
- Keep changes small so I can review every diff.
- If `docs/design.md` is unclear, or conflicts with my request, ask instead of guessing.
- When I ask for a review, point out problems and suggestions. Do not rewrite the code unless I ask.
