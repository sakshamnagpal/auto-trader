# Architecture and design

Status: **Draft, awaiting approval.** Implements `specs/00-product/requirements.md`.

Amendment A1 (quant methods, proposed 2026-12-12) adds sections 10 to 12 and changes sections 2, 3, 5, 6, 8 and 14. Changed items are marked **[A1]**. Rationale: `docs/adr/0005-deterministic-alpha-and-construction.md`.

Amendment A2 (proposed 2026-12-13) records the owner's decisions, specifies drawdown protection (section 4) and adds the learning loop (section 13). Changed items are marked **[A2]**. Rationale: `docs/adr/0006-learning-loop.md`.

## 1. Principles

1. **LLM proposes, deterministic code disposes.** Judgement lives in agents; anything that touches money or data integrity is deterministic and tested.
2. **Shared state first.** All runtime nodes communicate only through `RunState`. Change the schema before the node.
3. **Point-in-time everything.** Every read takes `as_of`.
4. **Replayable runs.** Every run is checkpointed; LLM outputs are cached by input hash.
5. **Boundaries enforced by tooling,** not convention (import-linter, CODEOWNERS, schema validation).
6. **[A1] Numbers come from formulas, not prose.** Signal weights, position sizes and limit prices are computed by deterministic, versioned code. LLMs supply features and judgement (keep, reduce, drop, veto), never arithmetic.

## 2. Layers and modules

| Layer | Module | Responsibility | LLM? |
| --- | --- | --- | --- |
| Data | `trader.data` | Ingestion jobs, storage, data-quality gate, point-in-time accessors | No |
| Signals | `trader.signals` | Quant signals, volatility and covariance estimates | No |
| Signals | `trader.signals.features` **[A1]** | Standardisation and the LLM-output-to-feature mapping | No |
| Signals | `trader.signals.alpha` **[A1]** | Alpha model: weight estimation and scoring | No |
| Signals | `trader.agents.analysts` | Announcements and Fundamentals analysts | Yes |
| Decision | `trader.construction` **[A1]** | Portfolio Constructor: target portfolio and candidate proposals | No |
| Decision | `trader.agents.portfolio_manager` **[A1]** | Reviews candidate buys: keep, reduce or drop, with rationale | Yes |
| Decision | `trader.agents.risk_reviewer` | Veto-only critique | Yes |
| Control | `trader.risk` | Hard limits, halts, kill switch | No |
| Execution | `trader.execution` | `BrokerAdapter`, simulator, IBKR, order lifecycle | No |
| Portfolio | `trader.portfolio` | Positions, cash, P&L, reconciliation | No |
| Orchestration | `trader.graph` | LangGraph graph, checkpoints, budget enforcement | Hosts agents |
| Feedback | `trader.agents.post_trade` | Journal, anomaly issues | Yes |
| Learning | `trader.learning` **[A2]** | Outcome labels, attribution, IC drift, hypothesis compiler and evaluator | No |
| Learning | `trader.agents.research` **[A2]** | Research Analyst: proposes hypotheses and lessons | Yes |
| Research | `trader.research` **[A1]**, `trader.backtest`; `evals/` | Trial registry, holdout, research statistics (`trader.research`); event-driven backtester (`trader.backtest`, section 12.8); IC and event-study reports | No |
| Cross-cutting | `trader.schemas`, `trader.observability`, `config` | Contracts, logs and traces, settings | No |

### Allowed dependencies

```
schemas      <- everything
config       <- everything
data         <- signals, agents, backtest, portfolio
signals      <- agents, graph, backtest, research  [A1] (signals imports only schemas, config, data, observability)
portfolio    <- risk, execution, construction, agents, graph
construction <- graph, backtest              [A1] (construction imports only schemas, config, portfolio, fills)
risk         <- graph, execution          (risk imports only schemas, config, portfolio)
execution    <- graph                      (execution imports only schemas, config, portfolio, risk)
learning     <- graph, backtest              [A2] (learning imports only schemas, config, data, signals)
agents       <- graph
graph        <- entrypoints only
```

Forbidden (CI-enforced):

- `risk`, `execution` or **[A1]** `construction` importing `agents`, `graph`, `anthropic`, `langchain`, `langgraph`.
- **[A1]** `agents` importing `execution`, `risk` or `construction`. Agents see candidates and verdicts only through `RunState`. This contract is not in `pyproject.toml` yet; add it in its own PR.
- **[A2]** `learning` importing `agents`, `graph` or LLM SDKs; `agents` importing `learning`. The Research Analyst reaches the evaluator only through tools wired up in `trader.graph`.

## 3. Core contracts

