from __future__ import annotations

import asyncio
import io
import json
from collections.abc import Iterator
from datetime import datetime
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import SecretStr

from trader.observability.logging import (
    REDACTED,
    configure_logging,
    get_logger,
    is_secret_key,
    redact,
    run_context,
)


@pytest.fixture
def stream() -> Iterator[io.StringIO]:
    buffer = io.StringIO()
    configure_logging(stream=buffer)
    yield buffer
    configure_logging()


def _lines(stream: io.StringIO) -> list[dict[str, Any]]:
    return [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]


# ---------------------------------------------------------------- output format


def test_output_is_one_json_object_per_line(stream: io.StringIO) -> None:
    log = get_logger("test")
    log.info("first", ticker="BHP")
    log.warning("second")
    lines = _lines(stream)
    assert [line["event"] for line in lines] == ["first", "second"]
    assert lines[0]["level"] == "info"
    assert lines[1]["level"] == "warning"
    assert lines[0]["ticker"] == "BHP"
    assert lines[0]["logger"] == "test"


def test_timestamps_are_utc_iso(stream: io.StringIO) -> None:
    get_logger().info("tick")
    stamp = datetime.fromisoformat(_lines(stream)[0]["timestamp"])
    assert stamp.utcoffset() is not None
    assert stamp.utcoffset().total_seconds() == 0  # type: ignore[union-attr]


def test_level_filtering() -> None:
    buffer = io.StringIO()
    configure_logging(level="WARNING", stream=buffer)
    try:
        log = get_logger()
        log.info("hidden")
        log.warning("shown")
    finally:
        configure_logging()
    assert [line["event"] for line in _lines(buffer)] == ["shown"]


def test_invalid_level_rejected() -> None:
    with pytest.raises(ValueError, match="level"):
        configure_logging(level="LOUD")


# ---------------------------------------------------------------- run context


def test_run_context_binds_run_id(stream: io.StringIO) -> None:
    log = get_logger()
    with run_context("run-2026-12-13"):
        log.info("inside")
        get_logger("other.module").info("another logger")
    lines = _lines(stream)
    assert all(line["run_id"] == "run-2026-12-13" for line in lines)
    assert len(lines) == 2


def test_run_id_absent_outside_context(stream: io.StringIO) -> None:
    log = get_logger()
    log.info("before")
    with run_context("r-1"):
        log.info("during")
    log.info("after")
    lines = _lines(stream)
    assert "run_id" not in lines[0]
    assert lines[1]["run_id"] == "r-1"
    assert "run_id" not in lines[2]


def test_nested_run_context_restores_outer(stream: io.StringIO) -> None:
    log = get_logger()
    with run_context("outer"):
        with run_context("inner"):
            log.info("a")
        log.info("b")
    assert [line["run_id"] for line in _lines(stream)] == ["inner", "outer"]


def test_run_context_unbinds_on_exception(stream: io.StringIO) -> None:
    log = get_logger()
    with pytest.raises(RuntimeError), run_context("r-err"):
        raise RuntimeError("boom")
    log.info("after")
    assert "run_id" not in _lines(stream)[0]


def test_run_context_isolated_between_async_tasks(stream: io.StringIO) -> None:
    log = get_logger()

    async def node(run_id: str) -> None:
        with run_context(run_id):
            await asyncio.sleep(0)
            log.info("node", node=run_id)
            await asyncio.sleep(0)

    async def main() -> None:
        await asyncio.gather(node("r-a"), node("r-b"), node("r-c"))

    asyncio.run(main())
    lines = _lines(stream)
    assert len(lines) == 3
    assert all(line["run_id"] == line["node"] for line in lines)


@pytest.mark.parametrize("bad", ["", "   "])
def test_run_context_rejects_empty_run_id(bad: str) -> None:
    with pytest.raises(ValueError, match="run_id"), run_context(bad):
        pass


# ---------------------------------------------------------------- redaction


@pytest.mark.parametrize(
    "key",
    [
        "ANTHROPIC_API_KEY",
        "api_key",
        "Price_Source_Api_Key",
        "GITHUB_TOKEN",
        "access_token",
        "client_secret",
        "AWS_SECRET",
        "password",
        "PASSWORD",
        "db_password",
    ],
)
def test_secret_keys_detected(key: str) -> None:
    assert is_secret_key(key)


@pytest.mark.parametrize(
    "key",
    ["ticker", "monkey", "keyboard", "input_tokens", "token_count", "key", "secretary"],
)
def test_ordinary_keys_not_detected(key: str) -> None:
    assert not is_secret_key(key)


