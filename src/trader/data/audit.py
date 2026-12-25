"""History-wide price data audit (issue #46).

    uv run trader-data-audit [--tickers ...] [--db ...] [--out ...]

The FR-DATA-5 quality gate checks the last few weeks before a run. This audit
scans the whole stored history for the vendor errors found in the 2026-12-16 dry
run, and writes one row per finding. It only reads.

Checks:
- `off_grid`: raw closes off the ASX price grid (`trader.fills.price_step`), which
  means the vendor rescaled old prices without reporting an action (for example a
  demerger). Reported as runs of consecutive bars.
- `fractional_split`: a split ratio strictly between 0.8 and 1.0, which is usually a
  capital return reported as a consolidation.
- `zero_volume_action_bar`: a zero-volume bar on, or one bar either side of, a split.
- `adjusted_move`: an adjusted close-to-close move beyond AUDIT_MAX_ADJ_MOVE.
- `action_mismatch`: a split whose ratio does not explain the raw move from the bar
  before its ex-date to the first traded bar from it (`explains_move`, the rule the
  quality gate also uses).
- `sub_cent`: a raw close below A$0.01.
- `stale_run`: identical closes with zero volume for more than
  QUALITY_STALE_REPEAT_DAYS bars.
- `unscaled_dividends`: dividends still in round, as-paid amounts inside an `off_grid`
  run, so prices were rescaled for a demerger and dividends were not (issue #67). It
  cannot see amounts that were never round (paid in a foreign currency) or that were
  also rescaled for a rights issue.

Fix findings by recording a correction (`trader-price-correction`), not by editing
the vendor cache.
"""

from __future__ import annotations

import argparse
import csv
import sys
from bisect import bisect_left
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import StrEnum
from itertools import pairwise
from pathlib import Path

import duckdb

from config.settings import Settings, get_settings
from trader.data.store import connect, migrate
from trader.fills import price_step
from trader.observability.logging import configure_logging

REPORT_ROOT = Path("reports/data_audit")
SUB_CENT = Decimal("0.01")
FRACTIONAL_LOW = Decimal("0.8")
OFF_GRID_MAX_GAP = 5
# Declared dividends are usually multiples of 0.05 cents. A run is flagged when it has at
# least MIN_DIVIDENDS and AS_PAID_SHARE or more of the amounts are still round. A rescaled
# amount looks round about 4% of the time, so 60% is far above chance.
DIVIDEND_STEP = Decimal("0.0005")
MIN_DIVIDENDS = 3
AS_PAID_SHARE = 0.6


