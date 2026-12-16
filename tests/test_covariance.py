"""Shrunk covariance for portfolio construction (issue #19; design 11.1)."""

from __future__ import annotations

import math
from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb
import numpy as np
import pandas as pd
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from config.settings import Settings
from trader.data.store import connect, migrate
from trader.schemas import CovarianceEstimate
from trader.signals.covariance import (
    CovarianceParams,
    covariance,
    ledoit_wolf_constant_correlation,
    make_psd,
)
from trader.signals.inputs import covariance_at
from trader.signals.price_signals import ewma_vol

SYDNEY = ZoneInfo("Australia/Sydney")
P = CovarianceParams()


def business_days(start: date, n: int) -> list[date]:
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def panel(returns: np.ndarray, start: date = date(2023, 1, 2)) -> pd.DataFrame:
    """Price panel (tickers T0, T1, ...) whose daily returns are `returns` (T x N);
    NaN returns become missing bars."""
    t, n = returns.shape
    days = business_days(start, t + 1)
    prices = np.ones((t + 1, n)) * 50.0
    for k in range(t):
        step = np.where(np.isnan(returns[k]), 0.0, returns[k])
        prices[k + 1] = prices[k] * (1 + step)
    frame = pd.DataFrame(prices, index=days, columns=[f"T{i}" for i in range(n)])
    mask = np.vstack([np.zeros((1, n), bool), np.isnan(returns)])
    return frame.mask(mask)


def as_of_for(frame: pd.DataFrame) -> datetime:
    return datetime.combine(frame.index[-1], time(17, 30), tzinfo=SYDNEY)


def correlated(t: int, n: int, rho: float, seed: int, vol: float = 0.01) -> np.ndarray:
    rng = np.random.default_rng(seed)
    common = rng.normal(size=(t, 1))
    own = rng.normal(size=(t, n))
    return vol * (math.sqrt(rho) * common + math.sqrt(1 - rho) * own)


# ---------------------------------------------------------------- Ledoit-Wolf


def naive_lw(x: np.ndarray) -> tuple[float, np.ndarray]:
    """Ledoit and Wolf (2004) constant-correlation shrinkage written from the paper's
    formulas with explicit loops, to check the vectorised version."""
    t, n = x.shape
    y = x - x.mean(axis=0)
    s = y.T @ y / t
    sd = np.sqrt(np.diag(s))
    r = s / np.outer(sd, sd)
    r_bar = (r.sum() - n) / (n * (n - 1))
    f = r_bar * np.outer(sd, sd)
    np.fill_diagonal(f, np.diag(s))
    pi = np.zeros((n, n))
    for i in range(n):
        for j in range(n):
            pi[i, j] = np.mean((y[:, i] * y[:, j] - s[i, j]) ** 2)
    rho = np.trace(pi)
    for i in range(n):
        for j in range(n):
            if i == j:
                continue
            th_ii = np.mean((y[:, i] ** 2 - s[i, i]) * (y[:, i] * y[:, j] - s[i, j]))
            th_jj = np.mean((y[:, j] ** 2 - s[j, j]) * (y[:, i] * y[:, j] - s[i, j]))
            rho += r_bar / 2 * (sd[j] / sd[i] * th_ii + sd[i] / sd[j] * th_jj)
    gamma = ((f - s) ** 2).sum()
    delta = max(0.0, min(1.0, (pi.sum() - rho) / gamma / t))
    return delta, delta * f + (1 - delta) * s


@pytest.mark.parametrize(("t", "n", "seed"), [(60, 4, 1), (252, 10, 2), (30, 25, 3)])
def test_ledoit_wolf_matches_the_paper(t: int, n: int, seed: int) -> None:
    x = correlated(t, n, 0.4, seed) + np.random.default_rng(seed).normal(0, 0.003, (t, n))
    got = ledoit_wolf_constant_correlation(x)
    delta, sigma = naive_lw(x)
    assert got.shrinkage == pytest.approx(delta, rel=1e-9)
    assert np.allclose(got.sigma, sigma, rtol=1e-9, atol=0)


def sectored(t: int, seed: int) -> np.ndarray:
    """Two sectors with different vols and correlations, so the constant-correlation
    target is wrong and the optimal shrinkage is below 1."""
    rng = np.random.default_rng(seed)
    market, a, b = (rng.normal(size=(t, 1)) for _ in range(3))
    banks = 0.008 * (0.5 * market + 0.8 * a + 0.3 * rng.normal(size=(t, 10)))
    miners = 0.02 * (0.2 * market + 0.2 * b + 0.95 * rng.normal(size=(t, 10)))
    return np.hstack([banks, miners])


def test_shrinkage_falls_with_more_data() -> None:
    few = ledoit_wolf_constant_correlation(sectored(40, 7))
    many = ledoit_wolf_constant_correlation(sectored(5000, 7))
    assert 0 <= many.shrinkage < few.shrinkage <= 1
    assert many.shrinkage < 0.1


