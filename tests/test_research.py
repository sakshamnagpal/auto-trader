"""Trial registry, holdout and research statistics (issue #20; FR-EVAL-8, 9, 12)."""

from __future__ import annotations

import json
import math
import random
from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb
import pytest

from config.settings import Settings
from trader.data.migrations import MIGRATIONS
from trader.data.store import connect, migrate
from trader.research.data import ResearchData
from trader.research.registry import (
    HoldoutError,
    canonical_json,
    config_hash,
    current_commit,
    family_deflated_sharpe,
    holdout_openings,
    holdout_window,
    record_trial,
    store_deflated_sharpe,
    trials,
)
from trader.research.stats import (
    UniformSource,
    bootstrap_ci,
    deflated_sharpe,
    deflated_sharpe_from_returns,
    expected_max_sharpe,
    minimum_detectable_sharpe,
    percentile_interval,
    sample_variance,
    sharpe,
    sharpe_standard_error,
    skew_kurtosis,
    stationary_bootstrap_indices,
)

SYDNEY = ZoneInfo("Australia/Sydney")
NOW = datetime(2026, 12, 13, 9, tzinfo=UTC)
CONFIG = {"strategy": "baseline", "params": {"top_n": 12, "vol_target": 0.15}}
SETTINGS = Settings(research_holdout_start=date(2025, 12, 1))


@pytest.fixture
def conn() -> Iterator[duckdb.DuckDBPyConnection]:
    c = connect(Path(":memory:"))
    migrate(c)
    yield c
    c.close()


# ---------------------------------------------------------------- moments


def test_sharpe_and_moments_hand_computed() -> None:
    # [1, 2, 3, 4]: mean 2.5, sample variance 5/3, Sharpe 2.5 / 1.290994449 = 1.936491673
    assert sharpe([1, 2, 3, 4]) == pytest.approx(1.936491673)
    # Population moments: m2 = 1.25, m3 = 0, m4 = 2.5625 -> g3 = 0, g4 = 1.64
    g3, g4 = skew_kurtosis([1, 2, 3, 4])
    assert g3 == pytest.approx(0.0) and g4 == pytest.approx(1.64)
    # [0, 0, 0, 4]: mean 1, m2 = 3, m3 = 6, m4 = 21 -> g3 = 6 / 3^1.5, g4 = 21 / 9
    g3, g4 = skew_kurtosis([0, 0, 0, 4])
    assert g3 == pytest.approx(1.154700538) and g4 == pytest.approx(2.333333333)


def test_moment_edge_cases() -> None:
    with pytest.raises(ValueError):
        sharpe([1.0])
    with pytest.raises(ValueError):
        sharpe([2.0, 2.0])
    assert sample_variance([1.0]) == 0.0


# ---------------------------------------------------------------- deflated Sharpe


def test_expected_max_sharpe_hand_computed() -> None:
    # N = 10, V = 0.0025: Phi_inv(0.9) = 1.281551566, Phi_inv(1 - 1/(10e)) =
    # Phi_inv(0.963212056) = 1.789241765. SR0 = 0.05 * (0.422784335 * 1.281551566
    # + 0.577215665 * 1.789241765) = 0.078729915
    assert expected_max_sharpe(0.0025, 10) == pytest.approx(0.078729915, rel=1e-7)
    # N = 100, V = 0.0004: Phi_inv(0.99) = 2.326347874, Phi_inv(1 - 1/(100e)) = 2.680210445
    assert expected_max_sharpe(0.0004, 100) == pytest.approx(0.050612058, rel=1e-7)
    assert expected_max_sharpe(0.0025, 1) == 0.0  # one trial: nothing to deflate
    assert expected_max_sharpe(0.0, 50) == 0.0


def test_deflated_sharpe_hand_computed() -> None:
    # SR 0.1 over T = 253, normal returns (g3 = 0, g4 = 3), 10 trials with V = 0.0025.
    # Denominator sqrt(1 - 0 + (3 - 1) / 4 * 0.01) = sqrt(1.005).
    # z = (0.1 - 0.078729915) * sqrt(252) / sqrt(1.005) = 0.336811153; Phi(z) = 0.631870
    assert deflated_sharpe(0.1, 253, 0.0, 3.0, 0.0025, 10) == pytest.approx(0.6318704, rel=1e-6)


