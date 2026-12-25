"""Data fingerprints and trader-reproduce (issue #56, FR-EVAL-8)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import duckdb
import numpy as np
import pytest

from config.settings import Settings
from trader.backtest.reproduce import NotReproducibleError, compare, main, reproduce
from trader.backtest.signal_report import (
    GATE_FAMILY,
    IC_FAMILY,
    SignalReportConfig,
    run_signal_report,
)
from trader.data.migrations import MIGRATIONS
from trader.data.store import connect, migrate
from trader.research.fingerprint import data_fingerprint
from trader.research.registry import (
    DirtyTreeError,
    is_clean_commit,
    record_trial,
    require_clean_commit,
    trials,
)

NOW = datetime(2026, 12, 16, tzinfo=UTC)
END = date(2024, 6, 28)
CLEAN = "a" * 40


# ---------------------------------------------------------------- fingerprint

AT = datetime(2024, 1, 2, 6, tzinfo=UTC)
ROWS: dict[str, tuple[object, ...]] = {
    "prices_raw": ("AAA", date(2024, 1, 2), 1, 2, 1, 2, 100, "test", AT, AT),
    "prices_adj": ("AAA", date(2024, 1, 2), 1, 2, 1, 2, 100, 1.0, AT, AT),
    "corporate_actions": ("AAA", date(2024, 1, 2), "split", 2, "test", AT, AT),
    "dividends": ("AAA", date(2024, 1, 2), None, 0.5, "AUD", None, "test", AT),
    "delistings": ("ZZZ", date(2024, 1, 2), None, None, "test", AT, AT),
    "price_corrections": (
        *("c1", "AAA", date(2024, 1, 2), "bar", "close", 2, False, "why", True, "me", AT),
    ),
    "sectors": ("AAA", "Materials", date(2024, 1, 1), None, "test", AT, None),
    "index_membership": ("PROXY", "AAA", date(2024, 1, 1), None, "proxy", AT),
}
CHANGES = {
    "prices_raw": ("close = 1.5", "volume = 101", "available_at = available_at + INTERVAL 1 HOUR"),
    "prices_adj": ("close = 1.5", "adj_factor = 0.99"),
    "corporate_actions": ("ratio = 3",),
    "dividends": ("amount = 0.51", "franking_pct = 0"),
    "delistings": ("final_return = -1",),
    "price_corrections": ("value = 3", "is_delete = TRUE"),
    "sectors": ("sector = 'Energy'", "industry_group = 'Metals'"),
    "index_membership": ("ticker = 'BBB'", "effective_to = '2024-02-01'"),
}


def _insert(conn: duckdb.DuckDBPyConnection, table: str, row: tuple[object, ...]) -> None:
    columns = [c[0] for c in conn.execute(f"DESCRIBE {table}").fetchall()]
    names = columns[: len(row)]
    if table == "dividends":
        names = [c for c in columns if c != "franking_recorded_at"][: len(row) + 1]
        row = (*row, AT)[: len(names)]
    marks = ", ".join("?" * len(names))
    conn.execute(f"INSERT INTO {table} ({', '.join(names)}) VALUES ({marks})", list(row))


@pytest.fixture
def small() -> Iterator[duckdb.DuckDBPyConnection]:
    c = connect(Path(":memory:"))
    migrate(c)
    for table, row in ROWS.items():
        _insert(c, table, row)
    yield c
    c.close()


def test_any_changed_value_changes_the_fingerprint(small: duckdb.DuckDBPyConnection) -> None:
    seen = {data_fingerprint(small, END)}
    for table, changes in CHANGES.items():
        for change in changes:
            small.execute(f"UPDATE {table} SET {change}")
            seen.add(data_fingerprint(small, END))
    assert len(seen) == 1 + sum(len(c) for c in CHANGES.values())


def test_removing_a_row_from_any_table_changes_the_fingerprint(
    small: duckdb.DuckDBPyConnection,
) -> None:
    seen = {data_fingerprint(small, END)}
    for table in ROWS:
        small.execute(f"DELETE FROM {table}")
        seen.add(data_fingerprint(small, END))
    assert len(seen) == 1 + len(ROWS)


def test_same_data_gives_the_same_fingerprint(small: duckdb.DuckDBPyConnection) -> None:
    other = connect(Path(":memory:"))
    migrate(other)
    extra = ("BBB", *ROWS["prices_raw"][1:])
    _insert(small, "prices_raw", extra)
    _insert(other, "prices_raw", extra)  # other row order
    for table, row in reversed(ROWS.items()):
        _insert(other, table, row)
    other.execute("UPDATE prices_raw SET ingested_at = now(), source = 'again'")
    other.execute("UPDATE prices_adj SET computed_at = now()")
    other.execute("SET TimeZone = 'America/New_York'")
    assert data_fingerprint(other, END) == data_fingerprint(small, END)
    other.close()


def test_data_after_the_window_does_not_count(small: duckdb.DuckDBPyConnection) -> None:
    before = data_fingerprint(small, END)
    late = ("AAA", END + timedelta(days=3), *ROWS["prices_raw"][2:])
    _insert(small, "prices_raw", late)
    assert data_fingerprint(small, END) == before
    assert data_fingerprint(small, END + timedelta(days=3)) != before


# ---------------------------------------------------------------- clean commits


def test_only_a_full_clean_hash_is_official() -> None:
    assert is_clean_commit(CLEAN)
    require_clean_commit(CLEAN)
    for commit in (f"{CLEAN}-dirty", "unknown", "abc123", ""):
        assert not is_clean_commit(commit)
        with pytest.raises(DirtyTreeError):
            require_clean_commit(commit)


# ---------------------------------------------------------------- comparison


def test_compare_flattens_and_applies_the_tolerance() -> None:
    logged = {"a": 1.0, "ci": {"low": 0.1, "high": 0.2}, "money": "100.50", "none": None}
    assert compare(logged, dict(logged), 0.0) == (5, ())
    near = {**logged, "a": 1.0 + 1e-10, "money": "100.5"}
    assert compare(logged, near, 1e-9)[1] == ()
    far = {**logged, "ci": {"low": 0.1, "high": 0.3}, "none": 1.0}
    assert [d.metric for d in compare(logged, far, 1e-9)[1]] == ["ci.high", "none"]
    missing = {k: v for k, v in logged.items() if k != "none"}
    assert [d.metric for d in compare(logged, missing, 1e-9)[1]] == ["none"]


# ---------------------------------------------------------------- reproduction

TICKERS = [f"T{i:02d}" for i in range(8)]
S = Settings(
    universe_size=10,
    universe_min_observations=5,
    signal_ic_min_names=5,
    signal_ic_min_sector_names=3,
    signal_min_sector_peers=2,
    signal_gate_top_n=3,
    signal_reversal_days=4,  # not the default: it must come from the trial
    bootstrap_samples=100,
)


def _seed(conn: duckdb.DuckDBPyConnection) -> None:
    rng = np.random.default_rng(3)
    first = date(2023, 1, 2)
    days = [first + timedelta(days=i) for i in range((END - first).days + 1)]
    days = [d for d in days if d.weekday() < 5]
    rows = []
    for j, t in enumerate(["STW", *TICKERS]):
        price = 20.0 + j
        for d in days:
            o = price
            price = max(1.0, price * (1 + rng.normal(0.0003, 0.015)))
            hi, lo = max(o, price) * 1.01, min(o, price) * 0.99
            at = datetime.combine(d, time(6), tzinfo=UTC)
            values = [round(v, 4) for v in (o, hi, lo, price)]
            rows.append((t, d, *values, 1_000_000 + 10_000 * j, at, at))
    conn.executemany("INSERT INTO prices_raw VALUES (?, ?, ?, ?, ?, ?, ?, 'test', ?, ?)", rows)
    conn.executemany("INSERT INTO prices_adj VALUES (?, ?, ?, ?, ?, ?, ?, 1.0, ?, ?)", rows)


@pytest.fixture(scope="module")
def template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A database with one official signal report run in it."""
    path = tmp_path_factory.mktemp("reproduce") / "t.duckdb"
    conn = connect(path)
    migrate(conn)
    _seed(conn)
    cfg = SignalReportConfig.from_settings(date(2024, 4, 1), END, 5, settings=S)
    cfg = cfg.model_copy(update={"signals": ("rev_5d", "low_vol")})
    run_signal_report(conn, cfg, settings=S, now=NOW, code_commit=CLEAN)
    conn.close()
    return path


