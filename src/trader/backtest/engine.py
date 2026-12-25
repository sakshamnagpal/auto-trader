"""Event-driven daily backtester (issue #14; FR-EVAL-1, 7, 8, 9, 10; design 12.8).

    result = run_backtest(conn, strategy, BacktestConfig(strategy="naive", ...))

Each trading day `t` (a date with a bar for MARKET_PROXY_TICKER), in this order:

1. Sale proceeds due today settle.
2. Cash dividends ex-dated `t` are credited on held shares. Then splits ex-dated `t`
   rescale held shares and lots; open orders in that ticker are cancelled.
3. Yesterday's orders meet today's bar under the simulator fill rule
   (`trader.fills`), sells first. Costs come from `trader.costs`, using the market
   context the order was decided with. Buys spend settled cash only and are cut to
   the whole shares it covers. Sale proceeds settle after BACKTEST_SETTLEMENT_DAYS.
4. A held stock whose delisting (dated on or before `t`) is known at the decision
   time is closed at its last close x (1 + final return). With no recorded final
   return it closes at the last close and is flagged.
5. Positions are marked at the latest known close; a holding with no bar today is
   counted at its stale close.
6. Except on the last day, the strategy decides at BACKTEST_DECISION_TIME (Sydney)
   on the close of `t`. Proposals are screened (market data, universe for buys,
   a position for sells, the optional risk hook) and queued for the next session.

Everything is read through `ResearchData` at the decision time, so the holdout
rules and point-in-time filters apply. Prices are loaded once per ticker and then
filtered by `available_at` each day, which is the accessor's own rule.

Every run writes one `research_trials` row (family = strategy name unless `family` is
set), then stores the deflated Sharpe ratio against the distinct configurations in
that family. Given the same data,
config and seed, results are identical apart from the trial id.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import duckdb
import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from config.settings import Settings, get_settings
from trader.backtest import metrics as m
from trader.backtest.result import (
    SENT_TO_MARKET,
    BacktestResult,
    EquityPoint,
    Metrics,
    OrderOutcome,
    OrderRecord,
    RoundTrip,
    TradeRecord,
)
from trader.backtest.strategy import RiskHook, Strategy, StrategyContext
from trader.costs import cost_breakdown
from trader.data.accessors import MARKET_TZ, rebalance_date
from trader.data.corrections import correction_note
from trader.fills import limit_fill_price
from trader.research.data import ResearchData
from trader.research.registry import (
    family_deflated_sharpe,
    record_trial,
    store_deflated_sharpe,
)
from trader.research.stats import sharpe as per_period_sharpe
from trader.schemas import (
    CostBreakdown,
    MarketContext,
    OrderProposal,
    PortfolioSnapshot,
    Position,
    PriceBar,
    Side,
    TickerMarket,
    Universe,
)

ENGINE_VERSION = "1"
_HISTORY_PAD_DAYS = 60  # calendar days of bars loaded before `start` for ADV
_ZERO = Decimal(0)


class BacktestConfig(BaseModel):
    """One backtest run. `params` are the strategy's own parameters, recorded in the
    trial registry. `family` groups trials for the deflated Sharpe ratio (default: the
    strategy name); it does not change the result, so it is not part of the config.
    `strategy_settings` lists prefixes of the settings the strategy reads, such as
    `signal_`; their values are recorded, so the trial can be run again from its
    config."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    strategy: str = Field(min_length=1)
    params: dict[str, Any] = Field(default_factory=dict)
    start: date
    end: date
    initial_capital: Decimal | None = Field(default=None, gt=0)
    seed: int = 0
    family: str | None = Field(default=None, min_length=1)
    strategy_settings: tuple[str, ...] = ()

    @property
    def trial_family(self) -> str:
        return self.family or self.strategy


def decision_time(day: date, settings: Settings) -> datetime:
    return datetime.combine(day, settings.backtest_decision_time, tzinfo=MARKET_TZ)


