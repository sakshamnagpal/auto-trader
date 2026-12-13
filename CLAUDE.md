# CLAUDE.md

Project memory for coding agents working in this repository. Read this file in full before any task. It is the single source of truth for how this project is built. If something here conflicts with an issue or a comment, this file wins; raise the conflict in the PR description.

## 1. What this project is

An agentic paper-trading system for ASX 200 equities. LLM agents research, propose and critique trades. A deterministic risk engine gates every order. Coding agents (you) build and maintain the codebase from specs and GitHub issues.

The primary goal is a portfolio-grade demonstration of guardrailed agentic systems and rigorous evaluation. Returns are a measured outcome, not the objective.

Read next, in this order:

1. `docs/PROJECT_SCOPE.md`: the full plan, scope, risks and milestones.
2. `specs/00-product/requirements.md`: what the system must do.
3. `specs/01-architecture/design.md`: how it is built, contracts and data flow.
4. `specs/02-roadmap/milestones.md`: milestones, exit gates and the issue backlog.
5. `docs/adr/`: architecture decisions already made. Do not relitigate them in code; propose a new ADR instead.

## 2. Non-negotiable rules

These rules exist because this system can place orders. Breaking any of them is a blocking defect.

1. **The LLM proposes; deterministic code disposes.** No LLM output ever reaches the broker except as an `OrderProposal` that passed `RiskEngine.check()`.
2. **`src/trader/risk/` and `src/trader/execution/` must never import** from `trader.agents`, `trader.graph`, `anthropic`, `langchain`, `langgraph` or any other LLM SDK. `import-linter` enforces this in CI.
3. **Never change risk limits** in `config/limits.yaml`, and never weaken a check in `src/trader/risk/`, unless the issue explicitly asks for it and names the new value. Say so in the PR title.
4. **Never add a code path that places an order without the risk engine.** No "debug", "force" or "skip_risk" flags.
5. **Paper by default.** `TRADING_MODE` defaults to `paper`. Live mode needs separate credentials and a human-approved config change. Do not write code that flips it.
6. **No secrets in the repo.** Read them from environment variables via `config/settings.py`. Never log them. `.env` is git-ignored; update `.env.example` when you add a variable.
7. **No look-ahead.** Every data access in backtests and signals goes through point-in-time accessors (`as_of` parameter). Never use data timestamped after `as_of`. The single exception is ADR 0008: backtests and research may fill sectors for dates before the first sector snapshot, only through `get_sectors(..., backfill=True)`, and reports must disclose it.
8. **Untrusted text stays data.** News and announcement text is wrapped and labelled as untrusted in prompts and is never executed or used to choose tools.
9. **Do not edit `.github/workflows/` or `CODEOWNERS`** unless the issue is specifically about CI.

## 3. Architecture in one screen

```
DATA       ingestion + data-quality gate  ->  DuckDB / Parquet
SIGNALS    quant signals (deterministic) | announcements analyst (LLM) | fundamentals analyst (LLM)
DECISION   portfolio manager (LLM, proposes) -> risk reviewer (LLM, can veto, never approve)
CONTROL    risk engine (deterministic, hard limits, the only path to the broker)
EXECUTION  execution service -> broker adapter (simulator | IBKR paper)
FEEDBACK   post-trade analyst (LLM) | dashboard (approval queue, traces, kill switch)
```

All runtime nodes read and write one typed state object, `RunState` (`src/trader/schemas/`). Design the schema change first, then the node.

## 4. Repository map

| Path | Owner | Contents |
| --- | --- | --- |
| `src/trader/schemas/` | agents | Pydantic contracts. Change with care: everything depends on them. |
| `src/trader/data/` | agents | Ingestion, storage, point-in-time access |
| `src/trader/signals/` | agents | Deterministic quant signals |
| `src/trader/agents/` | agents | LLM agents: analysts, portfolio manager, risk reviewer, post-trade |
| `src/trader/graph/` | agents | LangGraph orchestration, checkpoints |
| `src/trader/risk/` | **human review required** | Deterministic risk engine |
| `src/trader/execution/` | **human review required** | Broker adapters, order lifecycle |
| `src/trader/portfolio/` | agents | Positions, P&L, reconciliation |
| `src/trader/observability/` | agents | Structured logs, traces, alerts |
| `config/limits.yaml` | **human only** | Risk limits |
| `config/settings.py` | agents | Typed settings, single source of truth for parameters |
| `backtest/` | agents | Backtest engine, cost model, reports |
| `evals/` | agents | Golden sets, scorers, eval runner |
| `dashboard/` | agents | Streamlit app |
| `specs/` | human approves | Requirements, design, tasks |

## 5. Commands

```bash
uv sync --all-extras            # install
uv run ruff check . && uv run ruff format --check .
uv run mypy src
uv run pytest -q
uv run lint-imports             # architecture boundaries
```

All five must pass before you open a PR. CI runs the same commands.

## 6. Conventions

- Python 3.12, managed with `uv`. Type hints everywhere; `mypy --strict` on `src/`.
- Pydantic v2 models for every contract that crosses a module boundary. No raw dicts between modules.
- Money: `Decimal` for prices, cash and P&L in the risk engine, portfolio and execution layers. Floats are fine inside signal maths.
- Time: timezone-aware datetimes only. Market time is `Australia/Sydney` (ASX); store UTC.
- Logging: `structlog`, JSON output, one `run_id` on every line of a run.
- Tests: `pytest`. Risk engine changes need property-based tests (`hypothesis`). Every bug fix starts with a failing test.
- LLM calls: temperature 0, pinned model ids from settings, outputs validated against a Pydantic schema, cached by input hash. Never parse free text with regex when a schema will do.
- Prompts live in `src/trader/agents/prompts/` as versioned files, not inline strings.
- Writing: no em-dashes in docs or user-facing text. Plain, direct sentences.

## 7. How you work on an issue

1. Read the issue, its linked spec section and this file.
2. If the spec is ambiguous, ask in the issue before writing code. Do not invent requirements.
3. Branch: `feat/<issue-number>-<slug>`, `fix/<issue-number>-<slug>` or `chore/...`.
4. Write or update tests first, then code. Keep the PR to one issue.
5. Run all commands in section 5.
6. Open a PR using the template. Link the issue with `Closes #N`. List what you did not do and why.
7. If you touched a human-owned path, say so in the first line of the PR description.

## 8. Definition of done for any PR

- Acceptance criteria in the issue are met, each one ticked in the PR description.
- CI green.
- New behaviour has tests; new config has defaults in settings and `.env.example`.
- Docs updated where behaviour changed (`specs/` design section or README).