def test_deflated_sharpe_single_trial_with_fat_left_tail() -> None:
    # N = 1 so SR0 = 0. g3 = -1, g4 = 6: denominator 1 + 0.1 + 5/4 * 0.01 = 1.1125.
    # z = 0.1 * sqrt(252) / sqrt(1.1125) = 1.505047687; Phi(z) = 0.933844
    assert deflated_sharpe(0.1, 253, -1.0, 6.0, 0.0, 1) == pytest.approx(0.9338441, rel=1e-6)


def test_more_trials_deflate_more() -> None:
    few = deflated_sharpe(0.1, 253, 0.0, 3.0, 0.0025, 5)
    many = deflated_sharpe(0.1, 253, 0.0, 3.0, 0.0025, 500)
    assert many < few


def test_deflated_sharpe_validation() -> None:
    with pytest.raises(ValueError):
        deflated_sharpe(0.1, 1, 0.0, 3.0, 0.0, 1)
    with pytest.raises(ValueError):
        expected_max_sharpe(0.1, 0)


def test_deflated_sharpe_from_returns_matches_components() -> None:
    rng = random.Random(3)
    returns = [rng.gauss(0.0005, 0.01) for _ in range(500)]
    trial_sharpes = [0.01, 0.03, 0.05, sharpe(returns)]
    g3, g4 = skew_kurtosis(returns)
    expected = deflated_sharpe(
        sharpe(returns), 500, g3, g4, sample_variance(trial_sharpes), len(trial_sharpes)
    )
    assert deflated_sharpe_from_returns(returns, trial_sharpes) == pytest.approx(expected)


# ---------------------------------------------------------------- Lo (2002)


@pytest.mark.parametrize(
    ("years", "expected"),
    [(0.25, 3.9), (1, 2.0), (3, 1.1), (10, 0.62), (15, 0.51)],
)
def test_minimum_detectable_sharpe_matches_design_table(years: float, expected: float) -> None:
    # 1.959964 / sqrt(T), rounded as in design 12.3
    got = minimum_detectable_sharpe(years)
    assert round(got, 2 if expected < 1 else 1) == expected


def test_sharpe_standard_error_hand_computed() -> None:
    # SR 1 over 4 years: sqrt((1 + 0.5) / 4) = 0.612372436
    assert sharpe_standard_error(1.0, 4) == pytest.approx(0.612372436)


# ---------------------------------------------------------------- bootstrap


class Scripted(UniformSource):
    def __init__(self, indices: list[int], uniforms: list[float]) -> None:
        self._i, self._u = list(indices), list(uniforms)

    def index(self, n: int) -> int:
        return self._i.pop(0)

    def uniform(self) -> float:
        return self._u.pop(0)


def test_stationary_bootstrap_indices_hand_computed() -> None:
    # n = 5, mean block 2 (p = 0.5). Start 3; u = 0.9 -> continue to 4; u = 0.1 -> new
    # block at 0; u = 0.7 -> continue to 1; u = 0.2 -> new block at 2.
    src = Scripted([3, 0, 2], [0.9, 0.1, 0.7, 0.2])
    assert stationary_bootstrap_indices(5, 2, src) == [3, 4, 0, 1, 2]


def test_stationary_bootstrap_wraps_around() -> None:
    src = Scripted([4], [0.9, 0.9, 0.9, 0.9])
    assert stationary_bootstrap_indices(5, 2, src) == [4, 0, 1, 2, 3]


def test_percentile_interval_hand_computed() -> None:
    # 1..10 at 80%: positions 0.9 and 8.1 -> 1.9 and 9.1 (linear interpolation)
    assert percentile_interval([float(v) for v in range(10, 0, -1)], 0.8) == pytest.approx(
        (1.9, 9.1)
    )


def test_bootstrap_ci_scripted_end_to_end() -> None:
    # Two resamples of [10, 20, 30] with mean block 1 (every step a new block):
    # indices [0, 0, 0] -> mean 10; [2, 2, 1] -> mean 26.667. 50% interval of
    # [10, 26.667]: positions 0.25 and 0.75 -> 14.1667 and 22.5.
    src = Scripted([0, 0, 0, 2, 2, 1], [0.0] * 4)
    lo, hi = bootstrap_ci(
        [10.0, 20.0, 30.0],
        lambda xs: sum(xs) / len(xs),
        mean_block=1,
        n_samples=2,
        confidence=0.5,
        source=src,
    )
    assert (lo, hi) == pytest.approx((14.1666667, 22.5))


