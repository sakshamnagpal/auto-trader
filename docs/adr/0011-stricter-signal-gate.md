# 0011. Signal gate requires positive alpha and a positive IC in both halves

- Status: Accepted (owner decision, 2026-12-24)
- Date: 2026-12-24
- Deciders: Sak Nagpal
- Amends: FR-SIG-8, design section 10.5

## Context

The signal gate (FR-SIG-8) asked for two things: a 21-day rank IC with a Newey-West t-statistic of at least 2, and a standalone top-12 backtest with a net return above zero.

The second test is weak. The strategy is long-only, so a rising market can supply a positive return with no skill. The first signal report (2026-12-16, window 2014-12-01 to 2025-11-30) showed this: `resid_mom_12_1` passed with a net return of 142%, while the benchmark returned 156%.

The gate also said nothing about stability. A signal that worked in only one part of the window could pass on its average.

## Options considered

1. **Keep the gate.** Simple, but it does not test for skill beyond the market.
2. **Require a higher total return than the benchmark.** Easy to explain, but it penalises low-beta signals such as `low_vol` in a rising market.
3. **Require positive alpha, and a positive mean IC in both halves.** Alpha adjusts for beta. The halves check catches a signal that has stopped working or only recently started.
4. **Require statistically significant alpha.** The strongest test. No current signal passes it, and a 12-name portfolio over 11 years has little power to detect a realistic edge.

## Decision

Option 3. A signal passes only when all of these hold on the research window, with the holdout excluded:

1. The 21-day rank IC has a Newey-West t-statistic of at least 2 (unchanged).
2. The standalone backtest has a positive net return after costs (unchanged).
3. **New:** the same backtest has a positive annualised alpha against the benchmark, after costs. This is the point estimate. Its t-statistic and confidence interval are reported next to it.
4. **New:** the mean 21-day rank IC is positive in each half of the window. The halves are the evaluated sample dates in date order, split at the midpoint. With an odd count, the extra date goes to the second half.

A missing value fails the test it belongs to.

## Effect on the current signals

| Signal | IC t | Net return | Alpha a year (t) | Mean IC, first half | Mean IC, second half | Old gate | New gate |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `low_vol` | 2.86 | 182% | 3.0% (1.27) | 0.0228 | 0.0529 | pass | pass |
| `resid_mom_12_1` | 2.65 | 142% | 2.6% (0.78) | 0.0194 | 0.0381 | pass | pass |
| `mom_12_1` | 1.31 | 236% | 5.8% (0.82) | 0.0193 | 0.0192 | fail | fail |
| `rev_5d` | 0.97 | 39% | -1.6% (-0.35) | 0.0294 | -0.0116 | fail | fail |

No result changes. These figures come from the 2026-12-16 report and will be recomputed when the gate is implemented.

## What this does not prove

- **The change was made after seeing the results.** It is not independent evidence for the two signals that pass.
- **Neither passing signal has significant alpha.** Both confidence intervals include zero.
- **Alpha is an upper bound,** because of survivorship bias (ADR 0010).
- **The t-statistic threshold stays at 2.** That is acceptable for a few factors chosen in advance from published research. It is lenient for ideas found by search, so reports state the number of trials and the deflated Sharpe ratio.

## Not decided here

The threshold for learning-loop hypotheses (FR-LRN-5) is still open. The proposal is the larger of 3 and a bar that rises with the number of trials. It needs its own decision before M6.

## Consequences

- `SignalGate` and the `signal_gates` table gain the alpha and half-window IC values. Older rows keep empty values and their original result.
- Signals must be evaluated again under the new gate before the baseline report (#15) uses them.
- The gate can now reject a signal with a strong IC whose top 12 names do not beat the market after costs. The owner can still override the gate in an ADR (FR-SIG-8).
