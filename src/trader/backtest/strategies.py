"""The baseline strategies and their reference (issue #15; design 12.7).

- `NaiveMomentumStrategy`: raw 12-1 momentum, top N, equal weight, monthly. Orders not
  filled, or not funded because sale proceeds have not settled, are sent again on the
  following days, strongest momentum first.
- `PriceAlphaStrategy`: the alpha model on its price features, walk-forward, through
  the portfolio constructor. Scheduled rebalance on the first trading day of each
  month. On other days it acts only to finish orders the constructor deferred, or to
  leave a stock that dropped out of the universe (design 11.2 and 11.3).
- `BuyAndHoldStrategy`: the first day's universe at equal weight, never rebalanced.

`build_strategy` makes a strategy from a trial's recorded name and parameters, so
`trader-reproduce` can run it again.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

import duckdb

from config.settings import RiskLimits, Settings
from trader.backtest.strategy import (
    Decision,
    Strategy,
    StrategyContext,
    TargetRebalancer,
    orders_for_target_weights,
)
from trader.construction.constructor import ConstructionInputs, construct
from trader.construction.params import ConstructionParams
from trader.schemas import QuantSignal, Side, TargetPortfolio
from trader.signals.alpha_inputs import AlphaModel
from trader.signals.compute import compute_quant_signals
from trader.signals.inputs import covariance_at, load_signal_inputs
from trader.signals.params import SignalParams

NAIVE = "naive_momentum"
PRICE_ALPHA = "price_alpha"
BUY_AND_HOLD = "buy_and_hold"
NAIVE_SIGNAL = "mom_12_1"
BUILD_DAYS = 5  # days on which buy-and-hold retries names it has not bought yet

# Prefixes (or names) of the settings each strategy reads, recorded with its trial
STRATEGY_SETTINGS: dict[str, tuple[str, ...]] = {
    NAIVE: ("signal_",),
    PRICE_ALPHA: ("signal_", "signal_ic_min_names", "alpha_", "cov_", "construct_"),
    BUY_AND_HOLD: (),
}


def _names(ctx: StrategyContext, settings: Settings) -> list[str]:
    return [t for t in ctx.universe.tickers if t != settings.market_proxy_ticker]


def _signals(
    conn: duckdb.DuckDBPyConnection, names: Sequence[str], as_of: datetime, settings: Settings
) -> list[QuantSignal]:
    """All price signals for `names` at `as_of`, with sectors filled (ADR 0008)."""
    inputs = load_signal_inputs(conn, names, as_of, backfill_sectors=True, settings=settings)
    return compute_quant_signals(
        inputs.prices,
        inputs.market,
        inputs.sectors,
        as_of,
        inputs.data_version,
        SignalParams.from_settings(settings),
    )


def _equal_weights(tickers: Sequence[str]) -> dict[str, Decimal]:
    return {t: Decimal(1) / Decimal(len(tickers)) for t in tickers}


@dataclass
class NaiveMomentumStrategy:
    conn: duckdb.DuckDBPyConnection
    n: int
    settings: Settings
    _month: tuple[int, int] | None = field(default=None, init=False)
    _rebalancer: TargetRebalancer = field(init=False)

    def __post_init__(self) -> None:
        self._rebalancer = TargetRebalancer(self.settings, (NAIVE_SIGNAL,))

    def decide(self, ctx: StrategyContext) -> Decision:
        month = (ctx.day.year, ctx.day.month)
        if month == self._month:
            return self._rebalancer.resume(ctx)
        self._month = month
        names = _names(ctx, self.settings)
        if not names:
            return Decision()
        raw = {
            s.ticker: s.value
            for s in _signals(self.conn, names, ctx.as_of, self.settings)
            if s.name == NAIVE_SIGNAL and s.ticker in ctx.market.tickers
        }
        top = sorted(raw, key=lambda t: (-raw[t], t))[: self.n]
        if not top:
            return Decision()
        return self._rebalancer.start(ctx, _equal_weights(top))


@dataclass
class PriceAlphaStrategy:
    conn: duckdb.DuckDBPyConnection
    settings: Settings
    limits: RiskLimits
    model: AlphaModel = field(init=False)
    _month: tuple[int, int] | None = field(default=None, init=False)
    _target: TargetPortfolio | None = field(default=None, init=False)
    _pending: tuple[str, ...] = field(default=(), init=False)

    def __post_init__(self) -> None:
        self.model = AlphaModel(self.conn, settings=self.settings, backfill_sectors=True)

    def decide(self, ctx: StrategyContext) -> Decision:
        month = (ctx.day.year, ctx.day.month)
        names = _names(ctx, self.settings)
        scheduled = month != self._month
        left = {p.ticker for p in ctx.portfolio.positions if p.quantity > 0} - set(names)
        if not names or not (scheduled or self._pending or left):
            return Decision()
        self._month = month
        signals = _signals(self.conn, names, ctx.as_of, self.settings)
        result = construct(
            ConstructionInputs(
                as_of=ctx.as_of,
                alpha=self.model.scores_at(ctx.as_of, signals),
                vol={s.ticker: s.value for s in signals if s.name == "vol_fcst"},
                covariance=covariance_at(self.conn, names, ctx.as_of, settings=self.settings),
                market=ctx.market,
                portfolio=ctx.portfolio,
                settled_cash=ctx.settled_cash,
                universe=names,
                restricted=self.limits.restricted_tickers,
                prior_target=self._target,
                pending=self._pending,
            ),
            ConstructionParams.from_settings(self.settings),
            self.limits,
            kind="scheduled" if scheduled else "event",
        )
        self._target = result.target
        self._pending = tuple(sorted(result.deferred))
        return Decision(proposals=result.candidates)


@dataclass
class BuyAndHoldStrategy:
    settings: Settings
    _weights: dict[str, Decimal] | None = field(default=None, init=False)
    _bought: set[str] = field(default_factory=set, init=False)
    _days: int = field(default=0, init=False)

    def decide(self, ctx: StrategyContext) -> Decision:
        if self._weights is None:
            names = [t for t in _names(ctx, self.settings) if t in ctx.market.tickers]
            if not names:
                return Decision()
            self._weights = _equal_weights(names)
        self._days += 1
        self._bought |= {p.ticker for p in ctx.portfolio.positions if p.quantity > 0}
        members = set(ctx.universe.tickers)
        missing = {t: w for t, w in self._weights.items() if t not in self._bought and t in members}
        if self._days > BUILD_DAYS or not missing:
            return Decision()
        orders = orders_for_target_weights(
            ctx, missing, signal_ids=(BUY_AND_HOLD,), settings=self.settings
        )
        return Decision(proposals=tuple(p for p in orders if p.side is Side.BUY))


def strategy_params(name: str, settings: Settings, limits: RiskLimits) -> dict[str, Any]:
    """The parameters recorded with a trial of strategy `name`."""
    if name == NAIVE:
        return {
            "signal": NAIVE_SIGNAL,
            "top_n": settings.baseline_top_n,
            "rebalance": "monthly",
            "unfinished_orders": "carried",
        }
    if name == PRICE_ALPHA:
        return {"rebalance": "monthly", "limits": limits.model_dump(mode="json")}
    if name == BUY_AND_HOLD:
        return {"build_days": BUILD_DAYS}
    raise KeyError(name)


def build_strategy(
    conn: duckdb.DuckDBPyConnection, name: str, params: Mapping[str, Any], settings: Settings
) -> Strategy:
    """The strategy a trial recorded. KeyError if the name is not one of these."""
    if name == NAIVE:
        return NaiveMomentumStrategy(conn, int(params["top_n"]), settings)
    if name == PRICE_ALPHA:
        return PriceAlphaStrategy(conn, settings, RiskLimits.model_validate(params["limits"]))
    if name == BUY_AND_HOLD:
        return BuyAndHoldStrategy(settings)
    raise KeyError(name)
