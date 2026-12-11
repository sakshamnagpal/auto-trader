---
description: Run a backtest and summarise results against the baseline
argument-hint: <strategy name> [start] [end]
---

Run a backtest for: $ARGUMENTS

1. Use the backtest entry point in `backtest/` (see its README). If it does not exist yet, stop and say which issue builds it.
2. Run with costs on, point-in-time universe, and the configured holdout excluded unless I explicitly ask for it.
3. Report a table: CAGR, Sharpe, max drawdown, turnover, hit rate, cost drag, versus the baseline and the benchmark.
4. Flag anything suspicious: Sharpe above 2, turnover spikes, or LLM signals evaluated before the model knowledge cutoff.
