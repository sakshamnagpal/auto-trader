# Product requirements

Status: **APPROVED** Requirement ids are stable; reference them in issues and PRs (for example `FR-RISK-3`).

Format: EARS-style ("WHEN <trigger>, THE SYSTEM SHALL <response>").

Amendment A1 (quant methods, proposed 2026-12-12) changes or adds the requirements marked **[A1]**. See section 5 for the change log and `docs/adr/0005-deterministic-alpha-and-construction.md` for the rationale.

Amendment A2 (owner decisions, drawdown protection and learning loop, proposed 2026-12-13) changes or adds the requirements marked **[A2]**. Rationale for the learning loop: `docs/adr/0006-learning-loop.md`.

Amendment A3 (owner decision, drawdown event recording and staged re-entry, 2026-12-13) adds the requirements marked **[A3]**. Rationale: `docs/adr/0009-drawdown-events-and-staged-reentry.md`.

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
- **FR-DATA-3** **[A1]** THE SYSTEM SHALL store prices adjusted for splits and dividends, keep raw prices, and record each cash dividend with its franking percentage where the source provides it.
- **FR-DATA-4** THE SYSTEM SHALL expose all data through accessors that take an `as_of` timestamp and never return data published after it.
- **FR-DATA-5** WHEN a data-quality check fails (missing bars above threshold, stale prices, duplicate rows, price jumps without a corporate action), THE SYSTEM SHALL stop the run and record the failure.
- **FR-DATA-6** **[A2]** THE SYSTEM SHALL build a point-in-time universe so backtests use the constituents that applied on each date. Under ADR 0004 this is a liquidity proxy for the ASX 200 (the top 200 by trailing 3-month median traded value, rebuilt quarterly), not true index membership, until a paid membership source is adopted.
- **FR-DATA-7** **[A1]** THE SYSTEM SHALL hold at least 10 years, and a target of 15 years, of daily prices for quant research and the baseline backtest. The data-sources ADR records the length actually available.
- **FR-DATA-8** **[A1, A2]** THE SYSTEM SHALL record delistings with the delisting date, reason and final return where available. Under ADR 0004 this applies from the adoption date forward. Every backtest report SHALL state that history before that date carries survivorship bias.
- **FR-DATA-9** **[A1]** THE SYSTEM SHALL record a point-in-time sector classification for every ticker in the universe.

### Signals (FR-SIG)

- **FR-SIG-1** **[A1]** THE SYSTEM SHALL compute these deterministic price-based signals per ticker per day:
  - (a) raw 12-1 month momentum;
  - (b) residual 12-1 month momentum, after removing market and sector returns;
  - (c) a continuous volatility forecast;
  - (d) low volatility (negative trailing 12-month realised volatility);
  - (e) 5-day short-term reversal, as a research signal that is subject to FR-SIG-8.
- **FR-SIG-2** THE Announcements Analyst SHALL return an `EventSignal` for each new announcement or news item: sentiment in [-1, 1], materiality (low, medium, high), category and a one-sentence summary.
- **FR-SIG-3** THE Fundamentals Analyst SHALL return a weekly `FundamentalSignal` per held or watched ticker.
- **FR-SIG-4** **[A1]** Every signal SHALL carry a stable id, its source ids and the model id that produced it (if any). For price-based signals, the source ids identify the data version and `as_of` used.
- **FR-SIG-5** **[A1]** Every signal used by the alpha model SHALL be standardised as a cross-sectional z-score over the universe on that date, winsorised at plus or minus 3, and sector-neutralised where its definition says so.
- **FR-SIG-6** **[A1]** THE SYSTEM SHALL convert LLM outputs into numeric features with a deterministic, versioned mapping whose parameters live in settings. LLM output SHALL NOT reach the alpha model except through this mapping.
- **FR-SIG-7** **[A1]** THE SYSTEM SHALL combine features into one alpha score per ticker per day with a deterministic linear model. Its weights SHALL be estimated only from data available before the estimation date, SHALL be shrunk toward equal weights, SHALL be zero for features with non-positive information coefficient, and SHALL be recorded with a model version on every score.
- **FR-SIG-8** **[A1, A4]** A signal SHALL enter the alpha model only after it passes the signal gate on the research window: rank information coefficient at its target horizon with a Newey-West t-statistic of 2 or more; a positive mean information coefficient in each half of the window; and, in a standalone backtest after costs, a positive net return and a positive annualised alpha against the benchmark. The owner may override the gate with a decision recorded in an ADR. Signals that fail the gate are still computed and reported.
- **FR-SIG-9** **[A1]** WHERE point-in-time fundamentals data is available from the chosen source, THE SYSTEM SHALL compute a quality signal (profitability and leverage) and submit it to the signal gate.