def config_record(config: BacktestConfig, settings: Settings) -> dict[str, Any]:
    """The registry config: the run plus every setting that changes its result."""
    snapshot = settings_snapshot(
        settings, ("backtest_", "cost_", "universe_", "bootstrap_", *config.strategy_settings)
    )
    capital = config.initial_capital or settings.backtest_initial_capital_aud
    return {
        "engine_version": ENGINE_VERSION,
        "strategy": config.strategy,
        "params": config.params,
        "start": config.start.isoformat(),
        "end": config.end.isoformat(),
        "initial_capital": str(capital),
        "seed": config.seed,
        "settings": snapshot,
    }


def settings_snapshot(settings: Settings, prefixes: tuple[str, ...]) -> dict[str, Any]:
    """Settings that start with `prefixes`, plus the shared ones, as plain values. The
    report settings `signal_ic_*` and `signal_gate_*` are left out unless a prefix names
    them in full: they are recorded with the runs that use them."""
    keys = sorted(
        k
        for k in Settings.model_fields
        if (k.startswith(prefixes) and not k.startswith(("signal_ic_", "signal_gate_")))
        or k in prefixes
        or k in ("market_proxy_ticker", "price_available_time", "confidence_level")
    )
    return {k: _plain(getattr(settings, k)) for k in keys}


def trial_metrics(metrics: Metrics) -> dict[str, Any]:
    """The metrics logged with a trial. The deflated Sharpe ratio has its own columns."""
    return metrics.model_dump(
        mode="json", exclude={"fill_by_bucket", "deflated_sharpe", "n_trials"}
    )


def _plain(value: Any) -> Any:
    if isinstance(value, tuple):
        return [_plain(v) for v in value]
    if isinstance(value, Decimal | date | time):
        return str(value)
    return value


# ---------------------------------------------------------------- price cache


class _Prices:
    """Bars per ticker, loaded once, filtered by `available_at` on every read."""

    def __init__(self, data: ResearchData, start: date, end: date, as_of: datetime) -> None:
        self._data = data
        self._start = start
        self._end = end
        self._as_of = as_of
        self._bars: dict[str, list[PriceBar]] = {}
        self._dates: dict[str, list[date]] = {}

    def load(self, tickers: set[str]) -> None:
        missing = sorted(t for t in tickers if t not in self._bars)
        if not missing:
            return
        for t in missing:
            self._bars[t] = []
        for bar in self._data.prices(missing, self._start, self._end, self._as_of):
            self._bars[bar.ticker].append(bar)
        for t in missing:
            self._dates[t] = [b.date for b in self._bars[t]]

    def known(self, ticker: str, day: date, as_of: datetime, n: int) -> list[PriceBar]:
        """Up to `n` latest bars dated on or before `day` and known at `as_of`,
        oldest first."""
        bars = self._bars.get(ticker, [])
        i = bisect_right(self._dates.get(ticker, []), day)
        out: list[PriceBar] = []
        while i > 0 and len(out) < n:
            i -= 1
            if bars[i].available_at <= as_of:
                out.append(bars[i])
        out.reverse()
        return out

    def on(self, ticker: str, day: date, as_of: datetime) -> PriceBar | None:
        last = self.known(ticker, day, as_of, 1)
        return last[0] if last and last[0].date == day else None

    def tickers(self) -> list[str]:
        return sorted(self._bars)

    def last_close(self, ticker: str, day: date, as_of: datetime) -> Decimal | None:
        last = self.known(ticker, day, as_of, 1)
        return last[0].close if last else None


# ---------------------------------------------------------------- book


@dataclass
class _Lot:
    quantity: int
    price: Decimal  # per share, including the buy's costs
    opened: date


@dataclass
class _Pending:
    proposal: OrderProposal
    bucket: str
    decided_on: date
    decided_index: int
    market: MarketContext


