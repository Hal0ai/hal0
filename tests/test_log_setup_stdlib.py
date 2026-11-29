"""hal0's own handler for its standard-library loggers (#4087).

In hal0-api the only handler on the root logger was the MCP library's Rich
handler, format ``%(message)s``, which drops a record's ``extra=`` fields, so
the journal got a bare event name. ``install_hal0_log_handler`` gives the
``hal0`` logger tree a handler that renders them.
"""

from __future__ import annotations

import io
import logging
from collections.abc import Iterator

import pytest

from hal0.log_setup import ExtraFieldsFormatter, install_hal0_log_handler


@pytest.fixture
def hal0_stream() -> Iterator[io.StringIO]:
    """Install the handler on a buffer; restore the ``hal0`` logger after."""
    logger = logging.getLogger("hal0")
    handlers, propagate, level = list(logger.handlers), logger.propagate, logger.level
    stream = io.StringIO()
    install_hal0_log_handler(stream)
    logger.setLevel(logging.DEBUG)
    try:
        yield stream
    finally:
        logger.handlers[:] = handlers
        logger.propagate = propagate
        logger.setLevel(level)


def _lines(stream: io.StringIO) -> list[str]:
    return stream.getvalue().splitlines()


def test_extra_fields_are_rendered_after_the_event_name(hal0_stream: io.StringIO) -> None:
    logging.getLogger("hal0.slots.manager").info(
        "slot.transition", extra={"slot": "chat", "from": "ready", "to": "offline"}
    )
    (line,) = _lines(hal0_stream)
    assert line.startswith("INFO     slot.transition slot=chat from=ready to=offline (")
    assert line.endswith(".py:" + line.rsplit(":", 1)[1])


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        ("two words", '"two words"'),
        ("", '""'),
        ("a=b", '"a=b"'),
        (3, "3"),
        (None, "null"),
        (True, "true"),
        (["a", 1], '["a",1]'),
        ({"k": "v"}, '{"k":"v"}'),
    ],
)
def test_values_are_quoted_when_they_are_not_one_plain_word(
    hal0_stream: io.StringIO, value: object, shown: str
) -> None:
    logging.getLogger("hal0.x").info("evt", extra={"f": value})
    assert f" f={shown} (" in _lines(hal0_stream)[0]


def test_a_field_the_message_already_carries_is_not_repeated(hal0_stream: io.StringIO) -> None:
    """#4082's lifecycle lines put their fields in the message and in extra."""
    logging.getLogger("hal0.slots.watchdog").warning(
        "slot.unit_exited slot=chat state=ready stopped_by=not_hal0",
        extra={"slot": "chat", "state": "ready", "result": "signal"},
    )
    (line,) = _lines(hal0_stream)
    assert line.count("slot=chat") == 1 and line.count("state=ready") == 1
    assert "result=signal" in line


def test_secrets_in_fields_are_masked(hal0_stream: io.StringIO) -> None:
    """The old handler never printed fields, so printing them must not leak."""
    logging.getLogger("hal0.upstreams").info(
        "upstream.call",
        extra={
            "api_key": "sk-abc123456789abcdef",
            "url": "https://user:hunter2@up.example/v1",
            "headers": {"Authorization": "Bearer abcdefghijklmnopqrstuv"},
        },
    )
    line = _lines(hal0_stream)[0]
    for secret in ("sk-abc123456789abcdef", "hunter2", "abcdefghijklmnopqrstuv"):
        assert secret not in line
    assert "api_key=***REDACTED***" in line


@pytest.mark.parametrize(
    ("key", "value", "shown"),
    [
        ("max_tokens", 512, "512"),  # a count, not a credential (#3805)
        ("max_tokens", "sk-x", "***REDACTED***"),  # not a number: masked
        ("HF_TOKEN", 5, "***REDACTED***"),  # a token, not a count
        ("password", 0, "***REDACTED***"),
        ("client_key", "k", "***REDACTED***"),
        ("keyboard", "us", "us"),
        ("slot", "chat", "chat"),
    ],
)
def test_which_keys_are_masked(
    hal0_stream: io.StringIO, key: str, value: object, shown: str
) -> None:
    logging.getLogger("hal0.x").info("evt", extra={key: value})
    assert f" {key}={shown} (" in _lines(hal0_stream)[0]