### Decision (FR-DEC)

- **FR-DEC-1** **[A1]** THE Portfolio Constructor (deterministic) SHALL turn alpha scores, volatility forecasts and the current portfolio into a target portfolio and a list of candidate `OrderProposal` objects. THE Portfolio Manager SHALL review each candidate buy and keep, reduce or drop it, with a rationale that cites signal ids. THE Portfolio Manager SHALL NOT add tickers, increase a quantity or change a limit price.
- **FR-DEC-2** **[A1]** Proposals SHALL only be limit orders for tickers in the current universe.
- **FR-DEC-3** THE Risk Reviewer SHALL be able to veto a proposal with a reason, and SHALL NOT be able to approve or modify one.
- **FR-DEC-4** WHEN an agent output fails schema validation, THE SYSTEM SHALL reject that output, log it, and continue the run without it.
- **FR-DEC-5** **[A1]** THE Portfolio Constructor SHALL select the top N tickers by positive alpha score, weight them in proportion to the inverse of their volatility forecast, and cap each name and sector at the constructor caps.
- **FR-DEC-6** **[A1]** THE Portfolio Constructor SHALL scale gross exposure to a target portfolio volatility, using a shrunk covariance estimate, and SHALL never exceed 100% gross exposure.
- **FR-DEC-7** **[A1]** THE Portfolio Constructor SHALL run a full rebalance on a configured schedule (default monthly). Between rebalances, it SHALL only propose trades for tickers with a new medium or high materiality event signal, and exits for tickers that left the universe or became restricted. WHEN the gap between a ticker's target and current weight is below the no-trade band, THE SYSTEM SHALL NOT propose a trade.
- **FR-DEC-8** **[A1]** Constructor caps SHALL sit below the matching risk engine limits by a configured buffer, so that the risk engine rejects under 10% of proposals in normal operation.
- **FR-DEC-9** **[A1]** Proposal confidence SHALL NOT affect order size unless FR-EVAL-11 shows it is calibrated.
- **FR-DEC-10** **[A2]** WHEN the Portfolio Manager's decision for a candidate is missing or fails validation, THE SYSTEM SHALL keep the candidate unchanged and record the fallback in the trace.
- **FR-DEC-11** **[A2]** WHERE trading mode is live and drawdown protection is enabled, WHEN drawdown from peak equity reaches the de-risk threshold, THE Portfolio Constructor SHALL scale its volatility target by the de-risk factor until drawdown recovers to the recovery threshold.

### Risk (FR-RISK)

