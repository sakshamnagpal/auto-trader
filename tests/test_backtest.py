"""Event-driven backtester (issue #14; FR-EVAL-1, 7, 8, 9, 10)."""

from __future__ import annotations

import json
import math
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb
import numpy as np
import pytest
from hypothesis import given
from hypothesis import strategies as st

from config.settings import Settings
from trader.backtest import (
    BacktestConfig,
    Decision,
    OrderOutcome,
    StrategyContext,
    orders_for_target_weights,
    run_backtest,
    write_result,
)
from trader.backtest import metrics as m
from trader.backtest.result import RoundTrip
from trader.costs import cost_breakdown
from trader.data.accessors import get_universe
from trader.data.reference import record_delisting_return
from trader.data.store import connect, migrate
from trader.fills import limit_fill_price, price_step, round_to_step
from trader.research.data import ResearchData
from trader.research.registry import HoldoutError, trials
from trader.schemas import (
    MarketContext,
    OrderProposal,
    PortfolioSnapshot,
    RiskReasonCode,
    RiskVerdict,
    Side,
    TickerMarket,
)

D = Decimal
SYDNEY = ZoneInfo("Australia/Sydney")
NOW = datetime(2026, 12, 16, tzinfo=UTC)
S = Settings(
    universe_size=4,
    universe_min_observations=5,
    bootstrap_samples=200,
    research_holdout_start=date(2025, 12, 1),
)
START, END = date(2024, 4, 1), date(2024, 6, 28)
TICKERS = {"STW": 60.0, "AAA": 10.0, "BBB": 25.0, "CCC": 4.0}


def business_days(start: date, end: date) -> list[date]:
    out, d = [], start
    while d <= end:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


DAYS = business_days(date(2024, 1, 1), END)
WINDOW = [d for d in DAYS if d >= START]


def available(d: date) -> datetime:
    return datetime.combine(d, time(17), tzinfo=SYDNEY).astimezone(UTC)


def add_bar(
    conn: duckdb.DuckDBPyConnection,
    ticker: str,
    d: date,
    o: float,
    h: float,
    lo: float,
    c: float,
    volume: int = 1_000_000,
    available_at: datetime | None = None,
) -> None:
    at = available_at or available(d)
    values = [ticker, d, D(str(o)), D(str(h)), D(str(lo)), D(str(c)), volume]
    conn.execute("DELETE FROM prices_raw WHERE ticker = ? AND date = ?", [ticker, d])
    conn.execute("DELETE FROM prices_adj WHERE ticker = ? AND date = ?", [ticker, d])
    conn.execute(
        "INSERT INTO prices_raw VALUES (?, ?, ?, ?, ?, ?, ?, 'test', ?, ?)", [*values, at, at]
    )
    conn.execute(
        "INSERT INTO prices_adj VALUES (?, ?, ?, ?, ?, ?, ?, 1.0, ?, ?)", [*values, at, at]
    )


def close_of(ticker: str, k: int) -> float:
    base = TICKERS[ticker]
    phase = {"STW": 0.3, "AAA": 0.7, "BBB": 1.1, "CCC": 1.9}[ticker]
    return round(base * (1 + 0.02 * math.sin(k * phase) + 0.0005 * k), 2)


def seed(conn: duckdb.DuckDBPyConnection) -> None:
    """Bars for every ticker on every weekday. Open is the previous close, so a buy
    limited 1% above the last close fills at the open."""
    for t in TICKERS:
        prev = close_of(t, 0)
        for k, d in enumerate(DAYS):
            c = close_of(t, k)
            o = prev
            add_bar(conn, t, d, o, max(o, c) * 1.01, min(o, c) * 0.99, c)
            prev = c


@pytest.fixture
def conn() -> Iterator[duckdb.DuckDBPyConnection]:
    c = connect(Path(":memory:"))
    migrate(c)
    seed(c)
    yield c
    c.close()


def k_of(d: date) -> int:
    return DAYS.index(d)