def test_ledoit_wolf_rejects_bad_input() -> None:
    with pytest.raises(ValueError):
        ledoit_wolf_constant_correlation(np.zeros((10, 1)))
    with pytest.raises(ValueError):
        ledoit_wolf_constant_correlation(np.zeros((10, 3)))


# ---------------------------------------------------------------- estimate


def test_full_history_estimate_is_annualised_lw() -> None:
    r = correlated(300, 5, 0.5, 11)
    frame = panel(r)
    est = covariance(frame, as_of_for(frame), P)
    window = r[-252:]
    lw = ledoit_wolf_constant_correlation(window)
    assert est.tickers == tuple(f"T{i}" for i in range(5))
    assert np.allclose(np.array(est.matrix), lw.sigma * 252, rtol=1e-6)
    assert est.shrinkage == pytest.approx(lw.shrinkage, rel=1e-6)
    assert est.window_days == 252 and est.fallback == () and est.excluded == ()
    assert est.vols[0] == pytest.approx(math.sqrt(est.matrix[0][0]))


def test_uses_only_data_at_or_before_as_of() -> None:
    r = correlated(300, 4, 0.5, 12)
    frame = panel(r)
    as_of = as_of_for(frame)
    later = panel(np.vstack([r, correlated(40, 4, 0.9, 99, vol=0.05)]))
    assert covariance(later, as_of, P) == covariance(frame, as_of, P)


def test_missing_returns_in_the_window_add_nothing() -> None:
    r = correlated(300, 3, 0.4, 13)
    r[-50:-40, 0] = np.nan  # T0 suspended for 10 days: still has 242 returns
    frame = panel(r)
    est = covariance(frame, as_of_for(frame), P)
    assert "T0" not in est.fallback
    # A missing bar voids its own return and the next one (no return across a gap).
    block = frame.pct_change(fill_method=None).iloc[1:].to_numpy()[-252:]
    assert int(np.isnan(block[:, 0]).sum()) == 11
    means = np.nanmean(block, axis=0)
    block = np.where(np.isnan(block), means, block)
    expected = ledoit_wolf_constant_correlation(block).sigma * 252
    assert np.allclose(np.array(est.matrix), expected, rtol=1e-6)


def test_short_history_falls_back_to_vol_forecast_and_average_correlation() -> None:
    r = correlated(300, 5, 0.5, 14)
    r[:-60, 3] = np.nan  # T3 listed 60 days ago: fallback
    r[:-10, 4] = np.nan  # T4 listed 10 days ago: too little for any estimate
    frame = panel(r)
    est = covariance(frame, as_of_for(frame), P)
    assert est.fallback == ("T3",) and est.excluded == ("T4",)
    assert "T4" not in est.tickers
    rets = frame.pct_change(fill_method=None).iloc[1:]
    full = ledoit_wolf_constant_correlation(rets.to_numpy()[-252:, :3])
    assert est.average_correlation == pytest.approx(full.average_correlation)
    listed = rets["T3"].dropna().to_numpy()
    assert len(listed) == 59  # 60 bars give 59 returns
    vol3 = ewma_vol(listed, P.ewma_lambda) * math.sqrt(252)
    vol3 = min(max(vol3, P.vol_floor), P.vol_cap)
    assert est.vols[est.index("T3")] == pytest.approx(vol3)
    expected = vol3 * est.vols[est.index("T0")] * full.average_correlation
    assert est.cov("T3", "T0") == pytest.approx(expected, rel=1e-9)
    assert not est.repaired


def test_default_correlation_when_it_cannot_be_measured() -> None:
    r = correlated(300, 3, 0.5, 15)
    r[:-60, 1] = np.nan
    r[:-80, 2] = np.nan
    frame = panel(r)
    est = covariance(frame, as_of_for(frame), P)
    assert est.fallback == ("T1", "T2") and est.shrinkage is None
    assert est.average_correlation == pytest.approx(P.default_correlation)
    v1, v2 = est.vols[1], est.vols[2]
    assert est.cov("T1", "T2") == pytest.approx(v1 * v2 * 0.3)


def test_requested_tickers_without_prices_are_excluded() -> None:
    r = correlated(300, 2, 0.5, 16)
    frame = panel(r)
    est = covariance(frame, as_of_for(frame), P, tickers=["T0", "T1", "ZZZ"])
    assert est.excluded == ("ZZZ",) and est.tickers == ("T0", "T1")


def test_naive_as_of_is_rejected() -> None:
    frame = panel(correlated(30, 2, 0.5, 17))
    with pytest.raises(ValueError):
        covariance(frame, datetime(2024, 1, 1), P)  # noqa: DTZ001


# ---------------------------------------------------------------- PSD


