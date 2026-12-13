"""Quant signals (issue #12, FR-SIG-1, FR-SIG-4, FR-SIG-5, design 10.1 and 10.2).

Expected values are worked out by hand in the comments, not by calling the code
under test.
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import duckdb
import numpy as np
import pandas as pd
import pytest

from config.settings import Settings
from trader.data.accessors import get_sectors
from trader.data.store import connect, migrate
from trader.signals.compute import RANKING_SIGNALS, compute_quant_signals
from trader.signals.inputs import load_signal_inputs, quant_signals_at
from trader.signals.params import SignalParams
from trader.signals.price_signals import (
    ewma_vol,
    low_vol,
    mom_12_1,
    monthly_returns,
    resid_mom_12_1,
    rev_5d,
    vol_fcst,
)
from trader.signals.standardise import standardise

SYDNEY = ZoneInfo("Australia/Sydney")
SMALL = SignalParams(
    mom_lookback_days=4,
    mom_skip_days=1,
    low_vol_days=4,
    reversal_days=2,
    winsor_pct=0.0,
    min_sector_peers=2,
    min_coverage=1.0,
    vol_cap=5.0,
)


def frame(columns: dict[str, list[float]], start: date = date(2024, 1, 1)) -> Any:
    index = [start + timedelta(days=i) for i in range(len(next(iter(columns.values()))))]
    return pd.DataFrame(columns, index=index, dtype=float)


# ---------------------------------------------------------------- price signals


def test_mom_12_1_hand_computed() -> None:
    prices = frame({"A": [10, 11, 12, 13, 14, 15]})
    # t = 5; start = t - 4 -> 11; end = t - 1 -> 14; 14 / 11 - 1 = 3 / 11
    assert mom_12_1(prices, SMALL)["A"] == pytest.approx(3 / 11)


def test_mom_needs_full_lookback() -> None:
    assert math.isnan(mom_12_1(frame({"A": [10, 11, 12, 13]}), SMALL)["A"])


def test_mom_missing_endpoint_is_nan() -> None:
    prices = frame({"A": [10, np.nan, 12, 13, 14, 15]})
    assert math.isnan(mom_12_1(prices, SMALL)["A"])


def test_rev_5d_hand_computed() -> None:
    prices = frame({"A": [10, 11, 12, 13, 14, 15]})
    # -(15 / 13 - 1) = -2 / 13
    assert rev_5d(prices, SMALL)["A"] == pytest.approx(-2 / 13)


def test_low_vol_hand_computed() -> None:
    # Returns 0.10, -0.10, 0.05, 0.00. Mean 0.0125. Sample variance
    # (0.0875^2 + 0.1125^2 + 0.0375^2 + 0.0125^2) / 3 = 0.007291667; sd 0.085391256.
    # Annualised: 0.085391256 * sqrt(252) = 1.355544171; negated.
    prices = frame({"A": [100, 110, 99, 103.95, 103.95]})
    assert low_vol(prices, SMALL)["A"] == pytest.approx(-1.355544171, rel=1e-8)


def test_low_vol_needs_coverage() -> None:
    prices = frame({"A": [100, 110, np.nan, 103.95, 103.95]})
    assert math.isnan(low_vol(prices, SMALL)["A"])


def test_ewma_hand_computed() -> None:
    # lambda 0.5: var0 = 0.1^2 = 0.01; var1 = 0.5*0.01 + 0.5*0.01 = 0.01;
    # var2 = 0.5*0.01 + 0.5*0.0025 = 0.00625; vol = sqrt(0.00625) = 0.0790569
    assert ewma_vol(np.array([0.1, -0.1, 0.05]), 0.5) == pytest.approx(math.sqrt(0.00625))


def test_vol_fcst_annualised_and_clipped() -> None:
    prices = frame({"A": [100, 110, 99, 103.95]})  # returns 0.1, -0.1, 0.05
    p = SignalParams(ewma_lambda=0.5, low_vol_days=3, min_coverage=1.0, vol_floor=0.1, vol_cap=5.0)
    # sqrt(0.00625 * 252) = 1.254990040
    assert vol_fcst(prices, p)["A"] == pytest.approx(1.254990040)
    capped = SignalParams(ewma_lambda=0.5, low_vol_days=3, min_coverage=1.0, vol_cap=0.8)
    assert vol_fcst(prices, capped)["A"] == 0.8
    flat = frame({"A": [100, 100, 100, 100]})
    assert vol_fcst(flat, capped)["A"] == 0.1  # floor


# ---------------------------------------------------------------- monthly returns


def test_monthly_returns_use_completed_months_only() -> None:
    idx = [
        date(2024, 1, 10),
        date(2024, 1, 31),
        date(2024, 2, 29),
        date(2024, 3, 28),
        date(2024, 4, 2),
    ]
    prices = pd.DataFrame({"A": [1.0, 100.0, 110.0, 99.0, 500.0]}, index=idx)
    got = monthly_returns(prices)
    # Months Jan, Feb, Mar complete; April (contains t) excluded.
    # Feb: 110/100 - 1 = 0.10; Mar: 99/110 - 1 = -0.10
    assert list(got.index) == [(2024, 2), (2024, 3)]
    assert got["A"].tolist() == pytest.approx([0.10, -0.10])


def test_month_counts_as_complete_on_its_last_weekday() -> None:
    # Friday 31 May 2024 is the last weekday of May, and its bar is in the frame.
    idx = [date(2024, 3, 28), date(2024, 4, 30), date(2024, 5, 30), date(2024, 5, 31)]
    prices = pd.DataFrame({"A": [100.0, 110.0, 120.0, 121.0]}, index=idx)
    got = monthly_returns(prices)
    # Apr: 110/100 - 1 = 0.10; May: 121/110 - 1 = 0.10
    assert list(got.index) == [(2024, 4), (2024, 5)]
    assert got["A"].tolist() == pytest.approx([0.10, 0.10])


def test_month_ending_in_a_holiday_waits_for_next_month() -> None:
    # Good Friday 29 March 2024 is March's last weekday, but the ASX is closed, so
    # the last bar is Thursday 28 March. March only counts once April starts.
    idx = [date(2024, 1, 31), date(2024, 2, 29), date(2024, 3, 28)]
    prices = pd.DataFrame({"A": [100.0, 110.0, 99.0]}, index=idx)
    assert list(monthly_returns(prices).index) == [(2024, 2)]
    later = pd.concat([prices, pd.DataFrame({"A": [101.0]}, index=[date(2024, 4, 2)])])
    assert list(monthly_returns(later).index) == [(2024, 2), (2024, 3)]


def test_last_weekday_without_its_bar_is_incomplete() -> None:
    # as_of before the close on Friday 31 May: the frame ends on Thursday 30 May.
    idx = [date(2024, 3, 28), date(2024, 4, 30), date(2024, 5, 30)]
    prices = pd.DataFrame({"A": [100.0, 110.0, 120.0]}, index=idx)
    assert list(monthly_returns(prices).index) == [(2024, 4)]


# ---------------------------------------------------------------- residual momentum


def month_ends(n: int, start: tuple[int, int] = (2021, 1)) -> list[date]:
    out = []
    y, m = start
    for _ in range(n):
        nxt = date(y + (m == 12), m % 12 + 1, 1)
        out.append(nxt - timedelta(days=1))
        y, m = nxt.year, nxt.month
    return out


def orthogonal(v: np.ndarray, *basis: np.ndarray) -> np.ndarray:
    """v with its projection on [1, *basis] removed (builds exact fixtures)."""
    design = np.column_stack([np.ones(len(v)), *basis])
    beta, *_ = np.linalg.lstsq(design, v, rcond=None)
    return v - design @ beta


N_MONTHS = 30  # 30 monthly returns
RNG = np.random.default_rng(7)
R_M = RNG.normal(0.008, 0.04, N_MONTHS)
S = orthogonal(RNG.normal(0, 0.03, N_MONTHS), R_M)
E = orthogonal(RNG.normal(0, 0.02, N_MONTHS), R_M, S)


def closes_from_returns(returns: np.ndarray) -> list[float]:
    levels = [100.0]
    for r in returns:
        levels.append(levels[-1] * (1 + r))
    return levels


def resid_panel(stock_returns: dict[str, np.ndarray], market: np.ndarray) -> tuple[Any, Any]:
    """Month-end closes plus one row in the following (current) month."""
    idx = month_ends(len(market) + 1)
    current = idx[-1] + timedelta(days=3)
    prices = pd.DataFrame(
        {t: [*closes_from_returns(r), 1.0] for t, r in stock_returns.items()},
        index=[*idx, current],
    )
    mkt = pd.Series([*closes_from_returns(market), 1.0], index=[*idx, current])
    return prices, mkt


def expected_resid(e: np.ndarray) -> float:
    mom = e[-12:-1]  # months L-11 .. L-1
    return float(mom.sum() / mom.std(ddof=1))


RESID = SignalParams(resid_window_months=36, resid_min_months=24, min_sector_peers=5)


def test_resid_mom_market_only_recovers_residuals() -> None:
    r_i = 0.01 + 0.8 * R_M + E
    prices, mkt = resid_panel({"A": r_i}, R_M)
    # E is orthogonal to [1, r_M], so the OLS residuals are E exactly.
    assert resid_mom_12_1(prices, mkt, {}, RESID)["A"] == pytest.approx(expected_resid(E))


def test_resid_mom_with_sector_factor() -> None:
    # Five peers all return r_M + S, so r_S = r_M + S and r_S_orth = S.
    peers = {f"P{k}": R_M + S for k in range(5)}
    r_i = 0.01 + 0.8 * R_M + 0.5 * S + E
    prices, mkt = resid_panel({"A": r_i, **peers}, R_M)
    sectors = {t: "Materials" for t in ["A", *peers]}
    got = resid_mom_12_1(prices, mkt, sectors, RESID)["A"]
    assert got == pytest.approx(expected_resid(E))


def test_resid_mom_too_few_peers_uses_market_only() -> None:
    peers = {f"P{k}": R_M + S for k in range(4)}  # 4 < 5 peers
    r_i = 0.01 + 0.8 * R_M + 0.5 * S + E
    prices, mkt = resid_panel({"A": r_i, **peers}, R_M)
    sectors = {t: "Materials" for t in ["A", *peers]}
    # Without the sector factor, 0.5 S stays in the residual (S is orthogonal to r_M).
    got = resid_mom_12_1(prices, mkt, sectors, RESID)["A"]
    assert got == pytest.approx(expected_resid(0.5 * S + E))


def test_resid_mom_requires_24_months() -> None:
    r = 0.01 + 0.8 * R_M[:23] + E[:23]
    prices, mkt = resid_panel({"A": r}, R_M[:23])
    assert math.isnan(resid_mom_12_1(prices, mkt, {}, RESID)["A"])
    r24 = 0.01 + 0.8 * R_M[:24] + E[:24]
    prices24, mkt24 = resid_panel({"A": r24}, R_M[:24])
    assert math.isfinite(resid_mom_12_1(prices24, mkt24, {}, RESID)["A"])


def test_resid_mom_ignores_current_month() -> None:
    r_i = 0.01 + 0.8 * R_M + E
    prices, mkt = resid_panel({"A": r_i}, R_M)
    base = resid_mom_12_1(prices, mkt, {}, RESID)["A"]
    prices.iloc[-1, 0] = 1e6  # wild move in the incomplete month
    assert resid_mom_12_1(prices, mkt, {}, RESID)["A"] == pytest.approx(base)


# ---------------------------------------------------------------- standardisation


def test_standardise_winsorises_and_zscores() -> None:
    values = pd.Series([1.0, 2.0, 3.0, 4.0, 100.0], index=list("ABCDE"))
    p = SignalParams(winsor_pct=0.2)
    # 20th / 80th linear percentiles: 1.8 and 23.2 -> [1.8, 2, 3, 4, 23.2]
    # mean 6.8, population sd 8.237475341
    z = standardise(values, {}, sector_neutral=False, p=p)
    assert z.tolist() == pytest.approx(
        [-0.60698209, -0.582702807, -0.461306388, -0.33990997, 1.990901256]
    )


def test_standardise_sector_neutral() -> None:
    values = pd.Series([1.0, 2.0, 3.0, 10.0], index=list("ABCD"))
    sectors = {"A": "X", "B": "X", "C": "X", "D": "Y"}
    # z = [-0.848528137, -0.565685425, -0.282842712, 1.697056275]
    # Sector X mean -0.565685425 is subtracted; D (no peers) keeps its z.
    z = standardise(values, sectors, sector_neutral=True, p=SMALL)
    assert z.tolist() == pytest.approx([-0.282842712, 0.0, 0.282842712, 1.697056275])


def test_standardise_missing_becomes_zero_and_degenerate_cases() -> None:
    values = pd.Series([1.0, np.nan, 3.0], index=list("ABC"))
    z = standardise(values, {}, sector_neutral=False, p=SMALL)
    assert z["B"] == 0.0 and z["A"] == pytest.approx(-1.0) and z["C"] == pytest.approx(1.0)
    assert standardise(
        pd.Series([5.0, 5.0], index=list("AB")), {}, sector_neutral=False, p=SMALL
    ).tolist() == [0.0, 0.0]
    assert standardise(
        pd.Series([5.0], index=["A"]), {}, sector_neutral=False, p=SMALL
    ).tolist() == [0.0]


def test_ticker_without_sector_keeps_plain_z() -> None:
    values = pd.Series([1.0, 2.0, 3.0, 10.0], index=list("ABCD"))
    z = standardise(values, {"A": "X", "B": "X", "C": "X"}, sector_neutral=True, p=SMALL)
    assert z["D"] == pytest.approx(1.697056275)


# ---------------------------------------------------------------- compute_quant_signals


AS_OF = datetime(2024, 1, 6, 9, tzinfo=UTC)  # 20:00 Sydney on 6 January


def small_inputs() -> tuple[Any, Any, dict[str, str]]:
    prices = frame({"A": [10, 11, 12, 13, 14, 15], "B": [20, 19, 18, 17, 16, 15]})
    market = frame({"m": [1, 1, 1, 1, 1, 1]})["m"]
    return prices, market, {"A": "X", "B": "X"}


def test_compute_emits_raw_and_z_with_source_ids() -> None:
    prices, market, sectors = small_inputs()
    out = compute_quant_signals(prices, market, sectors, AS_OF, "prices_adj@v1", SMALL)
    names = {s.name for s in out}
    assert {"mom_12_1", "rev_5d", "vol_fcst", "low_vol"} <= names
    assert {n + ".z" for n in RANKING_SIGNALS} <= names
    assert "vol_fcst.z" not in names
    for s in out:
        assert s.source_ids == ("prices_adj@v1", f"as_of:{AS_OF.isoformat()}")
        assert s.signal_id == f"{s.name}:{s.ticker}:{AS_OF.isoformat()}"
        assert s.as_of == AS_OF
    mom = {s.ticker: s.value for s in out if s.name == "mom_12_1"}
    assert mom["A"] == pytest.approx(3 / 11)
    # Not enough months for residual momentum: no raw value, z = 0 for everyone.
    assert not [s for s in out if s.name == "resid_mom_12_1"]
    assert {s.value for s in out if s.name == "resid_mom_12_1.z"} == {0.0}


def test_compute_uses_only_data_at_or_before_as_of() -> None:
    prices, market, sectors = small_inputs()
    base = compute_quant_signals(prices, market, sectors, AS_OF, "v", SMALL)
    future_idx = [date(2024, 1, 7), date(2024, 1, 8)]
    future = pd.DataFrame({"A": [999.0, 1.0], "B": [1.0, 999.0]}, index=future_idx)
    longer = pd.concat([prices, future])
    longer_mkt = pd.concat([market, pd.Series([5.0, 0.1], index=future_idx)])
    assert compute_quant_signals(longer, longer_mkt, sectors, AS_OF, "v", SMALL) == base


def test_compute_rejects_naive_as_of() -> None:
    prices, market, sectors = small_inputs()
    with pytest.raises(ValueError, match="timezone-aware"):
        compute_quant_signals(prices, market, sectors, datetime(2024, 1, 6), "v", SMALL)  # noqa: DTZ001


# ---------------------------------------------------------------- loader and sector backfill


INGESTED = datetime(2030, 1, 1, tzinfo=UTC)


@pytest.fixture
def conn() -> Iterator[duckdb.DuckDBPyConnection]:
    c = connect(Path(":memory:"))
    migrate(c)
    yield c
    c.close()


def add_adj(conn: duckdb.DuckDBPyConnection, ticker: str, d: date, close: float) -> None:
    px = Decimal(str(round(close, 6)))
    conn.execute(
        "INSERT INTO prices_adj VALUES (?, ?, ?, ?, ?, ?, 1000, 1.0, ?, ?)",
        [ticker, d, px, px, px, px, datetime.combine(d, time(17), tzinfo=SYDNEY), INGESTED],
    )


def add_sector(
    conn: duckdb.DuckDBPyConnection, ticker: str, sector: str, recorded: datetime
) -> None:
    conn.execute(
        "INSERT INTO sectors (ticker, sector, effective_from, source, recorded_at) "
        "VALUES (?, ?, ?, 'asx', ?)",
        [ticker, sector, recorded.astimezone(SYDNEY).date(), recorded],
    )


SNAPSHOT = datetime(2026, 12, 13, 9, tzinfo=UTC)


def test_sector_backfill_only_before_first_snapshot(conn: duckdb.DuckDBPyConnection) -> None:
    add_sector(conn, "BHP", "Materials", SNAPSHOT)
    add_sector(conn, "NEW", "Energy", SNAPSHOT + timedelta(days=60))  # classified later
    past = datetime(2015, 6, 30, tzinfo=UTC)
    assert get_sectors(conn, ["BHP"], past) == {}  # strict by default
    filled = get_sectors(conn, ["BHP", "NEW"], past, backfill=True)
    assert filled["BHP"].sector == "Materials" and filled["BHP"].backfilled
    assert filled["NEW"].backfilled  # pre-history: earliest known classification
    # From the first snapshot on, backfill has no effect: no future reads in live runs.
    after = SNAPSHOT + timedelta(days=1)
    live = get_sectors(conn, ["BHP", "NEW"], after, backfill=True)
    assert set(live) == {"BHP"} and not live["BHP"].backfilled


def test_backfill_does_not_override_real_classification(conn: duckdb.DuckDBPyConnection) -> None:
    add_sector(conn, "BHP", "Materials", SNAPSHOT)
    got = get_sectors(conn, ["BHP"], SNAPSHOT + timedelta(hours=1), backfill=True)
    assert got["BHP"].backfilled is False


def test_loader_builds_panel_and_needs_market_proxy(conn: duckdb.DuckDBPyConnection) -> None:
    days = [date(2024, 1, 2) + timedelta(days=i) for i in range(10)]
    for i, d in enumerate(days):
        add_adj(conn, "AAA", d, 10 + i)
        add_adj(conn, "STW", d, 70 + i)
    add_sector(conn, "AAA", "Materials", SNAPSHOT)
    as_of = datetime(2024, 1, 11, 9, tzinfo=UTC)
    settings = Settings()
    inputs = load_signal_inputs(conn, ["AAA"], as_of, backfill_sectors=True, settings=settings)
    assert list(inputs.prices.columns) == ["AAA"]
    assert inputs.prices.index[-1] == date(2024, 1, 11)  # 12 Jan bar not known yet
    assert inputs.market.iloc[-1] == 79.0
    assert inputs.sectors == {"AAA": "Materials"}
    assert inputs.backfilled_sectors == ("AAA",)
    assert inputs.data_version.startswith("prices_adj@2030-01-01")
    conn.execute("DELETE FROM prices_adj WHERE ticker = 'STW'")
    with pytest.raises(ValueError, match="market proxy STW"):
        load_signal_inputs(conn, ["AAA"], as_of, settings=settings)


def test_quant_signals_at_end_to_end(conn: duckdb.DuckDBPyConnection) -> None:
    days = [date(2023, 1, 2) + timedelta(days=i) for i in range(420)]
    for i, d in enumerate(days):
        add_adj(conn, "AAA", d, 10 * (1.001**i))
        add_adj(conn, "BBB", d, 20 * (0.9995**i) + (i % 7) * 0.01)
        add_adj(conn, "STW", d, 70 * (1.0003**i))
    as_of = datetime(2024, 2, 20, 9, tzinfo=UTC)
    out = quant_signals_at(conn, ["AAA", "BBB"], as_of)
    mom = {s.ticker: s.value for s in out if s.name == "mom_12_1"}
    assert mom["AAA"] > 0 > mom["BBB"]
    z = {s.ticker: s.value for s in out if s.name == "mom_12_1.z"}
    assert z["AAA"] == pytest.approx(1.0) and z["BBB"] == pytest.approx(-1.0)
    assert all(s.source_ids and s.source_ids[1] == f"as_of:{as_of.isoformat()}" for s in out)
