# Backtest

The event-driven backtester lives in `src/trader/backtest/` (issue #14; design section 12.8). It uses the cost model `trader.costs` and the fill rule `trader.fills`. Reports built from its output go to `reports/` (issues #15 and #21).
