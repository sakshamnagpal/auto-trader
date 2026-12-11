from datetime import UTC, datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

from trader.schemas import OrderProposal, RunState, Side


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