- **FR-RISK-1** THE Risk Engine SHALL evaluate every proposal that survives review against all limits in `config/limits.yaml`.
- **FR-RISK-2** THE Risk Engine SHALL return an approve or reject verdict with a machine-readable reason code for every proposal.
- **FR-RISK-3** WHEN daily P&L is at or below the daily loss limit, THE Risk Engine SHALL reject all new buy orders for the rest of the day.
- **FR-RISK-4** **[A2]** WHERE trading mode is live and drawdown protection is enabled in `config/limits.yaml`, WHEN drawdown from peak equity reaches the absolute limit, or drawdown relative to the benchmark reaches the relative limit, THE Risk Engine SHALL reject all buy orders until a human resets the halt. Sells that reduce exposure SHALL remain allowed.
- **FR-RISK-5** WHEN the kill switch is active, THE SYSTEM SHALL place no orders and SHALL cancel open orders.
- **FR-RISK-6** The Risk Engine SHALL be deterministic: identical inputs give identical verdicts.
- **FR-RISK-7** **[A2]** WHERE trading mode is paper, THE Risk Engine SHALL NOT halt on drawdown. It SHALL record a shadow event for each day the live drawdown rules would have halted or de-risked, so their behaviour can be judged before going live.
- **FR-RISK-8** **[A2]** Settings validation SHALL refuse `TRADING_MODE=live` unless `config/limits.yaml` contains an explicit live drawdown setting: either enabled with all thresholds, or explicitly disabled.
- **FR-RISK-9** **[A3]** THE SYSTEM SHALL record every drawdown event in paper (as shadow events) and live mode: de-risk start and end, absolute or relative halt, re-entry readiness gained or lost, human reset, and re-entry stage change. Each record SHALL include the time, trading mode, absolute and relative drawdown, the thresholds in force and, for a reset, who reset it, their reason and whether the re-entry conditions were met. Events SHALL be shown on the dashboard and raise an alert.
- **FR-RISK-10** **[A3]** WHILE an absolute drawdown halt is active, THE SYSTEM SHALL evaluate the re-entry conditions every trading day and record the result. The conditions are: the market proxy closes above its moving average; the market proxy's realised volatility is below a ceiling; the relative halt is not active; and the halt has lasted a minimum time. WHEN all conditions hold for the confirmation period, THE SYSTEM SHALL alert the operator with a re-entry recommendation and its evidence. THE SYSTEM SHALL NOT reset a halt automatically. A human reset while the conditions do not hold SHALL require a written reason and SHALL be recorded as an override.
- **FR-RISK-11** **[A3]** WHEN a human resets a drawdown halt, THE Portfolio Constructor SHALL re-enter in stages, scaling its volatility target through the configured stages (default 0.5, 0.75, 1.0) at successive scheduled rebalances, and SHALL step up only at a rebalance where the re-entry conditions still hold. Buys during re-entry SHALL come only from the normal alpha model, constructor and risk engine. In paper mode the stage path SHALL be recorded as shadow events, as if the operator had reset on the first ready day.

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

- **FR-EVAL-1** **[A1]** THE SYSTEM SHALL backtest strategies on point-in-time constituents, including delisting returns, with brokerage, spread and slippage costs, and SHALL report the fill rate of limit orders.
- **FR-EVAL-2** **[A1]** THE eval runner SHALL score analyst agents against a labelled golden set and report macro-F1. Macro-F1 measures agreement with labels only; predictive value is measured by FR-EVAL-5 and FR-EVAL-6.
- **FR-EVAL-3** **[A1]** THE SYSTEM SHALL produce an ablation report comparing the naive baseline, the price-only alpha model, the alpha model plus each LLM feature, the full alpha model, and the full agent with Portfolio Manager review. Every variant SHALL be reported with the metrics in FR-EVAL-7 and the uncertainty in FR-EVAL-9.
- **FR-EVAL-4** LLM-signal evaluation SHALL use only data after the configured model knowledge cutoff, or forward paper results.
- **FR-EVAL-5** **[A1]** THE SYSTEM SHALL report, for each signal and for the alpha score: mean rank information coefficient at 1, 5 and 21 trading-day horizons, its Newey-West t-statistic, decay across horizons, results by year and by sector, and signal turnover.
- **FR-EVAL-6** **[A1]** THE SYSTEM SHALL run an event study for event signals: cumulative abnormal return against the ASX 200 from the first tradable open after publication, over 1, 5 and 21 trading days, bucketed by sentiment sign and materiality, with 95% confidence intervals.
- **FR-EVAL-7** **[A1]** Strategy reports SHALL include, against the S&P/ASX 200 Accumulation Index: beta, annualised alpha with its t-statistic, tracking error and information ratio. They SHALL also include Sharpe ratio, maximum drawdown, turnover, cost drag, and hit rate together with the average win to average loss ratio.
- **FR-EVAL-8** **[A1]** THE SYSTEM SHALL log every backtest configuration run on research data in a trial registry. Strategy reports SHALL state the number of trials and the deflated Sharpe ratio.
- **FR-EVAL-9** **[A1]** Every reported Sharpe ratio, information ratio and alpha SHALL carry a 95% confidence interval. Forward paper results SHALL also state the minimum detectable Sharpe ratio for their length.
- **FR-EVAL-10** **[A1]** THE SYSTEM SHALL report fill rates, and the subsequent returns of filled versus unfilled orders, by signal bucket, in backtests and in paper trading.
- **FR-EVAL-11** **[A1]** WHERE proposals carry a confidence value, THE SYSTEM SHALL report its calibration (reliability curve and Brier score) against whether the proposal's 21-day return beat the benchmark.
- **FR-EVAL-12** **[A1]** The final 12 months of history SHALL be held out from all research and tuning. THE SYSTEM SHALL record each time the holdout is evaluated, together with the configuration that was tested.

