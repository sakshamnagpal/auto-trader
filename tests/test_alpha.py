"""Alpha model with walk-forward weights (issue #22; FR-SIG-7, design 10.4)."""

from __future__ import annotations

import math
from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb
import numpy as np
import pytest
from pydantic import ValidationError

from config.settings import Settings
from trader.data.alpha_models import fits, latest_fit, record_fit, record_scores, scores_at
from trader.data.signal_gates import record_gate
from trader.data.store import connect, migrate
from trader.research.stats import spearman as research_spearman
from trader.schemas import AlphaModelFit, QuantSignal, SignalGate
from trader.signals.alpha import (
    AlphaParams,
    IcObservation,
    cross_section_ics,
    embargoed,
    fit_alpha,
    refit_boundary,
    refit_due,
    score_alpha,
    shrunk_weights,
)
from trader.signals.alpha_inputs import (
    AlphaModel,
    collect_ic_observations,
    decision_at,
    gated_features,
    sample_indices,
    trading_calendar,
)
from trader.signals.rank import spearman

SYDNEY = ZoneInfo("Australia/Sydney")
NOW = datetime(2026, 12, 24, tzinfo=UTC)


def at(d: date) -> datetime:
    return datetime.combine(d, time(17, 30), tzinfo=SYDNEY)


