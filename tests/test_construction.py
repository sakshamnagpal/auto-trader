"""Portfolio Constructor (issue #23; FR-DEC-1, FR-DEC-5 to 8, design 11)."""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from config.settings import RiskLimits, Settings, load_risk_limits
from trader.construction import (
    ConstructionConfigError,
    ConstructionInputs,
    ConstructionParams,
    ConstructionResult,
    construct,
)
from trader.construction.constructor import apply_caps
from trader.fills import price_step
from trader.schemas import (
    AlphaScore,
    CovarianceEstimate,
    MarketContext,
    PortfolioSnapshot,
    Position,
    Side,
    TickerMarket,
)

SYDNEY = ZoneInfo("Australia/Sydney")
AS_OF = datetime(2024, 4, 1, 17, 30, tzinfo=SYDNEY)
LIMITS = load_risk_limits()
P = ConstructionParams()
SECTORS = ("Financials", "Materials", "Health Care", "Energy", "Industrials")


def alpha(ticker: str, score: float) -> AlphaScore:
    return AlphaScore(
        ticker=ticker,
        as_of=AS_OF,
        score=score,
        contributions={"low_vol": score * 0.6, "resid_mom_12_1": score * 0.4},
        signal_ids=(f"low_vol.z:{ticker}:x", f"resid_mom_12_1.z:{ticker}:x"),
        model_version="alpha-test",
    )


def cov(vols: dict[str, float], rho: float = 0.3) -> CovarianceEstimate:
    tickers = tuple(sorted(vols))
    v = [vols[t] for t in tickers]
    matrix = tuple(
        tuple(v[i] ** 2 if i == j else rho * v[i] * v[j] for j in range(len(v)))
        for i in range(len(v))
    )
    return CovarianceEstimate(
        as_of=AS_OF,
        tickers=tickers,
        matrix=matrix,
        vols=tuple(v),
        shrinkage=0.5,
        average_correlation=rho,
        window_days=252,
    )


def scenario(
    n: int = 20,
    *,
    equity: Decimal = Decimal("1000000"),
    cash: Decimal | None = None,
    settled: Decimal | None = None,
    positions: dict[str, int] | None = None,
    scores: dict[str, float] | None = None,
    vols: dict[str, float] | None = None,
    adv: Decimal = Decimal("10000000"),
    price: Decimal = Decimal("20"),
    sectors: dict[str, str] | None = None,
    **kw: object,
) -> ConstructionInputs:
    tickers = [f"T{i:02d}" for i in range(n)]
    scores = scores if scores is not None else {t: 1.0 - 0.04 * i for i, t in enumerate(tickers)}
    vols = vols if vols is not None else {t: 0.15 + 0.01 * i for i, t in enumerate(tickers)}
    sectors = sectors or {t: SECTORS[i % len(SECTORS)] for i, t in enumerate(tickers)}
    positions = positions or {}
    held_value = sum((q * price for q in positions.values()), Decimal(0))
    cash = equity - held_value if cash is None else cash
    data: dict[str, object] = {
        "as_of": AS_OF,
        "alpha": [alpha(t, s) for t, s in scores.items()],
        "vol": vols,
        "covariance": cov(vols),
        "market": MarketContext(
            as_of=AS_OF,
            tickers={
                t: TickerMarket(last_close=price, adv_20d=adv, sector=sectors.get(t))
                for t in set(tickers) | set(positions)
            },
        ),
        "portfolio": PortfolioSnapshot(
            as_of=AS_OF,
            cash=cash,
            positions=tuple(
                Position(ticker=t, quantity=q, avg_cost=price) for t, q in positions.items()
            ),
            equity=equity,
            peak_equity=equity,
            daily_pnl=Decimal(0),
        ),
        "settled_cash": cash if settled is None else settled,
        "universe": tickers,
    }
    data.update(kw)
    return ConstructionInputs(**data)  # type: ignore[arg-type]


def run(
    inputs: ConstructionInputs, kind: str = "scheduled", params: ConstructionParams = P
) -> ConstructionResult:
    return construct(inputs, params, LIMITS, kind=kind)  # type: ignore[arg-type]


