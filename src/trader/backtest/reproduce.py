"""Run a logged research trial again and compare its metrics (issue #56, FR-EVAL-8).

    uv run trader-reproduce <trial_id> [--db ...]

The trial is rebuilt from its stored config, including the settings it recorded.
Everything the run writes is rolled back, so it is never counted as a new trial.

Exit codes: 0 when every metric is within REPRODUCE_TOLERANCE, 1 when one is not,
2 when the trial cannot be reproduced. A different commit or data fingerprint is
reported, and does not decide the exit code: the metrics do.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb
from pydantic import ValidationError

from config.settings import Settings, get_settings
from trader.backtest.engine import BacktestConfig, run_backtest, trial_metrics
from trader.backtest.signal_report import (
    GATE_PREFIX,
    IC_FAMILY,
    SignalReportConfig,
    TopNStrategy,
    analyse_all,
    collect,
    ic_metrics,
)
from trader.backtest.strategies import build_strategy
from trader.backtest.strategy import Strategy
from trader.data.store import connect, migrate
from trader.observability.logging import configure_logging
from trader.research.data import ResearchData
from trader.research.fingerprint import data_fingerprint
from trader.research.registry import canonical_json, current_commit, is_clean_commit, trials
from trader.schemas import ResearchTrial


class NotReproducibleError(RuntimeError):
    """The trial's record is not enough to run it again."""


@dataclass(frozen=True)
class Difference:
    metric: str
    logged: Any
    reproduced: Any


@dataclass(frozen=True)
class Reproduction:
    trial: ResearchTrial
    commit: str
    fingerprint: str
    compared: int
    differences: tuple[Difference, ...]

    @property
    def same_commit(self) -> bool:
        return self.commit == self.trial.code_commit

    @property
    def same_data(self) -> bool:
        return self.fingerprint == self.trial.data_fingerprint

    @property
    def matches(self) -> bool:
        return not self.differences


def _flatten(value: Any, path: str = "") -> dict[str, Any]:
    if isinstance(value, Mapping) and value:
        return {
            k: v
            for key, item in value.items()
            for k, v in _flatten(item, f"{path}.{key}" if path else str(key)).items()
        }
    return {path: value}


def _number(value: Any) -> float | None:
    """A metric as a number. Money is logged as a decimal string."""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        return float(value)
    except ValueError:
        return None


def compare(
    logged: Mapping[str, Any], reproduced: Mapping[str, Any], tolerance: float
) -> tuple[int, tuple[Difference, ...]]:
    """(metrics compared, those that differ by more than `tolerance`). A metric that is
    present or empty on one side only is a difference."""
    a, b = _flatten(logged), _flatten(reproduced)
    differences = []
    names = sorted(a.keys() | b.keys())
    for name in names:
        x, y = a.get(name), b.get(name)
        nx, ny = _number(x), _number(y)
        if nx is not None and ny is not None:
            same = math.isclose(nx, ny, rel_tol=0.0, abs_tol=tolerance)
        else:
            same = x == y and (name in a) == (name in b)
        if not same:
            differences.append(Difference(name, x, y))
    return len(names), tuple(differences)


def _strategy(
    conn: duckdb.DuckDBPyConnection, config: Mapping[str, Any], settings: Settings
) -> Strategy:
    name = str(config["strategy"])
    if name.startswith(GATE_PREFIX):
        params = config["params"]
        return TopNStrategy(conn, params["signal"], params["top_n"], settings)
    try:
        return build_strategy(conn, name, config["params"], settings)
    except KeyError as exc:
        raise NotReproducibleError(f"no way to rebuild strategy {name!r}") from exc


def _run(
    conn: duckdb.DuckDBPyConnection, trial: ResearchTrial, settings: Settings
) -> dict[str, Any]:
    config = trial.config
    data = ResearchData(conn, settings=settings)
    if trial.family == IC_FAMILY:
        cfg = SignalReportConfig.model_validate(
            {k: v for k, v in config.items() if k != "settings"}
        )
        sections, _ = collect(conn, data, cfg, settings)
        return ic_metrics(analyse_all(sections, cfg))
    result = run_backtest(
        conn,
        _strategy(conn, config, settings),
        BacktestConfig(
            strategy=config["strategy"],
            params=config["params"],
            start=date.fromisoformat(config["start"]),
            end=date.fromisoformat(config["end"]),
            initial_capital=Decimal(config["initial_capital"]),
            seed=config["seed"],
            family=trial.family,
        ),
        data=data,
        settings=settings,
    )
    return trial_metrics(result.metrics)


def reproduce(
    conn: duckdb.DuckDBPyConnection,
    trial_id: str,
    *,
    tolerance: float | None = None,
    commit: str | None = None,
) -> Reproduction:
    """Run the trial again, leaving the database unchanged, and compare its metrics."""
    trial = next((t for t in trials(conn) if t.trial_id == trial_id), None)
    if trial is None:
        raise NotReproducibleError(f"no trial {trial_id}")
    if trial.data_fingerprint is None:
        raise NotReproducibleError("the trial has no data fingerprint (logged before issue #56)")
    if not is_clean_commit(trial.code_commit):
        raise NotReproducibleError(f"the trial ran from uncommitted code ({trial.code_commit})")
    if trial.holdout_log_id is not None:
        raise NotReproducibleError("the trial used the holdout, which is not opened again")
    if "settings" not in trial.config:
        raise NotReproducibleError("the trial did not record its settings")
    try:
        settings = Settings(**trial.config["settings"])
    except ValidationError as exc:
        raise NotReproducibleError(f"the recorded settings are no longer valid: {exc}") from exc
    if tolerance is None:
        tolerance = settings.reproduce_tolerance
    conn.execute("BEGIN TRANSACTION")
    try:
        metrics = _run(conn, trial, settings)
    finally:
        conn.execute("ROLLBACK")
    # The same JSON round trip as the logged metrics
    compared, differences = compare(trial.metrics, json.loads(canonical_json(metrics)), tolerance)
    return Reproduction(
        trial=trial,
        commit=commit or current_commit(),
        fingerprint=data_fingerprint(conn, trial.data_end),
        compared=compared,
        differences=differences,
    )


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="trader-reproduce", description="Run a logged trial again and compare its metrics"
    )
    p.add_argument("trial_id")
    p.add_argument("--db", type=Path, help="database path (default DUCKDB_PATH)")
    args = p.parse_args(argv)
    configure_logging()
    tolerance = get_settings().reproduce_tolerance
    conn = connect(args.db)
    try:
        migrate(conn)
        r = reproduce(conn, args.trial_id, tolerance=tolerance)
    except NotReproducibleError as exc:
        print(f"Not reproducible: {exc}", file=sys.stderr)
        return 2
    finally:
        conn.close()
    print(f"Trial {r.trial.trial_id} ({r.trial.family})")
    if r.same_commit:
        print(f"Code: same commit, {r.commit}")
    else:
        print(f"Code: DIFFERENT commit. Logged {r.trial.code_commit}, now {r.commit}")
    if r.same_data:
        print("Data: same fingerprint")
    else:
        print(
            f"Data: DIFFERENT fingerprint. Logged {r.trial.data_fingerprint}, now {r.fingerprint}"
        )
    for d in r.differences:
        print(f"  {d.metric}: logged {d.logged}, reproduced {d.reproduced}")
    if r.matches:
        print(f"Reproduced: {r.compared} metrics within {tolerance}")
        return 0
    print(f"NOT reproduced: {len(r.differences)} of {r.compared} metrics differ by > {tolerance}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
