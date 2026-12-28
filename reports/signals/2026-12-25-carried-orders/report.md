# Signal research report

- Window: 2014-12-01 to 2025-11-30, sampled every 1 trading days (2783 dates)
- Evaluated: 2026-12-25T12:08:10.773005+00:00; trial `e2ea3dbf-0d24-490f-9532-a1a4882881a6`
- Code: `4f115f13dd77c1dc74c7f7b88e39e79e025b6a87`; data: `v1:229c182bf0236a2f22c96aaa3b379645e493816f81d060826d8c37720fca8d26`
- Reproduce: `uv run trader-reproduce e2ea3dbf-0d24-490f-9532-a1a4882881a6`
- Gate: Newey-West t >= 2.0 at 21 days, a positive mean IC in each half of the dates, and a positive net return and alpha for the top 12 names, equal weight, monthly (ADR 0011)

## Gate (FR-SIG-8)

| Signal | Horizon | Mean IC | Dates | Gate |
| --- | --- | --- | --- | --- |
| `mom_12_1` | 21 | 0.0203 | 2763 | fail |
| `resid_mom_12_1` | 21 | 0.0316 | 2763 | pass |
| `low_vol` | 21 | 0.0410 | 2763 | pass |
| `rev_5d` | 21 | 0.0028 | 2763 | fail |

### Conditions

Every condition must pass. The alpha condition uses the point estimate; its t-statistic and interval are for information.

| Signal | Condition | Value | Needed | Result |
| --- | --- | --- | --- | --- |
| `mom_12_1` | 21-day rank IC, Newey-West t | 1.75 | at least 2.0 | fail |
| `mom_12_1` | Net return after costs | 1.1597 | above 0 | pass |
| `mom_12_1` | Annualised alpha after costs | 0.0145 (t 0.17; 95% interval -0.1371 to 0.1818) | above 0 | pass |
| `mom_12_1` | Mean IC, first half | 0.0088 | above 0 | pass |
| `mom_12_1` | Mean IC, second half | 0.0318 | above 0 | pass |
| `resid_mom_12_1` | 21-day rank IC, Newey-West t | 3.80 | at least 2.0 | pass |
| `resid_mom_12_1` | Net return after costs | 2.4487 | above 0 | pass |
| `resid_mom_12_1` | Annualised alpha after costs | 0.0476 (t 1.09; 95% interval -0.0287 to 0.1266) | above 0 | pass |
| `resid_mom_12_1` | Mean IC, first half | 0.0154 | above 0 | pass |
| `resid_mom_12_1` | Mean IC, second half | 0.0477 | above 0 | pass |
| `low_vol` | 21-day rank IC, Newey-West t | 3.83 | at least 2.0 | pass |
| `low_vol` | Net return after costs | 2.3693 | above 0 | pass |
| `low_vol` | Annualised alpha after costs | 0.0392 (t 1.55; 95% interval -0.0138 to 0.0923) | above 0 | pass |
| `low_vol` | Mean IC, first half | 0.0287 | above 0 | pass |
| `low_vol` | Mean IC, second half | 0.0532 | above 0 | pass |
| `rev_5d` | 21-day rank IC, Newey-West t | 0.60 | at least 2.0 | fail |
| `rev_5d` | Net return after costs | 1.7349 | above 0 | pass |
| `rev_5d` | Annualised alpha after costs | 0.0336 (t 0.49; 95% interval -0.0936 to 0.1733) | above 0 | pass |
| `rev_5d` | Mean IC, first half | 0.0126 | above 0 | pass |
| `rev_5d` | Mean IC, second half | -0.0070 | above 0 | fail |

### Deflated Sharpe ratio

The probability that the true Sharpe ratio beats the best expected from this many unskilled trials. All signal gate backtests are counted together. Reported only; it is not a gate condition.

| Signal | Deflated Sharpe | Trials |
| --- | --- | --- |
| `mom_12_1` | 0.655 | 8 |
| `resid_mom_12_1` | 0.915 | 8 |
| `low_vol` | 0.963 | 8 |
| `rev_5d` | 0.766 | 8 |

## Rank IC by horizon (FR-EVAL-5)