### Learning loop (FR-LRN) [A2]

- **FR-LRN-1** THE Research Analyst (LLM) SHALL run on a weekly schedule outside the daily trading run, and SHALL NOT change signals, weights, prompts, limits or orders directly.
- **FR-LRN-2** THE SYSTEM SHALL record forward 1, 5 and 21 trading-day abnormal returns for every candidate (including dropped, vetoed, rejected and unfilled ones) and for every universe ticker, so learning uses counterfactual outcomes and not only executed trades.
- **FR-LRN-3** THE SYSTEM SHALL produce a weekly learning report: P&L attribution to features, the value added by Portfolio Manager decisions (kept versus dropped outcomes) and Risk Reviewer vetoes, rolling IC drift per feature, and fill analysis.
- **FR-LRN-4** THE Research Analyst SHALL express each proposed pattern as a structured `Hypothesis` built from an allowed grammar of deterministic building blocks, with expected sign, horizon and rationale. It SHALL NOT produce code that runs in production.
- **FR-LRN-5** Every hypothesis SHALL be evaluated by deterministic code on non-holdout data, logged in the trial registry, and judged by the signal gate and the deflated Sharpe ratio counting every trial the Research Analyst has made.
- **FR-LRN-6** Results on data before the configured model knowledge cutoff SHALL be marked contaminated. A hypothesis SHALL pass on post-cutoff data before it can be proposed for promotion.
- **FR-LRN-7** WHEN a hypothesis passes, THE SYSTEM SHALL open a GitHub issue proposing it. It SHALL enter the alpha model only after a human merges the change. There SHALL be no automatic promotion.
- **FR-LRN-8** THE Research Analyst MAY propose lessons for the Portfolio Manager and Risk Reviewer prompts, each citing evidence from FR-LRN-3 or FR-LRN-5. Lessons SHALL reach prompts only through a versioned prompt file merged by a human.
- **FR-LRN-9** WHEN a live feature's rolling 6-month IC is negative with a t-statistic of -2 or lower, THE SYSTEM SHALL open a GitHub issue proposing to review that feature.
- **FR-LRN-10** THE Research Analyst SHALL have a monthly trial cap and its own LLM budget in settings. WHEN either is exhausted, it SHALL stop until the next period.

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

## 5. Change log

### A1: quant methods (proposed 2026-12-12)

Why: the original draft had no deterministic way to combine signals (the Portfolio Manager LLM did it in prose), used equal weights that ignore risk, relied on raw momentum that is mostly a sector bet on the ASX, and had an evaluation plan without the statistical power to tell variants apart. Details and alternatives: ADR 0005 and design sections 10 to 12.