@dataclass
class Scripted:
    """Places the given orders on the given decision days and records each context."""

    script: dict[date, list[tuple[str, Side, int, str]]] = field(default_factory=dict)
    buckets: dict[str, str] = field(default_factory=dict)
    seen: list[StrategyContext] = field(default_factory=list)

    def decide(self, ctx: StrategyContext) -> Decision:
        self.seen.append(ctx)
        proposals = tuple(
            OrderProposal(
                proposal_id=f"{ctx.day}-{t}-{side.value}",
                ticker=t,
                side=side,
                quantity=q,
                limit_price=D(limit),
                confidence=0.5,
                rationale="Scripted order for the backtester tests.",
                signal_ids=("test",),
            )
            for t, side, q, limit in self.script.get(ctx.day, [])
        )
        return Decision(proposals=proposals, buckets=self.buckets)


def config(**kw: object) -> BacktestConfig:
    base: dict[str, object] = {"strategy": "test", "start": START, "end": END}
    base.update(kw)
    return BacktestConfig.model_validate(base)


def run(
    conn: duckdb.DuckDBPyConnection,
    strategy: Scripted,
    cfg: BacktestConfig | None = None,
    **kw: object,
):  # type: ignore[no-untyped-def]
    return run_backtest(
        conn, strategy, cfg or config(), settings=S, code_commit="test", now=NOW, **kw
    )


D0, D1, D2, D3, D4 = WINDOW[:5]


# ---------------------------------------------------------------- fill rule (design 5)


def test_price_steps_and_rounding() -> None:
    assert price_step(D("0.095")) == D("0.001")
    assert price_step(D("0.10")) == D("0.005")
    assert price_step(D("1.995")) == D("0.005")
    assert price_step(D("2.00")) == D("0.01")
    assert round_to_step(D("10.1234"), Side.BUY) == D("10.12")
    assert round_to_step(D("10.1234"), Side.SELL) == D("10.13")
    assert round_to_step(D("1.2345"), Side.BUY) == D("1.230")
    assert round_to_step(D("1.998"), Side.SELL) == D("2.000")
    assert round_to_step(D("0.0456"), Side.BUY) == D("0.045")


def test_buy_fill_rule() -> None:
    L = D("10.00")
    assert limit_fill_price(Side.BUY, L, D("9.90"), D("9.80"), D("10.20")) == D("9.90")
    assert limit_fill_price(Side.BUY, L, D("10.10"), D("9.99"), D("10.20")) == L
    # touching the limit is not enough: the low must be one step through it
    assert limit_fill_price(Side.BUY, L, D("10.10"), D("10.00"), D("10.20")) is None
    assert limit_fill_price(Side.BUY, L, D("10.10"), D("10.05"), D("10.20")) is None


def test_sell_fill_rule() -> None:
    L = D("10.00")
    assert limit_fill_price(Side.SELL, L, D("10.10"), D("9.80"), D("10.20")) == D("10.10")
    assert limit_fill_price(Side.SELL, L, D("9.90"), D("9.80"), D("10.01")) == L
    assert limit_fill_price(Side.SELL, L, D("9.90"), D("9.80"), D("10.00")) is None


prices = st.decimals(min_value=D("0.01"), max_value=D("200"), places=2)


@given(limit=prices, o=prices, lo=prices, hi=prices)
def test_fill_never_worse_than_limit(limit: Decimal, o: Decimal, lo: Decimal, hi: Decimal) -> None:
    lo, hi = min(lo, o, hi), max(lo, o, hi)
    buy = limit_fill_price(Side.BUY, limit, o, lo, hi)
    sell = limit_fill_price(Side.SELL, limit, o, lo, hi)
    assert buy is None or buy <= limit
    assert sell is None or sell >= limit


# ---------------------------------------------------------------- fills, costs, cash


