# 0008. Fill sectors before the first snapshot in backtests, as a disclosed exception to no look-ahead

- Status: Accepted (owner decision, 2026-12-13, recorded on issue #12)
- Date: 2026-12-13
- Deciders: Sak Nagpal

## Context

Sector membership drives three parts of the strategy: residual momentum (sector return), sector-neutral standardisation (low volatility, reversal) and the sector cap in the constructor and risk engine.

Under ADR 0004, sectors come from the ASX listed-companies file, which is current only. Point-in-time sector history therefore starts at the first snapshot (13 December 2026). The baseline backtest covers 2011 to 2026, so it would have no sectors at all.

CLAUDE.md rule 7 says never use data timestamped after `as_of`. Filling the past from a later snapshot breaks that rule, so this needs an explicit, narrow exception.

## Options considered

1. **Fill dates before the first snapshot with each ticker's earliest known classification.** The backtest runs the same strategy as live trading. GICS sector changes are rare (the main ones: Communication Services created in 2018; some retailers and payment companies moved in 2023), so the bias is small and can be stated.
2. **No sectors before the snapshot.** The backtest drops residual momentum's sector factor, sector neutralisation and the sector cap. It then tests a different strategy from the one that trades, which defeats its purpose.
3. **Buy historical classifications.** Accurate, but not free. It joins the paid-data upgrade trigger in ADR 0004.

## Decision

Option 1, with these limits:

- **Opt-in only.** `get_sectors` keeps its strict behaviour by default. Filling happens only with an explicit `backfill=True`, used by backtests and offline research.
- **Only before sector history begins.** Filling applies only when `as_of` is earlier than the first sector snapshot ever recorded (the earliest `recorded_at` in `sectors`). From then on, the flag has no effect, so a paper or live run can never read a classification from its future, even for a ticker first classified later.
- **Marked.** A filled result carries `backfilled=True`, so callers can count it.
- **Disclosed.** Every backtest report states the share of ticker-days that used filled sectors, next to the survivorship-bias statement (FR-DATA-8).

## Consequences

- CLAUDE.md rule 7 names this ADR as its single exception.
- The baseline backtest can run the full strategy from 2011.
- If option 3 is adopted later, the filled history is replaced and this ADR is superseded.
