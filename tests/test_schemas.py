from datetime import UTC, datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

from trader.schemas import (
    AlphaScore,
    FundamentalSignal,
    MarketContext,
    OrderProposal,
    PMDecision,
    QuantSignal,
    RunState,
    Side,
    TargetPortfolio,
    TargetWeight,
    TickerMarket,
)


def _proposal(**overrides: object) -> OrderProposal:
    data: dict[str, object] = {
        "proposal_id": "p-1",
        "ticker": "BHP",
        "side": Side.BUY,
        "quantity": 100,
        "limit_price": Decimal("45.10"),
        "confidence": 0.6,
        "rationale": "Momentum positive and results beat guidance.",
        "signal_ids": ("q-1",),
    }
    data.update(overrides)
    return OrderProposal.model_validate(data)


def test_valid_proposal() -> None:
    assert _proposal().order_type == "LIMIT"


@pytest.mark.parametrize(
    "overrides",
    [
        {"quantity": 0},
        {"limit_price": Decimal("0")},
        {"confidence": 1.5},
        {"signal_ids": ()},
        {"ticker": "bhp"},
        {"order_type": "MARKET"},
        {"unexpected": "field"},
    ],
)
def test_invalid_proposals_rejected(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        _proposal(**overrides)


def test_run_state_requires_aware_datetime() -> None:
    with pytest.raises(ValidationError):
        RunState(run_id="r-1", as_of=datetime(2026, 12, 11))  # noqa: DTZ001
    state = RunState(run_id="r-1", as_of=datetime(2026, 12, 11, tzinfo=UTC))
    assert state.mode == "paper"


# ---------------------------------------------------------------- [A1] issue #18

AS_OF = datetime(2026, 12, 11, 8, tzinfo=UTC)
NAIVE = datetime(2026, 12, 11, 8)  # noqa: DTZ001


def test_proposal_confidence_optional_and_target_weight() -> None:
    p = _proposal(confidence=None, target_weight=Decimal("0.0625"))
    assert p.confidence is None
    assert p.target_weight == Decimal("0.0625")
    assert _proposal().target_weight is None


@pytest.mark.parametrize("weight", [Decimal("-0.01"), Decimal("1.01")])
def test_proposal_target_weight_bounds(weight: Decimal) -> None:
    with pytest.raises(ValidationError):
        _proposal(target_weight=weight)


def test_proposal_target_weight_is_decimal() -> None:
    assert isinstance(_proposal(target_weight="0.05").target_weight, Decimal)


def _fundamental(**overrides: object) -> FundamentalSignal:
    data: dict[str, object] = {
        "signal_id": "f-1",
        "ticker": "CBA",
        "as_of": AS_OF,
        "stance": "positive",
        "thesis": "Margins recovering.",
        "model_id": "claude-sonnet-5-5",
        "source_ids": ("ann-1",),
    }
    data.update(overrides)
    return FundamentalSignal.model_validate(data)


def test_fundamental_signal_source_ids() -> None:
    assert _fundamental().source_ids == ("ann-1",)


@pytest.mark.parametrize("overrides", [{"source_ids": ()}, {"source_ids": None}, {"as_of": NAIVE}])
def test_fundamental_signal_invalid(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        _fundamental(**overrides)


def test_quant_signal_requires_source_ids() -> None:
    with pytest.raises(ValidationError):
        QuantSignal(
            signal_id="q", ticker="BHP", as_of=AS_OF, name="low_vol", value=0.1, source_ids=()
        )


def _alpha(**overrides: object) -> AlphaScore:
    data: dict[str, object] = {
        "ticker": "BHP",
        "as_of": AS_OF,
        "score": 0.75,
        "contributions": {"low_vol.z": 0.5, "resid_mom_12_1.z": 0.25},
        "signal_ids": ("low_vol.z:BHP:2026-12-11", "resid_mom_12_1.z:BHP:2026-12-11"),
        "model_version": "alpha-v1",
    }
    data.update(overrides)
    return AlphaScore.model_validate(data)


def test_alpha_score_valid() -> None:
    a = _alpha()
    assert a.score == pytest.approx(sum(a.contributions.values()))


@pytest.mark.parametrize(
    "overrides",
    [
        {"as_of": NAIVE},
        {"score": 1.0},  # does not equal the sum of contributions
        {"signal_ids": ()},
        {"model_version": ""},
        {"ticker": "bhp"},
        {"extra": 1},
    ],
)
def test_alpha_score_invalid(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        _alpha(**overrides)


def _tw(ticker: str = "BHP", weight: str = "0.06", **overrides: object) -> TargetWeight:
    data: dict[str, object] = {
        "ticker": ticker,
        "weight": Decimal(weight),
        "alpha_score": 0.75,
        "vol_forecast": 0.22,
    }
    data.update(overrides)
    return TargetWeight.model_validate(data)


def test_target_weight_valid() -> None:
    assert isinstance(_tw().weight, Decimal)


@pytest.mark.parametrize(
    "overrides",
    [
        {"weight": Decimal("-0.01")},
        {"weight": Decimal("1.5")},
        {"vol_forecast": 0.0},
    ],
)
def test_target_weight_invalid(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        _tw(**overrides)


def _portfolio(**overrides: object) -> TargetPortfolio:
    data: dict[str, object] = {
        "as_of": AS_OF,
        "weights": (_tw("BHP", "0.06"), _tw("CBA", "0.08")),
        "gross_exposure": Decimal("0.14"),
        "vol_target": 0.15,
        "forecast_vol": 0.12,
        "rebalance_kind": "scheduled",
        "constructor_version": "construct-v1",
    }
    data.update(overrides)
    return TargetPortfolio.model_validate(data)


def test_target_portfolio_valid() -> None:
    tp = _portfolio()
    assert tp.gross_exposure == Decimal("0.14")
    assert _portfolio(weights=(), gross_exposure=Decimal(0)).weights == ()
    assert _portfolio(rebalance_kind="event").rebalance_kind == "event"


@pytest.mark.parametrize(
    "overrides",
    [
        {"as_of": NAIVE},
        {"rebalance_kind": "adhoc"},
        {"gross_exposure": Decimal("0.20")},  # does not match the weights
        {"weights": (_tw("BHP"), _tw("BHP")), "gross_exposure": Decimal("0.12")},
        {
            "weights": tuple(_tw(t, "0.3") for t in ("BHP", "CBA", "CSL", "WBC")),
            "gross_exposure": Decimal("1.2"),
        },  # over 100% gross
        {"vol_target": 0.0},
        {"forecast_vol": -0.1},
        {"constructor_version": ""},
    ],
)
def test_target_portfolio_invalid(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        _portfolio(**overrides)


def _decision(**overrides: object) -> PMDecision:
    data: dict[str, object] = {
        "proposal_id": "p-1",
        "action": "keep",
        "scale": Decimal("1"),
        "rationale": "Alpha driven by low_vol.z; no adverse events.",
        "signal_ids": ("low_vol.z:BHP:2026-12-11",),
    }
    data.update(overrides)
    return PMDecision.model_validate(data)


def test_pm_decision_valid() -> None:
    assert _decision().scale == Decimal("1")
    assert _decision(action="reduce", scale=Decimal("0.5")).action == "reduce"
    assert _decision(action="drop", scale=Decimal("0")).scale == 0
    assert isinstance(_decision(scale="0.25", action="reduce").scale, Decimal)


@pytest.mark.parametrize(
    "overrides",
    [
        {"scale": Decimal("1.01")},
        {"scale": Decimal("-0.1")},
        {"action": "increase"},
        {"action": "drop", "scale": Decimal("0.5")},  # drop implies scale 0
        {"action": "drop", "scale": Decimal("1")},
        {"signal_ids": ()},
        {"rationale": ""},
    ],
)
def test_pm_decision_invalid(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        _decision(**overrides)


def test_run_state_new_fields() -> None:
    state = RunState(run_id="r-1", as_of=AS_OF)
    assert state.market_context is None
    assert state.alpha_scores == ()
    assert state.target_portfolio is None
    assert state.candidates == ()
    assert state.pm_decisions == ()

    ctx = MarketContext(
        as_of=AS_OF,
        tickers={"BHP": TickerMarket(last_close=Decimal("45"), adv_20d=Decimal("1e6"))},
    )
    full = state.model_copy(
        update={
            "market_context": ctx,
            "alpha_scores": (_alpha(),),
            "target_portfolio": _portfolio(),
            "candidates": (_proposal(target_weight=Decimal("0.06")),),
            "pm_decisions": (_decision(),),
        }
    )
    again = RunState.model_validate_json(full.model_dump_json())
    assert again == full
    assert isinstance(again.target_portfolio.weights[0].weight, Decimal)  # type: ignore[union-attr]