@dataclass
class _Sized:
    """The cost model's view of an order at its filled size."""

    ticker: str
    quantity: int
    limit_price: Decimal


@dataclass
class _Book:
    cash: Decimal
    receivables: list[tuple[int, Decimal]] = field(default_factory=list)  # (day index, A$)
    lots: dict[str, deque[_Lot]] = field(default_factory=dict)
    trades: list[TradeRecord] = field(default_factory=list)
    trips: list[RoundTrip] = field(default_factory=list)
    traded_notional: Decimal = _ZERO
    costs: Decimal = _ZERO

    def quantity(self, ticker: str) -> int:
        return sum(lot.quantity for lot in self.lots.get(ticker, ()))

    def held(self) -> list[str]:
        return sorted(t for t, lots in self.lots.items() if lots)

    def unsettled(self) -> Decimal:
        return sum((a for _, a in self.receivables), _ZERO)

    def settle(self, index: int) -> None:
        due = [a for i, a in self.receivables if i <= index]
        self.cash += sum(due, _ZERO)
        self.receivables = [(i, a) for i, a in self.receivables if i > index]

    def buy(self, ticker: str, day: date, quantity: int, total: Decimal) -> None:
        self.lots.setdefault(ticker, deque()).append(_Lot(quantity, total / quantity, day))

    def sell(self, ticker: str, day: date, quantity: int, net: Decimal) -> None:
        """Remove `quantity` shares first in, first out and record round trips."""
        exit_price = net / quantity
        lots = self.lots[ticker]
        left = quantity
        while left > 0:
            lot = lots[0]
            take = min(left, lot.quantity)
            self.trips.append(
                RoundTrip(
                    ticker=ticker,
                    opened=lot.opened,
                    closed=day,
                    quantity=take,
                    entry_price=lot.price,
                    exit_price=exit_price,
                    pnl=(exit_price - lot.price) * take,
                )
            )
            lot.quantity -= take
            left -= take
            if lot.quantity == 0:
                lots.popleft()
        if not lots:
            del self.lots[ticker]

    def split(self, ticker: str, ratio: Decimal) -> None:
        for lot in self.lots.get(ticker, ()):
            new_qty = math.floor(lot.quantity * ratio)
            if new_qty > 0:
                lot.price = lot.price * lot.quantity / new_qty
            lot.quantity = new_qty
        if ticker in self.lots:
            self.lots[ticker] = deque(lot for lot in self.lots[ticker] if lot.quantity > 0)
            if not self.lots[ticker]:
                del self.lots[ticker]


# ---------------------------------------------------------------- engine