@pytest.fixture(autouse=True)
def _keep_logging(monkeypatch: pytest.MonkeyPatch) -> None:
    """The command would bind the logger to this test's captured output."""
    monkeypatch.setattr("trader.backtest.reproduce.configure_logging", lambda: None)


@pytest.fixture
def db(template: Path, tmp_path: Path) -> Path:
    path = tmp_path / "t.duckdb"
    path.write_bytes(template.read_bytes())
    return path


def _ids_from(conn: duckdb.DuckDBPyConnection) -> dict[str, str]:
    """Trial id by gate signal, or by family for the IC trial."""
    return {
        t.config["params"]["signal"] if t.family == GATE_FAMILY else t.family: t.trial_id
        for t in trials(conn)
    }


def _ids(path: Path) -> dict[str, str]:
    conn = connect(path, read_only=True)
    try:
        return _ids_from(conn)
    finally:
        conn.close()


def _state(conn: duckdb.DuckDBPyConnection) -> list[object]:
    return [
        conn.execute(f"SELECT * FROM {t} ORDER BY ALL").fetchall()
        for t in ("research_trials", "signal_gates")
    ]


@pytest.mark.parametrize("which", [IC_FAMILY, "rev_5d"])
def test_a_trial_is_reproduced_and_not_counted_again(db: Path, which: str) -> None:
    conn = connect(db)
    before = _state(conn)
    r = reproduce(conn, _ids_from(conn)[which], commit=CLEAN)
    assert r.matches and r.compared > 5
    assert r.same_commit and r.same_data
    assert _state(conn) == before
    conn.close()


