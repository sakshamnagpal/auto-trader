# 0003. Paper trading only, ASX 200, daily cadence for v1

- Status: Proposed (confirm in M0-1)
- Date: 2026-12-11
- Deciders: Sak Nagpal

## Context

The project's value is in architecture and evaluation, not returns. Intraday trading multiplies cost and operational risk.

## Decision

v1 trades the ASX 200, long-only, limit orders, one decision run per day after the close, on a simulator and then an IBKR paper account. Live capital is out of scope until after M6 and needs a separate ADR.

## Consequences

- LLM cost stays low and runs are easy to inspect.
- Data must cover ASX index membership history and corporate actions.
- IB Gateway is required as a long-running service.