def obs(feature: str, ics: list[float], start: date = date(2015, 1, 1)) -> list[IcObservation]:
    """Monthly observations, one per month from `start`, exiting 30 days later."""
    out = []
    for k, ic in enumerate(ics):
        m = start.year * 12 + start.month - 1 + k
        s = date(m // 12, m % 12 + 1, 1)
        out.append(IcObservation(sample=s, exit=s + timedelta(days=30), feature=feature, ic=ic))
    return out


P = AlphaParams(features=("a", "b", "c"), kappa=0.5, min_obs=3, horizon_days=21)


# ---------------------------------------------------------------- weights


def test_spearman_is_shared_with_research() -> None:
    assert research_spearman is spearman


def test_weights_are_ic_weighted_and_shrunk_toward_equal() -> None:
    # IC a = 0.03, b = 0.01, c = -0.02. IC weights over positives: a 0.75, b 0.25.
    # Two active features: w = 0.5 x IC weight + 0.5 / 2.
    w = shrunk_weights({"a": 0.03, "b": 0.01, "c": -0.02}, 0.5)
    assert w["a"] == pytest.approx(0.625)
    assert w["b"] == pytest.approx(0.375)
    assert w["c"] == 0.0
    assert math.fsum(w.values()) == pytest.approx(1.0)


def test_kappa_extremes() -> None:
    ic = {"a": 0.03, "b": 0.01}
    assert shrunk_weights(ic, 0.0) == pytest.approx({"a": 0.75, "b": 0.25})
    assert shrunk_weights(ic, 1.0) == pytest.approx({"a": 0.5, "b": 0.5})


def test_non_positive_ic_gets_zero_weight() -> None:
    assert shrunk_weights({"a": 0.0, "b": -0.01, "c": 0.02}, 0.5) == pytest.approx(
        {"a": 0.0, "b": 0.0, "c": 1.0}
    )


def test_no_positive_ic_means_all_zero_weights_and_a_stored_fit() -> None:
    observations = obs("a", [-0.01] * 4) + obs("b", [0.0] * 4)
    fit = fit_alpha(observations, at(date(2016, 1, 4)), P)
    assert fit is not None
    assert fit.weights == {"a": 0.0, "b": 0.0, "c": 0.0}
    assert fit.active() == ()


def test_fit_from_observations() -> None:
    observations = obs("a", [0.02, 0.04, 0.03]) + obs("b", [0.01, 0.01, 0.01])
    observations += obs("c", [-0.05, 0.01, -0.02])
    fit = fit_alpha(observations, at(date(2016, 1, 4)), P)
    assert fit is not None
    assert fit.mean_ic["a"] == pytest.approx(0.03)
    assert fit.n_obs == {"a": 3, "b": 3, "c": 3}
    assert fit.weights == pytest.approx({"a": 0.625, "b": 0.375, "c": 0.0})
    assert fit.version.startswith("alpha-2016-01-04-")
    assert fit.config_hash == P.config_hash()
    assert fit.first_sample == date(2015, 1, 1) and fit.last_sample == date(2015, 3, 1)


def test_feature_short_of_min_obs_has_no_ic_and_no_weight() -> None:
    observations = obs("a", [0.02, 0.02, 0.02]) + obs("b", [0.05, 0.05])
    fit = fit_alpha(observations, at(date(2016, 1, 4)), P)
    assert fit is not None
    assert fit.mean_ic["b"] is None and fit.weights["b"] == 0.0
    assert fit.weights["a"] == pytest.approx(1.0)


def test_no_fit_until_a_feature_has_min_obs() -> None:
    assert fit_alpha(obs("a", [0.02, 0.02]), at(date(2016, 1, 4)), P) is None


def test_fit_version_is_deterministic() -> None:
    observations = obs("a", [0.02, 0.04, 0.03])
    one = fit_alpha(observations, at(date(2016, 1, 4)), P)
    two = fit_alpha(list(reversed(observations)), at(date(2016, 1, 4)), P)
    assert one is not None and two is not None and one.version == two.version


# ---------------------------------------------------------------- embargo


def test_embargo_drops_observations_whose_window_has_not_ended() -> None:
    t = at(date(2016, 3, 1))
    before = IcObservation(date(2016, 1, 4), date(2016, 2, 29), "a", 0.01)
    on_t = IcObservation(date(2016, 1, 29), date(2016, 3, 1), "a", 0.9)
    after = IcObservation(date(2016, 2, 1), date(2016, 3, 2), "a", 0.9)
    assert embargoed([before, on_t, after], t) == [before]


def test_embargo_changes_the_fit() -> None:
    t = at(date(2016, 1, 4))
    base = obs("a", [0.02, 0.02, 0.02]) + obs("b", [0.02, 0.02, 0.02])
    leaky = IcObservation(date(2015, 12, 1), date(2016, 1, 4), "a", 0.9)  # exits on t
    clean = fit_alpha(base, t, P)
    with_leak = fit_alpha([*base, leaky], t, P)
    assert clean is not None and with_leak is not None
    assert with_leak.weights == clean.weights
    assert with_leak.n_obs == clean.n_obs
    later = fit_alpha([*base, leaky], at(date(2016, 1, 5)), P)
    assert later is not None and later.n_obs["a"] == 4


def test_fit_requires_aware_as_of() -> None:
    with pytest.raises(ValueError):
        fit_alpha(obs("a", [0.02] * 3), datetime(2016, 1, 4), P)  # noqa: DTZ001


# ---------------------------------------------------------------- refit schedule


@pytest.mark.parametrize(
    ("day", "boundary"),
    [
        (date(2016, 1, 4), date(2016, 1, 1)),
        (date(2016, 3, 31), date(2016, 1, 1)),
        (date(2016, 4, 1), date(2016, 4, 1)),
        (date(2016, 12, 30), date(2016, 10, 1)),
    ],
)
def test_refit_boundary(day: date, boundary: date) -> None:
    assert refit_boundary(at(day), (1, 4, 7, 10)) == boundary
    assert refit_boundary(at(date(2016, 2, 1)), (4, 10)) == date(2015, 10, 1)


def test_refit_due_quarterly() -> None:
    months = (1, 4, 7, 10)
    assert refit_due(None, at(date(2016, 2, 10)), months)
    last = at(date(2016, 2, 10))
    assert not refit_due(last, at(date(2016, 3, 31)), months)
    assert refit_due(last, at(date(2016, 4, 1)), months)
    assert refit_due(last, at(date(2016, 4, 4)), months)


def test_settings_parse_comma_lists(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALPHA_FEATURES", "low_vol, rev_5d")
    monkeypatch.setenv("ALPHA_REFIT_MONTHS", "10,1,4,7")
    s = Settings()
    assert s.alpha_features == ("low_vol", "rev_5d")
    assert s.alpha_refit_months == (1, 4, 7, 10)
    assert AlphaParams.from_settings(s).features == ("low_vol", "rev_5d")
    with pytest.raises(ValidationError):
        Settings(alpha_refit_months=(13,))
    with pytest.raises(ValidationError):
        Settings(alpha_features=("a", "a"))


def test_default_settings() -> None:
    s = Settings()
    assert s.alpha_features == ("resid_mom_12_1", "low_vol")
    assert (s.alpha_kappa, s.alpha_min_ic_obs, s.alpha_ic_horizon_days) == (0.5, 36, 21)
    assert s.alpha_refit_months == (1, 4, 7, 10)


# ---------------------------------------------------------------- scoring


def _z(name: str, ticker: str, value: float, as_of: datetime) -> QuantSignal:
    return QuantSignal(
        signal_id=f"{name}:{ticker}:{as_of.isoformat()}",
        ticker=ticker,
        as_of=as_of,
        name=name,
        value=value,
        source_ids=("prices_adj@x",),
    )


def _fit(weights: dict[str, float]) -> AlphaModelFit:
    return AlphaModelFit(
        version="alpha-test",
        as_of=at(date(2016, 1, 4)),
        features=tuple(weights),
        weights=weights,
        mean_ic={f: 0.01 for f in weights},
        n_obs={f: 36 for f in weights},
        kappa=0.5,
        horizon_days=21,
        min_obs=36,
        config_hash="h",
    )


def test_scores_record_version_and_contributions() -> None:
    t = at(date(2016, 2, 1))
    fit = _fit({"a": 0.625, "b": 0.375})
    signals = [
        _z("a.z", "BHP", 1.0, t),
        _z("b.z", "BHP", -2.0, t),
        _z("a.z", "CBA", 0.5, t),  # no b.z: counts as 0
        _z("a", "BHP", 99.0, t),  # raw value, not a z-score: ignored
        _z("rev_5d.z", "WBC", 3.0, t),  # not a feature: WBC not scored
    ]
    scores = {s.ticker: s for s in score_alpha(fit, signals, t)}
    assert set(scores) == {"BHP", "CBA"}
    bhp = scores["BHP"]
    assert bhp.model_version == "alpha-test"
    assert bhp.contributions == pytest.approx({"a": 0.625, "b": -0.75})
    assert bhp.score == pytest.approx(-0.125)
    assert bhp.signal_ids == (f"a.z:BHP:{t.isoformat()}", f"b.z:BHP:{t.isoformat()}")
    assert scores["CBA"].contributions == pytest.approx({"a": 0.3125, "b": 0.0})


def test_zero_weight_fit_scores_zero() -> None:
    t = at(date(2016, 2, 1))
    scores = score_alpha(_fit({"a": 0.0}), [_z("a.z", "BHP", 2.0, t)], t)
    assert scores[0].score == 0.0


def test_fit_contract_validation() -> None:
    with pytest.raises(ValidationError):
        _fit({"a": 0.5, "b": 0.2})  # sums to 0.7
    with pytest.raises(ValidationError):
        _fit({"a": 1.5, "b": -0.5})


def test_cross_section_ics() -> None:
    z = {"a": {"X": 1.0, "Y": 2.0, "Z": 3.0}, "b": {"X": 1.0}}
    fwd = {"X": 0.01, "Y": 0.02, "Z": 0.03}
    out = cross_section_ics(date(2016, 1, 4), date(2016, 2, 2), z, fwd, ("a", "b"), 3)
    assert [(o.feature, o.ic) for o in out] == [("a", pytest.approx(1.0))]


# ---------------------------------------------------------------- storage


@pytest.fixture
def empty() -> Iterator[duckdb.DuckDBPyConnection]:
    c = connect(Path(":memory:"))
    migrate(c)
    yield c
    c.close()


def test_fits_are_stored_and_read_point_in_time(empty: duckdb.DuckDBPyConnection) -> None:
    first = fit_alpha(obs("a", [0.02, 0.03, 0.04]), at(date(2016, 1, 4)), P)
    second = fit_alpha(obs("a", [0.02, 0.03, 0.04, -0.5]), at(date(2016, 4, 1)), P)
    assert first is not None and second is not None
    record_fit(empty, first, now=NOW)
    record_fit(empty, first, now=NOW)  # same version: no-op
    record_fit(empty, second, now=NOW)
    assert [f.version for f in fits(empty)] == [first.version, second.version]
    assert latest_fit(empty, at(date(2015, 12, 31))) is None
    assert latest_fit(empty, at(date(2016, 3, 1))) == first
    assert latest_fit(empty, at(date(2016, 5, 1))) == second
    assert latest_fit(empty, at(date(2016, 5, 1)), config_hash="other") is None


def test_scores_are_stored(empty: duckdb.DuckDBPyConnection) -> None:
    t = at(date(2016, 2, 1))
    scores = score_alpha(_fit({"a": 0.6, "b": 0.4}), [_z("a.z", "BHP", 1.0, t)], t)
    record_scores(empty, scores)
    record_scores(empty, scores)
    assert scores_at(empty, t) == scores


# ---------------------------------------------------------------- end to end

TICKERS = [f"T{i:02d}" for i in range(10)]
S = Settings(
    universe_size=12,
    universe_min_observations=5,
    signal_ic_min_names=5,
    signal_min_sector_peers=2,
    signal_resid_window_months=4,
    signal_resid_min_months=3,
    signal_low_vol_days=40,
    signal_mom_lookback_days=60,
    signal_mom_skip_days=5,
    alpha_features=("low_vol", "rev_5d"),
    alpha_min_ic_obs=3,
    alpha_ic_horizon_days=5,
)


def business_days(start: date, end: date) -> list[date]:
    out, d = [], start
    while d <= end:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


DAYS = business_days(date(2023, 1, 2), date(2024, 6, 28))


def seed_market(conn: duckdb.DuckDBPyConnection) -> None:
    rng = np.random.default_rng(7)
    rows = []
    for j, t in enumerate(["STW", *TICKERS]):
        price = 20.0 + j
        for d in DAYS:
            o = price
            price = max(1.0, price * (1 + rng.normal(0.0003, 0.015 + 0.002 * j)))
            avail = datetime.combine(d, time(17), tzinfo=SYDNEY).astimezone(UTC)
            hi, lo = max(o, price) * 1.01, min(o, price) * 0.99
            vals = [round(v, 4) for v in (o, hi, lo, price)]
            rows.append((t, d, *vals, 1_000_000 + 10_000 * j, avail))
    conn.executemany(
        "INSERT INTO prices_raw VALUES (?, ?, ?, ?, ?, ?, ?, 'test', ?, ?)",
        [(*r, r[-1]) for r in rows],
    )
    conn.executemany(
        "INSERT INTO prices_adj VALUES (?, ?, ?, ?, ?, ?, ?, 1.0, ?, ?)",
        [(*r, r[-1]) for r in rows],
    )
    for i, t in enumerate(TICKERS):
        conn.execute(
            "INSERT INTO sectors VALUES (?, ?, ?, NULL, 'test', ?, NULL)",
            [t, "Financials" if i < 5 else "Materials", date(2023, 1, 2), NOW],
        )


@pytest.fixture
def conn() -> Iterator[duckdb.DuckDBPyConnection]:
    c = connect(Path(":memory:"))
    migrate(c)
    seed_market(c)
    yield c
    c.close()


def test_samples_are_first_trading_days_of_months() -> None:
    cal = [date(2024, 1, 30), date(2024, 1, 31), date(2024, 2, 1), date(2024, 2, 2)]
    assert sample_indices(cal) == [0, 2]


def test_collected_observations_respect_the_embargo(conn: duckdb.DuckDBPyConnection) -> None:
    params = AlphaParams.from_settings(S)
    calendar = trading_calendar(conn, at(DAYS[-1]), S)
    assert calendar[0] == date(2023, 5, 1)  # first proxy month + 4-month window
    # Pick t as the exit day of the 2024-03 sample: that sample must be excluded.
    i = next(k for k in sample_indices(calendar) if calendar[k] == date(2024, 3, 1))
    t_day = calendar[i + params.horizon_days]
    observed = collect_ic_observations(conn, at(t_day), params, S, backfill_sectors=True)
    assert observed, "expected observations before t"
    assert date(2024, 3, 1) not in observed
    assert date(2024, 2, 1) in observed
    assert all(o.exit < t_day for v in observed.values() for o in v)
    one_day_later = collect_ic_observations(
        conn, at(calendar[i + params.horizon_days + 1]), params, S, backfill_sectors=True
    )
    assert date(2024, 3, 1) in one_day_later


@pytest.mark.parametrize(
    "change",
    [
        {"universe_size": 4},  # fewer than signal_ic_min_names
        {"universe_min_observations": 100},  # more bars than three months hold
        # 30 bars fit in the default three months, but not in one
        {"universe_min_observations": 30, "universe_lookback_months": 1},
    ],
)
def test_samples_use_the_universe_of_their_own_settings(
    conn: duckdb.DuckDBPyConnection, change: dict[str, int]
) -> None:
    """Issue #76: these came from the global settings instead."""
    params = AlphaParams.from_settings(S)
    t = at(date(2024, 4, 1))
    assert collect_ic_observations(conn, t, params, S)[date(2024, 2, 1)]
    changed = S.model_copy(update=change)
    assert collect_ic_observations(conn, t, params, changed)[date(2024, 2, 1)] == []


def test_fit_ignores_prices_after_the_embargo(conn: duckdb.DuckDBPyConnection) -> None:
    """t is the exit day of the 2024-03 sample. Changing every price dated on or after
    t leaves the fit at t unchanged, so no return window ending on t is used."""
    params = AlphaParams.from_settings(S)
    calendar = trading_calendar(conn, at(DAYS[-1]), S)
    i = next(k for k in sample_indices(calendar) if calendar[k] == date(2024, 3, 1))
    t_day = calendar[i + params.horizon_days]
    t = at(t_day)

    def fit() -> AlphaModelFit | None:
        observed = collect_ic_observations(conn, t, params, S)
        return fit_alpha((o for v in observed.values() for o in v), t, params)

    before = fit()
    # Scale tickers differently: a uniform change would leave rank ICs unchanged.
    conn.execute(
        "UPDATE prices_adj SET close = close * CASE WHEN ticker < 'T05' THEN 0.5 ELSE 2 END "
        "WHERE date >= ?",
        [t_day],
    )
    after = fit()
    assert before is not None and after is not None
    assert before.version == after.version


def test_walk_forward_refits_quarterly_and_stores_fits(conn: duckdb.DuckDBPyConnection) -> None:
    model = AlphaModel(conn, settings=S)
    days = [d for d in DAYS if date(2023, 11, 1) <= d <= date(2024, 6, 28)]
    attempts = []
    for d in days:
        before = model._last_attempt
        model.fit_at(at(d))
        if model._last_attempt != before:
            attempts.append(d)
    # First decision date, then the first decision date of each quarter.
    assert attempts == [date(2023, 11, 1), date(2024, 1, 1), date(2024, 4, 1)]
    assert model.fits, "expected at least one valid fit"
    assert [f.version for f in fits(conn)] == [f.version for f in model.fits]
    for f in model.fits:
        assert set(f.features) == {"low_vol", "rev_5d"}
        assert f.last_sample is not None and f.last_sample < f.as_of.date()
    with pytest.raises(ValueError):
        model.fit_at(at(date(2024, 1, 2)))


def test_walk_forward_scores_use_the_fit_in_force(conn: duckdb.DuckDBPyConnection) -> None:
    model = AlphaModel(conn, settings=S)
    t = at(date(2024, 4, 2))
    signals = [_z("low_vol.z", "T01", 1.0, t), _z("rev_5d.z", "T01", 1.0, t)]
    scores = model.scores_at(t, signals)
    assert model.fit is not None
    assert scores[0].model_version == model.fit.version
    assert scores[0].score == pytest.approx(sum(model.fit.weights.values()))


def test_no_scores_before_the_first_fit(conn: duckdb.DuckDBPyConnection) -> None:
    model = AlphaModel(conn, settings=S.model_copy(update={"alpha_min_ic_obs": 1000}))
    t = at(date(2024, 4, 2))
    assert model.scores_at(t, [_z("low_vol.z", "T01", 1.0, t)]) == []
    assert fits(conn) == []


def _gate(signal: str, passed: bool) -> SignalGate:
    return SignalGate(
        gate_id=f"g-{signal}",
        signal=signal,
        evaluated_at=datetime(2024, 1, 1, tzinfo=UTC),
        window_start=date(2023, 1, 1),
        window_end=date(2023, 12, 31),
        horizon_days=21,
        mean_ic=0.02,
        ic_tstat=2.5 if passed else 1.0,
        n_dates=12,
        backtest_net_return=0.1,
        backtest_trial_id="t",
        passed=passed,
        config_hash="h",
    )


def test_live_runs_drop_features_whose_gate_has_not_passed(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    record_gate(conn, _gate("low_vol", True))
    record_gate(conn, _gate("rev_5d", False))
    assert gated_features(conn, ("low_vol", "rev_5d"), at(date(2024, 4, 1))) == ("low_vol",)
    assert gated_features(conn, ("low_vol",), at(date(2023, 12, 1))) == ()  # not yet gated
    model = AlphaModel(conn, settings=S, require_gate=True)
    fit = model.fit_at(at(date(2024, 4, 1)))
    assert fit is not None and fit.features == ("low_vol",)
    early = AlphaModel(conn, settings=S, require_gate=True, store=False)
    assert early.fit_at(at(date(2023, 12, 1))) is None


def test_decision_time() -> None:
    assert decision_at(date(2024, 4, 1), S) == at(date(2024, 4, 1))
