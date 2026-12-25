# Backtest

The event-driven backtester lives in `src/trader/backtest/` (issue #14; design section 12.8). It uses the cost model `trader.costs` and the fill rule `trader.fills`. Reports built from its output go to `reports/` (issues #15 and #21).

- `uv run trader-baseline-report`: the baseline report on the stored market data.
- `uv run trader-reproduce <trial_id>`: runs a logged trial again and compares its metrics.
- `uv run trader-baseline-nightly`: checks the baselines on the invented dataset in `nightly/` and fails when a metric moved. After a change that is meant to move results, run it with `--update` and commit `nightly/expected.json`.
