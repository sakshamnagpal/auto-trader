"""Constructor parameters (design 11) and their check against the risk limits."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from config.settings import RiskLimits, Settings, get_settings


class ConstructionConfigError(ValueError):
    """A constructor cap is not strictly below its matching risk limit (FR-DEC-8)."""


@dataclass(frozen=True)
class ConstructionParams:
    n: int = 12
    name_cap: Decimal = Decimal("0.08")
    sector_cap: Decimal = Decimal("0.25")
    adv_cap: Decimal = Decimal("0.008")
    vol_target: float = 0.15
    no_trade_band: Decimal = Decimal("0.02")
    rank_buffer: int = 2
    max_orders: int = 9
    limit_offset: Decimal = Decimal("0.01")
    min_order_aud: Decimal = Decimal("1000")

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> ConstructionParams:
        s = settings or get_settings()
        return cls(
            n=s.construct_n,
            name_cap=s.construct_name_cap,
            sector_cap=s.construct_sector_cap,
            adv_cap=s.construct_adv_cap,
            vol_target=s.construct_vol_target,
            no_trade_band=s.construct_no_trade_band,
            rank_buffer=s.construct_rank_buffer,
            max_orders=s.construct_max_orders,
            limit_offset=s.backtest_limit_offset_pct,
            min_order_aud=s.backtest_min_order_aud,
        )

    def check_against(self, limits: RiskLimits) -> None:
        """Raise unless every cap sits strictly below its matching risk limit."""
        pairs: list[tuple[str, Decimal | int, Decimal | int]] = [
            ("CONSTRUCT_NAME_CAP", self.name_cap, limits.max_position_pct),
            ("CONSTRUCT_SECTOR_CAP", self.sector_cap, limits.max_sector_pct),
            ("CONSTRUCT_ADV_CAP", self.adv_cap, limits.max_adv_participation_pct),
            ("BACKTEST_LIMIT_OFFSET_PCT", self.limit_offset, limits.max_price_deviation_pct),
            ("CONSTRUCT_N", self.n, limits.max_open_positions),
            ("CONSTRUCT_MAX_ORDERS", self.max_orders, limits.max_orders_per_day),
        ]
        bad = [f"{name}={cap} (limit {limit})" for name, cap, limit in pairs if cap >= limit]
        if bad:
            raise ConstructionConfigError(
                "constructor caps must be below the risk limits: " + ", ".join(bad)
            )
        if not limits.long_only:
            raise ConstructionConfigError("the constructor is long-only")