def weights(result: ConstructionResult) -> dict[str, Decimal]:
    return {w.ticker: w.weight for w in result.target.weights}


# ---------------------------------------------------------------- config


def test_defaults_sit_below_the_risk_limits() -> None:
    ConstructionParams.from_settings(Settings()).check_against(LIMITS)


@pytest.mark.parametrize(
    "change",
    [
        {"name_cap": Decimal("0.10")},
        {"sector_cap": Decimal("0.30")},
        {"adv_cap": Decimal("0.01")},
        {"limit_offset": Decimal("0.03")},
        {"n": 15},
        {"max_orders": 10},
    ],
)
def test_caps_at_or_above_a_limit_are_refused(change: dict[str, object]) -> None:
    with pytest.raises(ConstructionConfigError):
        replace(P, **change).check_against(LIMITS)  # type: ignore[arg-type]
    with pytest.raises(ConstructionConfigError):
        run(scenario(), params=replace(P, **change))  # type: ignore[arg-type]


# ---------------------------------------------------------------- weights


def test_name_cap_redistributes_in_proportion() -> None:
    raw = {"A": 0.5, "B": 0.3, "C": 0.2}
    w = apply_caps(raw, {"A": "s1", "B": "s2", "C": "s3"}, name_cap=0.4, sector_cap=1.0)
    assert w == pytest.approx({"A": 0.4, "B": 0.36, "C": 0.24})


def test_sector_cap_redistributes_and_strands_the_rest_in_cash() -> None:
    raw = {"A": 0.4, "B": 0.4, "C": 0.2}
    w = apply_caps(raw, {"A": "s1", "B": "s1", "C": "s2"}, name_cap=0.5, sector_cap=0.5)
    assert w["A"] + w["B"] == pytest.approx(0.5)
    assert w["C"] == pytest.approx(0.5)
    tight = apply_caps(raw, {"A": "s1", "B": "s1", "C": "s2"}, name_cap=0.3, sector_cap=0.5)
    assert tight["C"] == pytest.approx(0.3)
    assert math.fsum(tight.values()) == pytest.approx(0.8)  # 0.2 stays in cash


def test_scheduled_build_selects_top_n_by_alpha_inverse_vol() -> None:
    result = run(scenario(), params=replace(P, max_orders=9))
    w = weights(result)
    assert set(w) == {f"T{i:02d}" for i in range(12)}
    assert all(v <= P.name_cap for v in w.values())
    assert result.target.gross_exposure <= 1
    assert result.target.rebalance_kind == "scheduled"
    # Lower volatility gets more weight where no cap binds.
    assert w["T00"] >= w["T11"]


def test_volatility_target_scales_gross_exposure() -> None:
    hot = {f"T{i:02d}": 0.6 for i in range(20)}
    result = run(scenario(vols=hot))
    assert result.target.forecast_vol == pytest.approx(P.vol_target, rel=1e-3)
    assert result.target.gross_exposure < Decimal("0.5")
    calm = run(scenario(vols={f"T{i:02d}": 0.1 for i in range(20)}))
    assert calm.target.forecast_vol < P.vol_target  # g capped at 1, never levered


def test_negative_alpha_never_selected() -> None:
    scores = {f"T{i:02d}": (-0.1 if i % 2 else 0.5) for i in range(20)}
    assert all(
        not t.endswith(("1", "3", "5", "7", "9")) for t in weights(run(scenario(scores=scores)))
    )


def test_tickers_without_a_covariance_estimate_are_not_eligible() -> None:
    inputs = scenario()
    vols = {t: v for t, v in inputs.vol.items() if t != "T00"}
    result = run(replace(inputs, covariance=cov(vols)))
    assert "T00" not in weights(result)


# ---------------------------------------------------------------- trades


def test_order_cap_defers_the_rest_in_alpha_order() -> None:
    result = run(scenario())
    assert len(result.candidates) == P.max_orders
    assert all(p.side is Side.BUY for p in result.candidates)
    assert [p.ticker for p in result.candidates] == [f"T{i:02d}" for i in range(9)]
    assert result.deferred == {"T09": "order cap", "T10": "order cap", "T11": "order cap"}


