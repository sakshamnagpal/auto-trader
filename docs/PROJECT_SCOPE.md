# Agentic Auto-Trader: Project Scope

Version 1.0, 2026-12-11. Owner: Sak Nagpal.

## 1. Purpose and success criteria

The project builds a paper-trading system in which LLM agents research, propose and critique equity trades, a deterministic risk engine gates every order, and coding agents build and maintain the codebase from specs and GitHub issues. The primary goal is a portfolio-grade demonstration of guardrailed agentic systems and rigorous evaluation. Returns are a measured outcome, not the objective.

"Fully agentic" has two meanings here, and both are in scope:

- **Agentic at runtime:** agents run the daily trading loop end to end with no human action, with a switchable human-approval mode.
- **Agentic in development:** coding agents turn specs into issues, issues into PRs, and triage their own failures. Humans set direction, review protected code and merge.

Objectives:

1. An autonomous daily trading loop on a paper account, with a human-approval mode that can be switched on.
2. 100% of orders pass through the risk engine. Zero bypasses, enforced by tests and by code structure.
3. Every decision is traceable: inputs, tool calls, rationale, risk verdict and fill.
4. The agent strategy is benchmarked against a deterministic quant baseline and buy-and-hold over at least 3 months of forward paper trading.
5. At least 80% of merged PRs are authored by coding agents, with a human as reviewer.

## 2. Scope

Version 1 is a long-only, daily-cadence, paper-trading system on a single market.

| In scope (v1) | Out of scope (v1) |
| --- | --- |
| ASX 200 universe, daily bars | Intraday or high-frequency trading |
| Long-only cash equities, limit orders | Shorting, margin, options, futures, crypto |
| Paper trading (simulated, then broker paper account) | Live capital (optional, gated after M6) |
| Ingestion: prices, ASX announcements, news | Alternative data (social, satellite, order book) |
| LLM signal agents, portfolio manager agent, risk reviewer agent | Fine-tuning or training custom models |
| Deterministic quant baseline and backtester | Managing money for anyone else |
| Deterministic risk engine and execution adapter | Multi-user accounts or a public SaaS product |
| Streamlit dashboard with approval queue and kill switch | Mobile app |
| Evaluation harness, CI/CD, agentic dev workflow | Multi-broker or multi-market support |

## 3. Baseline assumptions and decisions

Each default below should be confirmed or changed before M0 closes. Decisions that are made are recorded in `docs/adr/`.

| Decision | Default assumption | Alternative | Why it matters |
| --- | --- | --- | --- |
| Market | ASX 200 (AUD, local hours) | S&P 500 | Shapes the data layer and broker adapter |
| Broker | Interactive Brokers paper account | Alpaca (US only; confirm eligibility for Australian residents) | Drives the execution adapter and the need for IB Gateway |
| Market data | Broker historical API plus one paid end-of-day vendor, picked in M0 | Free sources only | Point-in-time universe and corporate actions need a reliable source |
| Cadence | One run daily after the ASX close (about 18:00 Sydney/Melbourne time); limit orders for next open | Twice daily | Keeps LLM cost and operational load low |
| LLM | Claude via the Anthropic API, model tier configurable per agent | Bedrock-hosted Claude | Cost, latency, reproducibility |
| Orchestration | LangGraph with a typed shared state | Claude Agent SDK | Explicit graphs, checkpoints and replays for audit |
| Storage | DuckDB plus Parquet | Snowflake | Free and fast at this data volume |
| Hosting | Small VPS running Docker Compose | Home server over Tailscale | IB Gateway needs a long-running process |
| Approval mode | Human approves every order for the first 2 weeks of broker paper trading | Autonomous from day one | Calibrates trust before removing the human |
| Live capital | Not in v1 | Small capped amount after M6 | Needs its own decision and limits |

## 4. System architecture

The runtime is six layers, and the line between LLM judgement and deterministic control sits at the risk engine.

```
DATA       Ingestion and data-quality gate (prices, ASX announcements, news into DuckDB; a failed check stops the run)
              |                    |                         |
SIGNALS    Quant signals      Announcements analyst     Fundamentals analyst
           (deterministic)    (LLM)                      (LLM, weekly)
              \____________________|_________________________/
                                   v
DECISION   Portfolio Manager (LLM, writes OrderProposals) -> Risk Reviewer (LLM, can veto, never approve)
                                                                  | proposals not vetoed
CONTROL    Risk engine (deterministic hard limits from limits.yaml; the only path to the broker)
                 | approved orders
EXECUTION  Execution service (places, tracks, reconciles) -> Broker paper account (IBKR via IB Gateway)
                 | fills
FEEDBACK   Post-Trade Analyst (LLM: journal, anomaly issues) -> Dashboard (approval queue, traces, kill switch)
```

