from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
import yaml
from pydantic import SecretStr, ValidationError

from config.settings import (
    CONFIG_DIR,
    RiskLimits,
    RiskLimitsError,
    Settings,
    get_settings,
    load_risk_limits,
)

REPO_ROOT = CONFIG_DIR.parent
ENV_EXAMPLE = REPO_ROOT / ".env.example"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate every test from the developer's shell and from get_settings' cache."""
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    get_settings.cache_clear()


def _settings() -> Settings:
    return Settings(_env_file=None)


# ---------------------------------------------------------------- Settings: coverage


def _env_example_keys() -> list[str]:
    keys = []
    for line in ENV_EXAMPLE.read_text().splitlines():
        match = re.match(r"^([A-Z][A-Z0-9_]*)=", line.strip())
        if match:
            keys.append(match.group(1))
    return keys


def test_every_env_example_variable_has_a_setting() -> None:
    keys = _env_example_keys()
    assert keys, ".env.example has no variables"
    missing = [k for k in keys if k.lower() not in Settings.model_fields]
    assert missing == []


def test_env_example_values_are_valid_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    for line in ENV_EXAMPLE.read_text().splitlines():
        match = re.match(r"^([A-Z][A-Z0-9_]*)=(.*)$", line.strip())
        if match:
            monkeypatch.setenv(match.group(1), match.group(2))
    settings = _settings()
    assert settings.trading_mode == "paper"


# ---------------------------------------------------------------- Settings: defaults


def test_defaults() -> None:
    s = _settings()
    assert s.trading_mode == "paper"
    assert s.live_trading_confirmed is False
    assert s.kill_switch is False
    assert s.anthropic_api_key is None
    assert s.llm_daily_budget_aud == Decimal("3.0")
    assert s.model_analyst is None
    assert s.model_portfolio_manager is None
    assert s.model_risk_reviewer is None
    assert s.model_knowledge_cutoff is None
    assert s.ibkr_host == "127.0.0.1"
    assert s.ibkr_port == 4002
    assert s.ibkr_client_id == 1
    assert s.price_source_api_key is None
    assert s.announcements_source_api_key is None
    assert s.duckdb_path == Path("data/trader.duckdb")
    assert s.github_token is None


def test_empty_env_values_fall_back_to_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MODEL_ANALYST", "")
    monkeypatch.setenv("MODEL_KNOWLEDGE_CUTOFF", "")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    monkeypatch.setenv("IBKR_PORT", "")
    s = _settings()
    assert s.model_analyst is None
    assert s.model_knowledge_cutoff is None
    assert s.anthropic_api_key is None
    assert s.ibkr_port == 4002


# ---------------------------------------------------------------- Settings: overrides


def test_environment_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KILL_SWITCH", "true")
    monkeypatch.setenv("LLM_DAILY_BUDGET_AUD", "2.50")
    monkeypatch.setenv("MODEL_ANALYST", "claude-haiku-5-5")
    monkeypatch.setenv("MODEL_PORTFOLIO_MANAGER", "claude-opus-5-5")
    monkeypatch.setenv("MODEL_RISK_REVIEWER", "claude-sonnet-5-5")
    monkeypatch.setenv("MODEL_KNOWLEDGE_CUTOFF", "2026-06-30")
    monkeypatch.setenv("IBKR_HOST", "ib-gateway")
    monkeypatch.setenv("IBKR_PORT", "4001")
    monkeypatch.setenv("IBKR_CLIENT_ID", "7")
    monkeypatch.setenv("DUCKDB_PATH", "/tmp/x.duckdb")
    s = _settings()
    assert s.kill_switch is True
    assert s.llm_daily_budget_aud == Decimal("2.50")
    assert s.model_analyst == "claude-haiku-5-5"
    assert s.model_portfolio_manager == "claude-opus-5-5"
    assert s.model_risk_reviewer == "claude-sonnet-5-5"
    assert s.model_knowledge_cutoff == date(2026, 6, 30)
    assert s.ibkr_host == "ib-gateway"
    assert s.ibkr_port == 4001
    assert s.ibkr_client_id == 7
    assert s.duckdb_path == Path("/tmp/x.duckdb")


def test_env_file_is_read(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("KILL_SWITCH=true\nIBKR_PORT=4001\n")
    s = Settings(_env_file=env_file)
    assert s.kill_switch is True
    assert s.ibkr_port == 4001


def test_secrets_are_masked(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "sk-ant-should-never-appear"
    for name in (
        "ANTHROPIC_API_KEY",
        "PRICE_SOURCE_API_KEY",
        "ANNOUNCEMENTS_SOURCE_API_KEY",
        "GITHUB_TOKEN",
    ):
        monkeypatch.setenv(name, secret)
    s = _settings()
    assert isinstance(s.anthropic_api_key, SecretStr)
    assert s.anthropic_api_key.get_secret_value() == secret
    assert secret not in repr(s)
    assert secret not in str(s)
    assert secret not in s.model_dump_json()


# ---------------------------------------------------------------- Settings: invalid values


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("TRADING_MODE", "yolo"),
        ("KILL_SWITCH", "maybe"),
        ("LLM_DAILY_BUDGET_AUD", "0"),
        ("LLM_DAILY_BUDGET_AUD", "-1"),
        ("LLM_DAILY_BUDGET_AUD", "abc"),
        ("IBKR_PORT", "0"),
        ("IBKR_PORT", "70000"),
        ("IBKR_CLIENT_ID", "-1"),
        ("MODEL_KNOWLEDGE_CUTOFF", "not-a-date"),
    ],
)
def test_invalid_values_rejected(monkeypatch: pytest.MonkeyPatch, name: str, value: str) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError):
        _settings()


# ---------------------------------------------------------------- trading mode


def test_default_mode_is_paper() -> None:
    assert _settings().trading_mode == "paper"


def test_live_requires_confirmation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRADING_MODE", "live")
    with pytest.raises(ValidationError, match="LIVE_TRADING_CONFIRMED"):
        _settings()
    monkeypatch.setenv("LIVE_TRADING_CONFIRMED", "false")
    with pytest.raises(ValidationError, match="LIVE_TRADING_CONFIRMED"):
        _settings()


def test_live_with_confirmation_is_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRADING_MODE", "live")
    monkeypatch.setenv("LIVE_TRADING_CONFIRMED", "true")
    assert _settings().trading_mode == "live"


# ---------------------------------------------------------------- get_settings


def test_get_settings_is_cached_and_validated(monkeypatch: pytest.MonkeyPatch) -> None:
    first = get_settings()
    assert isinstance(first, Settings)
    assert get_settings() is first


def test_get_settings_fails_on_invalid_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRADING_MODE", "live")
    with pytest.raises(ValidationError):
        get_settings()


# ---------------------------------------------------------------- risk limits


def _write_limits(tmp_path: Path, data: object) -> Path:
    path = tmp_path / "limits.yaml"
    path.write_text(yaml.safe_dump(data))
    return path


def _valid_limits() -> dict[str, object]:
    raw = yaml.safe_load((CONFIG_DIR / "limits.yaml").read_text())
    assert isinstance(raw, dict)
    return raw


def test_limits_file_is_valid() -> None:
    limits = load_risk_limits()
    assert isinstance(limits, RiskLimits)
    assert limits.max_position_pct == Decimal("0.10")
    assert limits.max_open_positions == 15
    assert limits.long_only is True
    assert limits.restricted_tickers == ()


def test_limits_are_immutable() -> None:
    limits = load_risk_limits()
    with pytest.raises(ValidationError):
        limits.max_position_pct = Decimal("0.5")  # type: ignore[misc]


def test_limits_unknown_key_fails(tmp_path: Path) -> None:
    data = _valid_limits() | {"max_leverage": 2}
    with pytest.raises(RiskLimitsError, match="max_leverage"):
        load_risk_limits(_write_limits(tmp_path, data))


@pytest.mark.parametrize("key", sorted(RiskLimits.model_fields))
def test_limits_missing_key_fails(tmp_path: Path, key: str) -> None:
    data = _valid_limits()
    del data[key]
    with pytest.raises(RiskLimitsError, match=key):
        load_risk_limits(_write_limits(tmp_path, data))


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("max_position_pct", 0),
        ("max_position_pct", 1.5),
        ("max_position_pct", "ten percent"),
        ("max_open_positions", 0),
        ("max_open_positions", True),
        ("max_open_positions", 2.5),
        ("max_orders_per_day", -1),
        ("long_only", "yes please"),
        ("restricted_tickers", ["bhp"]),
        ("restricted_tickers", "BHP"),
    ],
)
def test_limits_invalid_value_fails(tmp_path: Path, key: str, value: object) -> None:
    data = _valid_limits() | {key: value}
    with pytest.raises(RiskLimitsError, match=key):
        load_risk_limits(_write_limits(tmp_path, data))


def test_limits_restricted_tickers_accepted(tmp_path: Path) -> None:
    data = _valid_limits() | {"restricted_tickers": ["BHP", "XRO"]}
    limits = load_risk_limits(_write_limits(tmp_path, data))
    assert limits.restricted_tickers == ("BHP", "XRO")


@pytest.mark.parametrize("content", ["", "- 1\n- 2\n", "just a string\n"])
def test_limits_not_a_mapping_fails(tmp_path: Path, content: str) -> None:
    path = tmp_path / "limits.yaml"
    path.write_text(content)
    with pytest.raises(RiskLimitsError, match="mapping"):
        load_risk_limits(path)


def test_limits_missing_file_fails(tmp_path: Path) -> None:
    with pytest.raises(RiskLimitsError, match="not found"):
        load_risk_limits(tmp_path / "nope.yaml")


def test_limits_malformed_yaml_fails(tmp_path: Path) -> None:
    path = tmp_path / "limits.yaml"
    path.write_text("max_position_pct: [unclosed\n")
    with pytest.raises(RiskLimitsError, match="YAML"):
        load_risk_limits(path)
