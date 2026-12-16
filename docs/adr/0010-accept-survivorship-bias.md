# 0010. Accept survivorship bias in historical research, with mitigations

- Status: Accepted (owner decision, 2026-12-16)
- Date: 2026-12-16
- Deciders: Sak Nagpal
- Amends: ADR 0004 (decision item 7, the paid-data upgrade trigger)

## Context

ADR 0004 chose free data and accepted survivorship bias for historical backtests. It also set an upgrade trigger: if the M2 baseline looked worth trusting, buy a source with delisted stocks (Norgate, or paid EODHD) before M6.

A dry run on real data (2026-12-16; 34 large caps plus STW, 2010 to 2025, in a scratch database) confirmed the size of the problem:

- **Yahoo has no history for delisted stocks.** Newcrest (NCM, taken over in 2023) returned nothing.
- **The ASX delisted feed covers only the last six months.** None of its 59 delistings fall inside the research window.
- **Results are visibly inflated.** On a hand-picked list of today's large caps, every gate backtest beat STW by 4% to 11% a year, including `low_vol`, whose 21-day IC was significantly negative.

The owner decided to accept the bias rather than buy data.

## What the bias does

It affects how the strategy is measured, not how it behaves. The signals, alpha model and constructor compute the same values either way.

1. **Returns and benchmark-relative alpha are overstated.** Companies that failed are missing, and so are their losses.
2. **Signal ICs are distorted, in a direction that depends on the signal.**
   - **Low volatility:** failing companies are typically volatile with falling prices. Without them, volatile stocks look better than they were, so `low_vol` looks worse.
   - **Momentum:** the worst-ranked stocks lose their worst outcomes, which tends to understate momentum's IC.
   - **Takeovers:** targets often jump before they delist, which pushes the other way.
3. **Gate decisions (FR-SIG-8) can be wrong in either direction.**
4. **Forward paper results are unaffected,** because they trade whatever is listed at the time. They are short, though: three months detects only a Sharpe ratio of about 3.9 (design 12.3).

## Decision

Accept survivorship bias in all historical research. Item 7 of ADR 0004 (the paid-data upgrade trigger) is withdrawn; no purchase is planned. Reopening this needs a new ADR.

Mitigations:

1. **A wide candidate list.** The backfill covers every ticker that was ever an ASX 200 member and still has Yahoo history, not just today's large caps. The universe filter (FR-DATA-6) already rebuilds membership point in time from that list, so the remaining bias comes only from companies with no surviving history.
2. **Comparisons between variants come first.** Results are read mainly as active returns between variants, such as price-only alpha against the naive baseline (design 12.3 and 12.7). Both variants carry roughly the same bias, so it largely cancels in the difference.
3. **Delistings are collected forward from now.** The ASX delisted feed runs daily (FR-DATA-8), so the bias shrinks for data from now on.
4. **Disclosure.** Every backtest and signal report states the bias and that absolute returns and alpha against the benchmark are upper bounds. Gate results are read alongside the IC by year and by sector, not as a single verdict.

## Consequences

- FR-DATA-8 and FR-EVAL-1 are unchanged. They already apply delisting returns only from the adoption date forward and require the survivorship statement.
- The candidate list is an owner input to the full backfill. It should be wide, as in mitigation 1.
- Report caveats (`trader.backtest.engine`, `trader.backtest.signal_report`) cite this ADR and state the upper bound.
- ADR 0008 (sector backfill) assumed a paid source might replace the filled sector history. With no purchase planned, that fill stays in place.
- Data-quality problems found in the same dry run, such as silent demerger back-adjustment and corrupted capital returns, are separate from survivorship. They are tracked in issue #46.
