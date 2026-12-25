"""Trial registry and holdout log (FR-EVAL-8, FR-EVAL-12; design 12.4 and 12.6).

    trial = record_trial(conn, config, metrics, data_start, data_end, sharpe=..., n_obs=...)
    dsr = family_deflated_sharpe(conn, "baseline", returns)

Every research backtest calls `record_trial`. A trial whose data window reaches
into the holdout is refused unless it carries the `holdout_log_id` of an opening
(see `trader.research.data.ResearchData.open_holdout`).
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import duckdb

from config.settings import Settings, get_settings
from trader.research.fingerprint import data_fingerprint
from trader.research.stats import deflated_sharpe_from_returns
from trader.schemas import HoldoutOpening, ResearchTrial

DEFAULT_FAMILY = "research"
_REPO_ROOT = Path(__file__).resolve().parents[3]


class HoldoutError(RuntimeError):
    """Research tried to use holdout data without an explicit, logged opening."""


def canonical_json(value: Mapping[str, Any]) -> str:
    """Deterministic JSON: sorted keys, no whitespace. Raises TypeError if a value
    is not JSON-serialisable, so configs stay plain data."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def config_hash(config: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_json(config).encode()).hexdigest()


def current_commit(repo: Path = _REPO_ROOT) -> str:
    """`git rev-parse HEAD`, suffixed `-dirty` if the work tree has changes, or
    'unknown' outside a git checkout."""
    try:
        sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
        ).stdout.strip()
        dirty = subprocess.run(
            ["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return f"{sha}-dirty" if dirty else sha


class DirtyTreeError(RuntimeError):
    """An official report was asked for from code that no commit identifies."""


def is_clean_commit(commit: str) -> bool:
    """True for a full commit hash without the `-dirty` suffix."""
    return re.fullmatch(r"[0-9a-f]{40}", commit) is not None


def require_clean_commit(commit: str) -> None:
    """Refuse `commit` for an official report unless it identifies the code exactly."""
    if not is_clean_commit(commit):
        raise DirtyTreeError(
            f"the code is at {commit!r}, so an official report could not be reproduced. "
            "Commit or stash your changes, or run with --exploratory"
        )


def holdout_window(settings: Settings | None = None) -> tuple[date, date]:
    """(first, last) date of the holdout."""
    s = settings or get_settings()
    start = s.research_holdout_start
    if start.day > 28:  # keeps the month arithmetic exact
        raise ValueError("RESEARCH_HOLDOUT_START must be on day 1 to 28 of a month")
    index = start.year * 12 + start.month - 1 + s.research_holdout_months
    end_exclusive = date(index // 12, index % 12 + 1, start.day)
    return start, date.fromordinal(end_exclusive.toordinal() - 1)


def record_trial(
    conn: duckdb.DuckDBPyConnection,
    config: Mapping[str, Any],
    metrics: Mapping[str, Any],
    data_start: date,
    data_end: date,
    *,
    family: str = DEFAULT_FAMILY,
    sharpe: float | None = None,
    n_obs: int | None = None,
    holdout_log_id: str | None = None,
    code_commit: str | None = None,
    now: datetime | None = None,
    settings: Settings | None = None,
) -> ResearchTrial:
    """Log one research trial, with a fingerprint of the data it can read up to
    `data_end`. `sharpe` is per-period over `n_obs` periods."""
    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    if data_end < data_start:
        raise ValueError("data_end is before data_start")
    holdout_start, _ = holdout_window(settings)
    if data_end >= holdout_start:
        if holdout_log_id is None:
            raise HoldoutError(
                f"data window ends {data_end}, inside the holdout from {holdout_start}; "
                "open the holdout explicitly and pass its holdout_log_id"
            )
        found = conn.execute(
            "SELECT 1 FROM holdout_log WHERE log_id = ?", [holdout_log_id]
        ).fetchone()
        if found is None:
            raise HoldoutError(f"unknown holdout_log_id {holdout_log_id}")
    trial = ResearchTrial(
        trial_id=str(uuid.uuid4()),
        family=family,
        config_hash=config_hash(config),
        config=dict(config),
        code_commit=code_commit or current_commit(),
        data_start=data_start,
        data_end=data_end,
        sharpe=sharpe,
        n_obs=n_obs,
        metrics=dict(metrics),
        holdout_log_id=holdout_log_id,
        created_at=now,
        data_fingerprint=data_fingerprint(conn, data_end),
    )
    conn.execute(
        "INSERT INTO research_trials (trial_id, family, config_hash, config, code_commit, "
        "data_start, data_end, sharpe, n_obs, metrics, holdout_log_id, created_at, "
        "data_fingerprint) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            trial.trial_id,
            trial.family,
            trial.config_hash,
            canonical_json(trial.config),
            trial.code_commit,
            trial.data_start,
            trial.data_end,
            trial.sharpe,
            trial.n_obs,
            canonical_json(trial.metrics),
            trial.holdout_log_id,
            trial.created_at,
            trial.data_fingerprint,
        ],
    )
    return trial


def trials(conn: duckdb.DuckDBPyConnection, family: str | None = None) -> list[ResearchTrial]:
    """Logged trials, oldest first, optionally for one family."""
    rows = conn.execute(
        "SELECT trial_id, family, config_hash, config, code_commit, data_start, data_end, "
        "sharpe, n_obs, metrics, holdout_log_id, created_at, deflated_sharpe, n_trials, "
        "data_fingerprint "
        "FROM research_trials "
        "WHERE ? IS NULL OR family = ? ORDER BY created_at, trial_id",
        [family, family],
    ).fetchall()
    return [
        ResearchTrial(
            trial_id=r[0],
            family=r[1],
            config_hash=r[2],
            config=json.loads(r[3]),
            code_commit=r[4],
            data_start=r[5],
            data_end=r[6],
            sharpe=r[7],
            n_obs=r[8],
            metrics=json.loads(r[9]),
            holdout_log_id=r[10],
            created_at=r[11],
            deflated_sharpe=r[12],
            n_trials=r[13],
            data_fingerprint=r[14],
        )
        for r in rows
    ]


def family_deflated_sharpe(
    conn: duckdb.DuckDBPyConnection,
    family: str,
    returns: Sequence[float],
    *,
    also_count: Sequence[str] = (),
) -> tuple[float, int]:
    """Deflated Sharpe of `returns` against the logged trials in `family` that have a
    Sharpe ratio. Log the trial first, so it counts itself. Runs of an identical
    config are one trial, with the Sharpe ratio of the latest run. `also_count` names
    other families whose trials led to this one. Returns (DSR, N)."""
    latest = {
        t.config_hash: t.sharpe
        for f in (family, *also_count)
        for t in trials(conn, f)
        if t.sharpe is not None
    }
    sharpes = sorted(latest.values())  # a fixed order, so sums do not vary
    return deflated_sharpe_from_returns(returns, sharpes), max(1, len(sharpes))


def store_deflated_sharpe(
    conn: duckdb.DuckDBPyConnection, trial_id: str, value: float, n_trials: int
) -> None:
    """Save the deflated Sharpe ratio and the trial count it used with the trial."""
    row = conn.execute(
        "UPDATE research_trials SET deflated_sharpe = ?, n_trials = ? WHERE trial_id = ?",
        [value, n_trials, trial_id],
    ).fetchone()
    if row is None or row[0] != 1:
        raise ValueError(f"unknown trial {trial_id}")


def log_holdout_opening(
    conn: duckdb.DuckDBPyConnection,
    config: Mapping[str, Any],
    reason: str,
    *,
    code_commit: str | None = None,
    now: datetime | None = None,
    settings: Settings | None = None,
) -> HoldoutOpening:
    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    start, end = holdout_window(settings)
    entry = HoldoutOpening(
        log_id=str(uuid.uuid4()),
        opened_at=now,
        config_hash=config_hash(config),
        config=dict(config),
        code_commit=code_commit or current_commit(),
        holdout_start=start,
        holdout_end=end,
        reason=reason,
    )
    conn.execute(
        "INSERT INTO holdout_log VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            entry.log_id,
            entry.opened_at,
            entry.config_hash,
            canonical_json(entry.config),
            entry.code_commit,
            entry.holdout_start,
            entry.holdout_end,
            entry.reason,
        ],
    )
    return entry


def holdout_openings(
    conn: duckdb.DuckDBPyConnection, config: Mapping[str, Any] | None = None
) -> list[HoldoutOpening]:
    """Holdout openings, oldest first; for one configuration if `config` is given."""
    h = None if config is None else config_hash(config)
    rows = conn.execute(
        "SELECT log_id, opened_at, config_hash, config, code_commit, holdout_start, "
        "holdout_end, reason FROM holdout_log WHERE ? IS NULL OR config_hash = ? "
        "ORDER BY opened_at, log_id",
        [h, h],
    ).fetchall()
    return [
        HoldoutOpening(
            log_id=r[0],
            opened_at=r[1],
            config_hash=r[2],
            config=json.loads(r[3]),
            code_commit=r[4],
            holdout_start=r[5],
            holdout_end=r[6],
            reason=r[7],
        )
        for r in rows
    ]
