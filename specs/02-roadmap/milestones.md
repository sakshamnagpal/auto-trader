# Milestones and backlog

Each milestone maps to a GitHub milestone. It closes only when its exit gate is met and the owner approves.

The issue backlog for M0 to M2 lives in [`backlog.yaml`](backlog.yaml), which is the single source of truth. `scripts/bootstrap_github.py` creates the labels, milestones and issues from it. Later milestones get their backlog when their feature specs are approved.

| Milestone | Weeks | Scope | Exit gate |
| --- | --- | --- | --- |
| M0 Foundations | 1 to 2 | Repo, `CLAUDE.md`, specs, CI, `CODEOWNERS`, Claude GitHub Action, accounts, data vendor | CI green; specs approved; first agent-authored PR merged |
| M1 Data layer | 3 to 4 | Ingestion, DuckDB storage, point-in-time universe and sectors, corporate actions, delistings | At least 10 years (target 15) of daily history loaded; data-quality tests pass |
| M2 Quant baseline | 5 to 6 | Signal service, alpha model, portfolio constructor, backtester, cost model, IC and walk-forward reports | Reproducible baseline backtest report after costs, with IC report and trial registry |
| M3 Risk and execution | 7 to 8 | Risk engine, simulator, IBKR paper adapter, reconciliation, kill switch | Property tests pass; baseline trades end to end on IBKR paper for 5 days |
| M4 Signal agents | 9 to 11 | Analysts, golden set, eval runner | Agent-level targets met |
| M5 Decision layer | 12 to 14 | Portfolio Manager, Risk Reviewer, LangGraph, approval queue, Post-Trade Analyst | 2 weeks of approval-mode paper trading with no bypass |
| M6 Autonomous run | 15 to 27 | Approval off, ops agent and learning loop live, weekly ablation reports | 3 months of forward results and a final write-up |
| M7 Live pilot (optional) | After M6 | Small capped live allocation | Separate human decision |

## Labels

| Label | Meaning |
| --- | --- |
| `agent-ready` | Spec is clear; a coding agent can pick this up |
| `needs-human` | Requires a human decision, account or credential |
| `human-review` | Touches a protected path (risk, execution, limits, workflows) |
| `area:data`, `area:signals`, `area:agents`, `area:risk`, `area:execution`, `area:backtest`, `area:infra`, `area:docs` | Component |
| `type:feature`, `type:bug`, `type:chore`, `type:spec` | Kind of work |

## Working order

Issues within a milestone are listed in dependency order in `backlog.yaml`. Agents should take the lowest-numbered open `agent-ready` issue whose dependencies are closed.
