"""Load the alpha model's inputs from the store and run it walk-forward (issue #22).

With `trader.signals.inputs`, this is the only I/O in `trader.signals`. The maths
lives in `trader.signals.alpha`.

IC observations are taken on the first trading day of each month (the market
proxy's calendar), from the first month with a full residual-momentum window. For
sample day `s` (index `i` in the calendar) the forward return runs from the open on
`calendar[i + 1]` to the close on `calendar[i + h]`, as in the signal report
(`trader.backtest.ic`). Z-scores come from `compute_quant_signals` at the decision
time on `s`, for the point-in-time universe at that time.

    model = AlphaModel(conn, settings=s)              # backtests: require_gate=False
    scores = model.scores_at(as_of, quant_signals)    # refits when due
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime

import duckdb

from config.settings import Settings, get_settings
from trader.data.accessors import MARKET_TZ, get_prices, get_universe
from trader.data.alpha_models import record_fit
from trader.data.signal_gates import latest_gate
from trader.observability.logging import get_logger
from trader.schemas import AlphaModelFit, AlphaScore, QuantSignal
from trader.signals.alpha import (
    AlphaParams,
    IcObservation,
    cross_section_ics,
    fit_alpha,
    local_date,
    refit_due,
    score_alpha,
)
from trader.signals.compute import Z_SUFFIX, compute_quant_signals
from trader.signals.inputs import load_signal_inputs
from trader.signals.params import SignalParams

log = get_logger(__name__)


def decision_at(day: date, settings: Settings) -> datetime:
    """The decision time on `day` (BACKTEST_DECISION_TIME, Sydney)."""
    return datetime.combine(day, settings.backtest_decision_time, tzinfo=MARKET_TZ)


def gated_features(
    conn: duckdb.DuckDBPyConnection, features: Sequence[str], as_of: datetime
) -> tuple[str, ...]:
    """The features whose signal gate result in force at `as_of` passed (design 10.5)."""
    kept: list[str] = []
    for f in features:
        gate = latest_gate(conn, f, as_of)
        if gate is not None and gate.passed:
            kept.append(f)
    return tuple(kept)


def trading_calendar(
    conn: duckdb.DuckDBPyConnection, as_of: datetime, settings: Settings
) -> list[date]:
    """Market-proxy trading days known at `as_of`, from the first IC sample month."""
    proxy = settings.market_proxy_ticker
    row = conn.execute(
        "SELECT min(date) FROM prices_adj WHERE ticker = ? AND available_at <= ?",
        [proxy, as_of],
    ).fetchone()
    if row is None or row[0] is None:
        raise ValueError(f"no prices for the market proxy {proxy} by {as_of.isoformat()}")
    first: date = row[0]
    months = first.year * 12 + first.month - 1 + settings.signal_resid_window_months
    start = date(months // 12, months % 12 + 1, 1)
    end = local_date(as_of)
    if start > end:
        return []
    return [b.date for b in get_prices(conn, [proxy], start, end, as_of, adjusted=True)]


def sample_indices(calendar: Sequence[date]) -> list[int]:
    """Indices of the first trading day of each month in `calendar`."""
    out: list[int] = []
    for i, d in enumerate(calendar):
        if i == 0 or (d.year, d.month) != (calendar[i - 1].year, calendar[i - 1].month):
            out.append(i)
    return out


def observations_for_sample(
    conn: duckdb.DuckDBPyConnection,
    calendar: Sequence[date],
    i: int,
    as_of: datetime,
    params: AlphaParams,
    settings: Settings,
    *,
    backfill_sectors: bool,
) -> list[IcObservation]:
    """IC observations of `params.features` on sample day `calendar[i]`. Prices for
    the forward return are those known at `as_of`; the caller ensures the window
    ended before it."""
    h = params.horizon_days
    day, entry, exit_ = calendar[i], calendar[i + 1], calendar[i + h]
    sample_as_of = decision_at(day, settings)
    proxy = settings.market_proxy_ticker
    universe = get_universe(
        conn,
        sample_as_of,
        size=settings.universe_size,
        lookback_months=settings.universe_lookback_months,
        min_observations=settings.universe_min_observations,
    )
    names = [t for t in universe.tickers if t != proxy]
    if len(names) < params.ic_min_names:
        return []
    inputs = load_signal_inputs(
        conn, names, sample_as_of, backfill_sectors=backfill_sectors, settings=settings
    )
    signals = compute_quant_signals(
        inputs.prices,
        inputs.market,
        inputs.sectors,
        sample_as_of,
        inputs.data_version,
        SignalParams.from_settings(settings),
    )
    wanted = {f + Z_SUFFIX: f for f in params.features}
    z: dict[str, dict[str, float]] = {f: {} for f in params.features}
    for sig in signals:
        feature = wanted.get(sig.name)
        if feature is not None:
            z[feature][sig.ticker] = sig.value
    bars = get_prices(conn, names, entry, exit_, as_of, adjusted=True)
    opens = {b.ticker: b.open for b in bars if b.date == entry}
    closes = {b.ticker: b.close for b in bars if b.date == exit_}
    forward = {t: float(closes[t] / opens[t]) - 1 for t in opens if t in closes}
    return cross_section_ics(day, exit_, z, forward, params.features, params.ic_min_names)


def collect_ic_observations(
    conn: duckdb.DuckDBPyConnection,
    as_of: datetime,
    params: AlphaParams,
    settings: Settings,
    *,
    known: dict[date, list[IcObservation]] | None = None,
    backfill_sectors: bool = False,
) -> dict[date, list[IcObservation]]:
    """IC observations by sample day for every sample whose return window ended
    before `as_of`'s date (the embargo). Samples already in `known` are reused, and
    `known` is updated in place when given."""
    cache = known if known is not None else {}
    t = local_date(as_of)
    calendar = trading_calendar(conn, as_of, settings)
    h = params.horizon_days
    out: dict[date, list[IcObservation]] = {}
    for i in sample_indices(calendar):
        if i + h >= len(calendar) or calendar[i + h] >= t:
            continue
        day = calendar[i]
        if day not in cache:
            cache[day] = observations_for_sample(
                conn, calendar, i, as_of, params, settings, backfill_sectors=backfill_sectors
            )
        out[day] = cache[day]
    return out


@dataclass
class AlphaModel:
    """The alpha model run walk-forward over decision times in increasing order.

    Refits when due (quarterly); between refits the last fit is used. Observations
    are cached by sample day. `require_gate` (live runs) drops features whose gate
    has not passed at the fit time; backtests use ALPHA_FEATURES as configured
    (issue #22, question 1). With `store`, each fit is recorded in `alpha_models`.
    """

    conn: duckdb.DuckDBPyConnection
    settings: Settings = field(default_factory=get_settings)
    params: AlphaParams | None = None
    require_gate: bool = False
    backfill_sectors: bool = False
    store: bool = True
    fit: AlphaModelFit | None = field(default=None, init=False)
    fits: list[AlphaModelFit] = field(default_factory=list, init=False)
    _last_attempt: datetime | None = field(default=None, init=False)
    _cache: dict[date, list[IcObservation]] = field(default_factory=dict, init=False)

    def __post_init__(self) -> None:
        if self.params is None:
            self.params = AlphaParams.from_settings(self.settings)

    def _params_at(self, as_of: datetime) -> AlphaParams | None:
        assert self.params is not None
        if not self.require_gate:
            return self.params
        features = gated_features(self.conn, self.params.features, as_of)
        if not features:
            return None
        return replace(self.params, features=features)

    def fit_at(self, as_of: datetime) -> AlphaModelFit | None:
        """The fit in force at `as_of`, refitting first if one is due."""
        assert self.params is not None
        if self._last_attempt is not None and as_of < self._last_attempt:
            raise ValueError("decision times must not go backwards")
        if not refit_due(self._last_attempt, as_of, self.params.refit_months):
            return self.fit
        self._last_attempt = as_of
        params = self._params_at(as_of)
        if params is None:
            log.info("alpha_no_gated_features", as_of=as_of.isoformat())
            self.fit = None
            return None
        # Observations cover every configured feature, so the cache stays valid when
        # the gated set changes; the fit uses only `params.features`.
        obs = collect_ic_observations(
            self.conn,
            as_of,
            self.params,
            self.settings,
            known=self._cache,
            backfill_sectors=self.backfill_sectors,
        )
        fit = fit_alpha((o for v in obs.values() for o in v), as_of, params)
        if fit is None:
            log.info("alpha_fit_skipped", as_of=as_of.isoformat(), samples=len(obs))
            self.fit = None
            return None
        if self.store:
            record_fit(self.conn, fit)
        self.fit = fit
        self.fits.append(fit)
        log.info("alpha_fit", as_of=as_of.isoformat(), version=fit.version, weights=fit.weights)
        return fit

    def scores_at(self, as_of: datetime, signals: Sequence[QuantSignal]) -> list[AlphaScore]:
        """Alpha scores at `as_of`, or none before the first valid fit."""
        fit = self.fit_at(as_of)
        return [] if fit is None else score_alpha(fit, signals, as_of)