def test_make_psd_repairs_a_non_psd_matrix() -> None:
    bad = np.array([[1.0, 0.9, -0.9], [0.9, 1.0, 0.9], [-0.9, 0.9, 1.0]])
    assert np.linalg.eigvalsh(bad).min() < 0
    fixed, repaired = make_psd(bad)
    assert repaired and np.linalg.eigvalsh(fixed).min() >= -1e-12
    same, changed = make_psd(np.eye(3))
    assert not changed and np.array_equal(same, np.eye(3))


@settings(max_examples=60, deadline=None)
@given(
    seed=st.integers(0, 10_000),
    n=st.integers(2, 12),
    t=st.integers(130, 320),
    rho=st.floats(-0.05, 0.95),
    short=st.integers(0, 4),
    gaps=st.floats(0, 0.05),
)
def test_covariance_is_symmetric_and_psd(
    seed: int, n: int, t: int, rho: float, short: int, gaps: float
) -> None:
    rng = np.random.default_rng(seed)
    r = correlated(t, n, max(rho, 0.0), seed, vol=float(rng.uniform(0.002, 0.04)))
    r[rng.random(r.shape) < gaps] = np.nan
    for k in range(min(short, n)):
        r[: -int(rng.integers(5, 125)), k] = np.nan  # listed recently
    frame = panel(r)
    est = covariance(frame, as_of_for(frame), P)
    m = np.array(est.matrix)
    if m.size == 0:
        return
    assert np.array_equal(m, m.T)
    eigs = np.linalg.eigvalsh(m)
    assert eigs.min() >= -1e-10 * max(1.0, float(np.abs(eigs).max()))
    assert all(v >= 0 for v in est.vols)
    assert set(est.tickers) | set(est.excluded) == set(frame.columns)


# ---------------------------------------------------------------- contract


def test_portfolio_vol_and_contract_checks() -> None:
    r = correlated(300, 3, 0.5, 18)
    frame = panel(r)
    est = covariance(frame, as_of_for(frame), P)
    w = {"T0": Decimal("0.5"), "T2": Decimal("0.3")}
    m = np.array(est.matrix)
    vec = np.array([0.5, 0.0, 0.3])
    assert est.portfolio_vol(w) == pytest.approx(math.sqrt(vec @ m @ vec))
    with pytest.raises(KeyError):
        est.portfolio_vol({"ZZZ": 0.1})
    with pytest.raises(ValidationError):
        CovarianceEstimate(
            as_of=est.as_of,
            tickers=("A", "B"),
            matrix=((1.0, 0.5), (0.4, 1.0)),
            vols=(1.0, 1.0),
            average_correlation=0.3,
            window_days=10,
        )
    with pytest.raises(ValidationError):
        CovarianceEstimate(
            as_of=est.as_of,
            tickers=("A",),
            matrix=((1.0, 0.0),),
            vols=(1.0,),
            average_correlation=0.3,
            window_days=10,
        )


def test_parameters_come_from_settings() -> None:
    s = Settings()
    assert (s.cov_window_days, s.cov_min_history_days, s.cov_min_vol_days) == (252, 126, 20)
    assert s.cov_default_correlation == 0.3
    p = CovarianceParams.from_settings(Settings(cov_window_days=100, signal_vol_cap=0.6))
    assert p.window_days == 100 and p.vol_cap == 0.6
    r = correlated(300, 3, 0.5, 19)
    frame = panel(r)
    assert covariance(frame, as_of_for(frame), p).window_days == 100


# ---------------------------------------------------------------- loader


@pytest.fixture
def conn() -> Iterator[duckdb.DuckDBPyConnection]:
    c = connect(Path(":memory:"))
    migrate(c)
    yield c
    c.close()


def test_loader_reads_point_in_time(conn: duckdb.DuckDBPyConnection) -> None:
    r = correlated(300, 3, 0.5, 20)
    frame = panel(r)
    as_of = as_of_for(frame)
    rows = []
    for d, row in frame.iterrows():
        at = datetime.combine(d, time(17), tzinfo=SYDNEY).astimezone(UTC)
        for t, v in row.items():
            px = Decimal(str(round(float(v), 6)))
            rows.append((t, d, px, px, px, px, 1000, at, at))
    conn.executemany("INSERT INTO prices_adj VALUES (?, ?, ?, ?, ?, ?, ?, 1.0, ?, ?)", rows)
    est = covariance_at(conn, ["T0", "T1", "T2"], as_of, settings=Settings())
    direct = covariance(frame.round(6), as_of, P)
    assert np.allclose(np.array(est.matrix), np.array(direct.matrix), rtol=1e-6)
    # A bar known only later is not used.
    late = datetime(2030, 1, 1, tzinfo=UTC)
    conn.execute(
        "UPDATE prices_adj SET close = close * 3, available_at = ? WHERE date = ?",
        [late, frame.index[-1]],
    )
    after = covariance_at(conn, ["T0", "T1", "T2"], as_of, settings=Settings())
    without_last = covariance(frame.round(6).iloc[:-1], as_of, P)
    assert np.allclose(np.array(after.matrix), np.array(without_last.matrix), rtol=1e-6)
