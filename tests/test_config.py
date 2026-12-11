from decimal import Decimal

import pytest
from pydantic import ValidationError

from config.settings import Settings, load_risk_limits


def test_limits_file_is_valid() -> None:
    limits = load_risk_limits()
    assert limits.max_position_pct == Decimal("0.10")
    assert limits.long_only is True


def test_default_mode_is_paper(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TRADING_MODE", raising=False)
    assert Settings(_env_file=None).trading_mode == "paper"  # type: ignore[call-arg]


def test_live_requires_confirmation() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, trading_mode="live")  # type: ignore[call-arg]