def test_sells_come_before_buys() -> None:
    positions = {"X1": 1000, "X2": 1000}
    inputs = scenario(positions=positions)
    result = run(inputs)
    sides = [p.side for p in result.candidates]
    assert sides[:2] == [Side.SELL, Side.SELL]
    assert all(p.quantity == 1000 for p in result.candidates[:2])  # full exits
    assert "left the universe" in result.candidates[0].rationale.lower()
    assert result.candidates[0].signal_ids == ("construction:exit:X1",)


def test_rank_buffer_keeps_holdings_within_2n() -> None:
    scores = {f"T{i:02d}": 1.0 - 0.02 * i for i in range(40)}
    positions = {"T20": 2000, "T30": 2000}
    result = run(scenario(40, scores=scores, positions=positions))
    w = weights(result)
    assert "T20" in w  # rank 20 < 24: kept
    assert "T30" not in w  # rank 30: sold
    sells = {p.ticker for p in result.candidates if p.side is Side.SELL}
    assert "T30" in sells and "T20" not in sells


def test_holding_with_negative_alpha_is_sold() -> None:
    scores = {f"T{i:02d}": 1.0 - 0.04 * i for i in range(20)}
    scores["T01"] = -0.2
    result = run(scenario(scores=scores, positions={"T01": 2000}))
    assert any(p.ticker == "T01" and p.side is Side.SELL for p in result.candidates)


def test_no_trade_band() -> None:
    first = run(scenario())
    target = weights(first)
    equity = Decimal("1000000")
    # Hold each target almost exactly; nothing should trade.
    positions = {t: int(w * equity / 20) for t, w in target.items()}
    again = run(scenario(positions=positions))
    assert again.candidates == ()


def test_minimum_order_value() -> None:
    result = run(scenario(equity=Decimal("10000")))
    assert result.candidates == ()  # every buy is below A$1,000


def test_buys_limited_by_settled_cash_in_alpha_order() -> None:
    result = run(scenario(settled=Decimal("100000")))
    notional = sum(p.quantity * p.limit_price for p in result.candidates)
    assert notional <= Decimal("100000")
    assert result.candidates[0].ticker == "T00"
    assert any(v == "cash or cap headroom" for v in result.deferred.values())


def test_liquidity_cap_limits_each_trade() -> None:
    result = run(scenario(adv=Decimal("100000")))
    for p in result.candidates:
        assert p.quantity <= math.floor(P.adv_cap * Decimal("100000"))
    assert any(v == "liquidity cap" for v in result.deferred.values())


def test_limit_prices_are_offset_and_on_the_grid() -> None:
    result = run(scenario(price=Decimal("1.234"), positions={"X1": 50000}))
    for p in result.candidates:
        last = Decimal("1.234")
        assert p.limit_price % price_step(p.limit_price) == 0
        assert abs(p.limit_price / last - 1) <= P.limit_offset
        assert (p.limit_price < last) == (p.side is Side.SELL)


def test_proposals_carry_target_weight_and_alpha_rationale() -> None:
    result = run(scenario())
    first = result.candidates[0]
    assert first.target_weight == weights(result)["T00"]
    assert "Alpha +1.000" in first.rationale and "low_vol" in first.rationale
    assert first.proposal_id == "2024-04-01-T00-BUY"
    assert first.confidence is None


def test_restricted_holding_is_exited() -> None:
    result = run(scenario(positions={"T00": 1000}, restricted=("T00",)), "event")
    sells = [p for p in result.candidates if p.side is Side.SELL]
    assert [p.ticker for p in sells] == ["T00"] and "restricted" in sells[0].rationale


# ---------------------------------------------------------------- event days


def test_event_day_leaves_other_holdings_alone() -> None:
    positions = {"T05": 3000, "T06": 1000}  # T05 at 6%, T06 at 2%: off target, no event
    result = run(scenario(positions=positions), "event")
    assert result.candidates == ()
    assert result.target.rebalance_kind == "event"
    assert weights(result) == {"T05": Decimal("0.06"), "T06": Decimal("0.02")}


