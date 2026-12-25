"""Signal research report and signal gate (issues #21 and #55; FR-EVAL-5, FR-SIG-8;
design 10.5 and 12.1).

    uv run trader-signal-report [--start 2015-01-01] [--end 2025-11-30] [--step 1]
                                [--exploratory]

For every ranking signal (`<signal>.z`, as the alpha model will use it):

1. On each sample date (every SIGNAL_IC_STEP_DAYS trading days), take the
   point-in-time universe at the close, compute the signals through
   `trader.signals` (sectors backfilled per ADR 0008, and disclosed), and the
   forward returns from the next open to the close `h` days on (adjusted prices).
2. Summarise the rank IC by horizon, year and sector, with Newey-West t-statistics,
   and the signal's turnover (`trader.backtest.ic`).
3. Gate (ADR 0011): at SIGNAL_GATE_HORIZON_DAYS the IC t-statistic must reach
   SIGNAL_GATE_MIN_TSTAT and the mean IC must be positive in each half of the sample
   dates. A standalone backtest (top SIGNAL_GATE_TOP_N names by z-score, equal
   weight, rebalanced on the first trading day of each month, default costs) must
   end with a positive net return and a positive annualised alpha. The result is
   stored in `signal_gates` with its date.

The IC run writes one `research_trials` row (family `signal_ic`); each gate
backtest writes its own, all in the family `signal_gate`. Once all are logged, the
deflated Sharpe ratio of each is computed against that family and stored. It is
reported only, not a gate condition (ADR 0011). The holdout is never opened, so a
window reaching into it raises HoldoutError.

The command refuses to run from uncommitted code (issue #56). `--exploratory` runs
anyway: the trials are still logged, and the report says it is not reproducible.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb
from pydantic import BaseModel, ConfigDict

from config.settings import Settings, get_settings
from trader.backtest import metrics as m
from trader.backtest.engine import (
    BacktestConfig,
    decision_time,
    run_backtest,
    settings_snapshot,
)
from trader.backtest.ic import CrossSection, SignalIc, analyse, half_window_ics
from trader.backtest.result import BacktestResult, Interval
from trader.backtest.strategy import Decision, StrategyContext, TargetRebalancer
from trader.data.accessors import rebalance_date
from trader.data.corrections import correction_note
from trader.data.signal_gates import record_gate
from trader.data.store import connect, migrate
from trader.observability.logging import configure_logging, get_logger
from trader.research.data import ResearchData
from trader.research.registry import (
    DirtyTreeError,
    config_hash,
    current_commit,
    family_deflated_sharpe,
    is_clean_commit,
    record_trial,
    require_clean_commit,
    store_deflated_sharpe,
)
from trader.schemas import SignalGate, Universe
from trader.signals.compute import RANKING_SIGNALS, Z_SUFFIX, compute_quant_signals
from trader.signals.inputs import load_signal_inputs
from trader.signals.params import SignalParams

log = get_logger(__name__)

HORIZONS = (1, 5, 21)
REPORT_ROOT = Path("reports/signals")
IC_FAMILY = "signal_ic"
GATE_FAMILY = "signal_gate"
GATE_PREFIX = "gate:"  # strategy name of a gate backtest: gate:<signal>
SIGNAL_SETTINGS = ("signal_",)  # settings prefixes the signal code reads


class SignalReportConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    start: date
    end: date
    step: int
    horizons: tuple[int, ...] = HORIZONS
    signals: tuple[str, ...] = tuple(RANKING_SIGNALS)
    gate_horizon: int
    gate_min_tstat: float
    gate_top_n: int
    min_names: int
    min_sector_names: int

    @classmethod
    def from_settings(
        cls, start: date, end: date, step: int | None = None, settings: Settings | None = None
    ) -> SignalReportConfig:
        s = settings or get_settings()
        return cls(
            start=start,
            end=end,
            step=step or s.signal_ic_step_days,
            gate_horizon=s.signal_gate_horizon_days,
            gate_min_tstat=s.signal_gate_min_tstat,
            gate_top_n=s.signal_gate_top_n,
            min_names=s.signal_ic_min_names,
            min_sector_names=s.signal_ic_min_sector_names,
        )

    def record(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class DeflatedSharpe(BaseModel):
    """A deflated Sharpe ratio and the number of distinct trials behind it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    value: float
    n_trials: int


class SignalReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    config: dict[str, Any]
    trial_id: str
    code_commit: str
    data_fingerprint: str | None
    reproducible: bool
    evaluated_at: datetime
    sample_dates: int
    results: tuple[SignalIc, ...]
    gates: tuple[SignalGate, ...]
    alpha_intervals: dict[str, Interval | None]  # by signal, at the settings confidence
    confidence_level: float
    deflated_sharpes: dict[str, DeflatedSharpe | None]  # by signal, reported only
    backfilled_sectors: tuple[str, ...]
    caveats: tuple[str, ...]


# ---------------------------------------------------------------- signals at a date


@dataclass(frozen=True)
class _Signals:
    z: dict[str, dict[str, float]]  # signal -> ticker -> z-score
    sectors: dict[str, str]
    backfilled: tuple[str, ...]


def signals_at(
    conn: duckdb.DuckDBPyConnection,
    tickers: Sequence[str],
    as_of: datetime,
    names: Sequence[str],
    settings: Settings,
) -> _Signals:
    """z-scores of `names` for `tickers` at `as_of`, with sectors (ADR 0008 fill)."""
    inputs = load_signal_inputs(conn, tickers, as_of, backfill_sectors=True, settings=settings)
    signals = compute_quant_signals(
        inputs.prices,
        inputs.market,
        inputs.sectors,
        as_of,
        inputs.data_version,
        SignalParams.from_settings(settings),
    )
    wanted = {f"{n}{Z_SUFFIX}": n for n in names}
    z: dict[str, dict[str, float]] = {n: {} for n in names}
    for sig in signals:
        if sig.name in wanted:
            z[wanted[sig.name]][sig.ticker] = sig.value
    return _Signals(z=z, sectors=dict(inputs.sectors), backfilled=inputs.backfilled_sectors)


# ---------------------------------------------------------------- gate backtest


def _positive(value: float | None) -> bool:
    return value is not None and value > 0


def gate_conditions(
    *,
    ic_tstat: float | None,
    net_return: float | None,
    alpha: float | None,
    mean_ic_first_half: float | None,
    mean_ic_second_half: float | None,
    min_tstat: float,
) -> dict[str, bool]:
    """Each gate condition with its own result (FR-SIG-8, ADR 0011). A missing value
    fails the condition it belongs to."""
    return {
        "ic_tstat": ic_tstat is not None and ic_tstat >= min_tstat,
        "net_return": _positive(net_return),
        "alpha": _positive(alpha),
        "mean_ic_first_half": _positive(mean_ic_first_half),
        "mean_ic_second_half": _positive(mean_ic_second_half),
    }


def passes_gate(
    *,
    ic_tstat: float | None,
    net_return: float | None,
    alpha: float | None,
    mean_ic_first_half: float | None,
    mean_ic_second_half: float | None,
    min_tstat: float,
) -> bool:
    """True when every gate condition holds."""
    return all(
        gate_conditions(
            ic_tstat=ic_tstat,
            net_return=net_return,
            alpha=alpha,
            mean_ic_first_half=mean_ic_first_half,
            mean_ic_second_half=mean_ic_second_half,
            min_tstat=min_tstat,
        ).values()
    )


def gate_checks(gate: SignalGate, min_tstat: float) -> dict[str, bool]:
    """`gate_conditions` for a gate evaluated under ADR 0011."""
    return gate_conditions(
        ic_tstat=gate.ic_tstat,
        net_return=gate.backtest_net_return,
        alpha=gate.alpha,
        mean_ic_first_half=gate.mean_ic_first_half,
        mean_ic_second_half=gate.mean_ic_second_half,
        min_tstat=min_tstat,
    )


