"""Transaction cost model (issue #13). Expected values are worked by hand."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from config.settings import Settings
from trader.costs import cost_breakdown, estimate_cost, half_spread_bps
from trader.schemas import (
    MarketContext,
    Order,
    OrderProposal,
    OrderStatus,
    Side,
    TickerMarket,
)

D = Decimal
AS_OF = datetime(2026, 12, 14, 7, tzinfo=UTC)
S = Settings()


def context(**tickers: tuple[str, str]) -> MarketContext:
    return MarketContext(
        as_of=AS_OF,
        tickers={
            t: TickerMarket(last_close=D(close), adv_20d=D(adv))
            for t, (close, adv) in tickers.items()
        },
    )


def proposal(ticker: str, quantity: int, limit: str, side: Side = Side.BUY) -> OrderProposal:
    return OrderProposal(
        proposal_id="p1",
        ticker=ticker,
        side=side,
        quantity=quantity,
        limit_price=D(limit),
        confidence=0.5,
        rationale="Constructor candidate for the cost model tests.",
        signal_ids=("s1",),
    )


# ---------------------------------------------------------------- acceptance criteria


def test_minimum_brokerage_applies_to_a_small_order() -> None:
    # 100 shares at A$10 = A$1,000. 0.08% = A$0.80 < A$6.00 minimum.
    # Brokerage 6.00 x 1.10 GST = 6.60.
    # ADV 2,000,000 shares x A$10 = A$20m a day: tier 2, 8 bps -> 1,000 x 0.0008 = 0.80.
    # Participation 100 / 2,000,000 = 0.00005; sqrt = 0.0070711; impact 0.70711 bps
    # -> 1,000 x 0.000070711 = 0.0707 -> 0.07. Total 7.47.
    ctx = context(AAA=("10", "2000000"))
    parts = cost_breakdown(proposal("AAA", 100, "10"), ctx)
    assert (parts.brokerage, parts.spread, parts.impact) == (D("6.60"), D("0.80"), D("0.07"))
    assert parts.total == D("7.47")
    assert estimate_cost(proposal("AAA", 100, "10"), ctx) == D("7.47")


def test_large_order_pays_square_root_impact() -> None:
    # 40,000 shares at A$25 = A$1,000,000. Brokerage 0.08% = 800 x 1.10 = 880.00.
    # ADV 400,000 x A$25 = A$10m: tier 2, 8 bps -> 800.00.
    # Participation 40,000 / 400,000 = 10%; sqrt = 0.316227766; impact 31.6227766 bps
    # -> 1,000,000 x 0.00316227766 = 3,162.28. Total 4,842.28.
    parts = cost_breakdown(proposal("BBB", 40000, "25"), context(BBB=("25", "400000")))
    assert parts.participation == D("0.1")
    assert parts.impact_bps == pytest.approx(D("31.6227766"), abs=D("0.0000001"))
    assert (parts.brokerage, parts.spread, parts.impact) == (D("880.00"), D("800.00"), D("3162.28"))
    assert parts.total == D("4842.28")


def test_impact_grows_with_square_root_of_participation() -> None:
    # 1% of ADV -> 10 bps; 4% -> 20 bps (coefficient 100 bps).
    ctx = context(CCC=("10", "1000000"))
    assert cost_breakdown(proposal("CCC", 10000, "10"), ctx).impact_bps == D("10")
    assert cost_breakdown(proposal("CCC", 40000, "10"), ctx).impact_bps == D("20")


# ---------------------------------------------------------------- components


def test_brokerage_above_minimum_is_percentage_plus_gst() -> None:
    # A$10,000 notional: 0.08% = 8.00 > 6.00 -> 8.00 x 1.10 = 8.80
    parts = cost_breakdown(proposal("AAA", 1000, "10"), context(AAA=("10", "100000000")))
    assert parts.brokerage == D("8.80")


@pytest.mark.parametrize(
    ("traded_value", "bps"),
    [
        ("50000000", "3"),  # exactly the tier 1 edge
        ("49999999.99", "8"),
        ("5000000", "8"),  # exactly the tier 2 edge
        ("4999999.99", "20"),
        ("1", "20"),
    ],
)
def test_half_spread_tiers(traded_value: str, bps: str) -> None:
    assert half_spread_bps(D(traded_value), S) == D(bps)


def test_spread_uses_traded_value_not_shares() -> None:
    # 1,000,000 shares a day at A$60 = A$60m -> tier 1 (3 bps), though share ADV is small.
    parts = cost_breakdown(proposal("CBA", 10, "60"), context(CBA=("60", "1000000")))
    assert parts.half_spread_bps == D("3")


def test_fill_price_overrides_limit_price() -> None:
    ctx = context(AAA=("10", "100000000"))
    at_limit = cost_breakdown(proposal("AAA", 10000, "10"), ctx)
    at_fill = cost_breakdown(proposal("AAA", 10000, "10"), ctx, price=D("9.50"))
    assert at_limit.notional == D("100000") and at_fill.notional == D("95000.00")
    assert at_fill.brokerage == D("83.60")  # 95,000 x 0.0008 = 76.00 x 1.10


def test_buys_and_sells_cost_the_same() -> None:
    ctx = context(AAA=("10", "2000000"))
    buy = estimate_cost(proposal("AAA", 5000, "10", Side.BUY), ctx)
    sell = estimate_cost(proposal("AAA", 5000, "10", Side.SELL), ctx)
    assert buy == sell


def test_accepts_an_order() -> None:
    order = Order(
        client_order_id="r1-p1",
        verdict_id="v1",
        ticker="AAA",
        side=Side.BUY,
        quantity=100,
        limit_price=D("10"),
        status=OrderStatus.SUBMITTED,
    )
    assert estimate_cost(order, context(AAA=("10", "2000000"))) == D("7.47")


def test_parameters_come_from_settings() -> None:
    cheap = Settings(cost_brokerage_min_aud=D("0"), cost_gst_rate=D("0"))
    # 100 x A$10: brokerage 0.08% of 1,000 = 0.80, no minimum or GST
    parts = cost_breakdown(
        proposal("AAA", 100, "10"), context(AAA=("10", "2000000")), settings=cheap
    )
    assert parts.brokerage == D("0.80")


def test_settings_defaults_match_issue_13() -> None:
    assert (S.cost_brokerage_pct, S.cost_brokerage_min_aud, S.cost_gst_rate) == (
        D("0.0008"),
        D("6.00"),
        D("0.10"),
    )
    assert (S.cost_spread_tier1_bps, S.cost_spread_tier2_bps, S.cost_spread_tier3_bps) == (
        D("3"),
        D("8"),
        D("20"),
    )
    assert S.cost_impact_coef_bps == D("100")


# ---------------------------------------------------------------- errors


def test_missing_ticker_or_zero_adv_is_an_error() -> None:
    with pytest.raises(KeyError, match="ZZZ"):
        estimate_cost(proposal("ZZZ", 100, "10"), context(AAA=("10", "1000")))
    with pytest.raises(ValueError, match="adv_20d"):
        estimate_cost(proposal("AAA", 100, "10"), context(AAA=("10", "0")))
    with pytest.raises(ValueError, match="price"):
        estimate_cost(proposal("AAA", 100, "10"), context(AAA=("10", "1000")), price=D("0"))


# ---------------------------------------------------------------- properties


@given(
    q1=st.integers(min_value=1, max_value=500_000),
    q2=st.integers(min_value=1, max_value=500_000),
    price=st.decimals(min_value=D("0.01"), max_value=D("500"), places=2),
    adv=st.integers(min_value=1_000, max_value=50_000_000),
)
def test_cost_is_at_least_minimum_brokerage_and_grows_with_size(
    q1: int, q2: int, price: Decimal, adv: int
) -> None:
    ctx = context(AAA=(str(price), str(adv)))
    small, large = sorted((q1, q2))
    c_small = cost_breakdown(proposal("AAA", small, str(price)), ctx)
    c_large = cost_breakdown(proposal("AAA", large, str(price)), ctx)
    assert c_small.brokerage >= D("6.60")
    assert c_small.total >= c_small.brokerage
    assert c_large.total >= c_small.total
    assert c_small.total == c_small.brokerage + c_small.spread + c_small.impact


# ---------------------------------------------------------------- MarketContext contract


def test_market_context_validation() -> None:
    from pydantic import ValidationError

    ok = MarketContext(
        as_of=AS_OF,
        tickers={
            "BHP": TickerMarket(last_close=D("45.10"), adv_20d=D("7000000"), sector="Materials")
        },
    )
    assert ok.get("BHP").sector == "Materials"
    with pytest.raises(ValidationError):
        TickerMarket(last_close=D("0"), adv_20d=D("1"))
    with pytest.raises(ValidationError):
        TickerMarket(last_close=D("1"), adv_20d=D("-1"))
    with pytest.raises(ValidationError):
        MarketContext(as_of=datetime(2026, 12, 14), tickers={})  # noqa: DTZ001
    with pytest.raises(ValidationError):
        MarketContext(
            as_of=AS_OF, tickers={"bad-code": TickerMarket(last_close=D("1"), adv_20d=D("1"))}
        )
