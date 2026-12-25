# Baseline report

- Window: 2017-12-01 to 2025-11-28 (2022 trading days)
- Holdout: from 2025-12-01, not read
- Evaluated: 2026-12-25T09:41:13.038101+00:00
- Code: `5b3695ed2e90ef63c89ac72eb750dd957bb34acd`; data: `v1:229c182bf0236a2f22c96aaa3b379645e493816f81d060826d8c37720fca8d26`

Price-only alpha averaged 0.2% a year more than naive momentum, but the interval (-17.5% to 17.1%) includes zero: this window does not show a real difference.

That is the average daily difference, scaled to a year. Compounded, the returns were 10.6% and 5.7% a year. The two measures differ because large swings reduce a compounded return.

![Growth](growth.svg)

## Results after costs

| | Price-only alpha | Naive momentum | Buy and hold | Index proxy |
| --- | --- | --- | --- | --- |
| Total return | 124.4% | 56.3% | 90.0% | 95.6% |
| Return a year | 10.6% | 5.7% | 8.3% | 8.7% |
| Volatility | 12.5% | 31.9% | 14.5% | 15.0% |
| Sharpe ratio | 0.87 | 0.33 | 0.63 | 0.63 |
| Sharpe 95% interval | 0.23 to 1.55 | -0.32 to 1.04 | -0.11 to 1.45 |  |
| Largest fall | 22.7% | 56.9% | 37.7% | 34.3% |
| Beta to index | 0.66 | 1.22 | 0.88 |  |
| Alpha to index, a year | 4.6% | -0.9% | 0.7% |  |
| Alpha 95% interval | -0.2% to 9.3% | -16.6% to 15.1% | -2.8% to 4.5% |  |
| Turnover a year, one way | 1.80 | 3.58 | 0.05 |  |
| Costs a year | 0.72% | 2.02% | 0.13% |  |
| Orders sent | 552 | 1359 | 214 |  |
| Orders filled | 95.3% | 87.9% | 92.5% |  |
| First order | 2017-12-01 | 2017-12-01 | 2017-12-01 |  |

The Sharpe ratios use returns before subtracting a cash rate.

![Drawdown](drawdown.svg)

## Active returns

Each row is the daily return of the first series minus the second. This tests whether one is better more directly than comparing two Sharpe ratios. Intervals are 95% stationary block bootstrap (2000 samples, mean block 21 days).

| Comparison | Active return a year | Interval | Tracking error | Information ratio | Interval |
| --- | --- | --- | --- | --- | --- |
| Price-only alpha minus naive momentum | 0.2% | -17.5% to 17.1% | 26.9% | 0.01 | -0.67 to 0.62 |
| Price-only alpha minus index proxy | 1.4% | -4.2% to 7.5% | 9.1% | 0.15 | -0.48 to 0.77 |
| Naive momentum minus index proxy | 1.2% | -14.5% to 17.4% | 26.3% | 0.04 | -0.55 to 0.68 |
| Price-only alpha minus buy and hold | 1.8% | -4.4% to 8.5% | 9.2% | 0.20 | -0.52 to 0.91 |
| Naive momentum minus buy and hold | 1.6% | -13.3% to 16.2% | 23.8% | 0.07 | -0.55 to 0.69 |

With 8.0 years of data, an information ratio below about 0.69 cannot be told apart from zero.

Adjusted for market exposure, the price-only alpha model has a beta of 0.22 to naive momentum and an alpha of 8.5% a year (2.2% to 14.9%).

![Active](active.svg)

## Deflated Sharpe ratio

The probability that the true Sharpe ratio beats the best expected from this many unskilled trials. The signal gate's backtests are counted too, because the gate chose the alpha model's features.

| Strategy | Deflated Sharpe | Trials |
| --- | --- | --- |
| Price-only alpha | 0.947 | 6 |
| Naive momentum | 0.548 | 6 |

## Return by calendar year

| Year | Price-only alpha | Naive momentum | Buy and hold | Index proxy |
| --- | --- | --- | --- | --- |
| 2017 | 0.9% | 8.4% | 0.7% | 1.4% |
| 2018 | 6.2% | -37.6% | -5.1% | -2.9% |
| 2019 | 8.5% | 30.1% | 28.6% | 23.2% |
| 2020 | 9.1% | 21.6% | 6.2% | 1.9% |
| 2021 | 16.1% | 23.2% | 15.2% | 16.7% |
| 2022 | 9.1% | -6.2% | -9.6% | -1.3% |
| 2023 | 15.8% | -5.8% | 8.5% | 12.2% |
| 2024 | 11.8% | 33.4% | 10.8% | 12.6% |
| 2025 | 7.8% | 0.7% | 16.1% | 8.9% |

The first and last years may be part years.

## Caveats

- The alpha features (resid_mom_12_1, low_vol) were chosen by the signal gate on a window that overlaps this one. The weights are walk-forward, the choice of features is not, so the alpha model's results are flattered.
- Buy and hold buys every stock in the first day's universe at equal weight, retries unfilled names for 5 days, then never trades. It ignores the minimum order size.
- The index proxy is an exchange-traded fund's adjusted price. It pays its own fee and no trading costs here.
- Survivorship bias: the universe is rebuilt each quarter from stored prices, so it only contains tickers whose history was loaded. Companies that delisted before the backfill and were never loaded are missing, so absolute returns and alpha against the benchmark are upper bounds; compare variants on active returns instead (ADR 0010). No delistings were known in this window.
- Benchmark: STW adjusted close, a proxy for the S&P/ASX 200 Accumulation Index (ADR 0004).
- Fills: day limit orders fill on the next session only when the price trades through the limit by one price step (design section 5).
- Dividends are credited in cash on the ex-date, before tax; franking is ignored. Round-trip P&L excludes dividends.
- Settlement: sale proceeds settle after the configured days; buys use settled cash only. Window 2017-12-01 to 2025-11-28.
- No risk engine was applied to proposals.
- Sectors filled from a later snapshot (ADR 0008) for 374 tickers.
- 96 manual price corrections apply in this window (96 vendor errors, visible from the original dates; issue #46): BHP, EHL, GNC, IAG, ILU, JMS, ORA, PDN, SUN, TAH, VEA, WES, WOW, WPR.

## Trials

- Price-only alpha: `dd1d8b7a-72fd-4214-a482-5c0dce372fae`: `uv run trader-reproduce dd1d8b7a-72fd-4214-a482-5c0dce372fae`
- Naive momentum: `ec6f6feb-aaa5-49c5-9a2e-851dc7e2a656`: `uv run trader-reproduce ec6f6feb-aaa5-49c5-9a2e-851dc7e2a656`
- Buy and hold: `9ee1cd65-deca-4c35-be7f-0aea1fad6778`: `uv run trader-reproduce 9ee1cd65-deca-4c35-be7f-0aea1fad6778`