Implemented in `src/trader/schemas/core.py`. The [A1] rows are implemented (issue #18); rows marked [A2] or [A3] are proposed and not yet implemented. Summary:

| Model | Key fields | Produced by | Consumed by |
| --- | --- | --- | --- |
| `QuantSignal` **[A1]** | `signal_id`, `ticker`, `as_of`, `name`, `value`, `source_ids` (new) | Quant service | Feature layer, backtest |
| `EventSignal` | `signal_id`, `ticker`, `as_of`, `source_ids`, `sentiment`, `materiality`, `category`, `summary`, `model_id` | Announcements Analyst | Feature layer, Portfolio Manager, Risk Reviewer |
| `FundamentalSignal` **[A1]** | `signal_id`, `ticker`, `as_of`, `thesis`, `stance`, `model_id`, `source_ids` (new) | Fundamentals Analyst | Feature layer, Portfolio Manager |
| `AlphaModelFit` **[A1]** | `version`, `as_of`, `features`, `weights`, `mean_ic`, `n_obs`, `kappa`, `horizon_days`, `min_obs`, `first_sample`, `last_sample`, `config_hash` | Alpha model | `alpha_models` table, scoring |
| `AlphaScore` **[A1]** | `ticker`, `as_of`, `score`, `contributions` (feature name to weighted z-score), `signal_ids`, `model_version` | Alpha model | Constructor, Portfolio Manager, dashboard |
| `TargetWeight` **[A1]** | `ticker`, `weight` (Decimal), `alpha_score`, `vol_forecast` | Constructor | Constructor, dashboard |
| `TargetPortfolio` **[A1]** | `as_of`, `weights`, `gross_exposure`, `vol_target`, `forecast_vol`, `rebalance_kind` (`scheduled` or `event`), `constructor_version` | Constructor | Portfolio Manager, dashboard, backtest |
| `CovarianceEstimate` **[A1]** | `as_of`, `tickers`, `matrix` (annualised), `vols`, `shrinkage`, `average_correlation`, `fallback`, `excluded`, `window_days`, `repaired`; `portfolio_vol(weights)` | Signals (`trader.signals.covariance`) | Constructor |
| `MarketContext` **[A1]** | `as_of`, per ticker: `last_close`, `adv_20d`, `sector` | Data layer | Constructor, Risk Engine |
| `OrderProposal` **[A1]** | `proposal_id`, `ticker`, `side`, `quantity`, `limit_price`, `confidence` (optional; not used for sizing), `rationale`, `signal_ids`, `target_weight` (new) | Constructor, then the PM-decision step | Risk Reviewer, Risk Engine |
| `PMDecision` **[A1]** | `proposal_id`, `action` (`keep`, `reduce`, `drop`), `scale` (0 to 1), `rationale`, `signal_ids` | Portfolio Manager | PM-decision step |
| `Review` | `proposal_id`, `vetoed`, `reason` | Risk Reviewer | Risk Engine |
| `RiskVerdict` | `verdict_id`, `proposal_id`, `approved`, `reason_code`, `detail` | Risk Engine | Execution, dashboard |
| `Order` | `client_order_id`, `verdict_id`, `ticker`, `side`, `quantity`, `limit_price`, `status` | Execution | Portfolio, dashboard |
| `Fill` | `client_order_id`, `quantity`, `price`, `fees`, `filled_at` | Broker adapter | Portfolio |
| `PortfolioSnapshot` | `as_of`, `cash`, `positions`, `equity`, `peak_equity`, `daily_pnl` | Portfolio | Risk, constructor, agents |
| `OutcomeLabel` **[A2]** | `ticker`, `as_of`, `candidate_id` (optional), `stage` (`universe`, `candidate`, `dropped`, `vetoed`, `rejected`, `unfilled`, `filled`), `abn_ret_1d`, `abn_ret_5d`, `abn_ret_21d` | Learning | Learning report, Research Analyst |
| `Hypothesis` **[A2]** | `hypothesis_id`, `spec` (grammar expression, section 13.3), `expected_sign`, `horizon_days`, `rationale`, `model_id` | Research Analyst | Hypothesis evaluator |
| `HypothesisResult` **[A2]** | `hypothesis_id`, `trial_id`, `ic`, `ic_tstat`, `deflated_sharpe`, `post_cutoff_ic`, `post_cutoff_tstat`, `contaminated`, `passed` | Hypothesis evaluator | Research Analyst, learning report |
| `Lesson` **[A2]** | `lesson_id`, `target_agent`, `text`, `evidence_ids` | Research Analyst | Human review, then a prompt file |
| `DrawdownState` **[A2]** | `as_of`, `abs_drawdown`, `rel_drawdown`, `derisk_active`, `halt_active`, `shadow` (true in paper); **[A3]** `halt_kind` (`absolute`, `relative` or none), `reentry_ready`, `reentry_stage` (0 when not re-entering) | Portfolio | Risk Engine, constructor, dashboard |
| `RiskEvent` **[A3]** | `event_id`, `at`, `mode`, `shadow`, `kind` (`derisk_on`, `derisk_off`, `halt_absolute`, `halt_relative`, `reentry_ready`, `reentry_lost`, `reset`, `reset_override`, `reentry_stage`), `abs_drawdown`, `rel_drawdown`, `thresholds`, `actor`, `reason`, `detail` | Portfolio | Dashboard, alerts, audit |
| `RunState` **[A1]** | all of the above plus `run_id`, `as_of`, `mode`, `traces`, `cost_aud`; new: `market_context`, `alpha_scores`, `target_portfolio`, `candidates`, `pm_decisions` | Graph | All nodes |

Money fields and portfolio weights use `Decimal`. Datetimes are timezone-aware. Signal and alpha values are floats. `PMDecision.scale` is a `Decimal` in [0, 1], and `drop` requires scale 0. `AlphaScore.contributions` must sum to `score`, and `TargetPortfolio.gross_exposure` must equal the sum of its weights and is at most 1. `OrderProposal.target_weight` is optional (unset for orders that do not come from the constructor).

## 4. Risk engine

- Input: `OrderProposal`, `PortfolioSnapshot`, `MarketContext` (last close, 20-day ADV, sector map), `RiskLimits`.
- Output: `RiskVerdict`.
- Checks run in a fixed order; the first failure wins and its reason code is returned:
  `KILL_SWITCH`, `DRAWDOWN_HALT`, `DAILY_LOSS_HALT`, `RESTRICTED`, `NOT_IN_UNIVERSE`, `MAX_ORDERS`, `PRICE_DEVIATION`, `INSUFFICIENT_CASH`, `MAX_POSITION`, `MAX_SECTOR`, `MAX_POSITIONS`, `LIQUIDITY`.
- Sells that reduce exposure bypass `DAILY_LOSS_HALT`, **[A2]** both drawdown halts, and sizing checks, but not `KILL_SWITCH`.
- Pure function of its inputs; no I/O, no clock reads (time is passed in). **[A2]** The trading mode and `DrawdownState` are inputs.
- **[A1]** The constructor (section 11) sizes below these limits so the risk engine acts as a backstop, not a sizing tool.

### 4.1 Drawdown protection [A2]

Behaviour by mode:

| Mode | Behaviour |
| --- | --- |
| Paper | No halt and no de-risk. `DrawdownState.shadow = true`. The live rules are evaluated every day and each would-be event is recorded (FR-RISK-7) and shown on the dashboard. |
| Live, enabled | Three tiers, below. |
| Live, explicitly disabled | No drawdown rules. Allowed only as a deliberate choice in `limits.yaml` (FR-RISK-8). |

Three tiers in live mode:

| Tier | Trigger (proposed default) | Effect | Ends when |
| --- | --- | --- | --- |
| De-risk | Absolute drawdown of 10% | Constructor scales its volatility target by 0.5 (FR-DEC-11) | Absolute drawdown recovers to 5% |
| Absolute halt | Absolute drawdown of 20% | Risk engine rejects buys with `DRAWDOWN_HALT` | A human resets it; **[A3]** the system recommends when (section 4.2), then re-enters in stages |
| Relative halt | Drawdown against the benchmark of 10% | Risk engine rejects buys with `RELATIVE_DRAWDOWN_HALT` (new reason code) | A human resets it |

Definitions, with `W` the strategy's equity and `B` the benchmark total-return series (the ASX 200 Accumulation Index, or the proxy chosen in ADR 0004), both measured from the start or from the last human reset:

```
abs_drawdown(t) = 1 - W(t) / max over s <= t of W(s)
R(t)            = W(t) / B(t)
rel_drawdown(t) = 1 - R(t) / max over s <= t of R(s)
```

Why these levels:
- A long-only ASX portfolio routinely falls 10% in ordinary corrections. A 10% hard halt would stop trading on market moves, so 10% only triggers the de-risk tier.
- The 20% absolute halt caps losses in a crash or a malfunction.
- The relative halt catches the case that matters most for this project: the strategy failing while the market is fine.
- Hysteresis on the de-risk tier (on at 10%, off at 5%) stops it switching back and forth.

Proposed `config/limits.yaml` shape. **Not applied.** The M3 risk engine issue must name these values (CLAUDE.md rule 3). It replaces the current `drawdown_halt_pct` key.

```yaml
drawdown:
  paper:
    halt: false              # shadow events only
  live:
    halt: true               # explicit choice required before live (FR-RISK-8)
    absolute_pct: 0.20
    relative_pct: 0.10
    derisk_pct: 0.10
    derisk_recover_pct: 0.05
    derisk_vol_scale: 0.5
    reentry:                 # [A3] section 4.2
      ma_days: 200
      max_market_vol: 0.25
      min_halt_days: 10
      confirm_days: 5
      stages: [0.5, 0.75, 1.0]
```

The daily loss halt (FR-RISK-3) is unchanged and applies in both modes.

### 4.2 Event recording and staged re-entry [A3]

Rationale and alternatives: ADR 0009.

- **Recording (FR-RISK-9).** Every `RiskEvent` is written to `risk_events`, shown on the dashboard and sent as an alert. Paper events have `shadow = true`.
- **Readiness (FR-RISK-10).** While an absolute halt is active, a deterministic daily job evaluates, on the market proxy (`MARKET_PROXY_TICKER`) at the close:
  1. close above its `ma_days` simple moving average;
  2. annualised 20-day realised volatility below `max_market_vol`;
  3. relative halt not active;
  4. at least `min_halt_days` trading days since the halt.

  `reentry_ready` becomes true when all four hold on `confirm_days` consecutive trading days, and false again when any fails. Each change is a `RiskEvent` (`reentry_ready` or `reentry_lost`), and the gain raises a recommendation alert with the evidence.
- **Reset.** Only a human resets a halt, from the dashboard (FR-RISK-4). A reset while not ready, or while the relative halt is active, needs a written reason and is recorded as `reset_override`.
- **Staged re-entry (FR-RISK-11).** After a reset, `reentry_stage` moves through `stages` at successive scheduled rebalances. The constructor multiplies its volatility target by the current stage, and by the de-risk scale if that is also active, taking the smaller. A step up happens only at a rebalance where the readiness conditions 1 and 2 still hold; otherwise the stage is held. The final stage ends re-entry (`reentry_stage = 0`). Drawdown is measured from the reset, so a new 20% fall halts again.
- **Paper.** All of the above runs in shadow, with a simulated reset on the first ready day, so the operator can judge the rule before live trading.
- **No separate buy path.** Re-entry only changes the constructor's exposure scale. Orders still come from the alpha model and constructor and pass the risk engine (rule 4).

## 5. Execution

- `BrokerAdapter` protocol: `place(order) -> Order`, `cancel(client_order_id)`, `open_orders()`, `positions()`, `fills(since)`.
- Implementations: `SimulatorAdapter` and `IbkrPaperAdapter` (via `ib_async` to IB Gateway).
- **[A1]** Simulator fill rule for a day limit order with limit `L` on the next session's bar (open `O`, low `Lo`, high `Hi`):
  - Buy: if `O <= L`, fill at `O`. Else if `Lo` is at least one price step below `L`, fill at `L`. Else the order expires unfilled.
  - Sell: the mirror image, using `Hi`.
  - Requiring the price to trade through by one step, not just touch `L`, is a deliberately conservative assumption about queue position.
  - Slippage and fees come from the cost model. The backtester uses the same function.
  - Implemented in `trader.fills` (`limit_fill_price`, plus `price_step` and `round_to_step` for the ASX price grid: A$0.001 below A$0.10, A$0.005 below A$2.00, then A$0.01). The whole order fills or none of it. `SimulatorAdapter` must import it rather than reimplement it.
- Cost model (`trader.costs`, issue #13): `estimate_cost(order, market_context, *, price=None) -> Decimal` (A$, cents) and `cost_breakdown(...)`. Brokerage `max(COST_BROKERAGE_MIN_AUD, COST_BROKERAGE_PCT x notional) x (1 + COST_GST_RATE)` (IBKR fixed ASX pricing: 0.08%, A$6.00 minimum, ex GST); half-spread by daily traded value `adv_20d x last_close` (>= A$50m: 3 bps, >= A$5m: 8 bps, else 20 bps), charged on every fill; impact `COST_IMPACT_COEF_BPS x sqrt(quantity / adv_20d)` bps (100: 10 bps at 1% of ADV). Notional uses the fill price when given, else the limit price. No stamp duty; buys and sells cost the same. `MarketContext.adv_20d` is in shares.
- `client_order_id = f"{run_id}-{proposal_id}"`; re-placing the same id is a no-op.
- Execution refuses any order without an approved `RiskVerdict` whose `proposal_id` matches.

## 6. Orchestration

LangGraph `StateGraph[RunState]` with nodes **[A1]**:

```
ingest -> quality_gate -> [quant_signals, announcements_analyst, fundamentals_analyst]
       -> features -> alpha_model -> portfolio_constructor
       -> portfolio_manager -> apply_pm_decisions -> risk_reviewer -> risk_engine
       -> (approval_queue | execution) -> post_trade
```

- `apply_pm_decisions` is deterministic. Final buy quantity is `floor(candidate_quantity * scale)`, and `drop` means scale 0. Sells pass through unchanged; the Portfolio Manager may annotate them but not alter them. **[A2]** A candidate with no valid `PMDecision` is kept unchanged, and the fallback is recorded in the trace (FR-DEC-10).
- Checkpointer: SQLite file per environment.
- Budget guard wraps every LLM node; exceeding `LLM_DAILY_BUDGET_AUD` aborts the run cleanly.
- Scheduler: APScheduler in the `runner` container (18:00 run, 10:30 reconcile, Australia/Sydney time). **[A2]** Weekly learning run on Saturday at 09:00 (section 13).

## 7. LLM usage

- Client wrapper in `trader.agents.llm`: pinned model id per agent from settings, temperature 0, structured output validated with Pydantic, cache keyed by sha256 of (model, prompt version, inputs).
- Prompts versioned in `src/trader/agents/prompts/<agent>/v<N>.md`.
- Untrusted text is wrapped in `<untrusted_document source="..."> ... </untrusted_document>` and the system prompt states it is data only.

## 8. Storage

- DuckDB database `data/trader.duckdb` with Parquet for raw drops under `data/raw/` (git-ignored).
- Tables: `prices_raw`, `prices_adj`, `corporate_actions`, `index_membership`, `announcements`, `news`, `signals`, `proposals`, `reviews`, `verdicts`, `orders`, `fills`, `snapshots`, `runs`, `llm_calls`.
- **[A1]** Additional tables: `dividends` (with franking percentage), `delistings`, `sectors` (point-in-time), `features`, `alpha_models` (weights and version), `alpha_scores`, `target_portfolios`, `pm_decisions`, `research_trials`, `holdout_log`.
- **[A2]** Additional tables: `outcome_labels`, `hypotheses`, `hypothesis_results`, `lessons`, `learning_reports`, `drawdown_state`.
- **[A3]** Additional table: `risk_events` (section 4.2).
- Schema is managed by versioned migrations in `src/trader/data/migrations/` (connection and `migrate()` in `trader.data.store`). The migrations are the source of truth for columns, types and keys. Migration 0001 creates the market data and run/audit tables. The A1 and A2 tables are added by later migrations, together with the issues that define their contracts.
- Conventions: prices, cash and P&L are `DECIMAL(18,6)`; timestamps are `TIMESTAMPTZ` in UTC; market data rows carry `available_at` (prices) or `published_at` (events) for point-in-time filtering.
- Point-in-time accessors live in `trader.data.accessors`: `get_prices(conn, tickers, start, end, as_of, adjusted=False)`, `get_announcements(conn, tickers, since, as_of)`, `get_universe(conn, as_of)` and `get_splits(conn, tickers, start, end, as_of)` (splits and consolidations from `corporate_actions`, by `published_at`). Each rejects a naive `as_of` and returns only rows known at `as_of`, so a row added later (including a late correction of an old bar) cannot change a past answer.
- Price ingestion (`trader.data.ingest_prices`, FR-DATA-1, FR-DATA-3): a `PriceSource` (`trader.data.sources`; Yahoo backfill now, IBKR forward later) returns bars as traded plus splits and cash dividends. Yahoo's split-adjusted values are converted back to as-traded. Raw bars go to `prices_raw`, splits to `corporate_actions`, dividends to `dividends` (franking left for #17), and `prices_adj` is rebuilt per ticker by backward adjustment (split ratio, and `1 - D / prior close` per dividend). Re-runs are idempotent: unchanged rows are not touched. A new bar is available at `PRICE_AVAILABLE_TIME` (17:00 Sydney) on its date; a new action is published at 00:00 Sydney on its ex-date; a row whose values change on a later run is restamped with the ingestion time. Backfill: `uv run trader-backfill --tickers ...` loads `PRICE_HISTORY_YEARS` (15, minimum 10).
- Data-quality gate (`trader.data.quality`, FR-DATA-5): `run_quality_gate(conn, tickers, as_of)` returns a `QualityReport` over the last `QUALITY_LOOKBACK_DAYS` (20) trading days, read through the point-in-time accessors. Checks: `market_lag` (latest trading date within `QUALITY_MAX_MARKET_LAG_DAYS` of `as_of`), `missing_bars` (over `QUALITY_MAX_MISSING_PCT` of the window), `stale_prices` (last bar behind the market, or close repeated with zero volume for `QUALITY_STALE_REPEAT_DAYS` bars), `duplicates` (bars or announcements) and `unexplained_jumps` (raw close move over `QUALITY_MAX_JUMP_PCT` that the splits ex-dated between the bars do not explain: the move times the product of their ratios must be within `AUDIT_ACTION_TOLERANCE`, 5%, of 1; issue #46). A per-ticker check fails when more than `QUALITY_MAX_FAILING_TICKERS` (0) tickers break it; duplicates always fail. The trading calendar is the set of dates with any bar until a holiday calendar exists. `apply_quality_report` sets `quality_passed`, `aborted_reason` and a trace on `RunState`.
- History-wide audit (`trader.data.audit`, issue #46; `uv run trader-data-audit`): scans all stored history and writes `reports/data_audit/<date>/` (markdown and CSV); read-only, and exits 1 if any finding is high severity. Checks:
  - `off_grid`: raw closes off the ASX price grid, which means silent vendor rescaling. Runs separated by up to 5 on-grid bars are merged. On Yahoo, runs end at demergers and rights issues, for example BHP to 2022-05-24 and WES to 2018-11-20.
  - `fractional_split`: a ratio between 0.8 and 1.0, usually a capital return.
  - `zero_volume_action_bar`: a zero-volume bar on or next to a split.
  - `adjusted_move`: an adjusted move over `AUDIT_MAX_ADJ_MOVE` (25%).
  - `action_mismatch`: a split ratio that does not explain the move to the first traded bar from the ex-date.
  - `sub_cent`: closes below A$0.01.
  - `stale_run`: zero-volume repeated closes.
  - `unscaled_dividends` (issue #67): an `off_grid` run with at least 3 dividends, 60% or more still in round, as-paid amounts. Yahoo rescales prices for a demerger but not the dividends, which gives a false adjusted gain on every ex-date. Fix it by recording each dividend times the price factor (owner decision, 2026-12-25: scale the dividends, do not restore as-traded prices). Rights issues scale both and are left alone. The check cannot see dividends paid in a foreign currency (BHP) or also scaled for a rights issue (TAH), so those need a manual review.
- Manual corrections (`trader.data.corrections`, migration 0006 `price_corrections`, issue #46; `uv run trader-price-correction TICKER DATE bar|split|dividend (--field F --value V | --delete) --reason ... --author ...`):
  - Corrections are append-only. The latest correction per (ticker, date, target, field) is in force, and a later delete removes older field corrections.
  - They are applied on top of vendor data on every ingestion, and by `apply_corrections` without a fetch, then `prices_adj` is rebuilt. Re-ingesting never undoes them, and the vendor cache is never edited. A capital return is recorded as a dividend. When it shares an ex-date with a split or consolidation, the amount is per share before that split, as announced.
  - **Point in time (owner decision, option a):** a `vendor_error` correction keeps the row's original `available_at` or `published_at`, so research sees the true history. Any other correction is stamped at `recorded_at`.
  - Backtest and signal reports list the corrections in force for their window.
, FR-DATA-3, 8, 9; `uv run trader-reference`):
  - Delistings come from the ASX delisted-companies JSON (`ASX_DELISTED_URL`, about six months deep), collected forward. A delisting is published when first seen. `record_delisting_return` adds a final return later; `get_delistings` hides it until `final_return_recorded_at`.
  - Sectors come from the ASX listed-companies CSV (`ASX_COMPANY_LIST_URL`), which gives the GICS industry group; `sector` is the GICS sector it rolls up to. Funds ("Not Applic") and pending classifications are skipped. Each snapshot is effective from its Sydney date; a change closes the previous row the day before. `get_sectors(conn, tickers, as_of)` picks, among rows recorded by `as_of`, the latest `effective_from` on or before the date, so `effective_to` (written later) is never relied on. History starts at the first snapshot.
  - Franking is recorded with `record_franking` (source: dividend announcements, later). `get_dividends` hides `franking_pct` until `franking_recorded_at`. Migration 0002 adds these `*_recorded_at` columns and `sectors.industry_group`.
- Announcements (`trader.data.ingest_announcements`, FR-DATA-2; `uv run trader-announcements --tickers ...` or `--universe`): an `AnnouncementSource` (`trader.data.sources.announcements`; the Markit Digital endpoint per ADR 0004, throttled by `ANNOUNCEMENTS_MIN_INTERVAL_SECONDS`) returns `Announcement`s. Rows are deduplicated by `source_id` and never modified after insert; `published_at` is stored as UTC. The endpoint returns only each company's latest five announcements with no paging, so collection must run at least daily, and a ticker whose fetched items are all new (with older rows stored) is reported as a possible gap. Document bodies are not fetched yet (`body_text` is null).
- News (`trader.data.ingest_news`, FR-DATA-2, ADR 0007; `uv run trader-news --tickers ...` or `--universe`): a `NewsSource` (`trader.data.sources.news`; Yahoo via `yfinance`, throttled and retried with the `YAHOO_*` settings) returns `NewsItem`s. Ticker links are the queried ticker plus Yahoo tags ending in `.AX` (suffix stripped, and limited to codes in the `sectors` snapshot when it has rows); tags without `.AX` are ignored because Yahoo mixes exchanges. Rows are deduplicated by `yahoo:<uuid>`; a later fetch may only add ticker links. Title, summary, publisher, URL and UTC `published_at` are stored, never the article body (migration 0003 adds `news.summary`). `get_news(conn, tickers, since, as_of)` matches any linked ticker. Yahoo returns only the latest ~10 items per ticker, so collection runs daily and possible gaps are reported. A news failure is reported, never raised, and does not stop a run.
- Universe (FR-DATA-6, ADR 0004): rebalanced on the first day of each calendar quarter in Sydney time. Members are the top `UNIVERSE_SIZE` (200) tickers by median daily traded value (raw close times volume) over bars dated in the `UNIVERSE_LOOKBACK_MONTHS` (3) before the rebalance date, counting only bars known at `as_of`. A ticker needs `UNIVERSE_MIN_OBSERVATIONS` (20) bars in the window and is excluded if a delisting dated before the rebalance date was published by `as_of`. Ties break by ticker. Membership is computed on read, not stored in `index_membership`.

## 9. Deployment

Docker Compose on a VPS: `ib-gateway`, `runner` (scheduler and graph), `dashboard` (Streamlit, Tailscale-only access). Secrets via environment. GitHub Actions for CI; a scheduled workflow for the ops agent.

## 10. Quant signals and alpha model [A1]

All parameters below are defaults that live in settings, not constants in code. `t` is the decision date (after the close). Returns are daily total returns from adjusted prices.

### 10.1 Price-based signals (FR-SIG-1)

| Signal | Definition | Sector-neutral |
| --- | --- | --- |
| `mom_12_1` | Cumulative return from `t-252` to `t-21` trading days | No (kept as the naive reference) |
| `resid_mom_12_1` | See below | Yes, by construction |
| `vol_fcst` | EWMA volatility of daily returns, `lambda = 0.94`, annualised by `sqrt(252)`, clipped to [10%, 80%] | Not a ranking signal; used for sizing |
| `low_vol` | Negative of 252-day realised volatility | Yes |
| `rev_5d` | Negative of the 5-day return. Research only until it passes the signal gate. | Yes |

Residual momentum (Blitz, Huij and Martens, 2011):

1. Use monthly returns. Sector return `r_S` is the equal-weighted return of the stock's sector excluding the stock itself. Orthogonalise `r_S` against the market return `r_M`, because banks and miners dominate both.
2. Over the trailing 36 months (minimum 24), estimate `r_i = a + b_M r_M + b_S r_S_orth + e_i`.
3. `resid_mom_12_1 = sum(e_i over months t-12 to t-2) / std(e_i over the same months)`.
4. A ticker with less than 24 months of history gets no value and is treated as neutral (z = 0).
5. `r_M` is the total return of the market proxy, an ASX 200 ETF (`MARKET_PROXY_TICKER`, default `STW`, from adjusted prices), the same proxy ADR 0004 uses for the benchmark. It must be included in the price backfill.
6. If the stock's sector has fewer than `SIGNAL_MIN_SECTOR_PEERS` (default 5) other stocks in the universe, `r_S` is not used: the regression is `r_i = a + b_M r_M + e_i`.
7. Sectors for dates before the first sector snapshot come from `get_sectors(..., backfill=True)` in backtests and research only (ADR 0008).

### 10.2 Standardisation (FR-SIG-5)

For each signal and date: winsorise at the 1st and 99th percentile across the universe, z-score, then (where marked) subtract the sector mean of the z-scores. Missing values become 0 after standardisation. A stock whose sector has fewer than `SIGNAL_MIN_SECTOR_PEERS` other stocks on that date keeps its plain z-score (not sector-neutralised).

Implementation (`trader.signals`): pure functions in `price_signals`, `standardise` and `compute` (`compute_quant_signals`); `inputs` is the only module with I/O. Winsorising uses linear percentiles and the z-score uses the population standard deviation. Monthly returns use completed calendar months only. The month containing `t` counts as complete when `t` is its last weekday (calendar knowledge, not later data); if that weekday is a holiday, the month waits until the next month starts, until an ASX holiday calendar exists. Raw values are emitted as `QuantSignal` rows named after the signal, z-scores as `<signal>.z` for the ranking signals (every universe ticker, 0 where missing). `signal_id` is `<name>:<ticker>:<as_of>`; `source_ids` are `prices_adj@<max computed_at>` and `as_of:<as_of>`.

### 10.3 LLM features (FR-SIG-6)

Event feature for ticker `i` on date `t`:

```
event_i(t) = sum over events k of  s_k * w(m_k) * 0.5 ** ((t - t_k) / h)
```

- `s_k` is the sentiment and `m_k` the materiality. Weights: `w(low) = 0.25`, `w(medium) = 0.5`, `w(high) = 1.0`.
- `h = 5` trading days is the half-life.
- `t_k` is the first decision date on which the event is visible. An announcement at 08:30 on day D is first visible at the 18:00 run on day D and first tradable at the open on D+1.
- Most tickers have no events on most days, so the feature is not z-scored cross-sectionally. It is divided by a scale constant estimated on the training window, the standard deviation of its non-zero values.

Fundamental feature: `stance` mapped to {-1, 0, 1}, held until the next weekly update.

The mapping version is recorded on every feature row.

### 10.4 Alpha model (FR-SIG-7)

```
alpha_i(t) = sum over features f of  w_f * z_i,f(t)

w_f = (1 - kappa) * w_f_ic + kappa * (1 / F_active)
w_f_ic = max(IC_f, 0) / sum over g of max(IC_g, 0)
```

- `IC_f` is the mean 21-day rank IC of feature `f` over the estimation window (default: all available history, at least 36 monthly observations).
- `F_active` counts features with `IC_f > 0`. Features with `IC_f <= 0` get `w_f = 0`.
- `kappa = 0.5` shrinks toward equal weights. With this little data, estimated IC differences are mostly noise.
- **Embargo:** an IC observation at date `s` uses returns up to `s + h`. Weights fitted at date `t` may only use observations with `s + h < t`.
- Refit quarterly. Each fit is stored in `alpha_models` with a version, and every `AlphaScore` records the version it used.

The "price-only alpha model" in the ablation uses only the price-based features that pass the signal gate.

Implementation (issue #22; decisions agreed on the issue):

- `trader.signals.alpha` is pure: `fit_alpha`, `score_alpha`, `refit_due`. `trader.signals.alpha_inputs` loads data and runs `AlphaModel` walk-forward. Fits are stored in `alpha_models` and scores in `alpha_scores` (migration 0007, `trader.data.alpha_models`).
- **Features** are `ALPHA_FEATURES` (default `resid_mom_12_1,low_vol`, the signals that passed the 2026-12-16 gate). Live runs (`require_gate=True`) also drop any feature whose gate in force at the fit time has not passed. Backtests use the configured set, because the gate was evaluated after the history it covers. Reports must disclose that the feature set was chosen on the same window.
- **IC observations** are taken on the first trading day of each month, from the first month with a full residual-momentum window. Each one is the rank IC of the feature's z-scores against the return from the next open to the close `ALPHA_IC_HORIZON_DAYS` (21) trading days on.
- **Embargo:** a fit at `t` uses only observations whose exit date is before `t`'s date.
- **Minimum history:** a feature needs `ALPHA_MIN_IC_OBS` (36) observations, or it has no IC and weight 0. With no such feature, no fit is made and no `AlphaScore`s are produced, so the constructor holds cash. With the history loaded, the first fit is about 2018-01.
- **No positive IC:** every weight is 0, and the fit is still stored.
- **Refits** happen on the first decision date on or after the first of each month in `ALPHA_REFIT_MONTHS` (1, 4, 7, 10), and on the first decision date of a run.
- **Model version:** `alpha-<date>-<hash>`, derived from the fit's content. Every `AlphaScore` records the version and its contributions `w_f * z`, which sum to the score.

### 10.5 Signal gate (FR-SIG-8)

A signal enters the alpha model when all of these hold on the research window (holdout excluded): its 21-day rank IC has a Newey-West t-statistic of at least 2; **[A4]** its mean 21-day rank IC is positive in each half of the window; and its standalone top-N backtest has a positive net return and **[A4]** a positive annualised alpha against the benchmark, both after costs. The two A4 conditions are defined in ADR 0011 (issue #55). A missing value fails its condition. The gate result and its date are stored with the signal definition.

Implementation (issue #21): `uv run trader-signal-report` (`trader.backtest.signal_report`) evaluates the four ranking signals' z-scores. The horizon is `SIGNAL_GATE_HORIZON_DAYS` (21) for every signal and the threshold is `SIGNAL_GATE_MIN_TSTAT` (2). The standalone backtest runs through the backtester (section 12.8): the top `SIGNAL_GATE_TOP_N` (12) names by z-score, equal weight, rebalanced on the first trading day of each month, with the default costs. Unfinished orders are sent again on the following days, highest rank first, as sale proceeds settle (`TargetRebalancer`, issue #72). Its total net return and annualised alpha must both be above 0; the alpha t-statistic and confidence interval are reported but not tested. The halves are the dates with an IC at the gate horizon, in date order, split at the midpoint, with the extra date of an odd count in the second half. The report lists every condition with its own pass or fail. The default window runs from the first market-proxy bar plus `SIGNAL_RESID_WINDOW_MONTHS` to the day before the holdout. Each evaluation is appended to `signal_gates` (migrations 0005 and 0008; rows from before 0008 have no alpha or half-window ICs and keep their original result), and `trader.data.signal_gates.latest_gate(conn, signal, as_of)` returns the result in force at a date. The IC run is logged as a trial (family `signal_ic`), and the gate backtests of all signals are logged in one family (`signal_gate`, issue #57). Once all are logged, each one's deflated Sharpe ratio is computed against that family, stored with the trial and reported; it is not a gate condition. An owner override (FR-SIG-8) is recorded in an ADR, not in this table.

## 11. Portfolio construction [A1]

`trader.construction` is a pure function of `AlphaScore`s, volatility forecasts, a covariance estimate, `MarketContext`, `PortfolioSnapshot` and settings. Default parameters:

| Parameter | Default | Matching risk limit |
| --- | --- | --- |
| Names held `N` | 12 | `max_open_positions` 15 |
| Name cap | 8% | `max_position_pct` 10% |
| Sector cap | 25% | `max_sector_pct` 30% |
| Liquidity cap | 0.8% of 20-day ADV | `max_adv_participation_pct` 1% |
| Limit price offset | 1% from last close | `max_price_deviation_pct` 3% |
| Volatility target | 15% annualised | none |
| No-trade band | 2% of equity | none |
| Rank buffer | hold until rank falls below `2N` | none |
| Minimum order value | A$1,000 | none |

### 11.1 Scheduled rebalance (default: first trading day of the month)

1. **Eligible:** in the universe at `t`, not restricted, alpha available.
2. **Select:** keep current holdings ranked within `2N`. Fill the remaining slots, up to `N` names, with the highest positive alpha.
3. **Raw weights:** `w_i = (1 / vol_i) / sum over j of (1 / vol_j)`.
4. **Caps:** apply the name and sector caps by iterative redistribution. Weight that cannot be placed stays in cash.
5. **Volatility target:**
   - `sigma_p = sqrt(w' Sigma w)`, where `Sigma` is the Ledoit-Wolf shrunk covariance of 252 daily returns (shrinkage target: constant correlation).
   - Scale all weights by `g = min(1, vol_target / sigma_p)`.
   - Tickers with under 126 days of history use their volatility forecast and the average pairwise correlation.
   - Implementation (`trader.signals.covariance`, issue #19; loader `trader.signals.inputs.covariance_at`):
     - Pure, on adjusted closes truncated to `as_of`. It returns a `CovarianceEstimate` (annualised), whose `portfolio_vol(weights)` gives `sigma_p`.
     - Full set: tickers with at least `COV_MIN_HISTORY_DAYS` (126) returns among the last `COV_WINDOW_DAYS` (252), and non-zero variance. A missing return is set to the ticker's mean. Estimated with Ledoit-Wolf constant-correlation shrinkage, following the authors' `covCor`; the intensity is clipped to [0, 1].
     - Fallback set: tickers with at least `COV_MIN_VOL_DAYS` (20) returns use an EWMA volatility with the `vol_fcst` lambda and clip, and the target's average correlation (`COV_DEFAULT_CORRELATION`, 0.3, if fewer than 2 tickers have full history).
     - Tickers with fewer returns are `excluded`, and the constructor cannot size them.
     - Negative eigenvalues are clipped to 0 and the estimate is marked `repaired`.
6. **Liquidity:** reduce any weight whose trade would exceed the liquidity cap.
7. **Trades:** `dw_i = w_i - w_current_i`. Skip if `|dw_i|` is below the no-trade band, unless the target is zero (full exit). Skip if the notional is below the minimum order value.
8. **Cash:** sells first. Buys are funded only from settled cash; ASX settlement is T+2. If cash is short, fill buys in alpha order.
9. **Orders:**
   - Quantity is `floor(|dw_i| * equity / limit_price)`.
   - Limit price is `last_close * (1 + offset)` for buys and `last_close * (1 - offset)` for sells, rounded to the ASX price step.
   - The rationale is a template showing the alpha score, its top contributions, and the target and current weights.

### 11.2 Event days (between rebalances)

Only tickers with a new medium or high materiality event signal, and exits, are considered:

- A held ticker whose alpha drops out of the top `2N` or turns negative is sold to zero.
- An unheld ticker whose alpha now ranks in the top `N` is bought to its inverse-volatility weight at the current scale `g`, subject to the caps and available cash.
- Other weights are not touched.

### 11.3 Implementation (issue #23)

`trader.construction.construct(inputs, params, limits, kind=...)` is pure and returns a `ConstructionResult`: the `TargetPortfolio`, the candidate proposals (each carrying `target_weight`), and `deferred`, which maps each ticker whose trade was cut short to the reason. Decisions agreed on #23:

- **Order cap.** At most `CONSTRUCT_MAX_ORDERS` (9) proposals per run, one below `max_orders_per_day`. Sells come first (full exits, then trims), then buys in alpha order. Deferred tickers are passed back as `pending` on the next run, which trades them towards the prior target even between scheduled rebalances. This carry-over is the only exception to "event days touch only event tickers and exits". A first build into 12 names takes two days.
- **Rank buffer.** A holding is kept only with positive alpha and a rank within `CONSTRUCT_RANK_BUFFER x N`.
- **Liquidity cap.** It applies to every trade, full exits included, so a large exit spans several days.
- **Buy guards.** Buys are limited by settled cash, by the name and sector caps after the trade (valued at the limit price), and by `max_open_positions`. This keeps every proposal inside the risk limits even when holdings have drifted.
- **Startup check.** Each cap must sit strictly below its risk limit, or construction raises `ConstructionConfigError` (FR-DEC-8).
- **Inputs.** Settled cash, event tickers, the prior target and pending tickers are arguments. A ticker without a covariance estimate is not eligible.
- **Event days.** An event-day entry is sized at the current scale, read as the prior target's gross exposure. A holding without a volatility forecast is left out of an event-day `TargetPortfolio` and is not traded.
- **Unknown sectors.** Tickers with no sector are grouped as one sector, `UNKNOWN`, for the caps.
- **Not yet covered.** Drawdown de-risking (FR-DEC-11) is not implemented. Buys spend settled cash up to the notional at the limit price, with no allowance for brokerage.

### 11.4 Later (not v1)

Mean-variance optimisation with an explicit turnover penalty and a factor risk model, once the baseline evidence justifies the added complexity.

## 12. Evaluation methods [A1]

### 12.1 Information coefficient (FR-EVAL-5)

- Spearman rank correlation, across the universe on date `t`, between the signal and the forward return from the open on `t+1` to the close on `t+h`, for `h` in {1, 5, 21}.
- Reported as the mean, with a Newey-West t-statistic using `h - 1` lags because daily-sampled horizons overlap.
- Also reported by year and by sector, with signal turnover (one minus the rank autocorrelation of the signal day to day).
- Implementation (`trader.backtest.ic`, pure; statistics in `trader.research.stats`):
  - Dates are every `SIGNAL_IC_STEP_DAYS` (1) trading days. With step `k`, the Newey-West lags are `max(0, ceil(h / k) - 1)`.
  - The cross-section is the point-in-time universe without the market proxy. A date needs `SIGNAL_IC_MIN_NAMES` (20) stocks with a forward return.
  - Sector ICs are computed within each sector's cross-section and need `SIGNAL_IC_MIN_SECTOR_NAMES` (10) stocks.
  - Forward returns use adjusted prices and never run past the window end.
  - Turnover is one minus the mean Spearman correlation of the signal between consecutive sample dates.
  - Ties take average ranks.
  - The report goes to `reports/signals/<date>/`: `report.md` plus CSVs and `summary.json`. It has no charts yet.

Rough statistical power for a 200-stock universe, where the standard deviation of IC over time is about 0.10:

| Sample | Smallest mean IC detectable at t = 2 |
| --- | --- |
| 36 monthly observations | about 0.033 |
| 120 monthly observations | about 0.018 |
| 63 daily observations, 1-day horizon (3 months forward) | about 0.02 |

### 12.2 Event study (FR-EVAL-6)

- **Abnormal return:** `AR = r_i - beta_i * r_M`, with `beta_i` estimated over trading days -260 to -11 before the event.
- **Two windows:**
  - The *market reaction*: from the last close before publication.
  - The *tradable* window: from the open after the first decision run that sees the event.
  - The gap between them shows how much of the move the daily cadence misses.
- **Buckets and uncertainty:** buckets are sentiment sign by materiality. Confidence intervals use standard errors clustered by date.

### 12.3 Strategy metrics and uncertainty (FR-EVAL-7, FR-EVAL-9)

- **Benchmark regression:** regress daily strategy returns on the S&P/ASX 200 Accumulation Index to get beta, alpha with its t-statistic, tracking error and information ratio.
- **Comparing variants:** use the *active return series* (variant minus reference), not two separate Sharpe ratios. The variants are highly correlated, and the difference series is what tests whether one is better.
- **Sharpe standard error:** approximately `sqrt((1 + SR^2 / 2) / T)`, with SR annualised and T in years (Lo, 2002, for independent returns). Reported intervals use a stationary block bootstrap, which allows for autocorrelation and fat tails.
- **Minimum detectable annualised Sharpe** (95% two-sided, true Sharpe 0):

| Length | Minimum detectable Sharpe |
| --- | --- |
| 3 months | 3.9 |
| 1 year | 2.0 |
| 3 years | 1.1 |
| 10 years | 0.62 |
| 15 years | 0.51 |

Three months of forward trading cannot rank strategies by Sharpe. Forward results are therefore judged mainly on IC, event-study and operational metrics, with strategy returns reported for completeness.

### 12.4 Multiple testing (FR-EVAL-8)

- Every research backtest writes a row to `research_trials`: config hash, config, code commit, data window, metrics and timestamp.
- Reports show the deflated Sharpe ratio (Bailey and López de Prado, 2014), using per-period Sharpe `SR`, skew `g3`, kurtosis `g4` and `T` observations:

```
DSR = Phi( (SR - SR0) * sqrt(T - 1) / sqrt(1 - g3 * SR + (g4 - 1) / 4 * SR^2) )
SR0 = sqrt(Var[SR_trials]) * ((1 - gamma) * Phi_inv(1 - 1/N) + gamma * Phi_inv(1 - 1/(N * e)))
```

`N` is the number of trials, `gamma` is the Euler-Mascheroni constant (about 0.5772), and `Var[SR_trials]` is the variance of Sharpe ratios across trials. Runs of an identical configuration count as one trial, with the Sharpe ratio of the latest run.

**Traceability (issue #56).**

- `uv run trader-signal-report` refuses to run unless `git` reports a clean work tree at a known commit. `--exploratory` runs anyway: its trials are logged, and its report is labelled as not reproducible. Any later command that writes a report from logged trials follows the same rule.
- Each trial stores a data fingerprint (`trader.research.fingerprint`, migration 0010): a hash of prices, corporate actions, dividends, delistings, corrections, sectors and index membership up to the last day of its window. Row order and load bookkeeping do not matter. All sector rows count (ADR 0008). An action after the window rescales the stored adjusted prices, so it does change the fingerprint.
- Each trial config records every setting its strategy reads. A new setting value is therefore a new trial.
- `uv run trader-reproduce <trial_id>` rebuilds the trial from its config, runs it, and compares the metrics. Everything it writes is rolled back, so it is not a new trial. It exits 1 when a metric differs by more than `REPRODUCE_TOLERANCE`, and 2 when the trial cannot be reproduced: logged before this change, run from uncommitted code, or run on the holdout. It says when the commit or the fingerprint differs.

### 12.5 Fill analysis and calibration (FR-EVAL-10, FR-EVAL-11)

- **Fill analysis:** fill rate by signal bucket. Forward 5-day and 21-day returns of filled versus unfilled orders. A large gap in favour of unfilled orders means the limit-price policy is selecting the wrong trades (adverse selection).
- **Calibration:** reliability curve and Brier score of `confidence` against whether the proposal's 21-day return beat the benchmark. Run only while proposals carry a confidence value.

### 12.6 Holdout (FR-EVAL-12)

The final 12 months are excluded from research accessors by default. Opening the holdout needs an explicit flag, writes a row to `holdout_log`, and is expected to happen once per pre-registered configuration.

Implementation (`trader.research`): the holdout is fixed, starting at `RESEARCH_HOLDOUT_START` (default 2025-12-01) for `RESEARCH_HOLDOUT_MONTHS` (at least 12), so it never rolls forward into research data. Research code reads data through `ResearchData`, which raises `HoldoutError` for any `as_of` or `end` inside the holdout. `ResearchData.open_holdout(conn, config, reason)` is the explicit flag: it writes `holdout_log` and returns a session that may read the holdout. `record_trial` refuses a data window that reaches the holdout unless it carries that opening's `holdout_log_id`. Trials are grouped by `family`; `family_deflated_sharpe` counts the distinct configurations logged in the family (log the trial first), and `store_deflated_sharpe` saves the ratio and the count on the trial row (migration 0009). Bootstrap intervals use `BOOTSTRAP_SAMPLES`, `BOOTSTRAP_MEAN_BLOCK` and `CONFIDENCE_LEVEL`.

### 12.8 Backtester (FR-EVAL-1, 7, 8, 9, 10; issue #14)

`trader.backtest.run_backtest(conn, strategy, BacktestConfig(...))` replays trading days (dates with a `MARKET_PROXY_TICKER` bar). All reads go through `ResearchData` at the decision time (`BACKTEST_DECISION_TIME`, 17:30 Sydney), so the holdout and point-in-time rules apply. Each day:

1. Sale proceeds due today settle (`BACKTEST_SETTLEMENT_DAYS`, 2).
2. Cash dividends ex-dated today are credited on held shares, before tax; franking is ignored. Then splits ex-dated today rescale held shares (rounded down) and cancel open orders in that ticker. A dividend on the same ex-date as a split is therefore paid per pre-split share.
3. Yesterday's orders meet today's bar under the fill rule (section 5), sells first. Costs come from `trader.costs` with the `MarketContext` the order was decided with. Buys spend settled cash only and are cut to the whole shares it covers (`partially_filled`) or recorded as `insufficient_cash`.
4. A held stock whose delisting (dated on or before today) is known is closed at its last close x (1 + final return). With no recorded final return it closes at the last close and is flagged.
5. Positions are marked at the latest known close; a holding with no bar is valued at its stale close.
6. Except on the last day, the strategy decides. It receives a `StrategyContext` (portfolio snapshot, settled cash, `MarketContext` for universe members and holdings with `adv_20d` over `BACKTEST_ADV_DAYS` known bars, the universe in force, and the `ResearchData` handle) and returns a `Decision` of `OrderProposal`s with optional bucket labels. Buys outside the universe, sells with nothing held and tickers with no market data are rejected before the market. An optional risk hook (the M3 risk engine) can reject proposals; without one, the report says so. `orders_for_target_weights` converts target weights into proposals using section 11 steps 7 and 9 (`BACKTEST_LIMIT_OFFSET_PCT`, `BACKTEST_MIN_ORDER_AUD`).

Outputs (`BacktestResult`; `write_result` writes `summary.json` and CSVs): the equity curve with the benchmark, every order with its outcome and signed forward 5 and 21-day returns, trades, first-in-first-out round trips, metrics and caveats. Metrics: total return, CAGR, volatility, Sharpe, maximum drawdown, beta, annualised alpha with its t-statistic, tracking error, information ratio, one-way turnover, cost drag, hit rate, average win to average loss, and fill rates overall and by bucket. Sharpe, information ratio and alpha carry paired stationary block bootstrap intervals seeded by `BacktestConfig.seed`. The universe is rebuilt from stored prices only, so tickers never loaded are missing; reports state this survivorship caveat and that absolute returns and benchmark-relative alpha are upper bounds (ADR 0010, which accepts the bias).

Every run writes a `research_trials` row (family = strategy name unless `BacktestConfig.family` is set; config includes every `BACKTEST_*`, `COST_*`, `UNIVERSE_*` and bootstrap setting), then stores and reports the deflated Sharpe against that family. Results are identical for the same data, config and seed, apart from the trial id.

### 12.7 Ablation variants (FR-EVAL-3)

| Variant | Definition |
| --- | --- |
| Naive baseline | Raw `mom_12_1`, top 15, equal weight, monthly rebalance (the original M2 baseline) |
| Price-only alpha | Alpha model with gated price features, through the constructor |
| Plus events | Price-only alpha plus the event feature |
| Plus fundamentals | Price-only alpha plus the fundamental feature |
| Full alpha | All gated features |
| Full agent | Full alpha plus Portfolio Manager review and Risk Reviewer vetoes |
| References | ASX 200 Accumulation Index; index plus cash at the price-only alpha model's volatility; buy-and-hold of the initial universe |

**Baseline report (issue #15).** `uv run trader-baseline-report` runs the first two variants and the buy-and-hold reference over one window and writes `reports/baseline/<date>/`: a markdown report, SVG charts, `summary.json` and `daily.csv`.

- **Window:** from the first month in which the alpha model can be fitted to the day before the holdout. The weights are walk-forward (section 10.4). The choice of features is not, and the report says so.
- **Naive momentum** sends unfinished orders again on the days after a rebalance, strongest momentum first, as sale proceeds settle (`TargetRebalancer`). Without this, buys that settled cash could not fund on the first day were lost for a month.
- **Price-only alpha** calls the constructor on the first trading day of each month. On other days it calls it only to finish deferred orders or to leave a stock that dropped out of the universe.
- **Buy and hold** buys the first day's universe at equal weight, retries unfilled names for 5 days, and never trades again. `BACKTEST_MIN_ORDER_AUD` is 0 for this run, because each position is smaller than the usual minimum.
- **Index plus cash** (issue #74) holds a fixed share in the index proxy, at most 100%, chosen so that its volatility over the window equals the price-only alpha model's. The rest is cash, which earns nothing. It shows whether the model does better than simply holding less of the index. The share is known only in hindsight, so this is a yardstick computed from the proxy's daily returns, not a backtest, and it is not logged as a trial.
- **Comparison:** variants are compared on active returns, with block bootstrap intervals (section 12.3).
- **Trials:** the two variants share the family `baseline`; the reference has its own. Their deflated Sharpe also counts the signal gate's trials, because the gate chose the features.
- **Nightly check:** `uv run trader-baseline-nightly` runs the same report on an invented dataset stored in `backtest/nightly/`, with fixed settings, and fails when any metric moves by more than `BASELINE_DRIFT_TOLERANCE`. A change that is meant to move results is accepted with `--update`, and the new `expected.json` is reviewed in the pull request.

## 13. Learning loop [A2]

The Research Analyst learns from trades and outcomes and looks for new patterns. It is a researcher, not a trader: it can observe, propose and test, but only a human can change what the system trades. Rationale and alternatives: ADR 0006.

### 13.1 What learns automatically, and what needs a human

| Change | How | Human approval |
| --- | --- | --- |
| Feature weights in the alpha model | Quarterly deterministic refit (section 10.4) | No; the method is already approved |
| A new feature or pattern | Hypothesis, evaluator, gate, then a GitHub issue (FR-LRN-7) | Yes |
| A lesson in an agent prompt | Proposed `Lesson`, then a merged prompt file (FR-LRN-8) | Yes |
| Removing or down-weighting a decaying feature | Drift alert issue (FR-LRN-9) | Yes |
| Limits, risk checks, execution | Never touched by the learning loop | Yes, as always |

### 13.2 Weekly run

A separate LangGraph graph (`learning_graph`), run on Saturday mornings:

```
label_outcomes -> learning_report -> research_analyst -> evaluate_hypotheses
              -> research_analyst (review results) -> open_issues
```

1. `label_outcomes` (deterministic) writes `OutcomeLabel` rows for every ticker and every candidate whose 1, 5 and 21-day windows completed that week. Abnormal returns use the beta method in section 12.2. Labelling every candidate, including dropped, vetoed and unfilled ones, matters because the portfolio makes only a few hundred trades a year. Patterns found in executed trades alone would be mostly noise.
2. `learning_report` (deterministic) computes FR-LRN-3: attribution, Portfolio Manager and Risk Reviewer value added (mean outcome of kept versus dropped, with confidence intervals), rolling 6-month IC per feature against its long-run IC, and fill analysis.
3. `research_analyst` (LLM) reads the report and proposes at most 5 `Hypothesis` objects and any `Lesson`s. Its tools are read-only: summary tables, outcome labels and the trial history, with the holdout excluded. It cannot see raw announcement text except through the standard untrusted-data wrapper.
4. `evaluate_hypotheses` (deterministic) compiles each spec into a feature and runs the IC report and the signal gate. It logs a trial for each, and computes the deflated Sharpe ratio against the total number of trials the Research Analyst has ever made.
5. The Research Analyst reviews the results and writes the weekly summary. `open_issues` opens a GitHub issue, labelled `learning`, for each passing hypothesis, each lesson and each drift alert.

### 13.3 Hypothesis grammar

Hypotheses are data, not code. A spec is a small expression tree over approved building blocks, validated by Pydantic and compiled by `trader.learning`:

| Node | Examples |
| --- | --- |
| Base series | `ret(window)`, `vol(window)`, `volume_ratio(short, long)`, `gap(open, prev_close)`, `feature(name)` |
| Event filter | `event(category=..., materiality=..., sentiment_sign=..., within_days=...)` |
| Transform | `zscore`, `sector_neutral`, `rank`, `decay(half_life)`, `lag(days)` |
| Combination | `product(a, b)`, `difference(a, b)`, `condition(a, regime)` where regime is `market_vol_high` or `market_trend_down` |

Example: "capital raises in stocks with strong momentum underperform over the next 21 days" becomes:

```
product(event(category="capital_raise", within_days=5), zscore(feature("mom_12_1")))
```

with expected sign negative and a 21-day horizon. The grammar has a fixed depth limit (3) and node count limit (8) to bound the search.

### 13.4 Guarding against false discoveries

- **Trial counting:** every hypothesis is a trial. The deflated Sharpe ratio and the gate both get harder as the Research Analyst tests more ideas.
- **Contamination:** the model may already know which historical patterns worked, so results on data before the model knowledge cutoff are marked contaminated (FR-LRN-6). Promotion needs a pass on post-cutoff data. In practice this means candidates wait for enough forward data, typically months. That is by design.
- **Holdout:** the holdout is never visible to the learning loop.
- **Budget:** a monthly trial cap (default 20) and a separate LLM budget (default A$10 a month) in settings (FR-LRN-10).

### 13.5 Lessons

A `Lesson` is a short, evidence-backed instruction for the Portfolio Manager or Risk Reviewer, for example: "Dropped candidates with a pending capital raise outperformed kept ones; do not drop solely for a raise." After human approval, a lesson is added to the next prompt version (`prompts/<agent>/v<N+1>.md`). Because the prompt version is part of the LLM cache key, replays stay reproducible. The ablation reports results with and without lessons.

## 14. Open design questions

Resolved by the owner (A2, 2026-12-13):

- The Portfolio Manager can never increase a candidate's size (FR-DEC-1).
- Invalid or missing Portfolio Manager output keeps the constructor's candidates (FR-DEC-10).
- Drawdown: none in paper, shadow events only; tiered protection available in live (section 4.1).
- The price-deviation limit (3%) and limit-price offset (1%) stay as they are. FR-EVAL-10 evidence will be reviewed before any change.
- The constructor defaults in section 11 are accepted.
- Data sources: the free stack in ADR 0004 (accepted). Universe is a liquidity proxy; historical backtests carry survivorship bias; a paid source is reconsidered after M2.
- Live drawdown option: built and tested in M3 alongside paper. Switching to live stays a separate decision (M7, ADR 0003 unchanged).
- The learning loop never promotes on its own (ADR 0006, accepted).
- Halts are recorded, and re-entry after an absolute halt is recommended by rule, confirmed by a human and staged (ADR 0009, accepted 2026-12-13).

Still open:

- Sector classification source (GICS licensing vs a free approximation). Needed for sector neutralisation, residual momentum and the risk check.
- Whether the Risk Reviewer runs on a different model family from the Portfolio Manager for independence.
- Point-in-time fundamentals for the quality signal (FR-SIG-9): available from the chosen vendor or deferred.
- A market trend overlay (cut exposure when the index is below its 10-month average) is a candidate for the ablation only, not v1 behaviour.
- **[A2]** Default levels for drawdown protection (section 4.1) and learning-loop budgets (section 13.4).