def test_bootstrap_mean_interval_is_about_right_for_iid_data() -> None:
    rng = random.Random(11)
    xs = [rng.gauss(0.0, 1.0) for _ in range(1000)]
    lo, hi = bootstrap_ci(xs, lambda s: sum(s) / len(s), mean_block=1, n_samples=1000, seed=1)
    # Theory: half-width 1.96 / sqrt(1000) = 0.062
    assert lo < sum(xs) / len(xs) < hi
    assert (hi - lo) / 2 == pytest.approx(0.062, abs=0.008)


def test_block_bootstrap_is_wider_for_autocorrelated_data() -> None:
    rng = random.Random(5)
    xs, prev = [], 0.0
    for _ in range(1000):
        prev = 0.8 * prev + rng.gauss(0.0, 1.0)
        xs.append(prev)

    def mean(s: list[float]) -> float:
        return sum(s) / len(s)

    iid = bootstrap_ci(xs, mean, mean_block=1, n_samples=500, seed=2)
    block = bootstrap_ci(xs, mean, mean_block=25, n_samples=500, seed=2)
    assert block[1] - block[0] > 1.8 * (iid[1] - iid[0])


def test_bootstrap_is_reproducible_by_seed() -> None:
    xs = [0.01, -0.02, 0.015, 0.0, 0.03, -0.01] * 20
    a = bootstrap_ci(xs, sharpe, mean_block=5, n_samples=200, seed=7)
    assert a == bootstrap_ci(xs, sharpe, mean_block=5, n_samples=200, seed=7)
    assert a != bootstrap_ci(xs, sharpe, mean_block=5, n_samples=200, seed=8)


# ---------------------------------------------------------------- registry


def test_config_hash_is_canonical() -> None:
    a = {"b": 1, "a": {"y": 2, "x": 1}}
    b = {"a": {"x": 1, "y": 2}, "b": 1}
    assert config_hash(a) == config_hash(b)
    assert canonical_json(a) == '{"a":{"x":1,"y":2},"b":1}'
    with pytest.raises(TypeError):
        config_hash({"when": date(2024, 1, 1)})
    with pytest.raises(ValueError):
        config_hash({"x": math.nan})


def test_record_trial_writes_row(conn: duckdb.DuckDBPyConnection) -> None:
    metrics = {"cagr": 0.08, "sharpe_annual": 0.7, "max_drawdown": -0.21}
    trial = record_trial(
        conn,
        CONFIG,
        metrics,
        date(2011, 1, 1),
        date(2025, 11, 30),
        family="baseline",
        sharpe=0.044,
        n_obs=3700,
        code_commit="abc123",
        now=NOW,
        settings=SETTINGS,
    )
    row = conn.execute(
        "SELECT family, config_hash, config, code_commit, data_start, data_end, sharpe, "
        "n_obs, metrics, created_at FROM research_trials"
    ).fetchone()
    assert row == (
        "baseline",
        config_hash(CONFIG),
        canonical_json(CONFIG),
        "abc123",
        date(2011, 1, 1),
        date(2025, 11, 30),
        0.044,
        3700,
        canonical_json(metrics),
        NOW,
    )
    assert trials(conn, "baseline") == [trial]
    assert trials(conn, "other") == []
    assert json.loads(str(row[2])) == CONFIG


def test_trial_inside_holdout_is_refused(conn: duckdb.DuckDBPyConnection) -> None:
    with pytest.raises(HoldoutError, match="inside the holdout"):
        record_trial(
            conn, CONFIG, {}, date(2011, 1, 1), date(2025, 12, 1), settings=SETTINGS, now=NOW
        )
    with pytest.raises(HoldoutError, match="unknown"):
        record_trial(
            conn,
            CONFIG,
            {},
            date(2011, 1, 1),
            date(2026, 6, 30),
            holdout_log_id="nope",
            settings=SETTINGS,
            now=NOW,
        )
    assert conn.execute("SELECT count(*) FROM research_trials").fetchone() == (0,)