def test_buy_fills_at_next_open_and_pays_the_cost_model(conn: duckdb.DuckDBPyConnection) -> None:
    strat = Scripted({D0: [("AAA", Side.BUY, 1000, "20.00")]})
    result = run(conn, strat)
    (order,) = result.orders
    assert order.outcome is OrderOutcome.FILLED and order.fill_date == D1
    expected_price = D(str(close_of("AAA", k_of(D0))))  # D1's open is D0's close
    assert order.fill_price == expected_price
    # Costed with the market context the order was decided with
    parts = cost_breakdown(
        result_order("AAA", 1000), strat.seen[0].market, price=expected_price, settings=S
    )
    assert order.cost == parts.total > 0
    (trade,) = result.trades
    assert trade.notional == expected_price * 1000 and trade.cost == parts.total
    day1 = result.equity[1]
    assert day1.cash == D("100000") - trade.notional - trade.cost
    assert day1.positions_value == 1000 * D(str(close_of("AAA", k_of(D1))))
    assert day1.equity == day1.cash + day1.positions_value


@dataclass
class CostedOrder:
    ticker: str
    quantity: int
    limit_price: Decimal


def result_order(ticker: str, quantity: int) -> CostedOrder:
    return CostedOrder(ticker, quantity, D("20.00"))


def test_cost_model_uses_decision_day_adv(conn: duckdb.DuckDBPyConnection) -> None:
    strat = Scripted({D0: [("AAA", Side.BUY, 100, "20.00")]})
    run(conn, strat)
    ctx = strat.seen[0].market.tickers["AAA"]
    assert ctx.adv_20d == D(1_000_000)
    assert ctx.last_close == D(str(close_of("AAA", k_of(D0))))


def test_limit_not_traded_through_expires(conn: duckdb.DuckDBPyConnection) -> None:
    strat = Scripted({D0: [("AAA", Side.BUY, 100, "1.00")]})
    result = run(conn, strat)
    (order,) = result.orders
    assert order.outcome is OrderOutcome.EXPIRED and order.limit_reached is False
    assert result.trades == ()
    assert result.metrics.fill_rate == 0.0


def test_fill_rates_by_bucket(conn: duckdb.DuckDBPyConnection) -> None:
    strat = Scripted(
        {D0: [("AAA", Side.BUY, 100, "20.00"), ("BBB", Side.BUY, 100, "1.00")]},
        buckets={f"{D0}-AAA-BUY": "top", f"{D0}-BBB-BUY": "bottom"},
    )
    met = run(conn, strat).metrics
    assert (met.orders_sent, met.orders_filled, met.fill_rate) == (2, 1, 0.5)
    assert met.fill_by_bucket["top"].fill_rate == 1.0
    assert met.fill_by_bucket["bottom"].fill_rate == 0.0
    assert met.fill_by_bucket["top"].fwd_5d_filled is not None
    assert met.fill_by_bucket["bottom"].fwd_5d_unfilled is not None


def test_forward_returns_are_signed_by_side(conn: duckdb.DuckDBPyConnection) -> None:
    strat = Scripted({D0: [("AAA", Side.BUY, 100, "20.00")], D1: [("AAA", Side.SELL, 50, "0.01")]})
    result = run(conn, strat)
    buy, sell = result.orders
    k = WINDOW.index(D0)
    start = D(str(close_of("AAA", k_of(D0))))  # D1 open
    end = D(str(close_of("AAA", k_of(WINDOW[k + 5]))))
    assert buy.fwd_ret_5d == pytest.approx(float(end / start) - 1)
    assert sell.fwd_ret_5d is not None
    k1 = WINDOW.index(D1)
    s_start = D(str(close_of("AAA", k_of(D1))))
    s_end = D(str(close_of("AAA", k_of(WINDOW[k1 + 5]))))
    assert sell.fwd_ret_5d == pytest.approx(-(float(s_end / s_start) - 1))


def test_sale_proceeds_settle_after_two_days(conn: duckdb.DuckDBPyConnection) -> None:
    px = close_of("AAA", k_of(D0))
    qty = int(99_000 / px)
    strat = Scripted(
        {
            D0: [("AAA", Side.BUY, qty, "20.00")],
            D1: [("AAA", Side.SELL, qty, "0.01")],
            D2: [("BBB", Side.BUY, 1000, "50.00")],  # fills D3: proceeds not settled
            D3: [("BBB", Side.BUY, 1000, "50.00")],  # fills D4: sold D2, settles D4
        }
    )
    result = run(conn, strat)
    by_id = {o.proposal_id: o for o in result.orders}
    early = by_id[f"{D2}-BBB-BUY"]
    assert early.outcome in (OrderOutcome.INSUFFICIENT_CASH, OrderOutcome.PARTIALLY_FILLED)
    assert early.filled_quantity < 1000
    assert by_id[f"{D3}-BBB-BUY"].outcome is OrderOutcome.FILLED
    assert result.equity[2].receivables > 0
    assert all(p.cash >= 0 for p in result.equity)