def test_command_reports_a_match_and_a_different_commit(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("trader.backtest.reproduce.current_commit", lambda: "b" * 40)
    assert main([_ids(db)["rev_5d"], "--db", str(db)]) == 0
    out = capsys.readouterr().out
    assert "Reproduced:" in out and "DIFFERENT commit" in out and "same fingerprint" in out


def test_command_fails_when_changed_data_changes_a_metric(
    db: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    conn = connect(db)
    for table in ("prices_raw", "prices_adj"):
        conn.execute(
            f"UPDATE {table} SET close = close * 1.05, high = high * 1.05 "
            "WHERE date BETWEEN '2024-05-01' AND '2024-05-10' AND ticker < 'T04'"
        )
    conn.close()
    assert main([_ids(db)["rev_5d"], "--db", str(db)]) == 1
    out = capsys.readouterr().out
    assert "DIFFERENT fingerprint" in out and "NOT reproduced" in out


def test_tolerance_comes_from_settings(db: Path) -> None:
    conn = connect(db)
    trial_id = _ids_from(conn)["rev_5d"]
    conn.execute(
        "UPDATE research_trials SET metrics = json_merge_patch(metrics, '{\"beta\": 9}') "
        "WHERE trial_id = ?",
        [trial_id],
    )
    assert [d.metric for d in reproduce(conn, trial_id).differences] == ["beta"]
    assert reproduce(conn, trial_id, tolerance=100).matches
    conn.close()


def test_trials_from_uncommitted_code_or_unknown_ids_are_refused(
    db: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    trial_id = _ids(db)["rev_5d"]
    conn = connect(db)
    conn.execute("UPDATE research_trials SET code_commit = code_commit || '-dirty'")
    conn.close()
    assert main([trial_id, "--db", str(db)]) == 2
    assert "uncommitted code" in capsys.readouterr().err
    assert main(["nope", "--db", str(db)]) == 2


def test_trials_from_before_this_change_are_readable_but_not_reproducible() -> None:
    conn = connect(Path(":memory:"))
    migrate(conn, MIGRATIONS[:9])
    conn.execute(
        "INSERT INTO research_trials VALUES ('old', 'signal_gate', 'h', '{}', ?, "
        "'2015-01-01', '2020-01-01', 0.01, 10, '{\"alpha\": 0.1}', NULL, ?, NULL, NULL)",
        [CLEAN, NOW],
    )
    migrate(conn)
    [old] = trials(conn)
    assert old.metrics == {"alpha": 0.1} and old.data_fingerprint is None
    with pytest.raises(NotReproducibleError, match="no data fingerprint"):
        reproduce(conn, "old")
    conn.close()


def test_a_strategy_that_cannot_be_rebuilt_is_refused() -> None:
    conn = connect(Path(":memory:"))
    migrate(conn)
    config = {"strategy": "mystery", "params": {}, "start": "2024-01-01", "end": "2024-02-01"}
    trial = record_trial(
        conn,
        {**config, "initial_capital": "1", "seed": 0, "settings": {}},
        {},
        date(2024, 1, 1),
        date(2024, 2, 1),
        code_commit=CLEAN,
        now=NOW,
    )
    with pytest.raises(NotReproducibleError, match="mystery"):
        reproduce(conn, trial.trial_id)
    conn.close()
