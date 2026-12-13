# 0009. Record every drawdown event and re-enter in stages after a halt

- Status: Accepted (owner decision, 2026-12-13)
- Date: 2026-12-13
- Deciders: Sak Nagpal
- Amends: design section 4.1 (ADR context: A2 drawdown protection)

## Context

Design section 4.1 (amendment A2) gives live trading three drawdown tiers: de-risk at 10%, an absolute halt at 20% and a relative halt at 10% against the benchmark. The halts block buys until a human resets them. Paper mode only records shadow events.

The owner reviewed this and asked for two changes:

1. **Every halt must be recorded.** Today only paper-mode shadow events have a recording requirement. Live triggers, resets and the values behind them do not.
2. **After a market-driven fall, the system should get back in when the market turns**, instead of staying out until someone happens to reset it.

Constraints on (2):

- **A bottom cannot be identified in real time.** A rule that fires "at the bottom" either buys too early (falling knives; 2008 had several false bottoms) or confirms the turn after the market is already 10 to 20% off its low. Only the second kind can be specified and tested.
- **A halt is not always caused by the market.** A 20% drawdown can come from a bug, bad data or strategy failure. Re-entering automatically would re-expose the portfolio to whatever caused it. That is why FR-RISK-4 requires a human reset.
- **There is one path to the broker.** CLAUDE.md rule 4 and ADR 0001 rule out a separate "strong buy" path from the risk side. Re-entry buys must come from the normal alpha model, constructor and risk engine.
- **Momentum is fragile at rebounds.** The sharpest rebounds after bear markets are led by the previous losers (Daniel and Moskowitz, 2016, "Momentum crashes"). Returning to full momentum exposure on the first day of a rebound is the riskiest timing for this strategy.
- **There is little history to test on.** The 2011 to 2025 research window holds few crashes (notably February to March 2020). A backtest can show how the rule behaves, but cannot prove it works statistically.

## Options considered

1. **Automatic "bottom" buy signal.** It does what was asked literally, but it would be an untestable trigger, a second path to the broker and a way back in after a malfunction. Rejected.
2. **Fully automatic re-entry when trend and volatility conditions hold, with no human reset.** Testable and guarded, but it removes the human check on whether the halt was a malfunction. Deferred: reconsider only after paper-mode shadow results show the rule behaves well.
3. **Record only; re-entry left to the operator's judgement.** Simple, but leaves the system out of the market for an unpredictable time with no evidence to decide on.
4. **Recorded, rule-based readiness, human confirmation, staged re-entry.** Chosen.

## Decision

**Recording (FR-RISK-9).** Every drawdown event is written to a `risk_events` table, in paper (as shadow events) and in live. It is also shown on the dashboard and sent as an alert. Events covered: de-risk on and off, absolute and relative halt, re-entry readiness gained and lost, human reset, and re-entry stage change. Each event records the time, the mode, the absolute and relative drawdown, the thresholds in force and, for a reset, the person, their reason and whether the re-entry conditions were met.

**Readiness (FR-RISK-10).** While an absolute halt is active, deterministic code checks the re-entry conditions every trading day and records the result. The halt is **ready for re-entry** when all of these hold on `confirm_days` consecutive trading days:

| Condition | Proposed default | Why |
| --- | --- | --- |
| The market proxy (STW, ADR 0004) closes above its moving average | 200 trading days | A confirmed trend turn, not a guessed bottom |
| Annualised 20-day realised volatility of the market proxy is below a ceiling | 25% | Avoids re-entering mid-crisis, when rebounds are violent and fragile |
| The relative halt is not active | n/a | The fall was the market's, not the strategy's. If the strategy also lagged the benchmark by 10%, the cause needs a human investigation first |
| The halt has lasted a minimum time | 10 trading days | No same-week flip-flopping |
| All of the above hold on consecutive days | 5 trading days | Filters one-day spikes above the average |

When the halt becomes ready, the system alerts the operator with a re-entry recommendation and the evidence. It never resets a halt itself.

**Reset.** Only a human resets a halt (FR-RISK-4 unchanged), from the dashboard.
- A reset while the conditions hold is recorded as a normal reset.
- A reset while they do not hold, or while the relative halt is active, is allowed, because the human keeps authority. It needs a written reason and is recorded as an **override**.

**Staged re-entry (FR-RISK-11).** After a reset, the constructor scales its volatility target to 0.5 at the next scheduled rebalance, then 0.75, then 1.0 at the following ones.
- It steps up only at a scheduled rebalance where the readiness conditions still hold; otherwise it stays at the current stage.
- Drawdown is measured from the reset (as section 4.1 already defines), so a renewed 20% fall halts again.
- Buys come only from the normal alpha model, constructor and risk engine. There is no separate buy signal.

**Paper mode.** The whole procedure runs in shadow:
- readiness is evaluated and recorded each day;
- the would-be stage path is recorded as if the operator had reset on the first ready day.

This produces the evidence to judge the rule before live trading, and before option 2 is reconsidered.

**Relation to the trend overlay.** Design section 14 lists a general market trend overlay (cut exposure below the index's 10-month average) as an ablation candidate only. This decision does not add that overlay. The moving-average condition here applies only while a halt is active, to decide when to recommend re-entry.

**Limits.** The re-entry parameters live under `drawdown.live.reentry` in `config/limits.yaml`. As with the A2 drawdown keys, the values are **not applied** by this ADR. The M3 risk engine issue must name them (CLAUDE.md rule 3).

## Consequences

- New requirements FR-RISK-9, 10 and 11 (amendment A3). FR-RISK-4 and FR-RISK-7 are unchanged.
- New contract fields on `DrawdownState`: `reentry_ready`, `reentry_stage` and `halt_kind`. A new contract `RiskEvent`, and a new table `risk_events`.
- The re-entry check needs the market proxy's prices, which are already required for residual momentum (design 10.1).
- The constructor reads `reentry_stage` alongside the de-risk scale. If both apply, the smaller scale wins.
- The dashboard needs a halt panel: current state, readiness checks, event history, and a reset button with a reason field.
- Paper-mode shadow results become the evidence for any later move to automatic re-entry. That would be a new ADR.