def test_secret_keys_redacted_in_output(stream: io.StringIO) -> None:
    secret = "sk-ant-never-log-me"
    get_logger().info(
        "calling api",
        anthropic_api_key=secret,
        github_token=secret,
        client_secret=secret,
        password=secret,
        ticker="BHP",
        input_tokens=1200,
    )
    raw = stream.getvalue()
    assert secret not in raw
    line = _lines(stream)[0]
    for key in ("anthropic_api_key", "github_token", "client_secret", "password"):
        assert line[key] == REDACTED
    assert line["ticker"] == "BHP"
    assert line["input_tokens"] == 1200


def test_nested_values_redacted(stream: io.StringIO) -> None:
    secret = "hunter2"
    get_logger().info(
        "config",
        settings={"ibkr_host": "127.0.0.1", "auth": {"PASSWORD": secret}},
        headers=[{"api_key": secret}, {"accept": "json"}],
    )
    assert secret not in stream.getvalue()
    line = _lines(stream)[0]
    assert line["settings"]["ibkr_host"] == "127.0.0.1"
    assert line["settings"]["auth"]["PASSWORD"] == REDACTED
    assert line["headers"][0]["api_key"] == REDACTED
    assert line["headers"][1]["accept"] == "json"


def test_secretstr_values_redacted_under_any_key(stream: io.StringIO) -> None:
    secret = "plain-text-secret"
    get_logger().info("loaded", credential=SecretStr(secret))
    assert secret not in stream.getvalue()
    assert _lines(stream)[0]["credential"] == REDACTED


def test_context_bound_secrets_redacted(stream: io.StringIO) -> None:
    secret = "bound-secret"
    get_logger().bind(api_key=secret).info("bound")
    assert secret not in stream.getvalue()


def test_redact_does_not_mutate_input() -> None:
    original = {"api_key": "x", "nested": {"token_secret": "y"}}
    redacted = redact(original)
    assert original == {"api_key": "x", "nested": {"token_secret": "y"}}
    assert redacted == {"api_key": REDACTED, "nested": {"token_secret": REDACTED}}


suffix = st.sampled_from(["_key", "_token", "_secret", "_KEY", "_Token", "_SECRET"])
prefix = st.text(alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_", min_size=1)


@given(prefix=prefix, suffix=suffix, value=st.text(min_size=1))
def test_property_any_secret_suffix_is_redacted(prefix: str, suffix: str, value: str) -> None:
    assert redact({prefix + suffix: value}) == {prefix + suffix: REDACTED}


def test_logger_created_before_configure_uses_configuration() -> None:
    """Modules create loggers at import time, before configure_logging() runs. Those
    loggers must still emit JSON with secrets redacted."""
    early = get_logger("early.module")
    early_unnamed = get_logger()
    buf = io.StringIO()
    configure_logging(stream=buf)
    early.info("hello", api_key="s3cret")
    early_unnamed.info("bye", github_token="t0ken")
    lines = _lines(buf)
    assert [line["event"] for line in lines] == ["hello", "bye"]
    assert lines[0]["logger"] == "early.module"
    assert lines[0]["api_key"] == REDACTED
    assert lines[1]["github_token"] == REDACTED
    assert "s3cret" not in buf.getvalue() and "t0ken" not in buf.getvalue()


def test_logger_follows_reconfiguration() -> None:
    log = get_logger("x")
    first, second = io.StringIO(), io.StringIO()
    configure_logging(stream=first)
    log.info("one")
    configure_logging(stream=second)
    log.info("two")
    assert [line["event"] for line in _lines(first)] == ["one"]
    assert [line["event"] for line in _lines(second)] == ["two"]


def test_early_logger_bind_unbind_and_new() -> None:
    log = get_logger("m").bind(a=1, b=2)
    buf = io.StringIO()
    configure_logging(stream=buf)
    log.info("both")
    log.unbind("a").info("b_only")
    log.try_unbind("zzz").info("unchanged")
    log.new(c=3).info("fresh")
    with pytest.raises(KeyError):
        log.unbind("zzz")
    lines = _lines(buf)
    assert (lines[0]["a"], lines[0]["b"], lines[0]["logger"]) == (1, 2, "m")
    assert "a" not in lines[1] and lines[1]["b"] == 2
    assert lines[2]["a"] == 1
    assert lines[3]["c"] == 3 and "logger" not in lines[3]