| Signal | 1d mean IC (t) | 5d mean IC (t) | 21d mean IC (t) | Turnover |
| --- | --- | --- | --- | --- |
| `mom_12_1` | 0.0076 (2.76) | 0.0163 (2.93) | 0.0203 (1.75) | 0.006 |
| `resid_mom_12_1` | 0.0139 (6.88) | 0.0205 (4.99) | 0.0316 (3.80) | 0.007 |
| `low_vol` | 0.0439 (16.57) | 0.0378 (7.36) | 0.0410 (3.83) | 0.001 |
| `rev_5d` | 0.0031 (1.48) | 0.0068 (1.93) | 0.0028 (0.60) | 0.258 |

## Rank IC by year

### `mom_12_1`

| Year | 1d mean IC (t) | 5d mean IC (t) | 21d mean IC (t) |
| --- | --- | --- | --- | 
| 2014 | 0.0000 (0.00) | 0.0269 (0.61) | 0.1344 (2.01) |
| 2015 | 0.0338 (4.22) | 0.0597 (3.53) | 0.1092 (3.17) |
| 2016 | -0.0301 (-3.49) | -0.0424 (-2.31) | -0.0939 (-2.53) |
| 2017 | 0.0170 (2.55) | 0.0294 (2.32) | 0.0503 (1.94) |
| 2018 | -0.0283 (-3.45) | -0.0249 (-1.68) | -0.0298 (-1.17) |
| 2019 | 0.0150 (1.76) | 0.0231 (1.23) | 0.0173 (0.52) |
| 2020 | 0.0036 (0.29) | 0.0171 (0.67) | -0.0071 (-0.13) |
| 2021 | -0.0057 (-0.63) | 0.0074 (0.43) | 0.0039 (0.15) |
| 2022 | 0.0062 (0.58) | 0.0102 (0.48) | 0.0052 (0.13) |
| 2023 | 0.0199 (2.28) | 0.0226 (1.47) | 0.0530 (1.74) |
| 2024 | 0.0312 (3.74) | 0.0543 (3.67) | 0.0795 (3.47) |
| 2025 | 0.0231 (2.32) | 0.0227 (1.08) | 0.0268 (0.62) |

### `resid_mom_12_1`

| Year | 1d mean IC (t) | 5d mean IC (t) | 21d mean IC (t) |
| --- | --- | --- | --- | 
| 2014 | 0.0207 (1.13) | 0.0580 (2.31) | 0.1235 (10.89) |
| 2015 | 0.0330 (5.55) | 0.0563 (4.54) | 0.0952 (4.67) |
| 2016 | -0.0114 (-2.10) | -0.0212 (-1.98) | -0.0565 (-3.07) |
| 2017 | 0.0196 (3.32) | 0.0063 (0.54) | 0.0166 (0.67) |
| 2018 | 0.0077 (1.42) | 0.0137 (1.39) | 0.0166 (0.96) |
| 2019 | 0.0122 (1.69) | 0.0083 (0.51) | -0.0108 (-0.35) |
| 2020 | 0.0076 (1.23) | 0.0343 (2.71) | 0.0532 (2.12) |
| 2021 | 0.0068 (0.94) | 0.0260 (1.88) | 0.0501 (2.59) |
| 2022 | 0.0206 (2.45) | 0.0298 (1.83) | 0.0505 (1.45) |
| 2023 | 0.0159 (2.24) | 0.0239 (1.80) | 0.0596 (2.18) |
| 2024 | 0.0251 (3.50) | 0.0362 (2.61) | 0.0483 (2.61) |
| 2025 | 0.0157 (2.14) | 0.0067 (0.45) | 0.0135 (0.45) |

### `low_vol`

