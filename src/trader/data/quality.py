"""Data-quality gate (FR-DATA-5).

    report = run_quality_gate(conn, universe, as_of)
    state = apply_quality_report(state, report)   # failed -> run stopped

Every check reads through the point-in-time accessors, so the gate sees exactly
the data the run would use. Checks look at the last QUALITY_LOOKBACK_DAYS trading
days up to `as_of`. There is no exchange holiday calendar yet, so the trading-day
calendar is the set of dates with at least one bar in `prices_raw` known at `as_of`.

Checks:
- market_lag: the latest trading date is no more than QUALITY_MAX_MARKET_LAG_DAYS
  calendar days before `as_of` (Sydney). Catches an ingestion run that loaded nothing.
- missing_bars: a ticker misses more than QUALITY_MAX_MISSING_PCT of the window.
- stale_prices: a ticker's last bar is more than QUALITY_MAX_STALE_LAG_DAYS trading
  days behind the market, or its close repeats with zero volume for
  QUALITY_STALE_REPEAT_DAYS bars in a row (a frozen feed).
- duplicates: the same (ticker, date) bar twice, or the same announcement (ticker,
  time, title) under two source ids.
- unexplained_jumps: a close-to-close move on raw prices above QUALITY_MAX_JUMP_PCT
  that the splits ex-dated between the two bars do not explain: the move times the
  product of their ratios must be within AUDIT_ACTION_TOLERANCE of 1 (issue #46).

A per-ticker check fails when more than QUALITY_MAX_FAILING_TICKERS tickers break it.
The default, 0, is strict: one bad ticker stops the run.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import date, datetime
from decimal import Decimal
from itertools import pairwise

import duckdb

from config.settings import Settings, get_settings
from trader.data.accessors import MARKET_TZ, get_announcements, get_prices
from trader.data.audit import explains_move
from trader.schemas import PriceBar, QualityCheck, QualityReport, RunState, TraceEvent

_SHOW = 10  # offenders listed in a detail string


def _offenders(name: str, offenders: dict[str, str], allowed: int) -> QualityCheck:
    tickers = tuple(sorted(offenders))
    passed = len(tickers) <= allowed
    if not tickers:
        detail = "ok"
    else:
        shown = "; ".join(f"{t}: {offenders[t]}" for t in tickers[:_SHOW])
        more = f" (+{len(tickers) - _SHOW} more)" if len(tickers) > _SHOW else ""
        detail = f"{len(tickers)} ticker(s), {allowed} allowed: {shown}{more}"
    return QualityCheck(name=name, passed=passed, detail=detail, tickers=tickers)


def _calendar(conn: duckdb.DuckDBPyConnection, as_of: datetime, days: int) -> list[date]:
    """The last `days` trading dates known at `as_of`, oldest first."""
    rows = conn.execute(
        "SELECT DISTINCT date FROM prices_raw WHERE available_at <= ? ORDER BY date DESC LIMIT ?",
        [as_of, days],
    ).fetchall()
    return sorted(r[0] for r in rows)


def run_quality_gate(
    conn: duckdb.DuckDBPyConnection,
    tickers: Sequence[str],
    as_of: datetime,
    *,
    settings: Settings | None = None,
) -> QualityReport:
    """Run every check for `tickers` at `as_of`."""
    if as_of.tzinfo is None:
        raise ValueError("as_of must be timezone-aware")
    s = settings or get_settings()
    n = s.quality_lookback_days
    # One extra date so the first bar of the window has a previous close.
    calendar = _calendar(conn, as_of, n + 1)
    window = calendar[-n:]

    if not window:
        empty = QualityCheck(name="market_lag", passed=False, detail="no price data known at as_of")
        return QualityReport(as_of=as_of, checks=(empty,))

    bars = get_prices(conn, tickers, calendar[0], window[-1], as_of)
    by_ticker: dict[str, list[PriceBar]] = defaultdict(list)
    for b in bars:
        by_ticker[b.ticker].append(b)

    checks = (
        _market_lag(as_of, window[-1], s),
        _missing_bars(tickers, by_ticker, window, s),
        _stale_prices(tickers, by_ticker, window, s),
        _duplicates(conn, tickers, bars, window, as_of),
        _unexplained_jumps(conn, by_ticker, window, as_of, s),
    )
    return QualityReport(as_of=as_of, checks=checks)


def _market_lag(as_of: datetime, latest: date, s: Settings) -> QualityCheck:
    lag = (as_of.astimezone(MARKET_TZ).date() - latest).days
    passed = lag <= s.quality_max_market_lag_days
    detail = f"latest trading date {latest}, {lag} day(s) before as_of"
    return QualityCheck(name="market_lag", passed=passed, detail=detail)


def _missing_bars(
    tickers: Sequence[str],
    by_ticker: dict[str, list[PriceBar]],
    window: list[date],
    s: Settings,
) -> QualityCheck:
    expected = set(window)
    offenders: dict[str, str] = {}
    for t in tickers:
        have = {b.date for b in by_ticker.get(t, [])} & expected
        missing = len(expected) - len(have)
        if missing / len(expected) > s.quality_max_missing_pct:
            offenders[t] = f"{missing}/{len(expected)} bars missing"
    return _offenders("missing_bars", offenders, s.quality_max_failing_tickers)


def _stale_prices(
    tickers: Sequence[str],
    by_ticker: dict[str, list[PriceBar]],
    window: list[date],
    s: Settings,
) -> QualityCheck:
    offenders: dict[str, str] = {}
    for t in tickers:
        series = [b for b in by_ticker.get(t, []) if b.date >= window[0]]
        if not series:
            offenders[t] = "no bars in window"
            continue
        lag = sum(1 for d in window if d > series[-1].date)
        if lag > s.quality_max_stale_lag_days:
            offenders[t] = f"last bar {series[-1].date}, {lag} trading day(s) behind"
            continue
        run, longest = 1, 1
        for prev, cur in pairwise(series):
            frozen = cur.close == prev.close and cur.volume == 0 and prev.volume == 0
            run = run + 1 if frozen else 1
            longest = max(longest, run)
        if longest >= s.quality_stale_repeat_days:
            offenders[t] = f"close unchanged with zero volume for {longest} bars"
    return _offenders("stale_prices", offenders, s.quality_max_failing_tickers)


def _duplicates(
    conn: duckdb.DuckDBPyConnection,
    tickers: Sequence[str],
    bars: Sequence[PriceBar],
    window: list[date],
    as_of: datetime,
) -> QualityCheck:
    offenders: dict[str, str] = {}
    for (ticker, d), count in Counter((b.ticker, b.date) for b in bars).items():
        if count > 1:
            offenders[ticker] = f"{count} bars on {d}"
    since = datetime.combine(window[0], datetime.min.time(), tzinfo=MARKET_TZ)
    anns = get_announcements(conn, tickers, since, as_of)
    for (ticker, published, title), count in Counter(
        (a.ticker, a.published_at, a.title) for a in anns
    ).items():
        if count > 1:
            offenders.setdefault(ticker, f"announcement {title!r} at {published} x{count}")
    # Duplicates are an integrity fault: any one fails the check.
    return _offenders("duplicates", offenders, 0)


def _unexplained_jumps(
    conn: duckdb.DuckDBPyConnection,
    by_ticker: dict[str, list[PriceBar]],
    window: list[date],
    as_of: datetime,
    s: Settings,
) -> QualityCheck:
    actions: dict[str, list[tuple[date, Decimal]]] = defaultdict(list)
    for ticker, ex_date, ratio in conn.execute(
        "SELECT ticker, ex_date, ratio FROM corporate_actions "
        "WHERE action_type = 'split' AND published_at <= ? AND ex_date <= ?",
        [as_of, window[-1]],
    ).fetchall():
        actions[ticker].append((ex_date, ratio))

    limit = Decimal(str(s.quality_max_jump_pct))
    offenders: dict[str, str] = {}
    for ticker, series in by_ticker.items():
        for prev, cur in pairwise(series):
            if cur.date < window[0]:
                continue
            move = cur.close / prev.close - 1
            if abs(move) <= limit:
                continue
            between = [r for ex, r in actions[ticker] if prev.date < ex <= cur.date]
            if not between:
                offenders[ticker] = f"{move:+.1%} on {cur.date} with no corporate action"
                break
            ratio = Decimal(1)
            for r in between:
                ratio *= r
            if not explains_move(prev.close, cur.close, ratio, s.audit_action_tolerance):
                offenders[ticker] = (
                    f"{move:+.1%} on {cur.date} not explained by split ratio {ratio}"
                )
                break
    return _offenders("unexplained_jumps", offenders, s.quality_max_failing_tickers)


def apply_quality_report(state: RunState, report: QualityReport) -> RunState:
    """Record the gate result on the run. A failed gate stops the run: it sets
    `quality_passed=False` and `aborted_reason`, which later nodes must respect."""
    detail = {c.name: c.detail for c in report.checks}
    trace = TraceEvent(
        at=report.as_of,
        node="quality_gate",
        event="passed" if report.passed else "failed",
        detail=detail,
    )
    update: dict[str, object] = {
        "quality_passed": report.passed,
        "traces": (*state.traces, trace),
    }
    if not report.passed:
        names = ", ".join(c.name for c in report.failures)
        update["aborted_reason"] = f"data quality gate failed: {names}"
    return state.model_copy(update=update)


__all__ = ["apply_quality_report", "run_quality_gate"]
