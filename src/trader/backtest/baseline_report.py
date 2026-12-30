"""Baseline walk-forward report (issue #15; design 12.3, 12.7; FR-EVAL-1, 7, 8, 9).

    uv run trader-baseline-report [--start 2018-01-02] [--end 2025-11-30]
                                  [--db ...] [--out ...] [--exploratory]

Runs the naive momentum baseline, the price-only alpha model through the portfolio
constructor, and a buy-and-hold of the initial universe over one window, and compares
their daily returns with each other, with the index proxy, and with a mix of the index
proxy and cash that has the alpha model's volatility (issue #74). Writes
`reports/baseline/<today>/`: `report.md`, `summary.json`, `daily.csv` and SVG charts.

The alpha model is refitted each quarter on information coefficients whose return
windows ended before the fit, so every day of the window is out of sample for the
weights. The default window starts when the model can first be fitted and ends the day
before the holdout, which is never read. Each backtest is logged as a trial.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb
import numpy as np

from config.settings import RiskLimits, Settings, get_settings, load_risk_limits
from trader.backtest.charts import COLOURS, MUTED, Line, line_chart
from trader.backtest.engine import BacktestConfig, run_backtest
from trader.backtest.metrics import (
    TRADING_DAYS,
    annual_sharpe,
    bootstrap_intervals,
    daily_returns,
    information_ratio,
    max_drawdown,
    regress,
    tracking_error,
)
from trader.backtest.result import BacktestResult, Interval, Metrics
from trader.backtest.signal_report import GATE_FAMILY
from trader.backtest.strategies import (
    BUILD_DAYS,
    BUY_AND_HOLD,
    NAIVE,
    PRICE_ALPHA,
    STRATEGY_SETTINGS,
    build_strategy,
    strategy_params,
)
from trader.data.store import connect, migrate
from trader.observability.logging import configure_logging, get_logger
from trader.research.registry import (
    DirtyTreeError,
    current_commit,
    family_deflated_sharpe,
    is_clean_commit,
    require_clean_commit,
    store_deflated_sharpe,
)
from trader.research.stats import bootstrap_ci, minimum_detectable_sharpe
from trader.signals.alpha_inputs import decision_at, sample_indices, trading_calendar

log = get_logger(__name__)

REPORT_ROOT = Path("reports/baseline")
FAMILY = "baseline"
REFERENCE_FAMILY = "reference"
INDEX = "index"
INDEX_AND_CASH = "index_and_cash"
NAMES = {
    PRICE_ALPHA: "Price-only alpha",
    NAIVE: "Naive momentum",
    BUY_AND_HOLD: "Buy and hold",
    INDEX: "Index proxy",
    INDEX_AND_CASH: "Index and cash",
}
# The mix is a yardstick made from the index, so it is grey
COLOUR = dict(zip(NAMES, (*COLOURS, MUTED), strict=True))
# (strategy, compared with). The first is the comparison the issue asks for.
PAIRS = (
    (PRICE_ALPHA, NAIVE),
    (PRICE_ALPHA, INDEX),
    (PRICE_ALPHA, INDEX_AND_CASH),
    (NAIVE, INDEX),
    (PRICE_ALPHA, BUY_AND_HOLD),
    (NAIVE, BUY_AND_HOLD),
)


@dataclass(frozen=True)
class Comparison:
    """Daily returns of `strategy` minus those of `reference`. Rates are annualised."""

    strategy: str
    reference: str
    active_return: float
    active_return_ci: Interval | None
    tracking_error: float | None
    information_ratio: float | None
    information_ratio_ci: Interval | None
    beta: float | None
    alpha: float | None
    alpha_ci: Interval | None


@dataclass(frozen=True)
class BaselineReport:
    start: date
    end: date
    evaluated_at: datetime
    code_commit: str
    data_fingerprint: str
    reproducible: bool
    settings: Settings
    runs: dict[str, BacktestResult]
    deflated: dict[str, tuple[float, int]]
    comparisons: tuple[Comparison, ...]
    values: dict[str, tuple[float, ...]]  # daily value of each series, index included
    index_share: float  # of the index and cash mix
    days: tuple[date, ...]
    note: str | None = None  # shown under the title


def first_fit_day(conn: duckdb.DuckDBPyConnection, end: date, settings: Settings) -> date:
    """The first trading day of the first month in which the alpha model has
    ALPHA_MIN_IC_OBS samples whose return windows have ended."""
    calendar = trading_calendar(conn, decision_at(end, settings), settings)
    samples = sample_indices(calendar)
    k = settings.alpha_min_ic_obs - 1
    h = settings.alpha_ic_horizon_days
    if k < len(samples) and samples[k] + h < len(calendar):
        exit_day = calendar[samples[k] + h]
        for i in samples:
            if calendar[i] > exit_day:
                return calendar[i]
    raise ValueError(f"not enough history before {end} to fit the alpha model")


def index_and_cash(index: Sequence[float], target: Sequence[float]) -> tuple[float, list[float]]:
    """The index share, at most 1, at which index plus cash has the volatility of
    `target`, and the mix's daily returns. The share is held constant every day at no
    cost, and cash earns nothing."""
    index_sd = float(np.std(index, ddof=1))
    share = min(1.0, float(np.std(target, ddof=1)) / index_sd) if index_sd else 1.0
    return share, [share * v for v in index]


def compare_returns(
    strategy: str,
    reference: str,
    y: Sequence[float],
    x: Sequence[float],
    settings: Settings,
    seed: int = 0,
) -> Comparison:
    """Compare two daily return series on their difference (design 12.3)."""
    a, b = np.asarray(y, dtype=float), np.asarray(x, dtype=float)
    active = [float(v) for v in a - b]
    both = bootstrap_intervals(
        y,
        x,
        n_samples=settings.bootstrap_samples,
        mean_block=settings.bootstrap_mean_block,
        confidence=settings.confidence_level,
        seed=seed,
    )
    low, high = bootstrap_ci(
        active,
        lambda s: float(np.mean(s)) * TRADING_DAYS,
        mean_block=settings.bootstrap_mean_block,
        n_samples=settings.bootstrap_samples,
        confidence=settings.confidence_level,
        seed=seed,
    )
    reg = regress(a, b)
    return Comparison(
        strategy=strategy,
        reference=reference,
        active_return=float(np.mean(active)) * TRADING_DAYS,
        active_return_ci=Interval(low=low, high=high),
        tracking_error=tracking_error(a, b),
        information_ratio=information_ratio(a, b),
        information_ratio_ci=both.information_ratio,
        beta=reg.beta if reg else None,
        alpha=reg.alpha if reg else None,
        alpha_ci=both.alpha,
    )


def run_baselines(
    conn: duckdb.DuckDBPyConnection,
    start: date,
    end: date,
    *,
    settings: Settings | None = None,
    limits: RiskLimits | None = None,
    code_commit: str | None = None,
    exploratory: bool = False,
    now: datetime | None = None,
    note: str | None = None,
) -> BaselineReport:
    """Run the three backtests over `start` to `end` and compare them."""
    s = settings or get_settings()
    limits = limits or load_risk_limits()
    commit = code_commit or current_commit()
    now = now or datetime.now(UTC)
    runs: dict[str, BacktestResult] = {}
    for name in (PRICE_ALPHA, NAIVE, BUY_AND_HOLD):
        run_settings = s
        if name == BUY_AND_HOLD:
            # About 200 equal positions are each smaller than the minimum order
            run_settings = s.model_copy(update={"backtest_min_order_aud": Decimal(0)})
        params = strategy_params(name, s, limits)
        runs[name] = run_backtest(
            conn,
            build_strategy(conn, name, params, run_settings),
            BacktestConfig(
                strategy=name,
                params=params,
                start=start,
                end=end,
                initial_capital=s.backtest_initial_capital_aud,
                family=REFERENCE_FAMILY if name == BUY_AND_HOLD else FAMILY,
                strategy_settings=STRATEGY_SETTINGS[name],
            ),
            settings=run_settings,
            code_commit=commit,
            now=now,
        )
        log.info("baseline_run", strategy=name, trial_id=runs[name].trial_id)

    first = runs[PRICE_ALPHA].equity
    values = {name: tuple(float(p.equity) for p in r.equity) for name, r in runs.items()}
    capital = float(s.backtest_initial_capital_aud)
    values[INDEX] = tuple(p.benchmark / first[0].benchmark * capital for p in first)
    returns = {name: daily_returns(v) for name, v in values.items()}
    index_share, returns[INDEX_AND_CASH] = index_and_cash(returns[INDEX], returns[PRICE_ALPHA])
    growth = np.cumprod([1.0, *(1 + v for v in returns[INDEX_AND_CASH])])
    values[INDEX_AND_CASH] = tuple(float(v) for v in growth * capital)

    # The gate chose the alpha model's features, so its trials count as attempts too.
    deflated: dict[str, tuple[float, int]] = {}
    for name in (PRICE_ALPHA, NAIVE):
        if np.std(returns[name]) == 0:
            continue
        deflated[name] = family_deflated_sharpe(
            conn, FAMILY, returns[name], also_count=(GATE_FAMILY,)
        )
        store_deflated_sharpe(conn, runs[name].trial_id, *deflated[name])

    found = conn.execute(
        "SELECT data_fingerprint FROM research_trials WHERE trial_id = ?",
        [runs[PRICE_ALPHA].trial_id],
    ).fetchone()
    assert found is not None  # logged by run_backtest above
    return BaselineReport(
        start=start,
        end=end,
        evaluated_at=now,
        code_commit=commit,
        data_fingerprint=found[0],
        reproducible=is_clean_commit(commit) and not exploratory,
        settings=s,
        runs=runs,
        deflated=deflated,
        comparisons=tuple(compare_returns(a, b, returns[a], returns[b], s) for a, b in PAIRS),
        values=values,
        index_share=index_share,
        days=tuple(p.date for p in first),
        note=note,
    )


# ---------------------------------------------------------------- output


def _pct(v: float | None, digits: int = 1) -> str:
    return "n/a" if v is None else f"{v:.{digits}%}"


def _num(v: float | None, digits: int = 2) -> str:
    return "n/a" if v is None else f"{v:.{digits}f}"


def _ci(ci: Interval | None, f: Callable[[float | None], str]) -> str:
    return "n/a" if ci is None else f"{f(ci.low)} to {f(ci.high)}"


def yearly_returns(days: Sequence[date], values: Sequence[float]) -> dict[int, float]:
    """Return in each calendar year. The first and last may be part years."""
    ends: dict[int, float] = {d.year: v for d, v in zip(days, values, strict=True)}
    out, previous = {}, values[0]
    for year, v in ends.items():
        out[year] = v / previous - 1
        previous = v
    return out


def _verdict(c: Comparison) -> str:
    """One plain sentence on whether the active return can be told apart from 0."""
    a, b, ci = NAMES[c.strategy], NAMES[c.reference].lower(), c.active_return_ci
    size = f"{_pct(abs(c.active_return))} a year"
    word = "more" if c.active_return > 0 else "less"
    if ci is None or ci.low <= 0 <= ci.high:
        return (
            f"{a} averaged {size} {word} than {b}, but the interval "
            f"({_ci(ci, _pct)}) includes zero: this window does not show a real difference."
        )
    return f"{a} averaged {size} {word} than {b}, and the interval ({_ci(ci, _pct)}) excludes zero."


def _same_risk(report: BaselineReport) -> list[str]:
    """The comparison with index plus cash at the alpha model's volatility."""
    share = report.index_share
    c = next(c for c in report.comparisons if c.reference == INDEX_AND_CASH)
    if share < 1:
        match = "which gives it the same volatility as the price-only alpha model"
    else:
        match = (
            "capped at 100% because the price-only alpha model was at least as volatile as "
            "the index, so the two volatilities may differ"
        )
    return [
        "## Against index plus cash at the same risk",
        "",
        "Holding part of the money in cash also lowers risk. This asks whether the alpha "
        f"model did better than that. The mix holds {_pct(share)} in the index proxy and the "
        f"rest in cash, {match}.",
        "",
        _verdict(c),
        "",
        "The share is set from the whole window, so it is known only in hindsight: this is a "
        "yardstick, not a strategy that could have been run, and it is not logged as a trial. "
        "Cash earns nothing, as in the backtests. The share is held constant every day with "
        "no trading costs. The interval treats the share as known.",
        "",
    ]