def run_backtest(
    conn: duckdb.DuckDBPyConnection,
    strategy: Strategy,
    config: BacktestConfig,
    *,
    data: ResearchData | None = None,
    risk_hook: RiskHook | None = None,
    settings: Settings | None = None,
    code_commit: str | None = None,
    now: datetime | None = None,
) -> BacktestResult:
    """Run `strategy` from `config.start` to `config.end` and log the trial."""
    s = settings or get_settings()
    data = data or ResearchData(conn, settings=s)
    if config.end <= config.start:
        raise ValueError("end must be after start")
    proxy = s.market_proxy_ticker
    end_as_of = decision_time(config.end, s)
    calendar = [
        b.date
        for b in data.prices([proxy], config.start, config.end, end_as_of)
        if b.available_at <= decision_time(b.date, s)
    ]
    if len(calendar) < 2:
        raise ValueError(f"fewer than 2 trading days with {proxy} bars in the window")
    bench_adj = {
        b.date: b.close
        for b in data.prices([proxy], config.start, config.end, end_as_of, adjusted=True)
    }
    missing_bench = [d for d in calendar if d not in bench_adj]
    if missing_bench:
        raise ValueError(f"{proxy} has no adjusted close on {missing_bench[0]}")

    capital = config.initial_capital or s.backtest_initial_capital_aud
    prices = _Prices(data, config.start - timedelta(days=_HISTORY_PAD_DAYS), config.end, end_as_of)
    book = _Book(cash=capital)
    pending: list[_Pending] = []
    records: list[OrderRecord] = []
    equity: list[EquityPoint] = []
    universes: dict[date, Universe] = {}
    delisted_done: set[tuple[str, date]] = set()
    delisted_no_return: set[str] = set()
    backfilled: set[str] = set()
    peak = capital
    previous_equity = capital

    for i, day in enumerate(calendar):
        as_of = decision_time(day, s)
        if i > 0:
            book.settle(i)
            pending = _corporate_actions(data, book, pending, records, day, as_of)
            _fill(book, prices, pending, records, i, day, as_of, s)
            pending = []
            _delistings(data, book, prices, records, day, as_of, delisted_done, delisted_no_return)

        positions_value = _ZERO
        positions: list[Position] = []
        for ticker in book.held():
            qty = book.quantity(ticker)
            close = prices.last_close(ticker, day, as_of) or _ZERO
            positions_value += qty * close
            avg = sum((lot.price * lot.quantity for lot in book.lots[ticker]), _ZERO) / qty
            positions.append(Position(ticker=ticker, quantity=qty, avg_cost=avg))
        total = book.cash + book.unsettled() + positions_value
        equity.append(
            EquityPoint(
                date=day,
                cash=book.cash,
                receivables=book.unsettled(),
                positions_value=positions_value,
                equity=total,
                benchmark=float(bench_adj[day]),
            )
        )
        peak = max(peak, total)
        if i == len(calendar) - 1:
            break

        key = rebalance_date(as_of)
        if key not in universes:
            universes[key] = data.universe(as_of)
        universe = universes[key]
        names = set(universe.tickers) | set(book.held())
        prices.load(names)
        market = _market_context(data, prices, names, day, as_of, s, backfilled)
        snapshot = PortfolioSnapshot(
            as_of=as_of,
            cash=book.cash + book.unsettled(),
            positions=tuple(positions),
            equity=total,
            peak_equity=peak,
            daily_pnl=total - previous_equity,
        )
        previous_equity = total
        ctx = StrategyContext(
            as_of=as_of,
            day=day,
            data=data,
            portfolio=snapshot,
            settled_cash=book.cash,
            market=market,
            universe=universe,
        )
        decision = strategy.decide(ctx)
        members = set(universe.tickers)
        for proposal in decision.proposals:
            bucket = decision.buckets.get(proposal.proposal_id, "all")
            outcome, detail = _screen(proposal, ctx, members, book, risk_hook)
            if outcome is None:
                pending.append(_Pending(proposal, bucket, day, i, market))
            else:
                records.append(_record(proposal, bucket, day, outcome, detail=detail))

    records = _forward_returns(data, records, calendar, end_as_of)
    return _finish(
        conn,
        data,
        config,
        s,
        calendar,
        equity,
        records,
        book,
        risk_hook,
        delisted_no_return,
        prices,
        backfilled,
        code_commit,
        now,
    )


def _record(
    p: OrderProposal,
    bucket: str,
    decided_on: date,
    outcome: OrderOutcome,
    *,
    fill_date: date | None = None,
    filled: int = 0,
    price: Decimal | None = None,
    cost: Decimal = _ZERO,
    reached: bool | None = None,
    detail: str = "",
) -> OrderRecord:
    return OrderRecord(
        proposal_id=p.proposal_id,
        ticker=p.ticker,
        side=p.side,
        quantity=p.quantity,
        limit_price=p.limit_price,
        decided_on=decided_on,
        fill_date=fill_date,
        outcome=outcome,
        bucket=bucket,
        filled_quantity=filled,
        fill_price=price,
        cost=cost,
        limit_reached=reached,
        detail=detail,
    )


