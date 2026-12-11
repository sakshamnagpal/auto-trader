# Product requirements

Status: **Draft, awaiting approval.** Requirement ids are stable; reference them in issues and PRs (for example `FR-RISK-3`).

Format: EARS-style ("WHEN <trigger>, THE SYSTEM SHALL <response>").

## 1. Users

| User | Need |
| --- | --- |
| Operator (owner) | Run the system unattended, intervene when needed, trust every order |
| Reviewer (owner, future readers) | Understand why each trade happened and whether the agents add value |
| Coding agent | Unambiguous specs, contracts and acceptance criteria |

## 2. Functional requirements

### Data (FR-DATA)

- **FR-DATA-1** THE SYSTEM SHALL ingest daily OHLCV bars for every ticker in the point-in-time ASX 200 universe.
- **FR-DATA-2** THE SYSTEM SHALL ingest ASX company announcements and news items with publish timestamps, linked to tickers.
- **FR-DATA-3** THE SYSTEM SHALL store prices adjusted for splits and dividends, and keep raw prices.
- **FR-DATA-4** THE SYSTEM SHALL expose all data through accessors that take an `as_of` timestamp and never return data published after it.
- **FR-DATA-5** WHEN a data-quality check fails (missing bars above threshold, stale prices, duplicate rows, price jumps without a corporate action), THE SYSTEM SHALL stop the run and record the failure.
- **FR-DATA-6** THE SYSTEM SHALL record index membership history so backtests use the constituents that applied on each date.

### Signals (FR-SIG)

- **FR-SIG-1** THE SYSTEM SHALL compute deterministic quant signals per ticker per day: 12-1 month momentum, short-term mean reversion and a volatility regime flag.
- **FR-SIG-2** THE Announcements Analyst SHALL return an `EventSignal` for each new announcement or news item: sentiment in [-1, 1], materiality (low, medium, high), category and a one-sentence summary.
- **FR-SIG-3** THE Fundamentals Analyst SHALL return a weekly `FundamentalSignal` per held or watched ticker.
- **FR-SIG-4** Every signal SHALL carry a stable id, its source ids and the model id that produced it (if any).

### Decision (FR-DEC)

- **FR-DEC-1** THE Portfolio Manager SHALL output zero or more `OrderProposal` objects per run, each with a rationale that cites signal ids.
- **FR-DEC-2** THE Portfolio Manager SHALL only propose limit orders for tickers in the current universe.
- **FR-DEC-3** THE Risk Reviewer SHALL be able to veto a proposal with a reason, and SHALL NOT be able to approve or modify one.
- **FR-DEC-4** WHEN an agent output fails schema validation, THE SYSTEM SHALL reject that output, log it, and continue the run without it.

### Risk (FR-RISK)

- **FR-RISK-1** THE Risk Engine SHALL evaluate every proposal that survives review against all limits in `config/limits.yaml`.
- **FR-RISK-2** THE Risk Engine SHALL return an approve or reject verdict with a machine-readable reason code for every proposal.
- **FR-RISK-3** WHEN daily P&L is at or below the daily loss limit, THE Risk Engine SHALL reject all new buy orders for the rest of the day.
- **FR-RISK-4** WHEN drawdown from peak equity is at or below the drawdown limit, THE SYSTEM SHALL halt trading until a human resets the halt.
- **FR-RISK-5** WHEN the kill switch is active, THE SYSTEM SHALL place no orders and SHALL cancel open orders.
- **FR-RISK-6** The Risk Engine SHALL be deterministic: identical inputs give identical verdicts.

### Execution (FR-EXE)

- **FR-EXE-1** THE Execution Service SHALL only accept orders carrying an approved risk verdict id.
- **FR-EXE-2** THE Execution Service SHALL place orders idempotently using a client order id derived from the proposal id.
- **FR-EXE-3** THE SYSTEM SHALL provide a simulator adapter and an IBKR paper adapter behind one `BrokerAdapter` interface.
- **FR-EXE-4** THE SYSTEM SHALL reconcile positions and fills with the broker after each session and flag mismatches.
- **FR-EXE-5** WHEN approval mode is on, approved orders SHALL wait in a queue until a human approves or rejects each one in the dashboard.

### Observability and feedback (FR-OBS)

- **FR-OBS-1** Every run SHALL have a `run_id` and a checkpointed `RunState` that can be replayed.
- **FR-OBS-2** THE SYSTEM SHALL record, per proposal: inputs, tool calls, rationale, review, risk verdict, order and fill.
- **FR-OBS-3** THE Post-Trade Analyst SHALL write a daily journal entry and open a GitHub issue for any anomaly.
- **FR-OBS-4** THE dashboard SHALL show positions, P&L, the approval queue, decision traces and the kill switch.
- **FR-OBS-5** THE SYSTEM SHALL record LLM token usage and cost per run and abort the run when the daily budget is exceeded.

### Evaluation (FR-EVAL)

- **FR-EVAL-1** THE SYSTEM SHALL backtest strategies on point-in-time constituents with brokerage, spread and slippage costs.
- **FR-EVAL-2** THE eval runner SHALL score analyst agents against a labelled golden set and report macro-F1.
- **FR-EVAL-3** THE SYSTEM SHALL produce an ablation report comparing baseline, each LLM signal and the full agent.
- **FR-EVAL-4** LLM-signal evaluation SHALL use only data after the configured model knowledge cutoff, or forward paper results.

## 3. Non-functional requirements

| Id | Requirement |
| --- | --- |
| NFR-1 | Daily run completes within 30 minutes for the full universe |
| NFR-2 | Daily run success rate of 98% or higher over any 30-day window |
| NFR-3 | LLM cost per daily run under A$3 |
| NFR-4 | Re-running a checkpointed run with cached LLM outputs reproduces identical proposals and verdicts |
| NFR-5 | No secret appears in the repo, logs or traces |
| NFR-6 | `risk/` and `execution/` have no dependency on LLM code (enforced by import-linter) |
| NFR-7 | Test coverage of `risk/` at 95% or higher, with property-based tests |

## 4. Out of scope (v1)

Intraday trading, shorting, margin, derivatives, crypto, live capital, multi-user support, other markets, model fine-tuning. See `docs/PROJECT_SCOPE.md`.
