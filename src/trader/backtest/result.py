"""Backtest outputs (issue #14): equity curve, orders, trades, round trips, metrics.

`write_result(result, directory)` writes them as CSV and JSON. Markdown reports
and charts are built from these files by the report issues (#15, #21).
"""

from __future__ import annotations

import csv
import json
from datetime import date
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from trader.schemas import Side
from trader.schemas.core import CalendarDate


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class OrderOutcome(StrEnum):
    """What happened to one proposal. The first four were sent to the market."""

    FILLED = "filled"
    PARTIALLY_FILLED = "partially_filled"  # cut to the shares settled cash could buy
    EXPIRED = "expired"  # the fill rule was not met
    NO_BAR = "no_bar"  # the stock did not trade on the fill day
    INSUFFICIENT_CASH = "insufficient_cash"  # marketable, but no settled cash for one share
    NOT_IN_UNIVERSE = "not_in_universe"
    NO_MARKET_DATA = "no_market_data"
    NO_POSITION = "no_position"  # a sell with nothing to sell
    RISK_REJECTED = "risk_rejected"
    CANCELLED = "cancelled"  # a split or delisting before the fill


SENT_TO_MARKET = frozenset(
    {
        OrderOutcome.FILLED,
        OrderOutcome.PARTIALLY_FILLED,
        OrderOutcome.EXPIRED,
        OrderOutcome.NO_BAR,
        OrderOutcome.INSUFFICIENT_CASH,
    }
)


class OrderRecord(_Record):
    """One proposal and its outcome. `limit_reached` is whether the fill rule was met
    (None if never sent). Forward returns run from the fill day's open to the close
    `h` trading days after the decision, signed by side (positive: the order's
    direction was right)."""

    proposal_id: str
    ticker: str
    side: Side
    quantity: int
    limit_price: Decimal
    decided_on: date
    fill_date: date | None
    outcome: OrderOutcome
    bucket: str
    filled_quantity: int = 0
    fill_price: Decimal | None = None
    cost: Decimal = Decimal(0)
    limit_reached: bool | None = None
    fwd_ret_5d: float | None = None
    fwd_ret_21d: float | None = None
    detail: str = ""


class TradeRecord(_Record):
    """A fill (`kind='order'`) or a forced close at delisting (`kind='delisting'`)."""

    date: CalendarDate
    ticker: str
    side: Side
    quantity: int
    price: Decimal
    notional: Decimal
    brokerage: Decimal
    spread: Decimal
    impact: Decimal
    cost: Decimal
    kind: Literal["order", "delisting"]
    proposal_id: str | None = None


class RoundTrip(_Record):
    """A bought lot matched first in, first out against a later sale. Prices include
    costs per share; dividends are not included in `pnl`."""

    ticker: str
    opened: date
    closed: date
    quantity: int
    entry_price: Decimal
    exit_price: Decimal
    pnl: Decimal


class EquityPoint(_Record):
    """Portfolio value at the close. `benchmark` is the market proxy's adjusted close."""

    date: CalendarDate
    cash: Decimal
    receivables: Decimal
    positions_value: Decimal
    equity: Decimal
    benchmark: float


class Interval(_Record):
    low: float
    high: float


class FillBucket(_Record):
    """Fill rate and mean forward returns (signed by side) of filled and unfilled
    orders in one bucket (FR-EVAL-10). Means are None when there is nothing to
    average."""

    orders: int
    filled: int
    fill_rate: float
    fwd_5d_filled: float | None
    fwd_5d_unfilled: float | None
    fwd_21d_filled: float | None
    fwd_21d_unfilled: float | None


class Metrics(_Record):
    """FR-EVAL-7 metrics with FR-EVAL-9 intervals. Rates are annualised with 252
    trading days; returns and drawdown are fractions (0.1 = 10%)."""

    days: int
    years: float
    start_equity: Decimal
    end_equity: Decimal
    total_return: float
    cagr: float
    volatility: float
    sharpe: float | None
    sharpe_ci: Interval | None
    max_drawdown: float
    benchmark_total_return: float
    beta: float | None
    alpha: float | None
    alpha_tstat: float | None
    alpha_ci: Interval | None
    tracking_error: float | None
    information_ratio: float | None
    information_ratio_ci: Interval | None
    turnover: float
    total_costs: Decimal
    cost_drag: float
    round_trips: int
    hit_rate: float | None
    win_loss_ratio: float | None
    orders_sent: int
    orders_filled: int
    fill_rate: float | None
    fill_by_bucket: dict[str, FillBucket]
    confidence_level: float
    bootstrap_samples: int
    deflated_sharpe: float | None = None
    n_trials: int | None = None


class BacktestResult(_Record):
    trial_id: str
    config: dict[str, Any]
    equity: tuple[EquityPoint, ...]
    orders: tuple[OrderRecord, ...]
    trades: tuple[TradeRecord, ...]
    round_trips: tuple[RoundTrip, ...]
    metrics: Metrics
    caveats: tuple[str, ...]
    delisted_without_return: tuple[str, ...]
    stale_tickers: tuple[str, ...]
    backfilled_sectors: tuple[str, ...]


def _write_csv(path: Path, rows: tuple[_Record, ...], model: type[_Record]) -> None:
    fields = list(model.model_fields)
    with path.open("w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow(row.model_dump(mode="json"))


def write_result(result: BacktestResult, directory: Path) -> list[Path]:
    """Write `summary.json` (config, trial id, metrics, caveats) and one CSV each for
    the equity curve, orders, trades and round trips. Returns the paths written."""
    directory.mkdir(parents=True, exist_ok=True)
    summary = result.model_dump(
        mode="json",
        include={
            "trial_id",
            "config",
            "metrics",
            "caveats",
            "delisted_without_return",
            "stale_tickers",
            "backfilled_sectors",
        },
    )
    paths = [directory / "summary.json"]
    paths[0].write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    for name, rows, model in (
        ("equity.csv", result.equity, EquityPoint),
        ("orders.csv", result.orders, OrderRecord),
        ("trades.csv", result.trades, TradeRecord),
        ("round_trips.csv", result.round_trips, RoundTrip),
    ):
        path = directory / name
        _write_csv(path, rows, model)
        paths.append(path)
    return paths
