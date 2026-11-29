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
import re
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


#: Longest a rendered field value may be; the rest is cut with a marker, so one
#: large error string cannot flood the journal.
_MAX_VALUE = 2000
#: What a value that cannot be turned into text prints, so the line still lands.
_UNRENDERABLE = "<unrenderable>"
#: How deep a nested value is walked for secret-named keys before it stops.
_MAX_DEPTH = 8


def _printable(text: str) -> str:
    """``text`` with every non-printable character escaped as ``\\uXXXX``.

    JSON already escapes C0 controls; this also catches DEL, C1 controls and
    the rest ``str.isprintable`` refuses, so an ESC sequence can never reach a
    terminal reading the journal. A space is kept as it is.
    """
    if text.isprintable():
        return text
    return "".join(c if c.isprintable() or c == " " else f"\\u{ord(c):04x}" for c in text)


def _safe_str(value: Any) -> str:
    try:
        return str(value)
    except Exception:
        return _UNRENDERABLE


def _is_count(key: str, value: Any) -> bool:
    """A token COUNT (``max_tokens=512``): a number under a name that reads as
    secret, which stays readable, as in :mod:`hal0.redaction` (#3805)."""
    from hal0.redaction import is_token_count_key

    return (
        is_token_count_key(key) and isinstance(value, int | float) and not isinstance(value, bool)
    )


#: Header names that carry a credential but match no secret word of
#: :func:`hal0.redaction.is_sensitive_key` (compared case-insensitively).
_SECRET_HEADERS: frozenset[str] = frozenset(
    {"authorization", "proxy-authorization", "cookie", "set-cookie"}
)


def _secret_name(key: Any, value: Any) -> bool:
    """Is ``key`` a name whose value is masked whole? (:func:`is_sensitive_key`,
    plus the credential headers it misses; a token count is not.)"""
    from hal0.redaction import is_sensitive_key

    name = _safe_str(key)
    if name.lower() in _SECRET_HEADERS:
        return True
    return is_sensitive_key(name) and not _is_count(name, value)


def _masked(value: Any, depth: int = 0) -> Any:
    """``value`` with every secret-named key masked, however deep (defence in depth).

    A dict's value under a secret-looking key becomes the mask, and so does the
    item after a ``--flag`` whose name is secret-looking in a list (or the part
    after ``=`` in ``--flag=value``). Anything else is kept for rendering.
    """
    from hal0.redaction import MASK

    if depth > _MAX_DEPTH:
        return "<nested too deep>"
    if isinstance(value, dict):
        return {
            _safe_str(k): MASK if _secret_name(k, v) else _masked(v, depth + 1)
            for k, v in value.items()
        }
    if isinstance(value, list | tuple):
        out: list[Any] = []
        hide_next = False
        for item in value:
            if hide_next:
                out.append(MASK)
                hide_next = False
                continue
            if isinstance(item, str) and item.startswith("-"):
                name, sep, _rest = item.lstrip("-").partition("=")
                if name and _secret_name(name, None):
                    if sep:
                        out.append(item[: len(item) - len(_rest)] + MASK)
                    else:
                        out.append(item)
                        hide_next = True
                    continue
            out.append(_masked(item, depth + 1))
        return out
    return value


def _field_value(value: Any) -> str:
    """One field value as it is printed: bare when it is one plain word.

    Never raises: a value whose ``str`` or ``repr`` raises prints as
    ``<unrenderable>``. Control characters are escaped, the value is redacted
    by shape and then cut at :data:`_MAX_VALUE` characters with a marker (in
    that order, so the cut cannot split a secret out of the redactor's view).
    """
    from hal0.redaction import redact_log_line

    try:
        if isinstance(value, str):
            plain = (
                value and value.isprintable() and not any(c.isspace() or c in '="' for c in value)
            )
            text = value if plain else json.dumps(value, ensure_ascii=False)
        elif value is None or isinstance(value, bool | int | float):
            text = json.dumps(value)
        else:
            text = json.dumps(
                _masked(value), ensure_ascii=False, default=_safe_str, separators=(",", ":")
            )
    except Exception:
        text = json.dumps(_safe_str(value), ensure_ascii=False)
    text = redact_log_line(_printable(text))
    if len(text) > _MAX_VALUE:
        text = f"{text[:_MAX_VALUE]}…(+{len(text) - _MAX_VALUE} chars)"
    return text


class ExtraFieldsFormatter(logging.Formatter):
    """``LEVEL    message key=value ... (file.py:line)`` on one line.

    The fields are the record's ``extra=`` keys, in the order they were
    given, after the message so the event name stays the first word after the
    level (journal greps match on it). A key the message already spells as
    ``key=`` is not repeated. A value under a secret-looking key
    (:func:`hal0.redaction.is_sensitive_key`) is masked by its name, except a
    number under a token-count name such as ``max_tokens``; inside a nested
    dict or list the same rule masks by key name and the item after a
    secret-named ``--flag`` (:func:`_masked`). Each value has its control
    characters escaped, is redacted by shape and is cut at :data:`_MAX_VALUE`
    characters; one that cannot be rendered prints ``<unrenderable>``, so the
    line is never lost. The whole line then goes through
    :func:`hal0.redaction.redact_log_line`, because a field can carry a header
    or a URL that the old handler never printed. A traceback follows on its
    own lines, as plain text with no frame locals.
    """

    def format(self, record: logging.LogRecord) -> str:
        from hal0.redaction import MASK, redact_log_line

        try:
            message = _printable(record.getMessage())
        except Exception:
            message = f"{_safe_str(record.msg)} {_UNRENDERABLE}"
        fields: list[str] = []
        for key, value in vars(record).items():
            if key in _RECORD_ATTRS or key.startswith("_"):
                continue
            # The message already shows this field (the whole ``name=`` token,
            # so ``slot_id=3`` does not hide a field ``id``).
            if re.search(rf"(?<![A-Za-z0-9_]){re.escape(key)}=", message):
                continue
            shown = MASK if _secret_name(key, value) else _field_value(value)
            fields.append(f"{_printable(key)}={shown}")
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