def test_a_secret_under_an_unlisted_name_is_masked_only_by_its_shape(
    hal0_stream: io.StringIO,
) -> None:
    """The key list is by name; anything else relies on the line pass, which
    sees shapes (Bearer tokens, URL userinfo, NAME=secret), not meaning."""
    logging.getLogger("hal0.x").info(
        "evt", extra={"note": "Bearer abcdefghijklmnopqrstuv", "plain": "hunter2hunter2"}
    )
    line = _lines(hal0_stream)[0]
    assert "abcdefghijklmnopqrstuv" not in line
    assert "plain=hunter2hunter2" in line  # no name or shape says secret: printed


def test_a_traceback_follows_on_its_own_lines_without_locals(hal0_stream: io.StringIO) -> None:
    secret = "Bearer zyxwvutsrqponmlkjihg"
    try:
        headers = {"Authorization": secret}  # a local the old Rich traceback could show
        raise RuntimeError("boom")
    except RuntimeError:
        logging.getLogger("hal0.x").exception("evt.failed", extra={"slot": "chat"})
    del headers
    lines = _lines(hal0_stream)
    assert lines[0].startswith("ERROR    evt.failed slot=chat (")
    assert lines[1] == "Traceback (most recent call last):"
    assert lines[-1] == "RuntimeError: boom"
    assert "zyxwvutsrqponmlkjihg" not in hal0_stream.getvalue()


def test_the_tree_stops_propagating_and_other_loggers_are_left_alone(
    hal0_stream: io.StringIO,
) -> None:
    root = logging.getLogger()
    seen: list[str] = []

    class Catch(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            seen.append(record.name)

    catch = Catch()
    root.addHandler(catch)
    try:
        logging.getLogger("hal0.slots").warning("hal0.line")
        logging.getLogger("httpx").warning("other.line")
    finally:
        root.removeHandler(catch)
    assert seen == ["httpx"]  # hal0's line is printed once, by hal0
    assert len(_lines(hal0_stream)) == 1
    assert "other.line" not in hal0_stream.getvalue()


def test_installing_twice_keeps_one_handler(hal0_stream: io.StringIO) -> None:
    install_hal0_log_handler(hal0_stream)
    install_hal0_log_handler(hal0_stream)
    logging.getLogger("hal0.x").info("once")
    assert len(_lines(hal0_stream)) == 1


def test_levels_are_still_the_parents(hal0_stream: io.StringIO) -> None:
    logger = logging.getLogger("hal0")
    logger.setLevel(logging.NOTSET)
    root = logging.getLogger()
    old = root.level
    root.setLevel(logging.WARNING)
    try:
        logging.getLogger("hal0.x").info("quiet")
        logging.getLogger("hal0.x").warning("loud")
    finally:
        root.setLevel(old)
    assert [line.split()[1] for line in _lines(hal0_stream)] == ["loud"]


def test_the_formatter_alone_on_a_plain_record() -> None:
    record = logging.LogRecord("hal0.x", logging.INFO, "/a/b/mod.py", 12, "evt %s", ("x",), None)
    assert ExtraFieldsFormatter().format(record) == "INFO     evt x (mod.py:12)"


def test_hal0_serve_installs_it_before_the_api_is_imported(monkeypatch: pytest.MonkeyPatch) -> None:
    from hal0.cli import main as cli_main

    order: list[str] = []
    monkeypatch.setattr(cli_main, "install_hal0_log_handler", lambda: order.append("handler"))
    monkeypatch.setattr(
        cli_main, "_convert_runner_system_before_boot", lambda: order.append("convert")
    )
    monkeypatch.setattr(cli_main.uvicorn, "run", lambda *a, **k: order.append("uvicorn"))
    cli_main.serve(host="127.0.0.1", port=8080, reload=False)
    assert order == ["handler", "convert", "uvicorn"]
