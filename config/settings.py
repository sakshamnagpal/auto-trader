"""Typed settings: the single source of truth for runtime parameters.

Secrets and environment-specific values come from environment variables (or .env).
Every variable in .env.example has a field here; tests enforce that.
Risk limits come from config/limits.yaml, which is human-owned.
"""

from __future__ import annotations

from datetime import date, time
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StrictBool,
    StrictInt,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

CONFIG_DIR = Path(__file__).resolve().parent
DEFAULT_LIMITS_PATH = CONFIG_DIR / "limits.yaml"

ModelId = Annotated[str, Field(min_length=1)]
# Same rule as trader.schemas.core.Ticker; config does not import trader.
Ticker = Annotated[str, Field(min_length=1, max_length=12, pattern=r"^[A-Z0-9.]+$")]
Fraction = Annotated[Decimal, Field(gt=0, le=1)]
PositiveInt = Annotated[StrictInt, Field(gt=0)]


class Settings(BaseSettings):
    """Runtime settings. Field names map to upper-case environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
        env_ignore_empty=True,
        protected_namespaces=(),
    )

    # Mode and safety
    trading_mode: Literal["paper", "live"] = "paper"
    live_trading_confirmed: bool = False
    kill_switch: bool = False

    # LLM
    anthropic_api_key: SecretStr | None = None
    llm_daily_budget_aud: Decimal = Field(default=Decimal("3.0"), gt=0)
    model_analyst: ModelId | None = None
    model_portfolio_manager: ModelId | None = None
    model_risk_reviewer: ModelId | None = None
    model_knowledge_cutoff: date | None = None

    # Broker (IBKR paper via IB Gateway)
    ibkr_host: str = Field(default="127.0.0.1", min_length=1)
    ibkr_port: int = Field(default=4002, ge=1, le=65535)
    ibkr_client_id: int = Field(default=1, ge=0)

    # Data sources
    price_source_api_key: SecretStr | None = None
    announcements_source_api_key: SecretStr | None = None

    # Storage
    duckdb_path: Path = Path("data/trader.duckdb")

    # Prices (ADR 0004: Yahoo backfill)
    price_history_years: int = Field(default=15, ge=10)
    price_available_time: time = time(17, 0)
    yahoo_cache_dir: Path = Path("data/raw/yahoo")
    yahoo_min_interval_seconds: float = Field(default=1.0, ge=0)
    yahoo_max_retries: int = Field(default=3, ge=0)

    # ASX reference data (ADR 0004): delisted list (last ~6 months) and listed companies
    asx_delisted_url: str = "https://www.asx.com.au/asx/1/delisted-companies"
    asx_company_list_url: str = "https://www.asx.com.au/asx/research/ASXListedCompanies.csv"

    # Announcements (ADR 0004: Markit Digital endpoint behind asx.com.au, no key)
    announcements_url_template: str = (
        "https://asx.api.markitdigital.com/asx-research/1.0/companies/{code}/announcements"
    )
    announcements_min_interval_seconds: float = Field(default=0.5, ge=0)

    # Universe: liquidity proxy for the ASX 200 (FR-DATA-6, ADR 0004)
    universe_size: int = Field(default=200, gt=0)
    universe_lookback_months: int = Field(default=3, gt=0)
    universe_min_observations: int = Field(default=20, gt=0)

    # Quant signals (FR-SIG-1, FR-SIG-5, design sections 10.1 and 10.2)
    signal_mom_lookback_days: int = Field(default=252, gt=1)
    signal_mom_skip_days: int = Field(default=21, ge=0)
    signal_ewma_lambda: float = Field(default=0.94, gt=0, lt=1)
    signal_vol_floor: float = Field(default=0.10, gt=0)
    signal_vol_cap: float = Field(default=0.80, gt=0)
    signal_low_vol_days: int = Field(default=252, gt=1)
    signal_reversal_days: int = Field(default=5, gt=0)
    signal_resid_window_months: int = Field(default=36, gt=2)
    signal_resid_min_months: int = Field(default=24, gt=2)
    signal_winsor_pct: float = Field(default=0.01, ge=0, lt=0.5)
    signal_min_sector_peers: int = Field(default=5, ge=1)
    signal_min_coverage: float = Field(default=0.9, gt=0, le=1)
    # Covariance (issue #19; design 11.1): Ledoit-Wolf, constant-correlation target
    cov_window_days: int = Field(default=252, gt=1)
    cov_min_history_days: int = Field(default=126, gt=1)
    cov_min_vol_days: int = Field(default=20, gt=1)
    cov_default_correlation: float = Field(default=0.3, ge=-1, le=1)
    market_proxy_ticker: str = Field(default="STW", pattern=r"^[A-Z0-9.]+$")

    # Signal research report and gate (issue #21; FR-EVAL-5, FR-SIG-8; design 10.5, 12.1)
    signal_ic_step_days: int = Field(default=1, gt=0)
    signal_ic_min_names: int = Field(default=20, gt=1)
    signal_ic_min_sector_names: int = Field(default=10, gt=1)
    signal_gate_horizon_days: int = Field(default=21, gt=0)
    signal_gate_min_tstat: float = Field(default=2.0, gt=0)
    signal_gate_top_n: int = Field(default=12, gt=0)

    # Alpha model (issue #22; FR-SIG-7, design 10.4). ALPHA_FEATURES are signal names
    # whose z-scores are combined; live runs also require a passed gate (design 10.5).
    alpha_features: Annotated[tuple[str, ...], NoDecode] = ("resid_mom_12_1", "low_vol")
    alpha_kappa: float = Field(default=0.5, ge=0, le=1)
    alpha_min_ic_obs: int = Field(default=36, gt=0)
    alpha_ic_horizon_days: int = Field(default=21, gt=0)
    alpha_refit_months: Annotated[tuple[int, ...], NoDecode] = (1, 4, 7, 10)

    # Portfolio constructor (issue #23; FR-DEC-5 to 8, design 11). Each cap must sit
    # strictly below its risk limit in config/limits.yaml (checked at startup). The
    # limit offset and minimum order value are BACKTEST_LIMIT_OFFSET_PCT and
    # BACKTEST_MIN_ORDER_AUD.
    construct_n: int = Field(default=12, gt=0)
    construct_name_cap: Decimal = Field(default=Decimal("0.08"), gt=0, le=1)
    construct_sector_cap: Decimal = Field(default=Decimal("0.25"), gt=0, le=1)
    construct_adv_cap: Decimal = Field(default=Decimal("0.008"), gt=0, le=1)
    construct_vol_target: float = Field(default=0.15, gt=0)
    construct_no_trade_band: Decimal = Field(default=Decimal("0.02"), ge=0, lt=1)
    construct_rank_buffer: int = Field(default=2, ge=1)
    construct_max_orders: int = Field(default=9, gt=0)

    # Transaction cost model (issue #13). Brokerage: IBKR fixed ASX pricing, ex GST.
    cost_brokerage_pct: Decimal = Field(default=Decimal("0.0008"), ge=0)
    cost_brokerage_min_aud: Decimal = Field(default=Decimal("6.00"), ge=0)
    cost_gst_rate: Decimal = Field(default=Decimal("0.10"), ge=0)
    cost_spread_tier1_min_adv_aud: Decimal = Field(default=Decimal("50000000"), gt=0)
    cost_spread_tier1_bps: Decimal = Field(default=Decimal("3"), ge=0)
    cost_spread_tier2_min_adv_aud: Decimal = Field(default=Decimal("5000000"), gt=0)
    cost_spread_tier2_bps: Decimal = Field(default=Decimal("8"), ge=0)
    cost_spread_tier3_bps: Decimal = Field(default=Decimal("20"), ge=0)
    cost_impact_coef_bps: Decimal = Field(default=Decimal("100"), ge=0)

    # Backtester (issue #14; design 12.8). Decisions are made at the close at
    # BACKTEST_DECISION_TIME (Sydney), after PRICE_AVAILABLE_TIME.
    backtest_initial_capital_aud: Decimal = Field(default=Decimal("100000"), gt=0)
    backtest_decision_time: time = time(17, 30)
    backtest_settlement_days: int = Field(default=2, ge=0)
    backtest_adv_days: int = Field(default=20, gt=0)
    backtest_limit_offset_pct: Decimal = Field(default=Decimal("0.01"), ge=0, lt=1)
    backtest_min_order_aud: Decimal = Field(default=Decimal("1000"), ge=0)

    # Research discipline (FR-EVAL-8, 9, 12; design 12.3, 12.4, 12.6)
    research_holdout_start: date = date(2025, 12, 1)
    research_holdout_months: int = Field(default=12, ge=12)
    bootstrap_samples: int = Field(default=2000, ge=100)
    bootstrap_mean_block: float = Field(default=21.0, ge=1)
    confidence_level: float = Field(default=0.95, gt=0, lt=1)
    # trader-reproduce: largest absolute difference allowed in any metric (issue #56)
    reproduce_tolerance: float = Field(default=1e-9, ge=0)
    # Naive baseline (design 12.7) and the nightly check on it (issue #15)
    baseline_top_n: int = Field(default=15, gt=0)
    baseline_drift_tolerance: float = Field(default=1e-6, ge=0)

    # Data-quality gate (FR-DATA-5)
    # A recorded split explains a raw move only when close/prev x ratio is within
    # AUDIT_ACTION_TOLERANCE of 1 (issue #46; also used by the history-wide audit).
    audit_action_tolerance: float = Field(default=0.05, gt=0, lt=1)
    audit_max_adj_move: float = Field(default=0.25, gt=0)
    quality_lookback_days: int = Field(default=20, gt=1)
    quality_max_missing_pct: float = Field(default=0.10, ge=0, lt=1)
    quality_max_stale_lag_days: int = Field(default=0, ge=0)
    quality_stale_repeat_days: int = Field(default=5, gt=1)
    quality_max_market_lag_days: int = Field(default=4, ge=0)
    quality_max_jump_pct: float = Field(default=0.30, gt=0)
    quality_max_failing_tickers: int = Field(default=0, ge=0)

    # Ops
    github_token: SecretStr | None = None

    @field_validator("alpha_features", "alpha_refit_months", mode="before")
    @classmethod
    def _split_csv(cls, value: object) -> object:
        if isinstance(value, str):
            return tuple(part.strip() for part in value.split(",") if part.strip())
        return value

    @field_validator("alpha_features")
    @classmethod
    def _features_valid(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value or len(set(value)) != len(value):
            raise ValueError("ALPHA_FEATURES must list at least one signal, without repeats")
        return value

    @field_validator("alpha_refit_months")
    @classmethod
    def _months_valid(cls, value: tuple[int, ...]) -> tuple[int, ...]:
        if not value or any(not 1 <= m <= 12 for m in value) or len(set(value)) != len(value):
            raise ValueError("ALPHA_REFIT_MONTHS must be distinct months 1 to 12")
        return tuple(sorted(value))

    @model_validator(mode="after")
    def _live_needs_confirmation(self) -> Settings:
        if self.trading_mode == "live" and not self.live_trading_confirmed:
            raise ValueError("TRADING_MODE=live requires LIVE_TRADING_CONFIRMED=true")
        return self


class RiskLimits(BaseModel):
    """Validated contents of config/limits.yaml.

    Every key is required and unknown keys are rejected, so a typo or a missing
    limit fails loudly instead of silently falling back to a default.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_position_pct: Fraction
    max_sector_pct: Fraction
    max_open_positions: PositiveInt
    max_orders_per_day: PositiveInt
    daily_loss_halt_pct: Fraction
    drawdown_halt_pct: Fraction
    max_price_deviation_pct: Fraction
    max_adv_participation_pct: Fraction
    long_only: StrictBool
    restricted_tickers: tuple[Ticker, ...]


class RiskLimitsError(ValueError):
    """config/limits.yaml is missing, unreadable or invalid."""


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide settings, validated on first call and cached."""
    return Settings()


def load_risk_limits(path: Path = DEFAULT_LIMITS_PATH) -> RiskLimits:
    """Load and validate the risk limits file. Raises RiskLimitsError on any problem."""
    try:
        text = path.read_text()
    except FileNotFoundError as exc:
        raise RiskLimitsError(f"Risk limits file not found: {path}") from exc

    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise RiskLimitsError(f"Risk limits file {path} is not valid YAML: {exc}") from exc

    if not isinstance(raw, dict):
        raise RiskLimitsError(
            f"Risk limits file {path} must be a mapping of limit names to values, "
            f"got {type(raw).__name__}"
        )

    try:
        return RiskLimits.model_validate(raw)
    except ValidationError as exc:
        raise RiskLimitsError(f"Invalid risk limits in {path}:\n{exc}") from exc
