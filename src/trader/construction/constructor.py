"""Portfolio Constructor (FR-DEC-1, FR-DEC-5 to 8; design 11; issue #23). Pure.

    result = construct(inputs, params, limits, kind="scheduled")

It turns alpha scores, volatility forecasts, a covariance estimate, market data and
the current portfolio into a `TargetPortfolio` and candidate `OrderProposal`s. No
I/O, no clock: time comes in as `inputs.as_of`.

Scheduled rebalance (11.1):

1. Eligible: in the universe, not restricted, with an alpha score, market data, a
   positive volatility forecast and a covariance estimate.
2. Select: keep holdings with positive alpha ranked within `rank_buffer x n`, then
   fill up to `n` names with the highest positive alpha.
3. Weights: inverse volatility, then name and sector caps by iterative
   redistribution (weight that cannot be placed stays in cash), then scaled by
   `g = min(1, vol_target / sigma_p)`, so gross exposure never exceeds 1.

Event days (11.2), and carry-over: only event tickers, exits (left the universe or
restricted) and `inputs.pending` tickers (trades deferred by an earlier run) are
considered; every other holding keeps its current weight. A held event ticker whose
alpha turns non-positive or falls out of the top `rank_buffer x n` is sold to zero.
An unheld event ticker in the top `n` is bought to its inverse-volatility weight at
the current scale, read as the prior target's gross exposure, within the caps,
while fewer than `n` names are held. A pending ticker trades towards the prior
target.

Trades (11.1 steps 6 to 9): skip a trade below the no-trade band unless it is a full
exit, and any trade below the minimum order value except full exits. Sells first
(full exits, then trims), then buys in alpha order. Each trade is limited to
`adv_cap` of 20-day ADV. Buys are limited by settled cash, by the name and sector
caps after the trade (valued at the limit price) and by the risk limit on open
positions. At most `max_orders` proposals are made. A trade cut short by any of
these is proposed in part, or not at all, and its ticker is reported in
`deferred` so the next run can pass it back as `pending`.

The `TargetPortfolio` holds the intended weights. Liquidity, cash and the order cap
limit the trades towards it, not the target itself.
"""

from __future__ import annotations

import math
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_FLOOR, Decimal
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict

from config.settings import RiskLimits
from trader.construction.params import ConstructionParams
from trader.fills import round_to_step
from trader.schemas import (
    AlphaScore,
    CovarianceEstimate,
    MarketContext,
    OrderProposal,
    PortfolioSnapshot,
    Side,
    TargetPortfolio,
    TargetWeight,
)

CONSTRUCTOR_VERSION = "construct-v1"
MARKET_TZ = ZoneInfo("Australia/Sydney")
WEIGHT_STEP = Decimal("0.000001")
UNKNOWN_SECTOR = "UNKNOWN"
_EPS = 1e-12

RebalanceKind = Literal["scheduled", "event"]


@dataclass(frozen=True)
class ConstructionInputs:
    """Everything the constructor needs at `as_of`. `vol` maps ticker to its
    annualised volatility forecast (`vol_fcst`). `settled_cash` is what buys can
    spend (ASX settlement is T+2)."""

    as_of: datetime
    alpha: Sequence[AlphaScore]
    vol: Mapping[str, float]
    covariance: CovarianceEstimate
    market: MarketContext
    portfolio: PortfolioSnapshot
    settled_cash: Decimal
    universe: Collection[str]
    restricted: Collection[str] = ()
    event_tickers: Collection[str] = ()
    prior_target: TargetPortfolio | None = None
    pending: Collection[str] = ()