def test_trial_inside_holdout_with_logged_opening(conn: duckdb.DuckDBPyConnection) -> None:
    data = ResearchData.open_holdout(
        conn, CONFIG, "final evaluation", code_commit="abc", now=NOW, settings=SETTINGS
    )
    trial = record_trial(
        conn,
        CONFIG,
        {"sharpe_annual": 0.4},
        date(2011, 1, 1),
        date(2026, 11, 30),
        holdout_log_id=data.holdout_log_id,
        code_commit="abc",
        settings=SETTINGS,
        now=NOW,
    )
    assert trial.holdout_log_id == data.holdout_log_id


def test_family_deflated_sharpe_counts_logged_trials(conn: duckdb.DuckDBPyConnection) -> None:
    rng = random.Random(9)
    returns = [rng.gauss(0.0006, 0.01) for _ in range(600)]
    for sr in (0.01, 0.02, 0.04):
        record_trial(
            conn,
            {"sr": sr},
            {},
            date(2011, 1, 1),
            date(2020, 1, 1),
            family="f",
            sharpe=sr,
            n_obs=600,
            code_commit="x",
            settings=SETTINGS,
            now=NOW,
        )
    record_trial(
        conn,
        {"other": 1},
        {},
        date(2011, 1, 1),
        date(2020, 1, 1),
        family="g",
        sharpe=0.5,
        n_obs=600,
        code_commit="x",
        settings=SETTINGS,
        now=NOW,
    )
    dsr, n = family_deflated_sharpe(conn, "f", returns)
    assert n == 3
    assert dsr == pytest.approx(deflated_sharpe_from_returns(returns, [0.01, 0.02, 0.04]))


def test_current_commit_format(tmp_path: Path) -> None:
    sha = current_commit()
    assert sha == "unknown" or len(sha.removesuffix("-dirty")) == 40
    assert current_commit(tmp_path) == "unknown"  # not a git checkout


# ---------------------------------------------------------------- holdout


def test_holdout_window_from_settings() -> None:
    assert holdout_window(SETTINGS) == (date(2025, 12, 1), date(2026, 11, 30))
    with pytest.raises(ValueError):
        holdout_window(Settings(research_holdout_start=date(2025, 1, 31)))
    with pytest.raises(ValueError):
        Settings(research_holdout_months=6)


INGESTED = datetime(2030, 1, 1, tzinfo=UTC)


def add_bar(conn: duckdb.DuckDBPyConnection, ticker: str, d: date) -> None:
    px = Decimal("10")
    conn.execute(
        "INSERT INTO prices_raw VALUES (?, ?, ?, ?, ?, ?, 1000, 'test', ?, ?)",
        [ticker, d, px, px, px, px, datetime.combine(d, time(17), tzinfo=SYDNEY), INGESTED],
    )


def test_research_data_excludes_holdout_by_default(conn: duckdb.DuckDBPyConnection) -> None:
    for d in (date(2025, 11, 28), date(2025, 12, 1), date(2025, 12, 2)):
        add_bar(conn, "BHP", d)
    data = ResearchData(conn, settings=SETTINGS)
    before = datetime(2025, 11, 30, 23, 59, tzinfo=SYDNEY)
    bars = data.prices(["BHP"], date(2025, 11, 1), date(2025, 11, 30), before)
    assert [b.date for b in bars] == [date(2025, 11, 28)]
    inside = datetime(2025, 12, 1, 0, 0, tzinfo=SYDNEY)
    for call in (
        lambda: data.prices(["BHP"], date(2025, 11, 1), date(2025, 11, 30), inside),
        lambda: data.prices(["BHP"], date(2025, 11, 1), date(2025, 12, 1), before),
        lambda: data.announcements(["BHP"], before - timedelta(days=5), inside),
        lambda: data.news(["BHP"], before - timedelta(days=5), inside),
        lambda: data.universe(inside),
        lambda: data.sectors(["BHP"], inside),
        lambda: data.dividends(["BHP"], date(2025, 1, 1), date(2025, 12, 31), before),
        lambda: data.delistings(inside),
    ):
        with pytest.raises(HoldoutError):
            call()
    assert conn.execute("SELECT count(*) FROM holdout_log").fetchone() == (0,)