def _screen(
    p: OrderProposal,
    ctx: StrategyContext,
    members: set[str],
    book: _Book,
    risk_hook: RiskHook | None,
) -> tuple[OrderOutcome | None, str]:
    if p.side is Side.BUY and p.ticker not in members:
        return (
            OrderOutcome.NOT_IN_UNIVERSE,
            f"not in the universe from {ctx.universe.effective_from}",
        )
    if p.side is Side.SELL and book.quantity(p.ticker) == 0:
        return OrderOutcome.NO_POSITION, "nothing held to sell"
    if p.ticker not in ctx.market.tickers:
        return OrderOutcome.NO_MARKET_DATA, "no known bar or zero ADV at the decision time"
    if risk_hook is not None:
        verdict = risk_hook(p, ctx.portfolio, ctx.market)
        if not verdict.approved:
            return OrderOutcome.RISK_REJECTED, f"{verdict.reason_code}: {verdict.detail}"
    return None, ""


def _market_context(
    data: ResearchData,
    prices: _Prices,
    names: set[str],
    day: date,
    as_of: datetime,
    s: Settings,
    backfilled: set[str],
) -> MarketContext:
    sectors = data.sectors(sorted(names), as_of, backfill=True)
    backfilled.update(t for t, c in sectors.items() if c.backfilled)
    tickers: dict[str, TickerMarket] = {}
    for t in sorted(names):
        bars = prices.known(t, day, as_of, s.backtest_adv_days)
        if not bars:
            continue
        adv = Decimal(sum(b.volume for b in bars)) / len(bars)
        if adv <= 0:
            continue
        sector = sectors[t].sector if t in sectors else None
        tickers[t] = TickerMarket(last_close=bars[-1].close, adv_20d=adv, sector=sector)
    return MarketContext(as_of=as_of, tickers=tickers)


def _corporate_actions(
    data: ResearchData,
    book: _Book,
    pending: list[_Pending],
    records: list[OrderRecord],
    day: date,
    as_of: datetime,
) -> list[_Pending]:
    names = sorted(set(book.held()) | {p.proposal.ticker for p in pending})
    if not names:
        return pending
    # Dividends first: an amount is per share before a split on the same ex-date, the
    # basis `trader.data.adjust` uses.
    for div in data.dividends(book.held(), day, day, as_of):
        book.cash += div.amount * book.quantity(div.ticker)
    split_tickers: set[str] = set()
    for sp in data.splits(names, day, day, as_of):
        book.split(sp.ticker, sp.ratio)
        split_tickers.add(sp.ticker)
    kept: list[_Pending] = []
    for p in pending:
        if p.proposal.ticker in split_tickers:
            records.append(
                _record(
                    p.proposal,
                    p.bucket,
                    p.decided_on,
                    OrderOutcome.CANCELLED,
                    detail=f"split ex-dated {day}",
                )
            )
        else:
            kept.append(p)
    return kept