In approval mode, approved orders wait in the dashboard queue before execution.

## 5. Runtime agent design

Four LLM agents do judgement work and four deterministic services do everything that touches money or data integrity. No agent holds broker credentials, and the only write tool any agent has is `propose_order`.

| Component | Type | Role | Tools | Output |
| --- | --- | --- | --- | --- |
| Announcements and News Analyst | LLM agent | Classifies each announcement and news item per ticker | `get_announcements`, `get_news`, `get_ticker_profile` | `EventSignal`: sentiment (-1 to 1), materiality, category |
| Fundamentals Analyst | LLM agent (weekly) | Summarises results, guidance changes, capital raises | `get_filings`, `get_fundamentals` | `FundamentalSignal` with a short thesis |
| Portfolio Manager | LLM agent | Combines signals and portfolio state into proposals | `get_signals`, `get_positions`, `get_prices`, `propose_order` | `OrderProposal` list, each citing signal ids |
| Risk Reviewer | LLM agent (advisory) | Critiques proposals for thin rationale, concentration, event risk | `get_proposals`, `get_signals`, `get_positions` | Review notes; can veto, never approve |
| Post-Trade Analyst | LLM agent | Daily and weekly report, P&L attribution, anomalies | `get_fills`, `get_pnl`, `get_traces` | Journal entry; GitHub issue on anomaly |
| Quant Signal Service | Deterministic | Momentum, mean reversion, volatility regime | Data layer | `QuantSignal` per ticker |
| Risk Engine | Deterministic | Hard limits; the only path to execution | Config, portfolio state | Approve or reject with reason |
| Execution Service | Deterministic | Places, tracks and reconciles orders | Broker adapter | Orders, fills, reconciliation report |

**Shared state comes first.** A single Pydantic `RunState` is defined before any agent is built. Every node reads and writes only this object, and each run is checkpointed so it can be replayed.

Daily loop:

1. **18:00** Ingest prices, announcements and news; run data-quality checks. A failed check stops the run.
2. Compute quant signals and run the analyst agents in parallel.
3. The Portfolio Manager produces proposals.
4. The Risk Reviewer critiques them and may veto individual proposals.
5. The Risk Engine applies hard limits to the remainder.
6. In approval mode, approved orders wait in the dashboard queue; otherwise they are queued as day limit orders for the next open.
7. **Next day 10:30** Reconcile fills against the broker and update the portfolio.
8. The Post-Trade Analyst writes the daily journal and opens a GitHub issue for any anomaly.

## 6. Agentic development model

Coding agents write the code; humans own the specs, the risk limits and the merge button on protected paths.

1. **Spec.** Each feature gets `requirements.md`, `design.md` and `tasks.md` under `specs/features/<feature>/`. Specs are approved before code.
2. **Backlog.** A planner agent turns `tasks.md` into GitHub issues with acceptance criteria, labels and milestone.
3. **Implementation.** Claude Code picks up an issue (locally, or through the Claude GitHub Action on an `@claude` mention) and opens a PR.
4. **Verification.** CI runs Ruff, mypy, pytest, risk-engine property tests, an import-boundary check and a backtest regression.
5. **Review.** A reviewer agent comments against the spec and `CLAUDE.md`. A human reviews and merges.
6. **Operations.** A scheduled ops agent reads run logs each morning and opens or updates issues for failures, drift or cost spikes.

Guardrails: `CODEOWNERS` on risk, execution, limits and workflows; branch protection on `main`; `CLAUDE.md` as project memory; restricted tool permissions in `.claude/settings.json`; secrets only in GitHub Actions secrets and local `.env`.

## 7. Risk controls

| Control | Starting limit | Enforced in |
| --- | --- | --- |
| Max position size | 10% of equity | Risk engine |
| Max sector exposure | 30% of equity | Risk engine |
| Max open positions | 15 | Risk engine |
| Max new orders per day | 10 | Risk engine |
| Daily loss halt | -2% of equity: no new orders that day | Risk engine |
| Drawdown halt | -10% from peak: trading stops until a human resets it | Risk engine and dashboard |
| Price sanity | Limit price within 3% of last close | Risk engine |
| Liquidity | Order no larger than 1% of 20-day average volume | Risk engine |
| No leverage | Buys only with settled cash; long-only | Risk engine and broker settings |
| Restricted list | Blocked tickers in config | Risk engine |
| Kill switch | Environment flag, dashboard button, broker-side cancel | All layers |
| LLM spend cap | Daily API budget; run aborts when exceeded | Orchestrator |

