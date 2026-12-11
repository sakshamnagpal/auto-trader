# Agentic Auto-Trader

A paper-trading system for ASX 200 equities in which LLM agents research, propose and critique trades, a deterministic risk engine gates every order, and coding agents build and maintain the codebase from specs and GitHub issues.

> Status: **M0 Foundations**. Nothing trades yet. Paper trading only; no live capital in v1.

## Why this exists

Most LLM trading demos let the model act on the account. This project tests a different design: **the LLM proposes, deterministic code disposes.** The interesting questions are architectural and evaluative:

- Can a guardrailed multi-agent system run a daily trading loop unattended, with zero risk-engine bypasses?
- Do LLM-derived signals add anything over a simple quant baseline, measured honestly (no look-ahead contamination, after costs)?
- How much of a production-style codebase can coding agents build and maintain, with humans owning specs and risk?

## Architecture

```
DATA       ingestion + data-quality gate  ->  DuckDB / Parquet
SIGNALS    quant signals | announcements analyst (LLM) | fundamentals analyst (LLM)
DECISION   portfolio manager (LLM) -> risk reviewer (LLM, veto only)
CONTROL    risk engine (deterministic; the only path to the broker)
EXECUTION  execution service -> broker (simulator | IBKR paper)
FEEDBACK   post-trade analyst (LLM) | Streamlit dashboard (approvals, traces, kill switch)
```

Details: [`specs/01-architecture/design.md`](specs/01-architecture/design.md).

## How this repo is built

This repository is developed agentically:

1. Specs in `specs/` define what to build. A human approves them.
2. Tasks become GitHub issues (`scripts/bootstrap_github.sh` seeds the first backlog).
3. Claude Code implements issues and opens PRs. Mention `@claude` on an issue to start it.
4. CI checks lint, types, tests and architecture boundaries. A reviewer agent comments.
5. A human reviews and merges. Risk and execution code always need human approval (`CODEOWNERS`).

Agent instructions: [`CLAUDE.md`](CLAUDE.md).

## Documents

| Document | Purpose |
| --- | --- |
| [`docs/SETUP.md`](docs/SETUP.md) | Getting from this repo to the first agent-authored PR |
| [`docs/PROJECT_SCOPE.md`](docs/PROJECT_SCOPE.md) | Full project plan: scope, decisions, risks, costs |
| [`specs/00-product/requirements.md`](specs/00-product/requirements.md) | Functional and non-functional requirements |
| [`specs/01-architecture/design.md`](specs/01-architecture/design.md) | Architecture, contracts, data flow |
| [`specs/02-roadmap/milestones.md`](specs/02-roadmap/milestones.md) | Milestones, exit gates, issue backlog |
| [`docs/adr/`](docs/adr/) | Architecture decision records |

## Quick start (development)

```bash
uv sync --all-extras
cp .env.example .env          # fill in keys; never commit .env
uv run pytest -q
```

## Disclaimer

Personal research project. Not financial advice. Paper trading only.
