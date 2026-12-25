"""Signal gate results (FR-SIG-8, design 10.5; issues #21, #55).

`record_gate` appends one evaluation; rows are never updated, so the history of
every gate decision is kept. `latest_gate(conn, signal, as_of)` is the result in
force at `as_of`: the most recent evaluation made by then. The alpha model (#22)
reads it here, because `trader.signals` may import `trader.data` but not the
research or backtest code that computes it.
"""

from __future__ import annotations

from datetime import datetime

import duckdb

from trader.schemas import SignalGate

_COLUMNS = (
    "gate_id, signal, evaluated_at, window_start, window_end, horizon_days, mean_ic, "
    "ic_tstat, n_dates, backtest_net_return, backtest_trial_id, passed, config_hash, "
    "alpha, alpha_tstat, mean_ic_first_half, mean_ic_second_half"
)


def record_gate(conn: duckdb.DuckDBPyConnection, gate: SignalGate) -> None:
    conn.execute(
        f"INSERT INTO signal_gates ({_COLUMNS}) VALUES ({', '.join('?' * 17)})",
        [
            gate.gate_id,
            gate.signal,
            gate.evaluated_at,
            gate.window_start,
            gate.window_end,
            gate.horizon_days,
            gate.mean_ic,
            gate.ic_tstat,
            gate.n_dates,
            gate.backtest_net_return,
            gate.backtest_trial_id,
            gate.passed,
            gate.config_hash,
            gate.alpha,
            gate.alpha_tstat,
            gate.mean_ic_first_half,
            gate.mean_ic_second_half,
        ],
    )


def _gate(row: tuple[object, ...]) -> SignalGate:
    return SignalGate.model_validate(dict(zip(_COLUMNS.split(", "), row, strict=True)))


def latest_gate(conn: duckdb.DuckDBPyConnection, signal: str, as_of: datetime) -> SignalGate | None:
    """The gate result in force for `signal` at `as_of`, or None if never evaluated."""
    if as_of.tzinfo is None:
        raise ValueError("as_of must be timezone-aware")
    row = conn.execute(
        f"SELECT {_COLUMNS} FROM signal_gates WHERE signal = ? AND evaluated_at <= ? "
        "ORDER BY evaluated_at DESC, gate_id DESC LIMIT 1",
        [signal, as_of],
    ).fetchone()
    return _gate(row) if row else None


def gate_history(conn: duckdb.DuckDBPyConnection, signal: str | None = None) -> list[SignalGate]:
    rows = conn.execute(
        f"SELECT {_COLUMNS} FROM signal_gates WHERE ? IS NULL OR signal = ? "
        "ORDER BY evaluated_at, gate_id",
        [signal, signal],
    ).fetchall()
    return [_gate(r) for r in rows]