@dataclass
class TopNStrategy:
    """Top `n` names by one signal's z-score, equal weight, rebalanced on the first
    trading day of each month (and on the first day of the backtest). Orders not
    filled, or not funded because sale proceeds have not settled, are sent again on
    the following days, highest rank first (issue #72)."""

    conn: duckdb.DuckDBPyConnection
    signal: str
    n: int
    settings: Settings
    _month: tuple[int, int] | None = field(default=None, init=False)
    _rebalancer: TargetRebalancer = field(init=False)

    def __post_init__(self) -> None:
        self._rebalancer = TargetRebalancer(self.settings, (f"{self.signal}{Z_SUFFIX}",))

    def decide(self, ctx: StrategyContext) -> Decision:
        month = (ctx.day.year, ctx.day.month)
        if month == self._month:
            return self._rebalancer.resume(ctx)
        self._month = month
        names = [t for t in ctx.universe.tickers if t != self.settings.market_proxy_ticker]
        if not names:
            return Decision()
        z = signals_at(self.conn, names, ctx.as_of, [self.signal], self.settings).z[self.signal]
        ranked = sorted((t for t in z if t in ctx.market.tickers), key=lambda t: (-z[t], t))
        top = ranked[: self.n]
        if not top:
            return Decision()
        weight = Decimal(1) / Decimal(len(top))
        return self._rebalancer.start(ctx, {t: weight for t in top})


# ---------------------------------------------------------------- collection


