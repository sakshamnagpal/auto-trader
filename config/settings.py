"""Typed settings: the single source of truth for runtime parameters.

Secrets and environment-specific values come from environment variables (or .env).
Risk limits come from config/limits.yaml, which is human-owned.
Issue M0-5 extends this module to cover every variable in .env.example.
"""

from __future__ import annotations

from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

CONFIG_DIR = Path(__file__).resolve().parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    trading_mode: Literal["paper", "live"] = "paper"
    live_trading_confirmed: bool = False
    kill_switch: bool = False

    anthropic_api_key: SecretStr | None = None
    llm_daily_budget_aud: Decimal = Decimal("3.0")

    duckdb_path: Path = Path("data/trader.duckdb")

    @model_validator(mode="after")
    def _live_needs_confirmation(self) -> Settings:
        if self.trading_mode == "live" and not self.live_trading_confirmed:
            raise ValueError("TRADING_MODE=live requires LIVE_TRADING_CONFIRMED=true")
        return self


class RiskLimits(BaseModel):
    """Validated contents of config/limits.yaml. Unknown keys are rejected."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_position_pct: Decimal = Field(gt=0, le=1)
    max_sector_pct: Decimal = Field(gt=0, le=1)
    max_open_positions: int = Field(gt=0)
    max_orders_per_day: int = Field(gt=0)
    daily_loss_halt_pct: Decimal = Field(gt=0, le=1)
    drawdown_halt_pct: Decimal = Field(gt=0, le=1)
    max_price_deviation_pct: Decimal = Field(gt=0, le=1)
    max_adv_participation_pct: Decimal = Field(gt=0, le=1)
    long_only: bool = True
    restricted_tickers: tuple[str, ...] = ()


@lru_cache
def get_settings() -> Settings:
    return Settings()


def load_risk_limits(path: Path = CONFIG_DIR / "limits.yaml") -> RiskLimits:
    raw = yaml.safe_load(path.read_text())
    return RiskLimits.model_validate(raw)