LLM-specific safeguards: schema validation on every agent output (invalid output rejected and logged), untrusted-data wrapping for news text, no agent access to limits or credentials, and live trading gated behind separate credentials plus a human-signed config change.

## 8. Evaluation framework

LLM-derived signals are only scored on data after the model's knowledge cutoff, or in forward paper trading. Earlier backtests are contaminated.

- **Agent level:** about 300 labelled ASX announcements score the analysts. Portfolio Manager evals check schema validity, pre-risk limit breaches and rationale faithfulness.
- **Strategy level:** point-in-time backtests with costs and walk-forward splits; ablation of baseline, baseline plus news, baseline plus fundamentals, full agent.
- **System level:** reliability, reconciliation, latency and cost per run.

| Metric | Target |
| --- | --- |
| Orders that bypass the risk engine | 0 |
| Daily run success rate | 98% or higher |
| Unresolved fill reconciliation mismatches after 24 hours | 0 |
| Schema-valid agent outputs | 99% or higher |
| Announcement classification macro-F1 | 0.75 or higher |
| Proposals rejected by the risk engine | Under 10% |
| Rationale faithfulness | 95% or higher |
| Sharpe, max drawdown, turnover, hit rate | Reported vs baseline and ASX 200 Accumulation Index, after costs |
| LLM cost per daily run | Under A$3 |

Reproducibility: temperature 0, pinned model versions, LLM outputs cached by input hash, every run's `RunState` checkpoint kept.

## 9. Delivery plan

| Milestone | Weeks | Scope | Exit gate |
| --- | --- | --- | --- |
| M0 Foundations | 1 to 2 | Repo, `CLAUDE.md`, specs, CI, `CODEOWNERS`, Claude GitHub Action, accounts, data vendor | CI green; specs approved; first agent-authored PR merged |
| M1 Data layer | 3 to 4 | Ingestion, DuckDB storage, point-in-time universe, corporate actions | 5 years of daily history loaded; data-quality tests pass |
| M2 Quant baseline | 5 to 6 | Signal service, backtester, cost model, walk-forward reports | Reproducible baseline backtest report after costs |
| M3 Risk and execution | 7 to 8 | Risk engine, simulator, IBKR paper adapter, reconciliation, kill switch | Property tests pass; baseline trades end to end on IBKR paper for 5 days |
| M4 Signal agents | 9 to 11 | Analysts, golden set, eval runner | Agent-level targets met |
| M5 Decision layer | 12 to 14 | Portfolio Manager, Risk Reviewer, LangGraph, approval queue, Post-Trade Analyst | 2 weeks of approval-mode paper trading with no bypass |
| M6 Autonomous run | 15 to 27 | Approval off, ops agent live, weekly ablation reports | 3 months of forward results and a final write-up |
| M7 Live pilot (optional) | After M6 | Small capped live allocation | Separate human decision |

## 10. Infrastructure and costs

Roughly A$70 to A$230 a month, to be confirmed in M0.

| Item | Choice | Approx. monthly cost (AUD) |
| --- | --- | --- |
| Compute | Small VPS with Docker Compose | 10 to 30 |
| LLM usage | Anthropic API, tiered models | 30 to 100 |
| Market data | Broker historical data plus a paid end-of-day vendor | 30 to 100 |
| CI and repo | GitHub, Actions free tier | 0 |

## 11. Project risks

| Risk | Impact | Mitigation |
| --- | --- | --- |
| Look-ahead contamination in LLM backtests | False conclusions | Score LLM signals only after the model cutoff or forward |
| Agent-written bugs in risk or execution | Orders that should have been blocked | CODEOWNERS, property tests, import boundaries, simulator first |
| Prompt injection via news text | Manipulated proposals | Untrusted-data wrapping, schemas, deterministic gate |
| IB Gateway disconnects | Missed runs, stuck orders | Health checks, reconnect, alerts, idempotent orders |
| Corporate actions and bad data | Wrong signals and P&L | Adjusted prices, data-quality gate |
| LLM cost overrun | Budget blowout | Spend cap, caching, model tiering |
| Overfitting | Fails forward | Walk-forward, untouched holdout |
| Scope creep | Never reaches M6 | Out-of-scope list; changes via spec update |
| Regulatory exposure | Licensing obligations | Personal account only; selling signals or managing others' money may need an AFSL |

## 12. Definition of done (v1)

- [ ] Daily loop runs unattended with a run success rate of 98% or higher
- [ ] Zero risk-engine bypasses across all runs
- [ ] Ablation report: baseline vs each LLM signal vs full agent, after costs
- [ ] Agent eval suite in CI, targets met
- [ ] 80% or more of merged PRs authored by coding agents
- [ ] Public README with architecture, results and lessons learned