def test_event_day_rules() -> None:
    base = scenario(positions={"T05": 3000})
    result = run(replace(base, event_tickers=("T00", "T15")), "event")
    tickers = {p.ticker: p for p in result.candidates}
    assert set(tickers) == {"T00"}  # T15 ranks outside the top N
    assert tickers["T00"].side is Side.BUY
    assert weights(result)["T00"] <= P.name_cap

    scores = {f"T{i:02d}": 1.0 - 0.04 * i for i in range(20)}
    scores["T05"] = -0.3
    neg = run(
        replace(scenario(positions={"T05": 3000}, scores=scores), event_tickers=("T05",)), "event"
    )
    assert [(p.ticker, p.side) for p in neg.candidates] == [("T05", Side.SELL)]


def test_deferred_trades_carry_over_to_the_next_day() -> None:
    first = run(scenario())
    assert set(first.deferred) == {"T09", "T10", "T11"}
    filled = {p.ticker: p.quantity for p in first.candidates}
    held_value = sum((q * Decimal("20") for q in filled.values()), Decimal(0))
    nxt = scenario(positions=filled, cash=Decimal("1000000") - held_value)
    result = run(replace(nxt, prior_target=first.target, pending=tuple(first.deferred)), "event")
    assert {p.ticker for p in result.candidates} == {"T09", "T10", "T11"}
    assert result.deferred == {}


# ---------------------------------------------------------------- properties


def _sector_of(inputs: ConstructionInputs, t: str) -> str:
    m = inputs.market.tickers.get(t)
    return (m.sector if m and m.sector else None) or "UNKNOWN"


@st.composite
def scenarios(draw: st.DrawFn) -> tuple[ConstructionInputs, str]:
    n = draw(st.integers(min_value=1, max_value=30))
    tickers = [f"T{i:02d}" for i in range(n)]
    scores = {t: draw(st.floats(-1, 1, allow_nan=False)) for t in tickers}
    vols = {t: draw(st.floats(0.1, 0.8)) for t in tickers}
    n_sectors = draw(st.integers(1, 5))
    sectors = {t: SECTORS[draw(st.integers(0, n_sectors - 1))] for t in tickers}
    prices = {
        t: Decimal(str(draw(st.sampled_from([0.05, 0.5, 1.99, 3.0, 20.0, 150.0])))) for t in tickers
    }
    advs = {t: Decimal(draw(st.integers(0, 5_000_000))) for t in tickers}
    equity = Decimal(draw(st.integers(10_000, 5_000_000)))
    positions: dict[str, int] = {}
    held_value = Decimal(0)
    for t in draw(st.lists(st.sampled_from(tickers), max_size=15, unique=True)):
        budget = (equity - held_value) * Decimal(str(draw(st.floats(0, 0.15))))
        q = int(budget / prices[t])
        if q > 0:
            positions[t] = q
            held_value += q * prices[t]
    cash = equity - held_value
    settled = cash * Decimal(str(draw(st.floats(0, 1))))
    universe = [t for t in tickers if draw(st.booleans()) or t not in positions]
    restricted = tuple(t for t in tickers if draw(st.integers(0, 9)) == 0)
    kind = draw(st.sampled_from(["scheduled", "event"]))
    events = tuple(t for t in tickers if draw(st.booleans()))
    inputs = ConstructionInputs(
        as_of=AS_OF,
        alpha=[alpha(t, s) for t, s in scores.items()],
        vol=vols,
        covariance=cov(vols),
        market=MarketContext(
            as_of=AS_OF,
            tickers={
                t: TickerMarket(last_close=prices[t], adv_20d=advs[t], sector=sectors[t])
                for t in tickers
            },
        ),
        portfolio=PortfolioSnapshot(
            as_of=AS_OF,
            cash=cash,
            positions=tuple(
                Position(ticker=t, quantity=q, avg_cost=prices[t]) for t, q in positions.items()
            ),
            equity=equity,
            peak_equity=equity,
            daily_pnl=Decimal(0),
        ),
        settled_cash=settled,
        universe=universe,
        restricted=restricted,
        event_tickers=events,
    )
    return inputs, kind