| Year | 1d mean IC (t) | 5d mean IC (t) | 21d mean IC (t) |
| --- | --- | --- | --- | 
| 2014 | 0.0628 (2.04) | 0.0325 (0.60) | -0.0482 (-1.75) |
| 2015 | 0.0426 (6.26) | 0.0328 (2.66) | 0.0197 (0.76) |
| 2016 | 0.0408 (6.75) | 0.0336 (3.13) | 0.0293 (1.43) |
| 2017 | 0.0553 (9.04) | 0.0359 (2.52) | 0.0287 (0.85) |
| 2018 | 0.0666 (8.73) | 0.0668 (4.66) | 0.0761 (2.39) |
| 2019 | 0.0496 (7.35) | 0.0325 (2.34) | 0.0283 (1.32) |
| 2020 | 0.0432 (3.81) | 0.0043 (0.17) | -0.0254 (-0.47) |
| 2021 | 0.0410 (4.06) | 0.0418 (2.43) | 0.0789 (3.12) |
| 2022 | 0.0466 (3.62) | 0.0639 (2.86) | 0.0794 (1.66) |
| 2023 | 0.0384 (4.29) | 0.0581 (3.95) | 0.0996 (3.84) |
| 2024 | 0.0303 (3.60) | 0.0279 (1.77) | 0.0353 (1.11) |
| 2025 | 0.0259 (2.87) | 0.0169 (0.86) | 0.0026 (0.06) |

### `rev_5d`

| Year | 1d mean IC (t) | 5d mean IC (t) | 21d mean IC (t) |
| --- | --- | --- | --- | 
| 2014 | 0.0152 (0.83) | 0.0508 (1.81) | 0.0406 (3.94) |
| 2015 | 0.0141 (2.39) | 0.0104 (1.06) | 0.0056 (0.45) |
| 2016 | 0.0125 (1.85) | 0.0209 (1.97) | 0.0243 (1.49) |
| 2017 | -0.0028 (-0.46) | -0.0041 (-0.45) | 0.0092 (0.81) |
| 2018 | -0.0006 (-0.10) | 0.0221 (2.32) | 0.0228 (1.91) |
| 2019 | -0.0023 (-0.37) | 0.0117 (1.21) | 0.0071 (0.59) |
| 2020 | 0.0273 (3.23) | 0.0213 (1.20) | -0.0121 (-0.74) |
| 2021 | 0.0051 (0.79) | 0.0099 (0.95) | 0.0127 (0.86) |
| 2022 | 0.0119 (1.45) | 0.0027 (0.21) | -0.0220 (-1.18) |
| 2023 | 0.0032 (0.51) | -0.0043 (-0.46) | -0.0125 (-0.86) |
| 2024 | -0.0115 (-1.76) | -0.0011 (-0.10) | 0.0118 (1.05) |
| 2025 | -0.0267 (-3.08) | -0.0212 (-1.39) | -0.0244 (-1.20) |


## Rank IC by sector

### `mom_12_1`

| Sector | 1d mean IC (t) | 5d mean IC (t) | 21d mean IC (t) |
| --- | --- | --- | --- | 
| Communication Services | 0.0265 (3.52) | 0.0187 (1.40) | -0.0031 (-0.12) |
| Consumer Discretionary | 0.0188 (4.04) | 0.0293 (3.30) | 0.0511 (2.68) |
| Consumer Staples | -0.0110 (-1.39) | 0.0064 (0.45) | 0.0029 (0.10) |
| Energy | 0.0029 (0.34) | -0.0032 (-0.22) | 0.0058 (0.20) |
| Financials | 0.0221 (4.78) | 0.0240 (2.73) | 0.0225 (1.26) |
| Health Care | -0.0104 (-1.81) | -0.0031 (-0.31) | 0.0048 (0.24) |
| Industrials | 0.0079 (1.60) | 0.0168 (1.79) | 0.0164 (0.81) |
| Information Technology | 0.0021 (0.28) | 0.0109 (0.82) | 0.0384 (1.44) |
| Materials | 0.0073 (1.53) | 0.0195 (2.05) | 0.0279 (1.40) |
| Real Estate | 0.0128 (2.62) | 0.0081 (0.94) | 0.0082 (0.43) |

### `resid_mom_12_1`

