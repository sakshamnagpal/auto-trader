"""Alpha model fits and scores (FR-SIG-7, design 10.4; issue #22).

`record_fit` stores a fit; recording the same version again is a no-op, because the
version is derived from the fit's content. `latest_fit(conn, as_of)` is the fit in
force at `as_of`: the most recent one made by then, optionally for one config.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

import duckdb

from trader.schemas import AlphaModelFit, AlphaScore

_FIT_COLUMNS = (
    "version, as_of, features, weights, mean_ic, n_obs, kappa, horizon_days, min_obs, "
    "first_sample, last_sample, config_hash"
)


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def record_fit(
    conn: duckdb.DuckDBPyConnection, fit: AlphaModelFit, *, now: datetime | None = None
) -> None:
    conn.execute(
        f"INSERT INTO alpha_models ({_FIT_COLUMNS}, recorded_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (version) DO NOTHING",
        [
            fit.version,
            fit.as_of,
            _json(list(fit.features)),
            _json(fit.weights),
            _json(fit.mean_ic),
            _json(fit.n_obs),
            fit.kappa,
            fit.horizon_days,
            fit.min_obs,
            fit.first_sample,
            fit.last_sample,
            fit.config_hash,
            now or datetime.now(UTC),
        ],
    )


def _fit(row: tuple[Any, ...]) -> AlphaModelFit:
    data = dict(zip(_FIT_COLUMNS.split(", "), row, strict=True))
    for key in ("features", "weights", "mean_ic", "n_obs"):
        data[key] = json.loads(data[key])
    return AlphaModelFit.model_validate(data)


def latest_fit(
    conn: duckdb.DuckDBPyConnection, as_of: datetime, *, config_hash: str | None = None
) -> AlphaModelFit | None:
    """The fit in force at `as_of` (for `config_hash`, if given), or None."""
    if as_of.tzinfo is None:
        raise ValueError("as_of must be timezone-aware")
    row = conn.execute(
        f"SELECT {_FIT_COLUMNS} FROM alpha_models WHERE as_of <= ? "
        "AND (? IS NULL OR config_hash = ?) ORDER BY as_of DESC, version DESC LIMIT 1",
        [as_of, config_hash, config_hash],
    ).fetchone()
    return _fit(row) if row else None


def fits(conn: duckdb.DuckDBPyConnection, config_hash: str | None = None) -> list[AlphaModelFit]:
    rows = conn.execute(
        f"SELECT {_FIT_COLUMNS} FROM alpha_models WHERE ? IS NULL OR config_hash = ? "
        "ORDER BY as_of, version",
        [config_hash, config_hash],
    ).fetchall()
    return [_fit(r) for r in rows]


def record_scores(conn: duckdb.DuckDBPyConnection, scores: Iterable[AlphaScore]) -> None:
    rows = [
        (
            s.ticker,
            s.as_of,
            s.model_version,
            s.score,
            _json(s.contributions),
            _json(list(s.signal_ids)),
        )
        for s in scores
    ]
    if rows:
        conn.executemany(
            "INSERT INTO alpha_scores VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (ticker, as_of, model_version) DO NOTHING",
            rows,
        )


def scores_at(
    conn: duckdb.DuckDBPyConnection, as_of: datetime, model_version: str | None = None
) -> list[AlphaScore]:
    rows = conn.execute(
        "SELECT ticker, as_of, model_version, score, contributions, signal_ids "
        "FROM alpha_scores WHERE as_of = ? AND (? IS NULL OR model_version = ?) "
        "ORDER BY model_version, ticker",
        [as_of, model_version, model_version],
    ).fetchall()
    return [
        AlphaScore(
            ticker=r[0],
            as_of=r[1],
            model_version=r[2],
            score=r[3],
            contributions=json.loads(r[4]),
            signal_ids=tuple(json.loads(r[5])),
        )
        for r in rows
    ]
