"""One owner for how a hal0 process configures structlog's console output.

structlog's default ``ConsoleRenderer`` formats tracebacks with Rich when
Rich is installed, and Rich's traceback renderer prints every frame's local
variables (``show_locals=True``). hal0 processes hold credentials in locals
all the time: a request header dict with ``Authorization: Bearer …``, a
provider API key, a bridge key. Any caught exception that reaches
``log.exception(...)`` / ``log.error(..., exc_info=True)`` therefore printed
them to the journal, where ``systemd-journal`` members and doctor bundles
could read them (#3137).

Every ``structlog.configure`` in hal0 goes through here so the renderer is
built once, with locals off. The exception text itself still goes through
:mod:`hal0.redaction` wherever hal0 re-emits it; this module closes the
traceback-locals hole, which line-based redaction cannot see because Rich
wraps a long value onto its own line.

The standard-library half lives here too (#4087). Most of hal0's modules log
with :mod:`logging` and pass their fields as ``extra=``; in hal0-api the only
handler was the one the MCP library's ``configure_logging`` puts on the root
logger (Rich, format ``%(message)s``), which drops ``extra``, so the journal
got a bare event name. :func:`install_hal0_log_handler` gives the ``hal0``
logger tree its own handler that renders those fields.
"""

from __future__ import annotations

import json
import logging
import sys
from typing import Any, TextIO

import structlog

__all__ = [
    "ExtraFieldsFormatter",
    "configure_stderr_logging",
    "console_renderer",
    "install_hal0_log_handler",
    "stderr_processors",
]


def console_renderer() -> structlog.dev.ConsoleRenderer:
    """structlog's console renderer with traceback locals switched off.

    Rich stays in use for the frame listing when it is installed, so a CLI
    user keeps the readable traceback; only the per-frame locals table goes.
    """
    return structlog.dev.ConsoleRenderer(
        exception_formatter=structlog.dev.RichTracebackFormatter(show_locals=False),
    )


def stderr_processors() -> list[Any]:
    """structlog's default processor chain with :func:`console_renderer` last.

    Mirrors ``structlog.get_config()["processors"]`` as shipped (context vars,
    level, stack info, exc_info, timestamp), swapping only the renderer, so
    the log lines look exactly as they did before #3137.
    """
    return [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.StackInfoRenderer(),
        structlog.dev.set_exc_info,
        structlog.processors.TimeStamper(fmt="%Y-%m-%d %H:%M:%S", utc=False),
        console_renderer(),
    ]


def configure_stderr_logging(*, level: int | None = None, file: TextIO | None = None) -> None:
    """Send structured logs to *file* (stderr by default) with locals off.

    *level* adds a filtering bound logger (``hal0 serve`` and the one-shot
    CLI use it so debug telemetry stays quiet for humans); ``None`` keeps
    structlog's unfiltered default, which the root updater helpers rely on.
    """
    kwargs: dict[str, Any] = {
        "processors": stderr_processors(),
        "logger_factory": structlog.PrintLoggerFactory(file=file or sys.stderr),
    }
    if level is not None:
        kwargs["wrapper_class"] = structlog.make_filtering_bound_logger(level)
    structlog.configure(**kwargs)


# ── standard-library logging (#4087) ────────────────────────────────────────

#: Every attribute a plain ``LogRecord`` carries, plus the two ``Formatter``
#: adds. Anything else on a record came in through ``extra=``.
_RECORD_ATTRS: frozenset[str] = frozenset(
    vars(logging.LogRecord("x", logging.INFO, "x", 0, "", None, None))
) | {"message", "asctime"}


def _field_value(value: Any) -> str:
    """One field value as it is printed: bare when it is one plain word."""
    if isinstance(value, str):
        if value and not any(c.isspace() or c in '="' for c in value):
            return value
        return json.dumps(value, ensure_ascii=False)
    if value is None or isinstance(value, bool | int | float):
        return json.dumps(value)
    try:
        return json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))
    except (TypeError, ValueError):
        return json.dumps(str(value), ensure_ascii=False)


class ExtraFieldsFormatter(logging.Formatter):
    """``LEVEL    message key=value ... (file.py:line)`` on one line.

    The fields are the record's ``extra=`` keys, in the order they were
    given, after the message so the event name stays the first word after the
    level (journal greps match on it). A key the message already spells as
    ``key=`` is not repeated. A value under a secret-looking key
    (:func:`hal0.redaction.is_sensitive_key`) is masked by its name, except a
    number under a token-count name such as ``max_tokens``, and the whole line
    then goes through
    :func:`hal0.redaction.redact_log_line`, because a field can carry a header
    or a URL that the old handler never printed. A traceback follows on its
    own lines, as plain text with no frame locals.
    """

    def format(self, record: logging.LogRecord) -> str:
        from hal0.redaction import MASK, is_sensitive_key, is_token_count_key, redact_log_line

        message = record.getMessage()
        fields: list[str] = []
        for key, value in vars(record).items():
            if key in _RECORD_ATTRS or key.startswith("_") or f"{key}=" in message:
                continue
            # A token COUNT (``max_tokens=512``) is a number under a name that
            # reads as secret; it stays readable, as in hal0.redaction (#3805).
            count = (
                is_token_count_key(key)
                and isinstance(value, int | float)
                and not isinstance(value, bool)
            )
            shown = MASK if is_sensitive_key(key) and not count else _field_value(value)
            fields.append(f"{key}={shown}")
        head = f"{record.levelname:<8} {message}"
        if fields:
            head += " " + " ".join(fields)
        head += f" ({record.filename}:{record.lineno})"
        parts = [redact_log_line(head)]
        if record.exc_info:
            parts.append(redact_log_line(self.formatException(record.exc_info)))
        elif record.exc_text:
            parts.append(redact_log_line(record.exc_text))
        if record.stack_info:
            parts.append(redact_log_line(self.formatStack(record.stack_info)))
        return "\n".join(parts)


class _Hal0Handler(logging.StreamHandler):  # type: ignore[type-arg]
    """The handler :func:`install_hal0_log_handler` owns, so a second call
    replaces it instead of adding another."""


def install_hal0_log_handler(stream: TextIO | None = None) -> logging.Handler:
    """Give the ``hal0`` logger tree its own stderr handler (#4087).

    It renders ``extra=`` fields (:class:`ExtraFieldsFormatter`) and stops the
    tree propagating to the root logger, so hal0's lines are printed once, by
    hal0, whatever a dependency installed on the root. Levels are untouched:
    a ``hal0.*`` logger still takes its effective level from its parents, the
    root included. Loggers outside ``hal0`` (uvicorn, httpx, the MCP library)
    keep their own handlers. Idempotent. ``hal0 serve`` calls it; tests and
    other processes are not affected unless they call it.
    """
    logger = logging.getLogger("hal0")
    for old in [h for h in logger.handlers if isinstance(h, _Hal0Handler)]:
        logger.removeHandler(old)
    handler = _Hal0Handler(stream or sys.stderr)
    handler.setFormatter(ExtraFieldsFormatter())
    logger.addHandler(handler)
    logger.propagate = False
    return handler
