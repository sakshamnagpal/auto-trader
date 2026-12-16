"""Event-driven backtester (issue #14). See `trader.backtest.engine`."""

from trader.backtest.engine import BacktestConfig, config_record, decision_time, run_backtest
from trader.backtest.result import (
    BacktestResult,
    EquityPoint,
    Metrics,
    OrderOutcome,
    OrderRecord,
    RoundTrip,
    TradeRecord,
    write_result,
)
from trader.backtest.strategy import (
    Decision,
    RiskHook,
    Strategy,
    StrategyContext,
    orders_for_target_weights,
)

__all__ = [
    "BacktestConfig",
    "BacktestResult",
    "Decision",
    "EquityPoint",
    "Metrics",
    "OrderOutcome",
    "OrderRecord",
    "RiskHook",
    "RoundTrip",
    "Strategy",
    "StrategyContext",
    "TradeRecord",
    "config_record",
    "decision_time",
    "orders_for_target_weights",
    "run_backtest",
    "write_result",
]