def _fill(
    book: _Book,
    prices: _Prices,
    pending: list[_Pending],
    records: list[OrderRecord],
    index: int,
    day: date,
    as_of: datetime,
    s: Settings,
) -> None:
    ordered = [p for p in pending if p.proposal.side is Side.SELL] + [
        p for p in pending if p.proposal.side is Side.BUY
    ]
    for p in ordered:
        order = p.proposal
        bar = prices.on(order.ticker, day, as_of)
        if bar is None:
            records.append(
                _record(
                    order,
                    p.bucket,
                    p.decided_on,
                    OrderOutcome.NO_BAR,
                    fill_date=day,
                    reached=False,
                    detail="no bar on the fill day",
                )
            )
            continue
        price = limit_fill_price(order.side, order.limit_price, bar.open, bar.low, bar.high)
        if price is None:
            records.append(
                _record(
                    order,
                    p.bucket,
                    p.decided_on,
                    OrderOutcome.EXPIRED,
                    fill_date=day,
                    reached=False,
                )
            )
            continue
        if order.side is Side.SELL:
            qty = min(order.quantity, book.quantity(order.ticker))
            if qty == 0:
                records.append(
                    _record(
                        order,
                        p.bucket,
                        p.decided_on,
                        OrderOutcome.NO_POSITION,
                        fill_date=day,
                        reached=True,
                        detail="nothing held at the fill",
                    )
                )
                continue
            parts = _cost(order, qty, price, p.market, s)
            net = parts.notional - parts.total
            book.receivables.append((index + s.backtest_settlement_days, net))
            book.sell(order.ticker, day, qty, net)
        else:
            qty, parts = _affordable(order, price, book.cash, p.market, s)
            if qty == 0:
                records.append(
                    _record(
                        order,
                        p.bucket,
                        p.decided_on,
                        OrderOutcome.INSUFFICIENT_CASH,
                        fill_date=day,
                        reached=True,
                        detail=f"settled cash {book.cash} is short of one share",
                    )
                )
                continue
            book.cash -= parts.notional + parts.total
            book.buy(order.ticker, day, qty, parts.notional + parts.total)
        book.traded_notional += parts.notional
        book.costs += parts.total
        book.trades.append(
            TradeRecord(
                date=day,
                ticker=order.ticker,
                side=order.side,
                quantity=qty,
                price=price,
                notional=parts.notional,
                brokerage=parts.brokerage,
                spread=parts.spread,
                impact=parts.impact,
                cost=parts.total,
                kind="order",
                proposal_id=order.proposal_id,
            )
        )
        outcome = OrderOutcome.FILLED if qty == order.quantity else OrderOutcome.PARTIALLY_FILLED
        detail = "" if qty == order.quantity else "cut to the shares the position or cash allowed"
        records.append(
            _record(
                order,
                p.bucket,
                p.decided_on,
                outcome,
                fill_date=day,
                filled=qty,
                price=price,
                cost=parts.total,
                reached=True,
                detail=detail,
            )
        )


def _cost(
    order: OrderProposal, qty: int, price: Decimal, market: MarketContext, s: Settings
) -> CostBreakdown:
    return cost_breakdown(
        _Sized(order.ticker, qty, order.limit_price), market, price=price, settings=s
    )


def _affordable(
    order: OrderProposal, price: Decimal, cash: Decimal, market: MarketContext, s: Settings
) -> tuple[int, CostBreakdown]:
    """The largest quantity up to the order's whose price plus costs fits in `cash`."""
    qty = order.quantity
    parts = _cost(order, qty, price, market, s)
    if parts.notional + parts.total <= cash:
        return qty, parts
    qty = min(qty, math.floor(cash / price))
    while qty > 0:
        parts = _cost(order, qty, price, market, s)
        over = parts.notional + parts.total - cash
        if over <= 0:
            return qty, parts
        qty -= max(1, math.ceil(over / price))
    return 0, parts


def _delistings(
    data: ResearchData,
    book: _Book,
    prices: _Prices,
    records: list[OrderRecord],
    day: date,
    as_of: datetime,
    done: set[tuple[str, date]],
    no_return: set[str],
) -> None:
    held = book.held()
    if not held:
        return
    for d in data.delistings(as_of, held):
        if d.delisted_on > day or (d.ticker, d.delisted_on) in done:
            continue
        done.add((d.ticker, d.delisted_on))
        qty = book.quantity(d.ticker)
        if qty == 0:
            continue
        close = prices.last_close(d.ticker, day, as_of)
        if close is None:
            continue
        if d.final_return is None:
            no_return.add(d.ticker)
        price = close * (1 + (d.final_return or _ZERO))
        notional = price * qty
        book.cash += notional
        book.sell(d.ticker, day, qty, notional)
        book.traded_notional += notional
        book.trades.append(
            TradeRecord(
                date=day,
                ticker=d.ticker,
                side=Side.SELL,
                quantity=qty,
                price=price,
                notional=notional,
                brokerage=_ZERO,
                spread=_ZERO,
                impact=_ZERO,
                cost=_ZERO,
                kind="delisting",
            )
        )