def default_window(
    conn: duckdb.DuckDBPyConnection, settings: Settings | None = None
) -> tuple[date, date]:
    """From the first proxy bar plus the residual-momentum window, to the day before
    the holdout."""
    s = settings or get_settings()
    row = conn.execute(
        "SELECT min(date) FROM prices_raw WHERE ticker = ?", [s.market_proxy_ticker]
    ).fetchone()
    if row is None or row[0] is None:
        raise ValueError(f"no prices for the market proxy {s.market_proxy_ticker}")
    first: date = row[0]
    months = first.year * 12 + first.month - 1 + s.signal_resid_window_months
    start = date(months // 12, months % 12 + 1, 1)
    end = s.research_holdout_start - timedelta(days=1)
    if start >= end:
        raise ValueError(f"not enough history: window {start} to {end}")
    return start, end


def collect(
    conn: duckdb.DuckDBPyConnection,
    data: ResearchData,
    cfg: SignalReportConfig,
    s: Settings,
) -> tuple[list[CrossSection], set[str]]:
    """Cross-sections on every `step`-th trading day of the window."""
    proxy = s.market_proxy_ticker
    end_as_of = decision_time(cfg.end, s)
    calendar = [b.date for b in data.prices([proxy], cfg.start, cfg.end, end_as_of)]
    samples = list(range(0, max(len(calendar) - 1, 0), cfg.step))
    universes: dict[date, Universe] = {}
    per_sample: list[tuple[int, Universe]] = []
    for i in samples:
        as_of = decision_time(calendar[i], s)
        key = rebalance_date(as_of)
        if key not in universes:
            universes[key] = data.universe(as_of)
        per_sample.append((i, universes[key]))
    tickers = sorted({t for u in universes.values() for t in u.tickers} - {proxy})
    adj = {
        (b.ticker, b.date): b
        for b in data.prices(tickers, cfg.start, cfg.end, end_as_of, adjusted=True)
    }
    sections: list[CrossSection] = []
    backfilled: set[str] = set()
    for i, universe in per_sample:
        day = calendar[i]
        names = [t for t in universe.tickers if t != proxy]
        if len(names) < cfg.min_names:
            continue
        sig = signals_at(conn, names, decision_time(day, s), cfg.signals, s)
        backfilled.update(sig.backfilled)
        forward: dict[int, dict[str, float]] = {}
        for h in cfg.horizons:
            if i + h >= len(calendar):
                continue
            entry, exit_ = calendar[i + 1], calendar[i + h]
            rets: dict[str, float] = {}
            for t in names:
                a, b = adj.get((t, entry)), adj.get((t, exit_))
                if a is not None and b is not None:
                    rets[t] = float(b.close / a.open) - 1
            forward[h] = rets
        sections.append(CrossSection(day=day, signals=sig.z, forward=forward, sectors=sig.sectors))
        log.info("signal_ic_sample", day=day.isoformat(), names=len(names))
    return sections, backfilled


def analyse_all(sections: Sequence[CrossSection], cfg: SignalReportConfig) -> tuple[SignalIc, ...]:
    """IC results for every signal in `cfg`."""
    return tuple(
        analyse(
            sections,
            name,
            cfg.horizons,
            step=cfg.step,
            min_names=cfg.min_names,
            min_sector_names=cfg.min_sector_names,
        )
        for name in cfg.signals
    )


def ic_metrics(results: Sequence[SignalIc]) -> dict[str, Any]:
    """The metrics logged with an IC trial: signal -> horizon -> statistics."""
    return {r.signal: {str(h): st.model_dump() for h, st in r.by_horizon.items()} for r in results}


# ---------------------------------------------------------------- report


def run_signal_report(
    conn: duckdb.DuckDBPyConnection,
    cfg: SignalReportConfig,
    *,
    settings: Settings | None = None,
    now: datetime | None = None,
    code_commit: str | None = None,
    exploratory: bool = False,
) -> SignalReport:
    """Compute the IC report, run the gate backtests and store the gate results. The
    report is marked reproducible only for a clean commit and a run that is not
    `exploratory`."""
    code_commit = code_commit or current_commit()
    s = settings or get_settings()
    now = now or datetime.now(UTC)
    if cfg.gate_horizon not in cfg.horizons:
        raise ValueError("gate_horizon must be one of the horizons")
    data = ResearchData(conn, settings=s)
    sections, backfilled = collect(conn, data, cfg, s)
    results = analyse_all(sections, cfg)
    record = {
        **cfg.record(),
        "settings": settings_snapshot(s, (*SIGNAL_SETTINGS, "universe_", "backtest_decision_")),
    }
    trial = record_trial(
        conn,
        record,
        ic_metrics(results),
        cfg.start,
        cfg.end,
        family=IC_FAMILY,
        n_obs=len(sections),
        code_commit=code_commit,
        now=now,
        settings=s,
    )
    gates = []
    alpha_intervals: dict[str, Interval | None] = {}
    backtests: dict[str, BacktestResult] = {}
    for r in results:
        bt = run_backtest(
            conn,
            TopNStrategy(conn, r.signal, cfg.gate_top_n, s),
            BacktestConfig(
                strategy=f"{GATE_PREFIX}{r.signal}",
                params={
                    "signal": r.signal,
                    "top_n": cfg.gate_top_n,
                    "rebalance": "monthly",
                    "unfinished_orders": "carried",
                },
                start=cfg.start,
                end=cfg.end,
                family=GATE_FAMILY,
                strategy_settings=SIGNAL_SETTINGS,
            ),
            data=data,
            settings=s,
            code_commit=code_commit,
            now=now,
        )
        stat = r.by_horizon[cfg.gate_horizon]
        net = bt.metrics.total_return
        first_half, second_half = half_window_ics(r.series, cfg.gate_horizon)
        passed = passes_gate(
            ic_tstat=stat.tstat,
            net_return=net,
            alpha=bt.metrics.alpha,
            mean_ic_first_half=first_half,
            mean_ic_second_half=second_half,
            min_tstat=cfg.gate_min_tstat,
        )
        alpha_intervals[r.signal] = bt.metrics.alpha_ci
        backtests[r.signal] = bt
        gate = SignalGate(
            gate_id=str(uuid.uuid4()),
            signal=r.signal,
            evaluated_at=now,
            window_start=cfg.start,
            window_end=cfg.end,
            horizon_days=cfg.gate_horizon,
            mean_ic=stat.mean_ic,
            ic_tstat=stat.tstat,
            n_dates=stat.n_dates,
            backtest_net_return=net,
            backtest_trial_id=bt.trial_id,
            passed=passed,
            config_hash=config_hash(record),
            alpha=bt.metrics.alpha,
            alpha_tstat=bt.metrics.alpha_tstat,
            mean_ic_first_half=first_half,
            mean_ic_second_half=second_half,
        )
        record_gate(conn, gate)
        gates.append(gate)
    deflated = {name: _deflate(conn, bt) for name, bt in backtests.items()}
    caveats = [
        "Signals are the standardised z-scores the alpha model uses; sector-neutral "
        "where design 10.1 says so.",
        "Forward returns run from the next open to the close h trading days on, from "
        "adjusted prices. The universe is rebuilt from stored prices only, so tickers "
        "that were never loaded are missing (survivorship bias, ADR 0010). It distorts "
        "ICs in a direction that depends on the signal, and gate backtest returns are "
        "upper bounds.",
        "Gate backtests apply the default cost model and no risk engine.",
    ]
    if backfilled:
        caveats.append(
            f"Sectors filled from a later snapshot (ADR 0008) for {len(backfilled)} tickers."
        )
    note = correction_note(conn, sorted(_window_tickers(sections)), cfg.start, cfg.end)
    if note:
        caveats.append(note)
    return SignalReport(
        config=record,
        trial_id=trial.trial_id,
        code_commit=trial.code_commit,
        data_fingerprint=trial.data_fingerprint,
        reproducible=is_clean_commit(trial.code_commit) and not exploratory,
        evaluated_at=now,
        sample_dates=len(sections),
        results=results,
        gates=tuple(gates),
        alpha_intervals=alpha_intervals,
        confidence_level=s.confidence_level,
        deflated_sharpes=deflated,
        backfilled_sectors=tuple(sorted(backfilled)),
        caveats=tuple(caveats),
    )


def _deflate(conn: duckdb.DuckDBPyConnection, bt: BacktestResult) -> DeflatedSharpe | None:
    """Deflated Sharpe of one gate backtest against every gate trial, stored with it.
    Call it once all backtests of the run are logged. None without a Sharpe ratio."""
    if bt.metrics.sharpe is None:
        return None
    returns = m.daily_returns([float(p.equity) for p in bt.equity])
    value, n_trials = family_deflated_sharpe(conn, GATE_FAMILY, returns)
    store_deflated_sharpe(conn, bt.trial_id, value, n_trials)
    return DeflatedSharpe(value=value, n_trials=n_trials)


def _window_tickers(sections: Sequence[CrossSection]) -> set[str]:
    return {t for cs in sections for by_ticker in cs.signals.values() for t in by_ticker}


def _fmt(value: float | None, digits: int = 3) -> str:
    return "n/a" if value is None else f"{value:.{digits}f}"


def _result(ok: bool) -> str:
    return "pass" if ok else "fail"


def _condition_rows(report: SignalReport, gate: SignalGate) -> list[str]:
    min_tstat: float = report.config["gate_min_tstat"]
    ci = report.alpha_intervals.get(gate.signal)
    interval = "n/a" if ci is None else f"{_fmt(ci.low, 4)} to {_fmt(ci.high, 4)}"
    alpha = (
        f"{_fmt(gate.alpha, 4)} (t {_fmt(gate.alpha_tstat, 2)}; "
        f"{report.confidence_level:.0%} interval {interval})"
    )
    shown = {
        "ic_tstat": (
            f"{gate.horizon_days}-day rank IC, Newey-West t",
            _fmt(gate.ic_tstat, 2),
            f"at least {min_tstat}",
        ),
        "net_return": ("Net return after costs", _fmt(gate.backtest_net_return, 4), "above 0"),
        "alpha": ("Annualised alpha after costs", alpha, "above 0"),
        "mean_ic_first_half": (
            "Mean IC, first half",
            _fmt(gate.mean_ic_first_half, 4),
            "above 0",
        ),
        "mean_ic_second_half": (
            "Mean IC, second half",
            _fmt(gate.mean_ic_second_half, 4),
            "above 0",
        ),
    }
    rows = []
    for name, ok in gate_checks(gate, min_tstat).items():
        label, value, needed = shown[name]
        rows.append(f"| `{gate.signal}` | {label} | {value} | {needed} | {_result(ok)} |")
    return rows


def render_markdown(report: SignalReport) -> str:
    cfg = report.config
    horizons: list[int] = list(cfg["horizons"])
    lines = [
        "# Signal research report",
        "",
        f"- Window: {cfg['start']} to {cfg['end']}, sampled every {cfg['step']} trading "
        f"days ({report.sample_dates} dates)",
        f"- Evaluated: {report.evaluated_at.isoformat()}; trial `{report.trial_id}`",
        f"- Code: `{report.code_commit}`; data: `{report.data_fingerprint}`",
        (
            f"- Reproduce: `uv run trader-reproduce {report.trial_id}`"
            if report.reproducible
            else "- **Exploratory run: not reproducible.** Do not cite these results."
        ),
        f"- Gate: Newey-West t >= {cfg['gate_min_tstat']} at {cfg['gate_horizon']} days, "
        "a positive mean IC in each half of the dates, and a positive net return and "
        f"alpha for the top {cfg['gate_top_n']} names, equal weight, monthly (ADR 0011)",
        "",
        "## Gate (FR-SIG-8)",
        "",
        "| Signal | Horizon | Mean IC | Dates | Gate |",
        "| --- | --- | --- | --- | --- |",
    ]
    for g in report.gates:
        lines.append(
            f"| `{g.signal}` | {g.horizon_days} | {_fmt(g.mean_ic, 4)} | {g.n_dates} "
            f"| {_result(g.passed)} |"
        )
    lines += [
        "",
        "### Conditions",
        "",
        "Every condition must pass. The alpha condition uses the point estimate; its "
        "t-statistic and interval are for information.",
        "",
        "| Signal | Condition | Value | Needed | Result |",
        "| --- | --- | --- | --- | --- |",
    ]
    for g in report.gates:
        lines += _condition_rows(report, g)
    lines += [
        "",
        "### Deflated Sharpe ratio",
        "",
        "The probability that the true Sharpe ratio beats the best expected from this many "
        "unskilled trials. All signal gate backtests are counted together. Reported only; "
        "it is not a gate condition.",
        "",
        "| Signal | Deflated Sharpe | Trials |",
        "| --- | --- | --- |",
    ]
    for g in report.gates:
        d = report.deflated_sharpes.get(g.signal)
        lines.append(
            f"| `{g.signal}` | {_fmt(d.value if d else None)} | {d.n_trials if d else 'n/a'} |"
        )
    head = " | ".join(f"{h}d mean IC (t)" for h in horizons)
    lines += [
        "",
        "## Rank IC by horizon (FR-EVAL-5)",
        "",
        f"| Signal | {head} | Turnover |",
        "| --- | " + "--- | " * len(horizons) + "--- |",
    ]

    def cell(st: Any) -> str:
        return f"{_fmt(st.mean_ic, 4)} ({_fmt(st.tstat, 2)})"

    for r in report.results:
        cells = " | ".join(cell(r.by_horizon[h]) for h in horizons)
        lines.append(f"| `{r.signal}` | {cells} | {_fmt(r.turnover)} |")
    for title, attr in (("year", "by_year"), ("sector", "by_sector")):
        lines += ["", f"## Rank IC by {title}", ""]
        for r in report.results:
            rows = getattr(r, attr)
            lines += [
                f"### `{r.signal}`",
                "",
                f"| {title.capitalize()} | {head} |",
                "| --- | " + "--- | " * len(horizons),
            ]
            if not rows:
                lines.append(f"| none | {' | '.join('n/a' for _ in horizons)} |")
            for key, by_h in rows.items():
                cells = " | ".join(cell(by_h[h]) if h in by_h else "n/a" for h in horizons)
                lines.append(f"| {key} | {cells} |")
            lines.append("")
    lines += ["## Caveats", ""] + [f"- {c}" for c in report.caveats]
    return "\n".join(lines).rstrip() + "\n"


def write_report(report: SignalReport, directory: Path) -> list[Path]:
    """`report.md`, `summary.json` and CSVs of the IC series, IC by year and by
    sector, and the gate results."""
    directory.mkdir(parents=True, exist_ok=True)
    paths = []

    def write_csv(name: str, header: list[str], rows: list[list[Any]]) -> None:
        path = directory / name
        with path.open("w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(header)
            w.writerows(rows)
        paths.append(path)

    md = directory / "report.md"
    md.write_text(render_markdown(report))
    paths.append(md)
    summary = directory / "summary.json"
    summary.write_text(
        json.dumps(report.model_dump(mode="json", exclude={"results"}), indent=2) + "\n"
    )
    paths.append(summary)
    write_csv(
        "ic_series.csv",
        ["signal", "date", "horizon", "ic"],
        [[r.signal, p.day.isoformat(), p.horizon, p.ic] for r in report.results for p in r.series],
    )
    for name, attr in (("ic_by_year.csv", "by_year"), ("ic_by_sector.csv", "by_sector")):
        rows = [
            [r.signal, key, h, st.mean_ic, st.tstat, st.n_dates]
            for r in report.results
            for key, by_h in getattr(r, attr).items()
            for h, st in by_h.items()
        ]
        write_csv(name, ["signal", attr[3:], "horizon", "mean_ic", "tstat", "n_dates"], rows)
    write_csv(
        "ic_summary.csv",
        ["signal", "horizon", "mean_ic", "tstat", "n_dates", "turnover"],
        [
            [r.signal, h, st.mean_ic, st.tstat, st.n_dates, r.turnover]
            for r in report.results
            for h, st in r.by_horizon.items()
        ],
    )
    write_csv(
        "gates.csv",
        list(SignalGate.model_fields),
        [list(g.model_dump(mode="json").values()) for g in report.gates],
    )
    return paths


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="trader-signal-report", description="Signal IC report and signal gate"
    )
    p.add_argument("--start", type=date.fromisoformat, help="first sample date")
    p.add_argument("--end", type=date.fromisoformat, help="last date (before the holdout)")
    p.add_argument("--step", type=int, help="trading days between samples")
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
        start, end = args.start, args.end
        if start is None or end is None:
            default_start, default_end = default_window(conn, s)
            start, end = start or default_start, end or default_end
        cfg = SignalReportConfig.from_settings(start, end, args.step, settings=s)
        report = run_signal_report(
            conn, cfg, settings=s, code_commit=commit, exploratory=args.exploratory
        )
    finally:
        conn.close()
    out = args.out or REPORT_ROOT / report.evaluated_at.date().isoformat()
    write_report(report, out)
    for g in report.gates:
        print(
            f"{g.signal}: t={_fmt(g.ic_tstat, 2)} net={_fmt(g.backtest_net_return, 4)} "
            f"alpha={_fmt(g.alpha, 4)} ic_halves={_fmt(g.mean_ic_first_half, 4)}/"
            f"{_fmt(g.mean_ic_second_half, 4)} passed={g.passed}"
        )
    print(f"Report written to {out / 'report.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