def test_sell_without_position_is_not_sent(conn: duckdb.DuckDBPyConnection) -> None:
    result = run(conn, Scripted({D0: [("AAA", Side.SELL, 10, "1.00")]}))
    assert result.orders[0].outcome is OrderOutcome.NO_POSITION
    assert result.metrics.orders_sent == 0 and result.metrics.fill_rate is None


def test_risk_hook_can_reject(conn: duckdb.DuckDBPyConnection) -> None:
    def hook(p: OrderProposal, snap: PortfolioSnapshot, mkt: MarketContext) -> RiskVerdict:
        return RiskVerdict(
            verdict_id="v",
            proposal_id=p.proposal_id,
            approved=False,
            reason_code=RiskReasonCode.MAX_POSITION,
            detail="too big",
        )

    result = run(conn, Scripted({D0: [("AAA", Side.BUY, 100, "20.00")]}), risk_hook=hook)
    assert result.orders[0].outcome is OrderOutcome.RISK_REJECTED
    assert "MAX_POSITION" in result.orders[0].detail
    assert not any("No risk engine" in c for c in result.caveats)


def test_no_risk_engine_is_disclosed(conn: duckdb.DuckDBPyConnection) -> None:
    result = run(conn, Scripted())
    assert any("No risk engine was applied" in c for c in result.caveats)


# ---------------------------------------------------------------- point in time


def test_universe_is_point_in_time_each_day(conn: duckdb.DuckDBPyConnection) -> None:
    # DDD only starts trading in May, so it cannot be in the Q2 universe.
    for d in DAYS:
        if d >= date(2024, 5, 1):
            add_bar(conn, "DDD", d, 5, 5.1, 4.9, 5, volume=50_000_000)
    strat = Scripted({WINDOW[30]: [("DDD", Side.BUY, 100, "6.00")]})
    result = run(conn, strat)
    for ctx in strat.seen:
        expected = get_universe(conn, ctx.as_of, size=4, min_observations=5)
        assert ctx.universe.tickers == expected.tickers
    assert "DDD" not in strat.seen[30].universe.tickers
    assert result.orders[0].outcome is OrderOutcome.NOT_IN_UNIVERSE


def test_bar_not_yet_available_is_not_used(conn: duckdb.DuckDBPyConnection) -> None:
    # D1's AAA bar was only known long afterwards (a late correction).
    add_bar(conn, "AAA", D1, 9, 9.5, 8.5, 9, available_at=NOW)
    strat = Scripted({D0: [("AAA", Side.BUY, 100, "20.00")]})
    result = run(conn, strat)
    assert result.orders[0].outcome is OrderOutcome.NO_BAR
    assert strat.seen[1].market.tickers["AAA"].last_close == D(str(close_of("AAA", k_of(D0))))


def test_holdout_window_is_refused(conn: duckdb.DuckDBPyConnection) -> None:
    with pytest.raises(HoldoutError):
        run(conn, Scripted(), config(end=date(2025, 12, 5)))


# ---------------------------------------------------------------- corporate actions


def test_dividend_is_credited_on_ex_date(conn: duckdb.DuckDBPyConnection) -> None:
    conn.execute(
        "INSERT INTO dividends VALUES ('AAA', ?, NULL, 0.50, 'AUD', NULL, 'test', ?, ?, NULL)",
        [D3, available(D3) - timedelta(days=30), NOW],
    )
    plain = run(conn, Scripted({D0: [("AAA", Side.BUY, 1000, "20.00")]}))
    conn.execute("DELETE FROM dividends")
    without = run(conn, Scripted({D0: [("AAA", Side.BUY, 1000, "20.00")]}))
    assert plain.equity[3].cash - without.equity[3].cash == D("500.00")