def _first_order(r: BacktestResult) -> str:
    return min(o.decided_on for o in r.orders).isoformat() if r.orders else "none"


def render_markdown(report: BaselineReport) -> str:
    s, runs = report.settings, report.runs
    level = f"{s.confidence_level:.0%}"
    lines = [
        "# Baseline report",
        "",
        *([f"**{report.note}**", ""] if report.note else []),
        f"- Window: {report.days[0]} to {report.days[-1]} ({len(report.days)} trading days)",
        f"- Holdout: from {s.research_holdout_start}, not read",
        f"- Evaluated: {report.evaluated_at.isoformat()}",
        f"- Code: `{report.code_commit}`; data: `{report.data_fingerprint}`",
        *([] if report.reproducible else ["- **Exploratory run: not reproducible.**"]),
        "",
        _verdict(report.comparisons[0]),
        "",
        "That is the average daily difference, scaled to a year. Compounded, the returns were "
        f"{_pct(runs[PRICE_ALPHA].metrics.cagr)} and {_pct(runs[NAIVE].metrics.cagr)} a year. The "
        "two measures differ because large swings reduce a compounded return.",
        "",
        "![Growth](growth.svg)",
        "",
        "## Results after costs",
        "",
    ]
    order = tuple(NAMES)
    traded, untraded = order[:3], order[3:]
    head = "| --- " * (len(order) + 1) + "|"
    lines += ["| | " + " | ".join(NAMES[n] for n in order) + " |", head]
    any_run = runs[PRICE_ALPHA].metrics

    def row(
        label: str,
        get: Callable[[Metrics], str],
        other: Callable[[Sequence[float]], str] = lambda v: "",
    ) -> None:
        cells = [get(runs[n].metrics) for n in traded]
        cells += [other(report.values[n]) for n in untraded]
        lines.append(f"| {label} | " + " | ".join(cells) + " |")

    def volatility(v: Sequence[float]) -> float:
        return float(np.std(daily_returns(v), ddof=1)) * math.sqrt(TRADING_DAYS)

    row("Total return", lambda m: _pct(m.total_return), lambda v: _pct(v[-1] / v[0] - 1))
    row(
        "Return a year",
        lambda m: _pct(m.cagr),
        lambda v: _pct(math.pow(v[-1] / v[0], 1 / any_run.years) - 1),
    )
    row("Volatility", lambda m: _pct(m.volatility), lambda v: _pct(volatility(v)))
    row(
        "Sharpe ratio",
        lambda m: _num(m.sharpe),
        lambda v: _num(annual_sharpe(np.asarray(daily_returns(v)))),
    )
    row(f"Sharpe {level} interval", lambda m: _ci(m.sharpe_ci, _num))
    row("Largest fall", lambda m: _pct(m.max_drawdown), lambda v: _pct(max_drawdown(v)))
    row("Beta to index", lambda m: _num(m.beta))
    row("Alpha to index, a year", lambda m: _pct(m.alpha))
    row(f"Alpha {level} interval", lambda m: _ci(m.alpha_ci, _pct))
    row("Turnover a year, one way", lambda m: _num(m.turnover))
    row("Costs a year", lambda m: _pct(m.cost_drag, 2))
    row("Orders sent", lambda m: str(m.orders_sent))
    row("Orders filled", lambda m: _pct(m.fill_rate))
    firsts = [_first_order(runs[n]) for n in traded] + [""] * len(untraded)
    lines.append("| First order | " + " | ".join(firsts) + " |")
    lines += [
        "",
        "The Sharpe ratios use returns before subtracting a cash rate.",
        "",
        "![Drawdown](drawdown.svg)",
        "",
        "## Active returns",
        "",
        "Each row is the daily return of the first series minus the second. This tests "
        "whether one is better more directly than comparing two Sharpe ratios. Intervals "
        f"are {level} stationary block bootstrap ({s.bootstrap_samples} samples, mean block "
        f"{s.bootstrap_mean_block:g} days).",
        "",
        "| Comparison | Active return a year | Interval | Tracking error "
        "| Information ratio | Interval |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for c in report.comparisons:
        lines.append(
            f"| {NAMES[c.strategy]} minus {NAMES[c.reference].lower()} | "
            f"{_pct(c.active_return)} | {_ci(c.active_return_ci, _pct)} | "
            f"{_pct(c.tracking_error)} | {_num(c.information_ratio)} | "
            f"{_ci(c.information_ratio_ci, _num)} |"
        )
    main = report.comparisons[0]
    detectable = minimum_detectable_sharpe(any_run.years, s.confidence_level)
    lines += [
        "",
        f"With {any_run.years:.1f} years of data, an information ratio below about "
        f"{detectable:.2f} cannot be told apart from zero.",
        "",
        f"Adjusted for market exposure, the price-only alpha model has a beta of "
        f"{_num(main.beta)} to naive momentum and an alpha of {_pct(main.alpha)} a year "
        f"({_ci(main.alpha_ci, _pct)}).",
        "",
        "![Active](active.svg)",
        "",
        *_same_risk(report),
        "## Deflated Sharpe ratio",
        "",
        "The probability that the true Sharpe ratio beats the best expected from this many "
        "unskilled trials. The signal gate's backtests are counted too, because the gate "
        "chose the alpha model's features.",
        "",
        "| Strategy | Deflated Sharpe | Trials |",
        "| --- | --- | --- |",
    ]
    for n in (PRICE_ALPHA, NAIVE):
        dsr = report.deflated.get(n)
        cells = f"{_num(dsr[0], 3)} | {dsr[1]}" if dsr else "n/a | n/a"
        lines.append(f"| {NAMES[n]} | {cells} |")
    by_year = {n: yearly_returns(report.days, report.values[n]) for n in order}
    lines += ["", "## Return by calendar year", ""]
    lines += ["| Year | " + " | ".join(NAMES[n] for n in order) + " |", head]
    for year in by_year[INDEX]:
        cells = " | ".join(_pct(by_year[n][year]) for n in order)
        lines.append(f"| {year} | {cells} |")
    lines += ["", "The first and last years may be part years.", "", "## Caveats", ""]
    caveats = [
        f"The alpha features ({', '.join(s.alpha_features)}) were chosen by the signal gate "
        "on a window that overlaps this one. The weights are walk-forward, the choice of "
        "features is not, so the alpha model's results are flattered.",
        f"Buy and hold buys every stock in the first day's universe at equal weight, retries "
        f"unfilled names for {BUILD_DAYS} days, then never trades. It ignores the minimum "
        "order size.",
        "The index proxy is an exchange-traded fund's adjusted price. It pays its own fee and "
        "no trading costs here.",
    ]
    for r in runs.values():
        caveats += [c for c in r.caveats if c not in caveats]
    lines += [f"- {c}" for c in caveats]
    lines += ["", "## Trials", ""]
    for n in traded:
        command = f": `uv run trader-reproduce {runs[n].trial_id}`" if report.reproducible else ""
        lines.append(f"- {NAMES[n]}: `{runs[n].trial_id}`{command}")
    return "\n".join(lines) + "\n"


def _weekly(days: Sequence[date], values: Sequence[float]) -> tuple[tuple[date, float], ...]:
    """The first point and the last point of each week."""
    last = {d.isocalendar()[:2]: (d, v) for d, v in zip(days, values, strict=True)}
    points = list(last.values())
    if points[0][0] != days[0]:
        points.insert(0, (days[0], values[0]))
    return tuple(points)


def _fall(values: Sequence[float]) -> list[float]:
    peaks = np.maximum.accumulate(np.asarray(values))
    return [float(v) for v in np.asarray(values) / peaks - 1]


def charts(report: BaselineReport) -> dict[str, str]:
    """File name -> SVG."""
    days, values = report.days, report.values

    def lines(names: Sequence[str], f: Callable[[Sequence[float]], Sequence[float]]) -> list[Line]:
        return [Line(NAMES[n], COLOUR[n], _weekly(days, f(values[n]))) for n in names]

    active = np.asarray(daily_returns(values[PRICE_ALPHA])) - np.asarray(
        daily_returns(values[NAIVE])
    )
    total = [0.0, *(float(v) for v in np.cumsum(active))]
    capital = f"A${report.settings.backtest_initial_capital_aud:,.0f}"
    return {
        "growth.svg": line_chart(
            f"Growth of {capital}",
            "After costs, weekly closes",
            lines(tuple(NAMES), lambda v: v),
            lambda v: f"{v / 1000:,.0f}k",
        ),
        "drawdown.svg": line_chart(
            "Fall from the previous peak",
            "Weekly closes, so the largest daily fall in the table can be deeper",
            lines((PRICE_ALPHA, NAIVE, INDEX, INDEX_AND_CASH), _fall),
            lambda v: f"{v:.0%}",
        ),
        "active.svg": line_chart(
            "Price-only alpha minus naive momentum",
            "Running sum of daily return differences, weekly closes",
            [Line("Difference", COLOUR[PRICE_ALPHA], _weekly(days, total))],
            lambda v: f"{v:.0%}",
            baseline=0.0,
        ),
    }


def summary(report: BaselineReport) -> dict[str, Any]:
    """The headline numbers as plain values, for `summary.json` and the nightly check."""

    def comparison(c: Comparison) -> dict[str, Any]:
        fields = {k: getattr(c, k) for k in Comparison.__dataclass_fields__}
        return {k: v.model_dump() if isinstance(v, Interval) else v for k, v in fields.items()}

    metrics: Mapping[str, Any] = {
        n: r.metrics.model_dump(
            mode="json", exclude={"fill_by_bucket", "deflated_sharpe", "n_trials"}
        )
        for n, r in report.runs.items()
    }
    return {
        "metrics": metrics,
        "index_share": report.index_share,
        "comparisons": {
            f"{c.strategy}_vs_{c.reference}": comparison(c) for c in report.comparisons
        },
        "deflated_sharpe": {
            n: {"value": v, "n_trials": k} for n, (v, k) in report.deflated.items()
        },
    }


def write_report(report: BaselineReport, directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "report.md").write_text(render_markdown(report))
    for name, svg in charts(report).items():
        (directory / name).write_text(svg)
    head = {
        "start": report.start.isoformat(),
        "end": report.end.isoformat(),
        "evaluated_at": report.evaluated_at.isoformat(),
        "code_commit": report.code_commit,
        "data_fingerprint": report.data_fingerprint,
        "reproducible": report.reproducible,
        "trials": {n: r.trial_id for n, r in report.runs.items()},
    }
    text = json.dumps({**head, **summary(report)}, indent=2)
    (directory / "summary.json").write_text(text + "\n")
    with (directory / "daily.csv").open("w", newline="") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow(["date", *report.values])
        for i, d in enumerate(report.days):
            w.writerow([d.isoformat(), *(f"{v[i]:.2f}" for v in report.values.values())])


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="trader-baseline-report", description="Baseline walk-forward report"
    )
    p.add_argument("--start", type=date.fromisoformat, help="default: the first alpha fit")
    p.add_argument("--end", type=date.fromisoformat, help="last date (before the holdout)")
    p.add_argument("--out", type=Path, help="output directory")
    p.add_argument("--db", type=Path, help="database path (default DUCKDB_PATH)")
    p.add_argument(
        "--exploratory",
        action="store_true",
        help="allow uncommitted code; the report is labelled as not reproducible",
    )
    args = p.parse_args(argv)
    configure_logging()
    commit = current_commit()
    if not args.exploratory:
        try:
            require_clean_commit(commit)
        except DirtyTreeError as exc:
            print(f"Refused: {exc}", file=sys.stderr)
            return 2
    s = get_settings()
    conn = connect(args.db)
    try:
        migrate(conn)
        end = args.end or s.research_holdout_start - timedelta(days=1)
        start = args.start or first_fit_day(conn, end, s)
        report = run_baselines(
            conn, start, end, settings=s, code_commit=commit, exploratory=args.exploratory
        )
    finally:
        conn.close()
    out = args.out or REPORT_ROOT / report.evaluated_at.date().isoformat()
    write_report(report, out)
    print(_verdict(report.comparisons[0]))
    print(f"Report written to {out / 'report.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