| Sector | 1d mean IC (t) | 5d mean IC (t) | 21d mean IC (t) |
| --- | --- | --- | --- | 
| Communication Services | 0.0199 (2.67) | 0.0284 (2.13) | 0.0118 (0.45) |
| Consumer Discretionary | 0.0249 (6.05) | 0.0308 (4.04) | 0.0526 (3.43) |
| Consumer Staples | 0.0085 (1.17) | 0.0073 (0.57) | -0.0022 (-0.09) |
| Energy | 0.0159 (1.87) | 0.0165 (1.03) | 0.0285 (0.90) |
| Financials | 0.0061 (1.42) | 0.0116 (1.47) | 0.0047 (0.31) |
| Health Care | 0.0019 (0.37) | 0.0039 (0.45) | -0.0013 (-0.08) |
| Industrials | 0.0083 (1.88) | 0.0117 (1.40) | 0.0091 (0.49) |
| Information Technology | 0.0027 (0.39) | 0.0092 (0.75) | 0.0290 (1.12) |
| Materials | 0.0169 (4.10) | 0.0350 (4.22) | 0.0675 (4.21) |
| Real Estate | 0.0141 (2.97) | 0.0042 (0.52) | 0.0094 (0.60) |

### `low_vol`

| Sector | 1d mean IC (t) | 5d mean IC (t) | 21d mean IC (t) |
| --- | --- | --- | --- | 
| Communication Services | 0.0084 (1.12) | 0.0195 (1.46) | 0.0112 (0.40) |
| Consumer Discretionary | 0.0376 (7.96) | 0.0475 (5.70) | 0.0756 (4.15) |
| Consumer Staples | 0.0480 (6.24) | 0.0502 (3.52) | 0.0335 (1.19) |
| Energy | 0.0559 (6.35) | 0.0478 (2.94) | 0.0408 (1.17) |
| Financials | 0.0279 (5.41) | 0.0168 (1.78) | 0.0044 (0.24) |
| Health Care | 0.0716 (11.45) | 0.0598 (5.29) | 0.0657 (2.84) |
| Industrials | 0.0168 (3.39) | 0.0219 (2.36) | 0.0010 (0.06) |
| Information Technology | 0.0788 (10.86) | 0.0881 (6.71) | 0.1307 (4.75) |
| Materials | 0.0686 (14.22) | 0.0511 (5.28) | 0.0523 (2.67) |
| Real Estate | 0.0109 (2.27) | 0.0115 (1.33) | 0.0078 (0.43) |

### `rev_5d`

| Sector | 1d mean IC (t) | 5d mean IC (t) | 21d mean IC (t) |
| --- | --- | --- | --- | 
| Communication Services | 0.0163 (2.22) | 0.0259 (2.35) | 0.0250 (1.80) |
| Consumer Discretionary | 0.0054 (1.24) | 0.0129 (1.88) | 0.0085 (0.97) |
| Consumer Staples | -0.0127 (-1.66) | -0.0148 (-1.24) | -0.0186 (-1.18) |
| Energy | -0.0099 (-1.22) | 0.0002 (0.01) | 0.0073 (0.48) |
| Financials | 0.0043 (0.96) | 0.0164 (2.34) | 0.0053 (0.61) |
| Health Care | 0.0084 (1.47) | 0.0109 (1.29) | 0.0107 (1.01) |
| Industrials | 0.0037 (0.79) | 0.0022 (0.30) | 0.0195 (1.93) |
| Information Technology | -0.0030 (-0.43) | -0.0064 (-0.60) | -0.0304 (-2.32) |
| Materials | -0.0027 (-0.60) | 0.0044 (0.60) | -0.0084 (-0.87) |
| Real Estate | 0.0402 (8.33) | 0.0359 (4.77) | 0.0231 (2.47) |

## Caveats

- Signals are the standardised z-scores the alpha model uses; sector-neutral where design 10.1 says so.
- Forward returns run from the next open to the close h trading days on, from adjusted prices. The universe is rebuilt from stored prices only, so tickers that were never loaded are missing (survivorship bias, ADR 0010). It distorts ICs in a direction that depends on the signal, and gate backtest returns are upper bounds.
- Gate backtests apply the default cost model and no risk engine.
- Sectors filled from a later snapshot (ADR 0008) for 448 tickers.
- 133 manual price corrections apply in this window (133 vendor errors, visible from the original dates; issue #46): BHP, EHL, GNC, GWA, IAG, ILU, JMS, ORA, PDN, QAN, SUN, TAH, VEA, WES, WOW, WPR.
