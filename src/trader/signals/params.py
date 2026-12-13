"""Signal parameters (design sections 10.1 and 10.2). Defaults live in settings."""

from __future__ import annotations

from dataclasses import dataclass

from config.settings import Settings, get_settings


@dataclass(frozen=True)
class SignalParams:
    mom_lookback_days: int = 252
    mom_skip_days: int = 21
    ewma_lambda: float = 0.94
    vol_floor: float = 0.10
    vol_cap: float = 0.80
    low_vol_days: int = 252
    reversal_days: int = 5
    resid_window_months: int = 36
    resid_min_months: int = 24
    winsor_pct: float = 0.01
    min_sector_peers: int = 5
    min_coverage: float = 0.9

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> SignalParams:
        s = settings or get_settings()
        return cls(
            mom_lookback_days=s.signal_mom_lookback_days,
            mom_skip_days=s.signal_mom_skip_days,
            ewma_lambda=s.signal_ewma_lambda,
            vol_floor=s.signal_vol_floor,
            vol_cap=s.signal_vol_cap,
            low_vol_days=s.signal_low_vol_days,
            reversal_days=s.signal_reversal_days,
            resid_window_months=s.signal_resid_window_months,
            resid_min_months=s.signal_resid_min_months,
            winsor_pct=s.signal_winsor_pct,
            min_sector_peers=s.signal_min_sector_peers,
            min_coverage=s.signal_min_coverage,
        )