def test_opening_the_holdout_is_explicit_and_logged(conn: duckdb.DuckDBPyConnection) -> None:
    add_bar(conn, "BHP", date(2025, 12, 2))
    data = ResearchData.open_holdout(
        conn, CONFIG, "pre-registered final test", code_commit="abc", now=NOW, settings=SETTINGS
    )
    assert data.holdout_open
    bars = data.prices(["BHP"], date(2025, 12, 1), date(2025, 12, 31), NOW)
    assert [b.date for b in bars] == [date(2025, 12, 2)]
    [entry] = holdout_openings(conn, CONFIG)
    assert entry.log_id == data.holdout_log_id
    assert (entry.opened_at, entry.code_commit, entry.reason) == (
        NOW,
        "abc",
        "pre-registered final test",
    )
    assert (entry.holdout_start, entry.holdout_end) == (date(2025, 12, 1), date(2026, 11, 30))
    assert entry.config == CONFIG and entry.config_hash == config_hash(CONFIG)
    assert holdout_openings(conn, {"other": True}) == []


def test_every_opening_is_logged(conn: duckdb.DuckDBPyConnection) -> None:
    for _ in range(2):
        ResearchData.open_holdout(conn, CONFIG, "again", code_commit="x", settings=SETTINGS)
    assert len(holdout_openings(conn, CONFIG)) == 2


def _trial(
    conn: duckdb.DuckDBPyConnection, config: dict[str, object], sr: float, at: datetime = NOW
) -> str:
    return record_trial(
        conn,
        config,
        {},
        date(2011, 1, 1),
        date(2020, 1, 1),
        family="f",
        sharpe=sr,
        n_obs=600,
        code_commit="x",
        settings=SETTINGS,
        now=at,
    ).trial_id


def test_a_repeated_config_is_one_trial_with_its_latest_sharpe(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    rng = random.Random(9)
    returns = [rng.gauss(0.0006, 0.01) for _ in range(600)]
    _trial(conn, {"a": 1}, 0.30)
    _trial(conn, {"a": 2}, 0.02)
    _trial(conn, {"a": 1}, 0.04, NOW + timedelta(days=1))
    assert len(trials(conn, "f")) == 3  # every run stays in the registry
    dsr, n = family_deflated_sharpe(conn, "f", returns)
    assert n == 2
    assert dsr == pytest.approx(deflated_sharpe_from_returns(returns, [0.02, 0.04]))


def test_deflated_sharpe_does_not_depend_on_the_order_of_trials() -> None:
    rng = random.Random(9)
    returns = [rng.gauss(0.0006, 0.01) for _ in range(600)]
    sharpes = [0.1, 0.034, 0.0388, 0.0454, 0.0178]
    results = set()
    for order in (sharpes, sharpes[::-1], [*sharpes[2:], *sharpes[:2]]):
        c = connect(Path(":memory:"))
        migrate(c)
        for sr in order:
            _trial(c, {"sr": sr}, sr)
        results.add(family_deflated_sharpe(c, "f", returns))
        c.close()
    assert len(results) == 1


def test_deflated_sharpe_is_stored_with_its_trial(conn: duckdb.DuckDBPyConnection) -> None:
    trial_id = _trial(conn, {"a": 1}, 0.04)
    before = trials(conn, "f")[0]
    assert before.deflated_sharpe is None and before.n_trials is None
    store_deflated_sharpe(conn, trial_id, 0.91, 4)
    after = trials(conn, "f")[0]
    assert (after.deflated_sharpe, after.n_trials) == (0.91, 4)
    assert after.model_copy(update={"deflated_sharpe": None, "n_trials": None}) == before
    with pytest.raises(ValueError, match="unknown trial"):
        store_deflated_sharpe(conn, "nope", 0.5, 1)


def test_old_gate_trials_move_to_the_shared_family() -> None:
    c = connect(Path(":memory:"))
    migrate(c, MIGRATIONS[:8])
    for i, family in enumerate(("gate:low_vol", "gate:rev_5d", "signal_ic", "naive")):
        c.execute(
            "INSERT INTO research_trials VALUES (?, ?, 'h', '{}', 'x', '2015-01-01', "
            "'2020-01-01', 0.01, 10, '{}', NULL, ?)",
            [str(i), family, NOW],
        )
    migrate(c)
    assert {t.trial_id: t.family for t in trials(c)} == {
        "0": "signal_gate",
        "1": "signal_gate",
        "2": "signal_ic",
        "3": "naive",
    }
    c.close()