| Id | Change |
| --- | --- |
| FR-DATA-3 | Added dividends with franking percentage |
| FR-DATA-7, 8, 9 | New: history length, delistings, point-in-time sectors |
| FR-SIG-1 | Added residual momentum and low volatility. The volatility regime flag became a continuous forecast. Reversal is research-only. |
| FR-SIG-4 | Defined source ids for price-based signals |
| FR-SIG-5 to 9 | New: standardisation, LLM feature mapping, alpha model, signal gate, quality factor |
| FR-DEC-1, 2 | A deterministic constructor proposes; the Portfolio Manager reviews and can only keep, reduce or drop buys |
| FR-DEC-5 to 9 | New: inverse-volatility weights, volatility targeting, rebalance and no-trade band, cap buffers, confidence not used for sizing |
| FR-EVAL-1, 2, 3 | Delisting returns and fill rate; macro-F1 scope clarified; ablation variants redefined |
| FR-EVAL-5 to 12 | New: information coefficient, event study, benchmark-relative metrics, trial registry and deflated Sharpe, confidence intervals, fill analysis, calibration, holdout discipline |

Not changed by A1: every FR-RISK and FR-EXE requirement, and `config/limits.yaml`. Risk questions raised by the review are listed as open questions in design section 14.

### A2: owner decisions, drawdown protection, learning loop (proposed 2026-12-13)

Owner decisions on the A1 open questions: the Portfolio Manager cannot upsize; invalid Portfolio Manager output keeps the constructor's candidates; the price-deviation limit and limit-price offset stay as they are; the A1 constructor defaults are accepted. The owner also asked for no drawdown halt in paper trading, an option for live, and a self-learning agent.

| Id | Change |
| --- | --- |
| FR-DEC-10 | New: keep candidates when Portfolio Manager output is invalid |
| FR-DEC-11 | New: live-only de-risk tier in the constructor |
| FR-DATA-6, 8 | Relaxed to match the free data stack in ADR 0004: liquidity-proxy universe; delistings recorded forward only, with survivorship bias disclosed |
| FR-RISK-4 | Drawdown halt applies only in live mode when enabled; absolute and benchmark-relative limits; blocks buys, allows reducing sells |
| FR-RISK-7, 8 | New: paper mode records shadow drawdown events; live mode needs an explicit drawdown setting |
| FR-LRN-1 to 10 | New: learning loop with counterfactual outcomes, structured hypotheses, statistical gate and human promotion |

`config/limits.yaml` is not changed by this amendment. The new drawdown keys (design section 4) will be set by the M3 risk engine issue, which must name the values.

### A3: drawdown event recording and staged re-entry (2026-12-13)

The owner asked that every halt be recorded, and that after a market-driven fall the system get back in when the market turns. A "buy at the bottom" signal was rejected: bottoms cannot be identified in real time, a halt may be caused by a malfunction, and a separate buy path would bypass the risk engine. Details and alternatives: ADR 0009.

| Id | Change |
| --- | --- |
| FR-RISK-9 | New: every de-risk, halt, readiness change, reset and re-entry stage is recorded, in paper (shadow) and live |
| FR-RISK-10 | New: daily re-entry readiness check while halted (trend, volatility, relative halt clear, minimum duration); operator alerted; no automatic reset; overrides need a reason |
| FR-RISK-11 | New: staged re-entry through the normal constructor after a human reset (0.5, 0.75, 1.0 of the volatility target) |

FR-RISK-4 is unchanged: only a human resets a halt. `config/limits.yaml` is not changed; the M3 risk engine issue must name the re-entry values.

### A4: stricter signal gate (2026-12-24)

The old gate accepted any positive net return, which a rising market can supply without skill. Details and alternatives: ADR 0011.

| Id | Change |
| --- | --- |
| FR-SIG-8 | Added two conditions: positive alpha against the benchmark after costs, and a positive mean information coefficient in each half of the research window |