class Severity(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


@dataclass(frozen=True)
class Finding:
    ticker: str
    start: date
    end: date
    check: str
    severity: Severity
    detail: str


def explains_move(prev_close: Decimal, close: Decimal, ratio: Decimal, tolerance: float) -> bool:
    """Whether a split of `ratio` (new shares per old) accounts for the move from
    `prev_close` to `close`: the move times the ratio is within `tolerance` of 1."""
    return abs(float(close / prev_close * ratio) - 1) <= tolerance


def on_grid(price: Decimal) -> bool:
    """Whether `price` sits on the ASX grid, allowing float noise of 1% of a step
    (vendors store 31.959999 for 31.96)."""
    step = price_step(price)
    remainder = price % step
    return min(remainder, step - remainder) <= step / 100


def is_round_amount(amount: Decimal) -> bool:
    """Whether a dividend is a multiple of DIVIDEND_STEP, allowing 2% of a step for the
    six-decimal rounding of stored amounts."""
    remainder = amount % DIVIDEND_STEP
    return min(remainder, DIVIDEND_STEP - remainder) <= DIVIDEND_STEP / 50


@dataclass(frozen=True)
class _Bar:
    day: date
    close: Decimal
    volume: int


def _bars(
    conn: duckdb.DuckDBPyConnection, table: str, tickers: Sequence[str] | None
) -> dict[str, list[_Bar]]:
    rows = conn.execute(
        f"SELECT ticker, date, close, volume FROM {table} "
        "WHERE ? IS NULL OR list_contains(?, ticker) ORDER BY ticker, date",
        [None if tickers is None else list(tickers)] * 2,
    ).fetchall()
    out: dict[str, list[_Bar]] = {}
    for t, d, c, v in rows:
        out.setdefault(t, []).append(_Bar(d, c, v))
    return out


def _runs(days: list[date], flags: list[bool], max_gap: int = 0) -> list[tuple[date, date, int]]:
    """Runs of flagged bars as (first, last, flagged count). Runs separated by at most
    `max_gap` unflagged bars are merged."""
    spans: list[list[int]] = []
    for i, flag in enumerate(flags):
        if not flag:
            continue
        if spans and i - spans[-1][1] - 1 <= max_gap:
            spans[-1][1] = i
            spans[-1][2] += 1
        else:
            spans.append([i, i, 1])
    return [(days[a], days[b], n) for a, b, n in spans]


def run_audit(
    conn: duckdb.DuckDBPyConnection,
    tickers: Sequence[str] | None = None,
    settings: Settings | None = None,
) -> list[Finding]:
    """Every finding over the full stored history, sorted by ticker, date, check."""
    s = settings or get_settings()
    raw = _bars(conn, "prices_raw", tickers)
    adj = _bars(conn, "prices_adj", tickers)
    splits: dict[str, list[tuple[date, Decimal]]] = {}
    for t, d, r in conn.execute(
        "SELECT ticker, ex_date, ratio FROM corporate_actions WHERE action_type = 'split' "
        "AND (? IS NULL OR list_contains(?, ticker)) ORDER BY ticker, ex_date",
        [None if tickers is None else list(tickers)] * 2,
    ).fetchall():
        splits.setdefault(t, []).append((d, r))

    dividends: dict[str, list[tuple[date, Decimal]]] = {}
    for t, d, amount in conn.execute(
        "SELECT ticker, ex_date, amount FROM dividends "
        "WHERE ? IS NULL OR list_contains(?, ticker) ORDER BY ticker, ex_date",
        [None if tickers is None else list(tickers)] * 2,
    ).fetchall():
        dividends.setdefault(t, []).append((d, amount))

    findings: list[Finding] = []
    for ticker, bars in raw.items():
        days = [b.day for b in bars]
        # Rescaled prices land on the grid by chance now and then, so off-grid runs
        # separated by up to OFF_GRID_MAX_GAP on-grid bars count as one run.
        off = [not on_grid(b.close) for b in bars]
        for start, end, n in _runs(days, off, OFF_GRID_MAX_GAP):
            findings.append(
                Finding(
                    ticker,
                    start,
                    end,
                    "off_grid",
                    Severity.MEDIUM,
                    f"{n} closes off the ASX price grid: likely silent vendor rescaling",
                )
            )
            paid = [(d, a) for d, a in dividends.get(ticker, []) if start < d <= end]
            as_paid = sum(is_round_amount(a) for _, a in paid)
            if len(paid) >= MIN_DIVIDENDS and as_paid >= AS_PAID_SHARE * len(paid):
                findings.append(
                    Finding(
                        ticker,
                        paid[0][0],
                        paid[-1][0],
                        "unscaled_dividends",
                        Severity.HIGH,
                        f"{as_paid} of {len(paid)} dividends are as paid while prices are "
                        f"rescaled until {end}: likely a demerger",
                    )
                )
        for start, end, n in _runs(days, [b.close < SUB_CENT for b in bars]):
            findings.append(
                Finding(ticker, start, end, "sub_cent", Severity.LOW, f"{n} closes below A$0.01")
            )
        stale = [False] * len(bars)
        i = 0
        while i < len(bars):
            j = i
            while (
                j + 1 < len(bars)
                and bars[j + 1].close == bars[i].close
                and bars[j + 1].volume == 0
                and bars[i].volume == 0
            ):
                j += 1
            if j - i + 1 > s.quality_stale_repeat_days:
                for k in range(i, j + 1):
                    stale[k] = True
            i = j + 1
        for start, end, n in _runs(days, stale):
            findings.append(
                Finding(
                    ticker,
                    start,
                    end,
                    "stale_run",
                    Severity.LOW,
                    f"{n} identical closes with zero volume",
                )
            )

        for ex, ratio in splits.get(ticker, []):
            if FRACTIONAL_LOW < ratio < 1:
                findings.append(
                    Finding(
                        ticker,
                        ex,
                        ex,
                        "fractional_split",
                        Severity.MEDIUM,
                        f"split ratio {ratio}: probably a capital return",
                    )
                )
            k = bisect_left(days, ex)
            if k == len(days):
                continue
            near = [bars[n] for n in (k - 1, k, k + 1) if 0 <= n < len(bars)]
            zero = [b for b in near if b.volume == 0]
            if zero:
                findings.append(
                    Finding(
                        ticker,
                        zero[0].day,
                        zero[-1].day,
                        "zero_volume_action_bar",
                        Severity.HIGH,
                        f"zero-volume bar next to the split on {ex} (ratio {ratio})",
                    )
                )
            # Compare with the first traded bar from the ex-date, so a zero-volume
            # placeholder that happens to match the ratio does not hide a mismatch.
            t = next((n for n in range(k, len(bars)) if bars[n].volume > 0), None)
            if (
                k > 0
                and t is not None
                and not explains_move(
                    bars[k - 1].close, bars[t].close, ratio, s.audit_action_tolerance
                )
            ):
                move = bars[t].close / bars[k - 1].close - 1
                findings.append(
                    Finding(
                        ticker,
                        ex,
                        ex,
                        "action_mismatch",
                        Severity.HIGH,
                        f"raw move {move:+.1%} across the split is not explained by ratio {ratio}",
                    )
                )

    limit = Decimal(str(s.audit_max_adj_move))
    for ticker, bars in adj.items():
        for prev, cur in pairwise(bars):
            move = cur.close / prev.close - 1
            if abs(move) > limit:
                findings.append(
                    Finding(
                        ticker,
                        cur.day,
                        cur.day,
                        "adjusted_move",
                        Severity.HIGH,
                        f"adjusted close moved {move:+.1%} from {prev.day}",
                    )
                )
    return sorted(findings, key=lambda f: (f.ticker, f.start, f.check))


def render_markdown(findings: Sequence[Finding], tickers: int, generated: datetime) -> str:
    counts: dict[tuple[str, str], int] = {}
    for f in findings:
        counts[(f.check, f.severity.value)] = counts.get((f.check, f.severity.value), 0) + 1
    lines = [
        "# Price data audit",
        "",
        f"- Generated: {generated.isoformat()}",
        f"- Tickers scanned: {tickers}; findings: {len(findings)}",
        "- Fix a finding by recording a correction with `trader-price-correction`; the "
        "vendor cache is never edited.",
        "",
        "## Summary",
        "",
        "| Check | Severity | Findings |",
        "| --- | --- | --- |",
    ]
    lines += [f"| `{c}` | {sev} | {n} |" for (c, sev), n in sorted(counts.items())]
    lines += [
        "",
        "## Findings",
        "",
        "| Ticker | From | To | Check | Severity | Detail |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    lines += [
        f"| {f.ticker} | {f.start} | {f.end} | `{f.check}` | {f.severity.value} | {f.detail} |"
        for f in findings
    ]
    return "\n".join(lines) + "\n"


def write_audit(
    findings: Sequence[Finding], tickers: int, directory: Path, generated: datetime
) -> list[Path]:
    directory.mkdir(parents=True, exist_ok=True)
    md = directory / "report.md"
    md.write_text(render_markdown(findings, tickers, generated))
    path = directory / "findings.csv"
    with path.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["ticker", "start", "end", "check", "severity", "detail"])
        w.writerows(
            [f.ticker, f.start.isoformat(), f.end.isoformat(), f.check, f.severity.value, f.detail]
            for f in findings
        )
    return [md, path]


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="trader-data-audit", description="Audit stored prices")
    p.add_argument("--tickers", nargs="*", help="limit to these ASX codes")
    p.add_argument("--out", type=Path, help="output directory")
    p.add_argument("--db", type=Path, help="database path (default DUCKDB_PATH)")
    args = p.parse_args(argv)
    configure_logging()
    conn = connect(args.db)
    try:
        migrate(conn)
        findings = run_audit(conn, args.tickers or None)
        scanned = conn.execute(
            "SELECT count(DISTINCT ticker) FROM prices_raw "
            "WHERE ? IS NULL OR list_contains(?, ticker)",
            [args.tickers or None] * 2,
        ).fetchone()
    finally:
        conn.close()
    now = datetime.now(UTC)
    out = args.out or REPORT_ROOT / now.date().isoformat()
    write_audit(findings, scanned[0] if scanned else 0, out, now)
    high = sum(f.severity is Severity.HIGH for f in findings)
    print(f"{len(findings)} findings ({high} high) written to {out / 'report.md'}")
    return 1 if high else 0


if __name__ == "__main__":
    sys.exit(main())