class ConstructionResult(BaseModel):
    """The target, the candidates, and the tickers whose trade was cut short, with
    the reason for each (for the trace)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    target: TargetPortfolio
    candidates: tuple[OrderProposal, ...]
    deferred: dict[str, str]


def floor_weight(value: float | Decimal) -> Decimal:
    d = value if isinstance(value, Decimal) else Decimal(repr(float(value)))
    return max(d.quantize(WEIGHT_STEP, rounding=ROUND_FLOOR), Decimal(0))


# ---------------------------------------------------------------- weights


def apply_caps(
    raw: Mapping[str, float],
    sector_of: Mapping[str, str],
    name_cap: float,
    sector_cap: float,
    max_iter: int = 100,
) -> dict[str, float]:
    """Cap each name at `name_cap` and each sector at `sector_cap`, redistributing
    the excess to uncapped names in proportion to their raw weight. Weight that no
    name can take stays in cash, so the result sums to at most the raw total."""
    w = dict(raw)

    def clip() -> None:
        for t in w:
            w[t] = min(w[t], name_cap)
        totals: dict[str, float] = {}
        for t, v in w.items():
            totals[sector_of[t]] = totals.get(sector_of[t], 0.0) + v
        for t in w:
            total = totals[sector_of[t]]
            if total > sector_cap:
                w[t] *= sector_cap / total

    for _ in range(max_iter):
        clip()
        totals: dict[str, float] = {}
        for t, v in w.items():
            totals[sector_of[t]] = totals.get(sector_of[t], 0.0) + v
        free = math.fsum(raw.values()) - math.fsum(w.values())
        receivers = [
            t for t in w if w[t] < name_cap - _EPS and totals[sector_of[t]] < sector_cap - _EPS
        ]
        if free <= _EPS or not receivers:
            break
        base = math.fsum(raw[t] for t in receivers)
        for t in receivers:
            w[t] += free * raw[t] / base
    clip()
    return w


def inverse_vol(tickers: Sequence[str], vol: Mapping[str, float]) -> dict[str, float]:
    inv = {t: 1.0 / vol[t] for t in tickers}
    total = math.fsum(inv.values())
    return {t: v / total for t, v in inv.items()} if total > 0 else {}


# ---------------------------------------------------------------- construction


@dataclass
class _Desired:
    ticker: str
    side: Side
    quantity: int
    limit: Decimal
    full_exit: bool
    target: Decimal
    current: Decimal
    reason: str


@dataclass
class _State:
    inputs: ConstructionInputs
    params: ConstructionParams
    equity: Decimal
    held: dict[str, int]
    current: dict[str, Decimal]
    alpha: dict[str, AlphaScore]
    sector_of: dict[str, str]
    eligible: list[str]
    rank: dict[str, int]
    reasons: dict[str, str] = field(default_factory=dict)


def _sector(market: MarketContext, ticker: str) -> str:
    m = market.tickers.get(ticker)
    return (m.sector if m is not None and m.sector else None) or UNKNOWN_SECTOR


def _state(inputs: ConstructionInputs, params: ConstructionParams) -> _State:
    equity = inputs.portfolio.equity
    held = {p.ticker: p.quantity for p in inputs.portfolio.positions if p.quantity > 0}
    current: dict[str, Decimal] = {}
    for t, q in held.items():
        m = inputs.market.tickers.get(t)
        if m is not None and equity > 0:
            current[t] = q * m.last_close / equity
    alpha = {a.ticker: a for a in inputs.alpha}
    universe, restricted = set(inputs.universe), set(inputs.restricted)
    cov = set(inputs.covariance.tickers)
    eligible = [
        t
        for t in alpha
        if t in universe
        and t not in restricted
        and t in inputs.market.tickers
        and t in cov
        and math.isfinite(inputs.vol.get(t, math.nan))
        and inputs.vol[t] > 0
    ]
    eligible.sort(key=lambda t: (-alpha[t].score, t))
    tickers = set(held) | set(alpha)
    return _State(
        inputs=inputs,
        params=params,
        equity=equity,
        held=held,
        current=current,
        alpha=alpha,
        sector_of={t: _sector(inputs.market, t) for t in tickers},
        eligible=eligible,
        rank={t: i for i, t in enumerate(eligible)},
    )


def _exit_reason(st: _State, ticker: str) -> str | None:
    if ticker in set(st.inputs.restricted):
        return "exit: restricted"
    if ticker not in set(st.inputs.universe):
        return "exit: left the universe"
    return None


def _scheduled_targets(st: _State) -> dict[str, Decimal]:
    p = st.params
    buffer = p.rank_buffer * p.n
    kept = [
        t for t in st.eligible if t in st.held and st.alpha[t].score > 0 and st.rank[t] < buffer
    ][: p.n]
    fill = [t for t in st.eligible if st.alpha[t].score > 0 and t not in kept]
    selected = kept + fill[: p.n - len(kept)]
    raw = inverse_vol(selected, st.inputs.vol)
    capped = apply_caps(raw, st.sector_of, float(p.name_cap), float(p.sector_cap))
    sigma = st.inputs.covariance.portfolio_vol(capped) if capped else 0.0
    g = min(1.0, p.vol_target / sigma) if sigma > 0 else 1.0
    targets = {t: floor_weight(w * g) for t, w in capped.items()}
    for t in st.held:
        targets.setdefault(t, Decimal(0))
        if t not in capped:
            st.reasons[t] = _exit_reason(st, t) or "exit: not selected"
    for t in selected:
        st.reasons[t] = "scheduled rebalance"
    return targets


def _event_targets(st: _State) -> dict[str, Decimal]:
    p, inputs = st.params, st.inputs
    prior = inputs.prior_target
    prior_w = {w.ticker: w.weight for w in prior.weights} if prior else {}
    targets: dict[str, Decimal] = {t: floor_weight(w) for t, w in st.current.items()}
    for t in inputs.pending:
        if t in prior_w or t in st.held:
            targets[t] = prior_w.get(t, Decimal(0))
            st.reasons[t] = "carry-over towards the last target"
    buffer = p.rank_buffer * p.n
    for t in sorted(set(inputs.event_tickers)):
        if t in st.held:
            a = st.alpha.get(t)
            if a is not None and (a.score <= 0 or st.rank.get(t, buffer) >= buffer):
                targets[t] = Decimal(0)
                st.reasons[t] = "event: alpha no longer in the top 2N or positive"
    for t in st.held:
        reason = _exit_reason(st, t)
        if reason:
            targets[t] = Decimal(0)
            st.reasons[t] = reason
    names = sum(1 for w in targets.values() if w > 0)
    g = float(prior.gross_exposure) if prior else 1.0
    for t in sorted(set(inputs.event_tickers), key=lambda t: st.rank.get(t, 1 << 30)):
        if t in st.held or t not in st.rank or st.rank[t] >= p.n or st.alpha[t].score <= 0:
            continue
        if names >= p.n:
            break
        pool = [u for u, w in targets.items() if w > 0 and u in inputs.vol] + [t]
        inv = {u: 1.0 / inputs.vol[u] for u in pool if inputs.vol[u] > 0}
        weight = floor_weight(g * inv[t] / math.fsum(inv.values()))
        sector_used = sum(
            (w for u, w in targets.items() if st.sector_of.get(u) == st.sector_of[t]),
            Decimal(0),
        )
        headroom = min(
            p.name_cap,
            p.sector_cap - sector_used,
            Decimal(1) - sum(targets.values(), Decimal(0)),
        )
        weight = min(weight, floor_weight(max(headroom, Decimal(0))))
        if weight > 0:
            targets[t] = weight
            names += 1
            st.reasons[t] = "event: alpha entered the top N"
    return _fit_gross(targets, st.current)


def _fit_gross(targets: dict[str, Decimal], current: Mapping[str, Decimal]) -> dict[str, Decimal]:
    """Scale down the increases so the targets sum to at most 1."""
    total = sum(targets.values(), Decimal(0))
    if total <= 1:
        return targets
    ups = {t: w - current.get(t, Decimal(0)) for t, w in targets.items()}
    ups = {t: d for t, d in ups.items() if d > 0}
    excess, up_total = total - 1, sum(ups.values(), Decimal(0))
    out = dict(targets)
    for t, d in ups.items():
        out[t] = floor_weight(targets[t] - min(d, excess * d / up_total + WEIGHT_STEP))
    return out


def _target_portfolio(
    st: _State, targets: Mapping[str, Decimal], kind: RebalanceKind
) -> TargetPortfolio:
    inputs = st.inputs
    weights = []
    for t in sorted(targets):
        w = targets[t]
        vol = inputs.vol.get(t, 0.0)
        if w <= 0 or not (math.isfinite(vol) and vol > 0):
            continue
        a = st.alpha.get(t)
        weights.append(
            TargetWeight(ticker=t, weight=w, alpha_score=a.score if a else 0.0, vol_forecast=vol)
        )
    in_cov = {w.ticker: w.weight for w in weights if w.ticker in set(inputs.covariance.tickers)}
    return TargetPortfolio(
        as_of=inputs.as_of,
        weights=tuple(weights),
        gross_exposure=sum((w.weight for w in weights), Decimal(0)),
        vol_target=st.params.vol_target,
        forecast_vol=inputs.covariance.portfolio_vol(in_cov) if in_cov else 0.0,
        rebalance_kind=kind,
        constructor_version=CONSTRUCTOR_VERSION,
    )


def _desired(st: _State, targets: Mapping[str, Decimal]) -> list[_Desired]:
    p, market = st.params, st.inputs.market
    out: list[_Desired] = []
    for t in sorted(set(targets) | set(st.held)):
        m = market.tickers.get(t)
        if m is None:
            continue
        cur_qty = st.held.get(t, 0)
        cur_w = st.current.get(t, Decimal(0))
        tgt = targets.get(t, cur_w)
        dw = tgt - cur_w
        full_exit = tgt == 0 and cur_qty > 0
        if not full_exit and abs(dw) < p.no_trade_band:
            continue
        if dw == 0:
            continue
        side = Side.BUY if dw > 0 else Side.SELL
        raw = m.last_close * (1 + p.limit_offset if side is Side.BUY else 1 - p.limit_offset)
        limit = round_to_step(raw, side)
        if full_exit:
            qty = cur_qty
        else:
            qty = math.floor(abs(dw) * st.equity / limit)
            if side is Side.SELL:
                qty = min(qty, cur_qty)
        if qty <= 0 or (not full_exit and qty * limit < p.min_order_aud):
            continue
        out.append(
            _Desired(t, side, qty, limit, full_exit, tgt, cur_w, st.reasons.get(t, "rebalance"))
        )
    sells = sorted(
        (d for d in out if d.side is Side.SELL), key=lambda d: (not d.full_exit, d.ticker)
    )
    buys = sorted(
        (d for d in out if d.side is Side.BUY),
        key=lambda d: (
            -(st.alpha[d.ticker].score if d.ticker in st.alpha else -math.inf),
            d.ticker,
        ),
    )
    return sells + buys


def _rationale(st: _State, d: _Desired) -> str:
    a = st.alpha.get(d.ticker)
    if a is not None:
        top = sorted(a.contributions.items(), key=lambda kv: (-abs(kv[1]), kv[0]))[:2]
        parts = ", ".join(f"{k} {v:+.3f}" for k, v in top)
        alpha = f"Alpha {a.score:+.3f} ({parts})"
    else:
        alpha = "No alpha score"
    return (
        f"{d.reason.capitalize()}. {alpha}. Target weight {d.target:.4f}, current {d.current:.4f}."
    )


def _signal_ids(st: _State, d: _Desired) -> tuple[str, ...]:
    a = st.alpha.get(d.ticker)
    if a is not None:
        return a.signal_ids
    code = d.reason.split(":")[0].replace(" ", "_")
    return (f"construction:{code}:{d.ticker}",)


def _orders(
    st: _State, desired: Sequence[_Desired], limits: RiskLimits
) -> tuple[list[OrderProposal], dict[str, str]]:
    p, inputs = st.params, st.inputs
    cash = inputs.settled_cash
    names = len(st.held)
    sector_value: dict[str, Decimal] = {}
    for t, q in st.held.items():
        m = inputs.market.tickers.get(t)
        if m is not None:
            sector_value[st.sector_of[t]] = sector_value.get(st.sector_of[t], Decimal(0)) + (
                q * m.last_close
            )
    day = inputs.as_of.astimezone(MARKET_TZ).date().isoformat()
    proposals: list[OrderProposal] = []
    deferred: dict[str, str] = {}

    for d in desired:
        if len(proposals) >= p.max_orders:
            deferred[d.ticker] = "order cap"
            continue
        m = inputs.market.tickers[d.ticker]
        qty = d.quantity
        adv_shares = math.floor(p.adv_cap * m.adv_20d)
        if qty > adv_shares:
            qty = adv_shares
            deferred[d.ticker] = "liquidity cap"
        if d.side is Side.BUY:
            cur_qty = st.held.get(d.ticker, 0)
            new_name = cur_qty == 0
            if new_name and names + 1 > limits.max_open_positions:
                deferred[d.ticker] = "open positions limit"
                continue
            sector = st.sector_of[d.ticker]
            room = min(
                p.sector_cap * st.equity - sector_value.get(sector, Decimal(0)),
                p.name_cap * st.equity - cur_qty * m.last_close,
                cash,
            )
            fit = max(math.floor(room / d.limit), 0)
            if fit < qty:
                qty = fit
                deferred[d.ticker] = "cash or cap headroom"
            if qty <= 0 or qty * d.limit < p.min_order_aud:
                deferred.setdefault(d.ticker, "below minimum order")
                continue
            cash -= qty * d.limit
            sector_value[sector] = sector_value.get(sector, Decimal(0)) + qty * d.limit
            if new_name:
                names += 1
        else:
            if qty <= 0:
                continue
            if d.full_exit and qty == st.held.get(d.ticker, 0):
                names -= 1
        proposals.append(
            OrderProposal(
                proposal_id=f"{day}-{d.ticker}-{d.side.value}",
                ticker=d.ticker,
                side=d.side,
                quantity=qty,
                limit_price=d.limit,
                rationale=_rationale(st, d),
                signal_ids=_signal_ids(st, d),
                target_weight=d.target,
            )
        )
    return proposals, deferred


def construct(
    inputs: ConstructionInputs,
    params: ConstructionParams,
    limits: RiskLimits,
    *,
    kind: RebalanceKind,
) -> ConstructionResult:
    """Build the target portfolio and candidate proposals at `inputs.as_of`."""
    if inputs.as_of.tzinfo is None:
        raise ValueError("as_of must be timezone-aware")
    params.check_against(limits)
    st = _state(inputs, params)
    if st.equity <= 0:
        empty = _target_portfolio(st, {}, kind)
        return ConstructionResult(target=empty, candidates=(), deferred={})
    targets = _scheduled_targets(st) if kind == "scheduled" else _event_targets(st)
    target = _target_portfolio(st, targets, kind)
    proposals, deferred = _orders(st, _desired(st, targets), limits)
    return ConstructionResult(target=target, candidates=tuple(proposals), deferred=deferred)
