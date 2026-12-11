# Architecture and design

Status: **Draft, awaiting approval.** Implements `specs/00-product/requirements.md`.

## 1. Principles

1. **LLM proposes, deterministic code disposes.** Judgement lives in agents; anything that touches money or data integrity is deterministic and tested.
2. **Shared state first.** All runtime nodes communicate only through `RunState`. Change the schema before the node.
3. **Point-in-time everything.** Every read takes `as_of`.
4. **Replayable runs.** Every run is checkpointed; LLM outputs are cached by input hash.
5. **Boundaries enforced by tooling,** not convention (import-linter, CODEOWNERS, schema validation).

## 2. Layers and modules

| Layer | Module | Responsibility | LLM? |
| --- | --- | --- | --- |
| Data | `trader.data` | Ingestion jobs, storage, data-quality gate, point-in-time accessors | No |
| Signals | `trader.signals` | Quant signals | No |
| Signals | `trader.agents.analysts` | Announcements and Fundamentals analysts | Yes |
| Decision | `trader.agents.portfolio_manager` | Proposals | Yes |
| Decision | `trader.agents.risk_reviewer` | Veto-only critique | Yes |
| Control | `trader.risk` | Hard limits, halts, kill switch | No |
| Execution | `trader.execution` | `BrokerAdapter`, simulator, IBKR, order lifecycle | No |
| Portfolio | `trader.portfolio` | Positions, cash, P&L, reconciliation | No |
| Orchestration | `trader.graph` | LangGraph graph, checkpoints, budget enforcement | Hosts agents |
| Feedback | `trader.agents.post_trade` | Journal, anomaly issues | Yes |
| Cross-cutting | `trader.schemas`, `trader.observability`, `config` | Contracts, logs and traces, settings | No |

### Allowed dependencies

```
schemas      <- everything
config       <- everything
data         <- signals, agents, backtest, portfolio
signals      <- agents, graph, backtest
portfolio    <- risk, execution, agents, graph
risk         <- graph, execution          (risk imports only schemas, config, portfolio)
execution    <- graph                      (execution imports only schemas, config, portfolio, risk)
agents       <- graph
graph        <- entrypoints only
```

Forbidden (CI-enforced): `risk` or `execution` importing `agents`, `graph`, `anthropic`, `langchain`, `langgraph`.

## 3. Core contracts

Implemented in `src/trader/schemas/core.py`. Summary:

| Model | Key fields | Produced by | Consumed by |
| --- | --- | --- | --- |
| `QuantSignal` | `signal_id`, `ticker`, `as_of`, `name`, `value` | Quant service | Portfolio Manager, backtest |
| `EventSignal` | `signal_id`, `ticker`, `as_of`, `source_ids`, `sentiment`, `materiality`, `category`, `summary`, `model_id` | Announcements Analyst | Portfolio Manager, Risk Reviewer |
| `FundamentalSignal` | `signal_id`, `ticker`, `as_of`, `thesis`, `stance`, `model_id` | Fundamentals Analyst | Portfolio Manager |
| `OrderProposal` | `proposal_id`, `ticker`, `side`, `quantity`, `limit_price`, `confidence`, `rationale`, `signal_ids` | Portfolio Manager | Risk Reviewer, Risk Engine |
| `Review` | `proposal_id`, `vetoed`, `reason` | Risk Reviewer | Risk Engine |
| `RiskVerdict` | `verdict_id`, `proposal_id`, `approved`, `reason_code`, `detail` | Risk Engine | Execution, dashboard |
| `Order` | `client_order_id`, `verdict_id`, `ticker`, `side`, `quantity`, `limit_price`, `status` | Execution | Portfolio, dashboard |
| `Fill` | `client_order_id`, `quantity`, `price`, `fees`, `filled_at` | Broker adapter | Portfolio |
| `PortfolioSnapshot` | `as_of`, `cash`, `positions`, `equity`, `peak_equity`, `daily_pnl` | Portfolio | Risk, agents |
| `RunState` | all of the above plus `run_id`, `as_of`, `mode`, `traces`, `cost_aud` | Graph | All nodes |

Money fields use `Decimal`. Datetimes are timezone-aware.

## 4. Risk engine

- Input: `OrderProposal`, `PortfolioSnapshot`, market context (last close, 20-day ADV, sector map), `RiskLimits`.
- Output: `RiskVerdict`.
- Checks run in a fixed order; the first failure wins and its reason code is returned:
  `KILL_SWITCH`, `DRAWDOWN_HALT`, `DAILY_LOSS_HALT`, `RESTRICTED`, `NOT_IN_UNIVERSE`, `MAX_ORDERS`, `PRICE_DEVIATION`, `INSUFFICIENT_CASH`, `MAX_POSITION`, `MAX_SECTOR`, `MAX_POSITIONS`, `LIQUIDITY`.
- Sells that reduce exposure bypass `DAILY_LOSS_HALT` and sizing checks but not `KILL_SWITCH`.
- Pure function of its inputs; no I/O, no clock reads (time is passed in).

## 5. Execution

- `BrokerAdapter` protocol: `place(order) -> Order`, `cancel(client_order_id)`, `open_orders()`, `positions()`, `fills(since)`.
- Implementations: `SimulatorAdapter` (fills at next open within limit, configurable slippage) and `IbkrPaperAdapter` (via `ib_async` to IB Gateway).
- `client_order_id = f"{run_id}-{proposal_id}"`; re-placing the same id is a no-op.
- Execution refuses any order without an approved `RiskVerdict` whose `proposal_id` matches.

## 6. Orchestration

LangGraph `StateGraph[RunState]` with nodes:

```
ingest -> quality_gate -> [quant_signals, announcements_analyst, fundamentals_analyst]
       -> portfolio_manager -> risk_reviewer -> risk_engine -> (approval_queue | execution)
       -> post_trade
```

- Checkpointer: SQLite file per environment.
- Budget guard wraps every LLM node; exceeding `LLM_DAILY_BUDGET_AUD` aborts the run cleanly.
- Scheduler: APScheduler in the `runner` container (18:00 run, 10:30 reconcile, Australia/Sydney time).

## 7. LLM usage

- Client wrapper in `trader.agents.llm`: pinned model id per agent from settings, temperature 0, structured output validated with Pydantic, cache keyed by sha256 of (model, prompt version, inputs).
- Prompts versioned in `src/trader/agents/prompts/<agent>/v<N>.md`.
- Untrusted text is wrapped in `<untrusted_document source="..."> ... </untrusted_document>` and the system prompt states it is data only.

## 8. Storage

- DuckDB database `data/trader.duckdb` with Parquet for raw drops under `data/raw/` (git-ignored).
- Tables: `prices_raw`, `prices_adj`, `corporate_actions`, `index_membership`, `announcements`, `news`, `signals`, `proposals`, `reviews`, `verdicts`, `orders`, `fills`, `snapshots`, `runs`, `llm_calls`.

## 9. Deployment

Docker Compose on a VPS: `ib-gateway`, `runner` (scheduler and graph), `dashboard` (Streamlit, Tailscale-only access). Secrets via environment. GitHub Actions for CI; a scheduled workflow for the ops agent.

## 10. Open design questions

- End-of-day data vendor and announcements source (decide in M0, record as ADR).
- Sector classification source (GICS licensing vs a free approximation).
- Whether the Risk Reviewer runs on a different model family from the Portfolio Manager for independence.
