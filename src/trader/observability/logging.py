"""Structured JSON logging with a bound run_id and secret redaction.

Usage:

    from trader.observability.logging import configure_logging, get_logger, run_context

    configure_logging()                 # once, at process start
    log = get_logger(__name__)

    with run_context(run_id):
        log.info("ingest.done", rows=1234)   # every line carries run_id

Every line is one JSON object with `timestamp` (ISO 8601, UTC), `level`, `event`,
`logger` (when named), `run_id` (inside a run) and the call's key-value pairs.

Redaction (NFR-5): values are replaced with REDACTED when their key ends in
`_key`, `_token` or `_secret`, or contains `password` (all case-insensitive), at any
depth of nested dicts and lists. Pydantic SecretStr and SecretBytes values are
redacted under any key.
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Iterator, Mapping, MutableMapping
from contextlib import contextmanager
from typing import Any, TextIO, cast

import structlog
from pydantic import SecretBytes, SecretStr
from structlog.contextvars import bound_contextvars, merge_contextvars
from structlog.typing import FilteringBoundLogger

REDACTED = "[REDACTED]"
_SECRET_SUFFIXES = ("_key", "_token", "_secret")


def is_secret_key(key: str) -> bool:
    """True if a log key names a secret: *_KEY, *_TOKEN, *_SECRET or *password*."""
    lowered = key.lower()
    return lowered.endswith(_SECRET_SUFFIXES) or "password" in lowered


def redact(value: Any) -> Any:
    """Return a copy of value with secret-like keys and Secret* values redacted."""
    if isinstance(value, SecretStr | SecretBytes):
        return REDACTED
    if isinstance(value, Mapping):
        return {
            k: REDACTED if isinstance(k, str) and is_secret_key(k) else redact(v)
            for k, v in value.items()
        }
    if isinstance(value, list | tuple):
        return type(value)(redact(item) for item in value)
    return value


def _redact_processor(
    _logger: Any, _method: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    return cast(MutableMapping[str, Any], redact(event_dict))


def _parse_level(level: str | int) -> int:
    if isinstance(level, int):
        return level
    mapping = logging.getLevelNamesMapping()
    try:
        return mapping[level.upper()]
    except KeyError:
        raise ValueError(f"Unknown log level {level!r}; use one of {sorted(mapping)}") from None


def configure_logging(level: str | int = "INFO", stream: TextIO | None = None) -> None:
    """Configure structlog for JSON output. Safe to call more than once."""
    structlog.configure(
        processors=[
            merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.format_exc_info,
            _redact_processor,
            structlog.processors.JSONRenderer(sort_keys=True),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(_parse_level(level)),
        logger_factory=structlog.PrintLoggerFactory(file=stream or sys.stdout),
        cache_logger_on_first_use=False,
    )


def get_logger(name: str | None = None) -> FilteringBoundLogger:
    """Return a structured logger, optionally tagged with a `logger` name.

    The logger is a lazy proxy: it reads the current configuration on every call,
    so module-level loggers created before configure_logging() still emit JSON with
    secrets redacted. Calling .bind() here would freeze the configuration in force
    at import time.
    """
    initial: dict[str, Any] = {"logger": name} if name else {}
    return cast(FilteringBoundLogger, _LazyLogger(initial))


class _LazyLogger:
    """Resolves the configured structlog logger on every call, then binds context.

    structlog's own lazy proxy is private, and passing `logger=` to
    structlog.get_logger() clashes with a parameter name, so this does the same job
    with the public API.
    """

    __slots__ = ("_context",)

    def __init__(self, context: dict[str, Any]) -> None:
        self._context = context

    def _resolve(self) -> Any:
        return structlog.get_logger().bind(**self._context)

    def bind(self, **new_values: Any) -> _LazyLogger:
        return _LazyLogger({**self._context, **new_values})

    def new(self, **new_values: Any) -> _LazyLogger:
        return _LazyLogger(dict(new_values))

    def unbind(self, *keys: str) -> _LazyLogger:
        missing = [k for k in keys if k not in self._context]
        if missing:
            raise KeyError(missing[0])
        return self.try_unbind(*keys)

    def try_unbind(self, *keys: str) -> _LazyLogger:
        return _LazyLogger({k: v for k, v in self._context.items() if k not in keys})

    def __getattr__(self, name: str) -> Any:
        return getattr(self._resolve(), name)


@contextmanager
def run_context(run_id: str) -> Iterator[None]:
    """Bind run_id to every log line emitted inside the block.

    Uses context variables, so concurrent asyncio tasks keep separate run ids and
    nested contexts restore the outer run_id on exit.
    """
    if not run_id.strip():
        raise ValueError("run_id must be a non-empty string")
    with bound_contextvars(run_id=run_id):
        yield
