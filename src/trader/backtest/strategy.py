"""What a strategy sees and returns in a backtest (issue #14).

At the close of each trading day the engine calls `strategy.decide(ctx)`. The
strategy returns `OrderProposal`s (day limit orders for the next session), with an
optional bucket label per proposal for the fill analysis (FR-EVAL-10). The
portfolio constructor (#23) already produces proposals, so it plugs in directly;
`orders_for_target_weights` turns plain target weights into proposals for simple
strategies such as the naive baseline.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Protocol

from config.settings import Settings, get_settings
from trader.fills import round_to_step
from trader.research.data import ResearchData
from trader.schemas import (
    MarketContext,
    OrderProposal,
    PortfolioSnapshot,
    RiskVerdict,
    Side,
    Universe,
)


@dataclass(frozen=True)
class StrategyContext:
    """Everything known at the close of `day` (decision time `as_of`).

    `data` is the research accessor (holdout rules apply); use it with `as_of` for
    anything else, such as signals. `settled_cash` is what buys can spend: sale
    proceeds settle after BACKTEST_SETTLEMENT_DAYS trading days.
    """

    as_of: datetime
    day: date
    data: ResearchData
    portfolio: PortfolioSnapshot
    settled_cash: Decimal
    market: MarketContext
    universe: Universe

    def quantity(self, ticker: str) -> int:
        for p in self.portfolio.positions:
            if p.ticker == ticker:
                return p.quantity
        return 0


@dataclass(frozen=True)
class Decision:
    """A strategy's orders for the next session. `buckets` maps proposal_id to a
    label (for example a signal decile) used to split fill rates; default 'all'."""

    proposals: tuple[OrderProposal, ...] = ()
    buckets: Mapping[str, str] = field(default_factory=dict)


class Strategy(Protocol):
    def decide(self, ctx: StrategyContext) -> Decision: ...


# Screens a proposal before it is sent to the simulated market. The M3 risk engine
# will plug in here; without one, reports say no risk engine was applied.
RiskHook = Callable[[OrderProposal, PortfolioSnapshot, MarketContext], RiskVerdict]


def orders_for_target_weights(
    ctx: StrategyContext,
    targets: Mapping[str, Decimal],
    *,
    signal_ids: Sequence[str] = ("target_weights",),
    settings: Settings | None = None,
) -> list[OrderProposal]:
    """Limit orders that move the portfolio towards `targets` (weights of equity).

    Follows design section 11.1 steps 7 and 9: a held ticker missing from `targets`
    has target 0; a trade below BACKTEST_MIN_ORDER_AUD is skipped unless it is a full
    exit; quantity is `floor(|dw| x equity / limit)`; the limit is the last close
    moved BACKTEST_LIMIT_OFFSET_PCT towards the other side and rounded to the price
    step. Tickers without market data are skipped. Sells come first.
    """
    s = settings or get_settings()
    equity = ctx.portfolio.equity
    held = {p.ticker: p.quantity for p in ctx.portfolio.positions if p.quantity > 0}
    sells: list[OrderProposal] = []
    buys: list[OrderProposal] = []
    for ticker in sorted(set(targets) | set(held)):
        market = ctx.market.tickers.get(ticker)
        if market is None:
            continue
        weight = targets.get(ticker, Decimal(0))
        qty_now = held.get(ticker, 0)
        current = qty_now * market.last_close
        delta = weight * equity - current
        full_exit = weight == 0 and qty_now > 0
        if delta == 0 or (abs(delta) < s.backtest_min_order_aud and not full_exit):
            continue
        side = Side.BUY if delta > 0 else Side.SELL
        offset = s.backtest_limit_offset_pct
        raw_limit = market.last_close * (1 + offset if side is Side.BUY else 1 - offset)
        limit = round_to_step(raw_limit, side)
        if full_exit:
            quantity = qty_now
        else:
            quantity = math.floor(abs(delta) / limit)
            if side is Side.SELL:
                quantity = min(quantity, qty_now)
        if quantity <= 0:
            continue
        current_w = current / equity if equity else Decimal(0)
        proposal = OrderProposal(
            proposal_id=f"{ctx.day.isoformat()}-{ticker}-{side.value}",
            ticker=ticker,
            side=side,
            quantity=quantity,
            limit_price=limit,
            rationale=(
                f"Target weight {weight:.4f} against current {current_w:.4f} "
                f"at the close of {ctx.day.isoformat()}."
            ),
            signal_ids=tuple(signal_ids),
        )
        (buys if side is Side.BUY else sells).append(proposal)
    return sells + buys


@dataclass
class TargetRebalancer:
    """Trades towards target weights over several days, until the next target is set.

    Sale proceeds settle after two trading days, so a full rebalance cannot fund all
    its buys on the first day. Each day:

    - unfinished sells are sent again at a new limit;
    - unfinished buys are sent in the order of `targets` (strongest first), as far as
      settled cash goes. The rest wait for the next day.

    An order is finished when the holding reached the quantity asked for, or when what
    is left is below BACKTEST_MIN_ORDER_AUD. Finished tickers are left alone, so price
    drift between rebalances causes no trades.
    """

    settings: Settings
    signal_ids: tuple[str, ...]
    _targets: dict[str, Decimal] = field(default_factory=dict, init=False)
    _open: dict[str, tuple[Side, int]] = field(default_factory=dict, init=False)

    def start(self, ctx: StrategyContext, targets: Mapping[str, Decimal]) -> Decision:
        """Set new targets, listed strongest first, and send the first orders."""
        self._targets = dict(targets)
        return self._send(ctx, self._orders(ctx))

    def resume(self, ctx: StrategyContext) -> Decision:
        """Send what is still unfinished from the last `start`."""
        left = {
            t: side
            for t, (side, goal) in self._open.items()
            if (ctx.quantity(t) < goal if side is Side.BUY else ctx.quantity(t) > goal)
        }
        if not left:
            self._open = {}
            return Decision()
        return self._send(ctx, [p for p in self._orders(ctx) if left.get(p.ticker) is p.side])

    def _orders(self, ctx: StrategyContext) -> list[OrderProposal]:
        return orders_for_target_weights(
            ctx, self._targets, signal_ids=self.signal_ids, settings=self.settings
        )

    def _send(self, ctx: StrategyContext, orders: Sequence[OrderProposal]) -> Decision:
        self._open = {
            p.ticker: (
                p.side,
                ctx.quantity(p.ticker) + (p.quantity if p.side is Side.BUY else -p.quantity),
            )
            for p in orders
        }
        rank = {t: i for i, t in enumerate(self._targets)}
        send = [p for p in orders if p.side is Side.SELL]
        cash = ctx.settled_cash
        for p in sorted((p for p in orders if p.side is Side.BUY), key=lambda p: rank[p.ticker]):
            quantity = min(p.quantity, math.floor(cash / p.limit_price))
            if quantity < p.quantity and quantity * p.limit_price < (
                self.settings.backtest_min_order_aud
            ):
                break  # weaker names wait too, so cash is kept for this one
            send.append(p.model_copy(update={"quantity": quantity}))
            cash -= quantity * p.limit_price
            if quantity < p.quantity:
                break
        return Decision(proposals=tuple(send))