def _check(inputs: ConstructionInputs, result: ConstructionResult, limits: RiskLimits) -> None:
    equity = inputs.portfolio.equity
    target = result.target
    # Target caps (scheduled targets are built under the constructor caps).
    assert target.gross_exposure <= 1
    if target.rebalance_kind == "scheduled":
        assert len(target.weights) <= P.n
        assert all(w.weight <= P.name_cap for w in target.weights)
        by_sector: dict[str, Decimal] = {}
        for w in target.weights:
            s = _sector_of(inputs, w.ticker)
            by_sector[s] = by_sector.get(s, Decimal(0)) + w.weight
        assert all(v <= P.sector_cap for v in by_sector.values())

    # Every proposal within the risk limits.
    held = {p.ticker: p.quantity for p in inputs.portfolio.positions}
    value = {t: q * inputs.market.tickers[t].last_close for t, q in held.items()}
    sector_value: dict[str, Decimal] = {}
    for t, v in value.items():
        sector_value[_sector_of(inputs, t)] = (
            sector_value.get(_sector_of(inputs, t), Decimal(0)) + v
        )
    names = len([q for q in held.values() if q > 0])
    cash = inputs.settled_cash
    assert len(result.candidates) <= P.max_orders < limits.max_orders_per_day
    assert len({p.proposal_id for p in result.candidates}) == len(result.candidates)
    for p in result.candidates:
        m = inputs.market.tickers[p.ticker]
        assert abs(p.limit_price / m.last_close - 1) <= limits.max_price_deviation_pct
        assert p.quantity <= limits.max_adv_participation_pct * m.adv_20d
        if p.side is Side.SELL:
            assert p.quantity <= held.get(p.ticker, 0)  # long only
            if p.quantity == held.get(p.ticker, 0):
                names -= 1
            continue
        assert p.ticker in set(inputs.universe) and p.ticker not in set(inputs.restricted)
        notional = p.quantity * p.limit_price
        cash -= notional
        assert cash >= 0
        if held.get(p.ticker, 0) == 0:
            names += 1
        assert names <= limits.max_open_positions
        assert value.get(p.ticker, Decimal(0)) + notional <= limits.max_position_pct * equity
        s = _sector_of(inputs, p.ticker)
        sector_value[s] = sector_value.get(s, Decimal(0)) + notional
        assert sector_value[s] <= limits.max_sector_pct * equity


@settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(scenarios())
def test_property_caps_and_risk_limits(case: tuple[ConstructionInputs, str]) -> None:
    inputs, kind = case
    result = construct(inputs, P, LIMITS, kind=kind)  # type: ignore[arg-type]
    _check(inputs, result, LIMITS)


def test_new_names_wait_while_exits_are_throttled_at_the_positions_limit() -> None:
    # 15 holdings ranked 25 to 39 (outside 2N): all exits, but their ADV is tiny, so
    # no exit completes today. New names must not take the book above 15 positions.
    scores = {f"T{i:02d}": 1.0 - 0.02 * i for i in range(40)}
    held = {f"T{i:02d}": 500 for i in range(25, 40)}
    inputs = scenario(40, scores=scores, positions=held)
    tickers = {
        t: (m.model_copy(update={"adv_20d": Decimal("10000")}) if t in held else m)
        for t, m in inputs.market.tickers.items()
    }
    inputs = replace(inputs, market=inputs.market.model_copy(update={"tickers": tickers}))
    # A loose order limit, so only the positions limit can stop the buys.
    limits = LIMITS.model_copy(update={"max_orders_per_day": 100})
    result = construct(inputs, replace(P, max_orders=50), limits, kind="scheduled")
    sells = [p for p in result.candidates if p.side is Side.SELL]
    assert len(sells) == 15 and all(p.quantity == 80 for p in sells)  # 0.8% of 10,000
    assert not [p for p in result.candidates if p.side is Side.BUY]
    assert set(result.deferred.values()) >= {"open positions limit", "liquidity cap"}