def test_split_rescales_holding_and_cancels_open_orders(conn: duckdb.DuckDBPyConnection) -> None:
    conn.execute(
        "INSERT INTO corporate_actions VALUES ('AAA', ?, 'split', 2, 'test', ?, ?)",
        [D3, available(D3) - timedelta(days=30), NOW],
    )
    strat = Scripted({D0: [("AAA", Side.BUY, 1000, "20.00")], D2: [("AAA", Side.BUY, 10, "40.00")]})
    result = run(conn, strat)
    assert strat.seen[3].quantity("AAA") == 2000
    assert result.orders[1].outcome is OrderOutcome.CANCELLED


def test_same_day_dividend_is_paid_on_shares_held_before_the_split(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    """A capital return with a consolidation (SUN 2025-02-17, issue #54) is declared per
    pre-consolidation share, so 1000 shares earn 1000 x 0.50 although 500 remain."""
    strategy = {D0: [("AAA", Side.BUY, 1000, "20.00")]}
    conn.execute(
        "INSERT INTO corporate_actions VALUES ('AAA', ?, 'split', 0.5, 'test', ?, ?)",
        [D3, available(D3) - timedelta(days=30), NOW],
    )
    without = run(conn, Scripted(strategy))
    conn.execute(
        "INSERT INTO dividends VALUES ('AAA', ?, NULL, 0.50, 'AUD', NULL, 'test', ?, ?, NULL)",
        [D3, available(D3) - timedelta(days=30), NOW],
    )
    strat = Scripted(strategy)
    paid = run(conn, strat)
    assert strat.seen[3].quantity("AAA") == 500
    assert paid.equity[3].cash - without.equity[3].cash == D("500.00")


# ---------------------------------------------------------------- delistings


def _delist(conn: duckdb.DuckDBPyConnection, ticker: str, on: date, published: datetime) -> None:
    conn.execute(
        "INSERT INTO delistings VALUES (?, ?, 'takeover', NULL, 'test', ?, ?, NULL)",
        [ticker, on, published, published],
    )


def test_delisting_closes_at_recorded_final_return(conn: duckdb.DuckDBPyConnection) -> None:
    _delist(conn, "CCC", D3, available(D0))
    record_delisting_return(conn, "CCC", D3, D("0.25"), now=available(D0))
    result = run(conn, Scripted({D0: [("CCC", Side.BUY, 1000, "10.00")]}))
    trade = next(t for t in result.trades if t.kind == "delisting")
    assert trade.date == D3 and trade.quantity == 1000
    assert trade.price == D(str(close_of("CCC", k_of(D3)))) * D("1.25")
    assert result.delisted_without_return == ()
    assert all(p.positions_value == 0 for p in result.equity[4:])


def test_delisting_without_return_is_flagged(conn: duckdb.DuckDBPyConnection) -> None:
    _delist(conn, "CCC", D3, available(D0))
    result = run(conn, Scripted({D0: [("CCC", Side.BUY, 1000, "10.00")]}))
    trade = next(t for t in result.trades if t.kind == "delisting")
    assert trade.price == D(str(close_of("CCC", k_of(D3))))
    assert result.delisted_without_return == ("CCC",)
    assert any("no recorded final return" in c and "CCC" in c for c in result.caveats)


def test_delisting_not_yet_published_is_not_used(conn: duckdb.DuckDBPyConnection) -> None:
    _delist(conn, "CCC", D3, NOW)  # first seen long after the backtest
    result = run(conn, Scripted({D0: [("CCC", Side.BUY, 1000, "10.00")]}))
    assert not any(t.kind == "delisting" for t in result.trades)


def test_survivorship_caveat_is_reported(conn: duckdb.DuckDBPyConnection) -> None:
    result = run(conn, Scripted())
    (survivorship,) = [c for c in result.caveats if c.startswith("Survivorship bias")]
    assert "upper bounds" in survivorship and "ADR 0010" in survivorship


# ---------------------------------------------------------------- metrics, registry


def _buy_and_hold(conn: duckdb.DuckDBPyConnection, seed: int = 0):  # type: ignore[no-untyped-def]
    strat = Scripted(
        {
            D0: [("AAA", Side.BUY, 4000, "20.00"), ("BBB", Side.BUY, 1500, "50.00")],
            WINDOW[40]: [("AAA", Side.SELL, 4000, "0.01")],
        }
    )
    return run(conn, strat, config(seed=seed))


def test_outputs_equity_trades_and_metrics(conn: duckdb.DuckDBPyConnection) -> None:
    result = _buy_and_hold(conn)
    met = result.metrics
    assert [p.date for p in result.equity] == WINDOW
    assert [p.benchmark for p in result.equity] == [close_of("STW", k_of(d)) for d in WINDOW]
    values = [float(p.equity) for p in result.equity]
    assert met.total_return == pytest.approx(values[-1] / values[0] - 1)
    assert met.max_drawdown == pytest.approx(m.max_drawdown(values))
    for name in ("sharpe", "beta", "alpha", "alpha_tstat", "tracking_error", "information_ratio"):
        assert getattr(met, name) is not None, name
    for ci, point in (
        (met.sharpe_ci, met.sharpe),
        (met.alpha_ci, met.alpha),
        (met.information_ratio_ci, met.information_ratio),
    ):
        assert ci is not None and ci.low < ci.high
        assert point is not None
    assert met.total_costs == sum(t.cost for t in result.trades)
    assert met.round_trips == 1 and met.hit_rate in (0.0, 1.0)
    assert met.turnover > 0 and met.cost_drag > 0


def test_deterministic_given_seed_and_data() -> None:
    def fresh() -> duckdb.DuckDBPyConnection:
        c = connect(Path(":memory:"))
        migrate(c)
        seed(c)
        return c

    a, b = _buy_and_hold(fresh(), seed=7), _buy_and_hold(fresh(), seed=7)
    assert a.model_dump(exclude={"trial_id"}) == b.model_dump(exclude={"trial_id"})
    c = _buy_and_hold(fresh(), seed=8)
    assert c.metrics.sharpe == a.metrics.sharpe
    assert c.metrics.sharpe_ci != a.metrics.sharpe_ci


def test_every_run_writes_a_trial_row(conn: duckdb.DuckDBPyConnection) -> None:
    first = _buy_and_hold(conn)
    second = _buy_and_hold(conn, seed=1)
    by_id = {r.trial_id: r for r in trials(conn, "test")}
    assert set(by_id) == {first.trial_id, second.trial_id}
    rows = [by_id[first.trial_id], by_id[second.trial_id]]
    assert rows[0].data_start == START and rows[0].data_end == END
    assert rows[0].config["strategy"] == "test" and rows[0].config["seed"] == 0
    assert rows[0].config["settings"]["cost_brokerage_min_aud"] == "6.00"
    assert rows[0].n_obs == len(WINDOW) - 1 and rows[0].sharpe is not None
    assert first.metrics.n_trials == 1 and second.metrics.n_trials == 2
    assert second.metrics.deflated_sharpe is not None
    # stored with the trial, and equal to what the run reported
    for result in (first, second):
        row = by_id[result.trial_id]
        assert row.deflated_sharpe == result.metrics.deflated_sharpe
        assert row.n_trials == result.metrics.n_trials
        assert "deflated_sharpe" not in row.metrics and "n_trials" not in row.metrics
    assert _buy_and_hold(conn).metrics.n_trials == 2  # an identical config is not a new trial


def test_write_result(conn: duckdb.DuckDBPyConnection, tmp_path: Path) -> None:
    result = _buy_and_hold(conn)
    paths = write_result(result, tmp_path / "run")
    names = sorted(p.name for p in paths)
    assert names == ["equity.csv", "orders.csv", "round_trips.csv", "summary.json", "trades.csv"]
    summary = json.loads((tmp_path / "run" / "summary.json").read_text())
    assert summary["trial_id"] == result.trial_id and summary["caveats"]
    lines = (tmp_path / "run" / "equity.csv").read_text().splitlines()
    assert len(lines) == len(WINDOW) + 1


def test_research_data_handle_is_used(conn: duckdb.DuckDBPyConnection) -> None:
    data = ResearchData(conn, settings=S)
    strat = Scripted()
    run(conn, strat, data=data)
    assert all(ctx.data is data for ctx in strat.seen)
    assert len(strat.seen) == len(WINDOW) - 1  # no decision on the last day


# ---------------------------------------------------------------- metric maths


def test_regression_recovers_beta_and_alpha() -> None:
    rng = np.random.default_rng(0)
    x = rng.normal(0, 0.01, 500)
    y = 0.0002 + 1.5 * x
    reg = m.regress(y, x)
    assert reg is not None
    assert reg.beta == pytest.approx(1.5)
    assert reg.alpha == pytest.approx(0.0002 * 252)


def test_max_drawdown_and_trade_stats() -> None:
    assert m.max_drawdown([100, 120, 90, 130, 117]) == pytest.approx(0.25)

    def trip(pnl: str) -> RoundTrip:
        return RoundTrip(
            ticker="AAA",
            opened=D0,
            closed=D1,
            quantity=1,
            entry_price=D(1),
            exit_price=D(1),
            pnl=D(pnl),
        )

    stats = m.trade_stats([trip("30"), trip("10"), trip("-10")])
    assert stats.hit_rate == pytest.approx(2 / 3)
    assert stats.win_loss_ratio == pytest.approx(2.0)


def test_turnover_and_cost_drag() -> None:
    # A$200k traded over one year on A$100k: one-way turnover 1.0
    assert m.turnover(D(200_000), 100_000.0, 1.0) == pytest.approx(1.0)
    assert m.cost_drag(D(500), 100_000.0, 0.5) == pytest.approx(0.01)


# ---------------------------------------------------------------- target weights helper


def _ctx(positions: dict[str, int], equity: str = "100000") -> StrategyContext:
    from trader.schemas import Position, Universe

    at = datetime(2024, 4, 1, 17, 30, tzinfo=SYDNEY)
    market = MarketContext(
        as_of=at,
        tickers={
            "AAA": TickerMarket(last_close=D("10.00"), adv_20d=D(1_000_000)),
            "BBB": TickerMarket(last_close=D("1.234"), adv_20d=D(1_000_000)),
        },
    )
    snap = PortfolioSnapshot(
        as_of=at,
        cash=D(equity),
        equity=D(equity),
        peak_equity=D(equity),
        daily_pnl=D(0),
        positions=tuple(
            Position(ticker=t, quantity=q, avg_cost=D(1)) for t, q in positions.items()
        ),
    )
    universe = Universe(as_of=at, effective_from=date(2024, 4, 1), method="proxy", tickers=())
    return StrategyContext(at, date(2024, 4, 1), None, snap, D(equity), market, universe)  # type: ignore[arg-type]


def test_orders_for_target_weights() -> None:
    ctx = _ctx({"AAA": 3000})
    orders = orders_for_target_weights(ctx, {"BBB": D("0.10")}, settings=S)
    sell, buy = orders
    # AAA not in targets: full exit, sells first, limit 1% below and rounded up
    assert (sell.ticker, sell.side, sell.quantity, sell.limit_price) == (
        "AAA",
        Side.SELL,
        3000,
        D("9.90"),
    )
    # BBB: 1.234 x 1.01 = 1.24634 -> 1.245 (step 0.005, rounded down); 10,000 / 1.245 = 8032
    assert (buy.ticker, buy.side, buy.limit_price, buy.quantity) == (
        "BBB",
        Side.BUY,
        D("1.245"),
        8032,
    )


def test_orders_below_minimum_are_skipped() -> None:
    ctx = _ctx({"AAA": 1000})  # A$10,000 = 10%
    assert orders_for_target_weights(ctx, {"AAA": D("0.105")}, settings=S) == []
    (sell,) = orders_for_target_weights(ctx, {"AAA": D("0.05")}, settings=S)
    assert sell.side is Side.SELL and sell.quantity == 505  # 5,000 / 9.90
