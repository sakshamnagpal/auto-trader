# 0005. Deterministic alpha model and portfolio construction; the Portfolio Manager reviews

- Status: Accepted (owner decision, 2026-12-13)
- Date: 2026-12-12
- Deciders: Sak Nagpal

Number 0004 is reserved for the data-sources ADR (issue M0-3).

## Context

The first draft of the specs had the Portfolio Manager LLM combine quant and LLM signals, choose tickers and set quantities in free text. A review of the quant methods found these problems:

1. **No combination model.** LLMs weigh numbers inconsistently. The result cannot be reproduced as a formula, and no single signal's contribution can be measured, which undermines the ablation that the project exists to produce.
2. **Uncalibrated confidence.** An LLM-supplied confidence was available for sizing without any evidence that it is calibrated.
3. **Equal weights ignore risk.** The baseline weighted holdings equally, so a 20% volatility stock and a 50% volatility stock carried the same size.
4. **Raw momentum is a sector bet.** Financials and materials are about half of the ASX 200, so raw momentum is largely a bet on one of them, and it collides with the sector limit.
5. **Underpowered evaluation.** The plan could not tell variants apart: 3 months of forward Sharpe, 5 years of history, and no correction for multiple testing.

ADR 0001 (the LLM proposes, deterministic code disposes) still holds. This ADR moves the numeric parts of "proposing" into deterministic code as well.

## Options considered

1. **Keep the LLM as the allocator** and add prompt rules for sizing. Least code, but none of problems 1 to 3 are fixed, and replays depend on the LLM cache.
2. **Fully deterministic decision layer** with no Portfolio Manager. Clean and measurable, but it removes LLM judgement from decisions except through features, which narrows the project's question.
3. **Deterministic alpha model and constructor; the Portfolio Manager reviews candidate buys** and may keep, reduce or drop them, with a cited rationale. It cannot add tickers or increase size.
4. **Machine-learning alpha model** (for example gradient-boosted trees over many features). Documented gains on large US datasets, but it overfits easily on about 200 stocks and 5 to 15 years of data. Deferred until the linear model's evidence is in.

## Decision

Option 3.

- LLM outputs become numeric features through a fixed, versioned mapping.
- An IC-weighted linear alpha model, shrunk toward equal weights, combines all features that pass a signal gate.
- An inverse-volatility, volatility-targeted constructor sizes positions below the risk limits.
- The Portfolio Manager's discretion is one-directional: it can only remove risk from the candidates.
- The evaluation plan moves to IC, event studies, benchmark-relative alpha with confidence intervals, a trial registry and the deflated Sharpe ratio.

Details: requirements amendment A1, and design sections 10 to 12.

## Consequences

- Each layer can be ablated on its own: price-only alpha, plus each LLM feature, plus Portfolio Manager review.
- Replays reproduce sizes exactly from code. The LLM cache only affects features and keep, reduce or drop decisions.
- The risk engine becomes a backstop rather than the sizing mechanism, so its rejection rate should fall.
- New work in M2: schema changes, a volatility and covariance module, the alpha model, the constructor, research reports and the trial registry. The data layer must supply longer history, delistings and point-in-time sectors.
- The Portfolio Manager prompt and evals (M5) change scope: they judge candidates rather than generate them.
- Risk limits are unchanged. The drawdown and price-deviation questions raised in the review are open questions for a human decision.