def _forward_returns(
    data: ResearchData,
    records: list[OrderRecord],
    calendar: list[date],
    as_of: datetime,
) -> list[OrderRecord]:
    """Signed forward returns from the fill day's open to the close of the `h`th
    trading day after the decision (design 12.1), within the backtest window."""
    sent = [r for r in records if r.outcome in SENT_TO_MARKET]
    if not sent:
        return records
    tickers = sorted({r.ticker for r in sent})
    adj: dict[tuple[str, date], PriceBar] = {
        (b.ticker, b.date): b
        for b in data.prices(tickers, calendar[0], calendar[-1], as_of, adjusted=True)
    }
    position = {d: k for k, d in enumerate(calendar)}

    def ret(r: OrderRecord, h: int) -> float | None:
        k = position[r.decided_on]
        if k + h >= len(calendar):
            return None
        start = adj.get((r.ticker, calendar[k + 1]))
        end = adj.get((r.ticker, calendar[k + h]))
        if start is None or end is None:
            return None
        raw = float(end.close / start.open) - 1
        return raw if r.side is Side.BUY else -raw

    out = []
    for r in records:
        if r.outcome in SENT_TO_MARKET:
            r = r.model_copy(update={"fwd_ret_5d": ret(r, 5), "fwd_ret_21d": ret(r, 21)})
        out.append(r)
    return out


def _caveats(
    data: ResearchData,
    calendar: list[date],
    risk_hook: RiskHook | None,
    no_return: set[str],
    stale: list[str],
    backfilled: set[str],
    proxy: str,
    as_of: datetime,
) -> list[str]:
    known = data.delistings(as_of)
    first = min((d.published_at for d in known), default=None)
    out = [
        "Survivorship bias: the universe is rebuilt each quarter from stored prices, so "
        "it only contains tickers whose history was loaded. Companies that delisted "
        "before the backfill and were never loaded are missing, so absolute returns and "
        "alpha against the benchmark are upper bounds; compare variants on active "
        "returns instead (ADR 0010). "
        + (
            f"Delistings are known only as published from {first.date()}."
            if first
            else "No delistings were known in this window."
        ),
        f"Benchmark: {proxy} adjusted close, a proxy for the S&P/ASX 200 Accumulation "
        "Index (ADR 0004).",
        "Fills: day limit orders fill on the next session only when the price trades "
        "through the limit by one price step (design section 5).",
        "Dividends are credited in cash on the ex-date, before tax; franking is ignored. "
        "Round-trip P&L excludes dividends.",
        f"Settlement: sale proceeds settle after the configured days; buys use settled "
        f"cash only. Window {calendar[0]} to {calendar[-1]}.",
    ]
    if risk_hook is None:
        out.append("No risk engine was applied to proposals.")
    if no_return:
        out.append(
            "Delisted with no recorded final return, closed at the last close: "
            + ", ".join(sorted(no_return))
        )
    if stale:
        out.append("Held at a stale close on the last day (no bar): " + ", ".join(stale))
    if backfilled:
        out.append(
            f"Sectors filled from a later snapshot (ADR 0008) for {len(backfilled)} tickers."
        )
    return out


def _finish(
    conn: duckdb.DuckDBPyConnection,
    data: ResearchData,
    config: BacktestConfig,
    s: Settings,
    calendar: list[date],
    equity: list[EquityPoint],
    records: list[OrderRecord],
    book: _Book,
    risk_hook: RiskHook | None,
    no_return: set[str],
    prices: _Prices,
    backfilled: set[str],
    code_commit: str | None,
    now: datetime | None,
) -> BacktestResult:
    last = calendar[-1]
    last_as_of = decision_time(last, s)
    stale = [t for t in book.held() if prices.on(t, last, last_as_of) is None]
    values = [float(p.equity) for p in equity]
    bench = [p.benchmark for p in equity]
    returns = m.daily_returns(values)
    bench_returns = m.daily_returns(bench)
    y = np.asarray(returns, dtype=float)
    x = np.asarray(bench_returns, dtype=float)
    years = len(returns) / m.TRADING_DAYS
    reg = m.regress(y, x)
    intervals = m.bootstrap_intervals(
        returns,
        bench_returns,
        n_samples=s.bootstrap_samples,
        mean_block=s.bootstrap_mean_block,
        confidence=s.confidence_level,
        seed=config.seed,
    )
    trade_stats = m.trade_stats(book.trips)
    sent, filled, rate, buckets = m.fill_analysis(records)
    avg_equity = sum(values) / len(values)
    growth = values[-1] / values[0]
    metrics = Metrics(
        days=len(calendar),
        years=years,
        start_equity=equity[0].equity,
        end_equity=equity[-1].equity,
        total_return=growth - 1,
        cagr=growth ** (1 / years) - 1 if years > 0 and growth > 0 else -1.0,
        volatility=float(y.std(ddof=1)) * math.sqrt(m.TRADING_DAYS) if len(y) > 1 else 0.0,
        sharpe=m.annual_sharpe(y),
        sharpe_ci=intervals.sharpe,
        max_drawdown=m.max_drawdown(values),
        benchmark_total_return=bench[-1] / bench[0] - 1,
        beta=reg.beta if reg else None,
        alpha=reg.alpha if reg else None,
        alpha_tstat=reg.alpha_tstat if reg else None,
        alpha_ci=intervals.alpha,
        tracking_error=m.tracking_error(y, x),
        information_ratio=m.information_ratio(y, x),
        information_ratio_ci=intervals.information_ratio,
        turnover=m.turnover(book.traded_notional, avg_equity, years),
        total_costs=book.costs,
        cost_drag=m.cost_drag(book.costs, avg_equity, years),
        round_trips=trade_stats.round_trips,
        hit_rate=trade_stats.hit_rate,
        win_loss_ratio=trade_stats.win_loss_ratio,
        orders_sent=sent,
        orders_filled=filled,
        fill_rate=rate,
        fill_by_bucket=buckets,
        confidence_level=s.confidence_level,
        bootstrap_samples=s.bootstrap_samples,
    )
    record = config_record(config, s)
    try:
        daily_sharpe: float | None = per_period_sharpe(returns)
    except ValueError:
        daily_sharpe = None
    trial = record_trial(
        conn,
        record,
        trial_metrics(metrics),
        calendar[0],
        last,
        family=config.trial_family,
        sharpe=daily_sharpe,
        n_obs=len(returns),
        holdout_log_id=data.holdout_log_id,
        code_commit=code_commit,
        now=now,
        settings=s,
    )
    if daily_sharpe is not None:
        dsr, n_trials = family_deflated_sharpe(conn, config.trial_family, returns)
        store_deflated_sharpe(conn, trial.trial_id, dsr, n_trials)
        metrics = metrics.model_copy(update={"deflated_sharpe": dsr, "n_trials": n_trials})
    caveats = _caveats(
        data,
        calendar,
        risk_hook,
        no_return,
        stale,
        backfilled,
        s.market_proxy_ticker,
        last_as_of,
    )
    note = correction_note(conn, prices.tickers(), calendar[0], last)
    if note:
        caveats.append(note)
    return BacktestResult(
        trial_id=trial.trial_id,
        config=record,
        equity=tuple(equity),
        orders=tuple(sorted(records, key=lambda r: (r.decided_on, r.proposal_id))),
        trades=tuple(book.trades),
        round_trips=tuple(book.trips),
        metrics=metrics,
        caveats=tuple(caveats),
        delisted_without_return=tuple(sorted(no_return)),
        stale_tickers=tuple(stale),
        backfilled_sectors=tuple(sorted(backfilled)),
    )
