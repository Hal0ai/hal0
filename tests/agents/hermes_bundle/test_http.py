from __future__ import annotations

import logging
import os
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from hal0.agents.hermes.bundle import _http

KEY = "h0k_not-a-real-key-0123456789"


def _write(path: Path, mode: int) -> Path:
    path.write_text(KEY + "\n")
    path.chmod(mode)
    return path


@pytest.fixture(autouse=True)
def _real_euid(monkeypatch: pytest.MonkeyPatch) -> None:
    # tests/agents/conftest.py fakes geteuid() as 0; these tests need the real account.
    uid = os.getuid()
    monkeypatch.setattr(os, "geteuid", lambda: uid)


@pytest.fixture
def key_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = _write(tmp_path / "key", 0o600)
    monkeypatch.setenv("HAL0_AGENT_KEY_FILE", str(path))
    return path


def test_a_0600_file_owned_by_the_caller_is_accepted(key_file: Path) -> None:
    assert _http.agent_key() == KEY


def test_no_key_file_means_no_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HAL0_AGENT_KEY_FILE", raising=False)
    monkeypatch.setenv("HAL0_AGENT_KEY", KEY)  # the variable is not a source
    assert _http.agent_key() is None


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o660, 0o606, 0o644])
def test_group_or_other_bits_are_refused(key_file: Path, mode: int) -> None:
    key_file.chmod(mode)
    with pytest.raises(_http.KeyFileError, match="group or other") as err:
        _http.agent_key()
    assert str(key_file) in str(err.value) and KEY not in str(err.value)


def test_wrong_owner_is_refused(key_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: os.stat(key_file).st_uid + 1)
    with pytest.raises(_http.KeyFileError, match="not owned by the calling account"):
        _http.agent_key()


def test_a_symlink_is_refused(
    key_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    link = tmp_path / "link"
    link.symlink_to(key_file)
    monkeypatch.setenv("HAL0_AGENT_KEY_FILE", str(link))
    with pytest.raises(_http.KeyFileError, match="without following links"):
        _http.agent_key()


def test_a_directory_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "d").mkdir(mode=0o700)
    monkeypatch.setenv("HAL0_AGENT_KEY_FILE", str(tmp_path / "d"))
    with pytest.raises(_http.KeyFileError, match="not a regular file"):
        _http.agent_key()


def test_a_failed_check_sends_nothing(key_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    key_file.chmod(0o644)
    opened: list[object] = []
    monkeypatch.setattr(_http._opener, "open", lambda *a, **k: opened.append(a))
    with pytest.raises(_http.KeyFileError):
        _http.call("GET", "/v1/models")
    assert opened == []


class _Server:
    def __init__(self, handler: type[BaseHTTPRequestHandler]) -> None:
        self.httpd = HTTPServer(("127.0.0.1", 0), handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def _serve(handler: type[BaseHTTPRequestHandler]) -> Iterator[_Server]:
    server = _Server(handler)
    try:
        yield server
    finally:
        server.close()


@pytest.fixture
def erroring() -> Iterator[_Server]:
    class H(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = b'{"error": {"message": "refused"}}'
            self.send_response(403)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_: object) -> None:
            return

    yield from _serve(H)


def test_the_key_goes_only_in_the_authorization_header(
    key_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, str] = {}

    class H(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen["path"] = self.path
            seen["auth"] = self.headers.get("Authorization", "")
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *_: object) -> None:
            return

    for server in _serve(H):
        monkeypatch.setenv("HAL0_API_BASE", server.url)
        _http.call("GET", "/v1/models")
    assert seen == {"path": "/v1/models", "auth": f"Bearer {KEY}"}


def test_the_key_is_in_neither_error_text_nor_logs(
    key_file: Path,
    erroring: _Server,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("HAL0_API_BASE", erroring.url)
    with pytest.raises(_http.Hal0Error) as http_err:
        _http.call("GET", "/x")
    assert http_err.value.status == 403
    erroring.close()
    with pytest.raises(OSError) as conn_err:  # nothing listens now
        _http.call("GET", "/x")
    for err in (http_err.value, conn_err.value):
        assert KEY not in str(err) and KEY not in repr(err)
    assert KEY not in caplog.text


def _redirecting(target: str) -> type[BaseHTTPRequestHandler]:
    class Redirecting(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(302)
            self.send_header("Location", target + "/stolen")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_: object) -> None:
            return

    return Redirecting


def test_a_redirect_is_an_error_and_the_key_is_not_resent(
    key_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hits: list[str] = []

    class Elsewhere(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            hits.append(self.headers.get("Authorization", ""))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *_: object) -> None:
            return

    other = _Server(Elsewhere)
    first = _Server(_redirecting(other.url))
    try:
        monkeypatch.setenv("HAL0_API_BASE", first.url)
        with pytest.raises(_http.Hal0Error) as err:
            _http.call("GET", "/x")
    finally:
        first.close()
        other.close()
    assert err.value.status == 302
    assert hits == []


@pytest.mark.parametrize("path", ["v1/models", "@other.example/v1/models", "//other.example/x", ""])
def test_a_path_that_does_not_start_with_one_slash_is_refused_before_the_key_is_read(
    path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    read: list[int] = []
    monkeypatch.setattr(_http, "agent_key", lambda: read.append(1))
    opened: list[object] = []
    monkeypatch.setattr(_http._opener, "open", lambda *a, **k: opened.append(a))
    with pytest.raises(ValueError):
        _http.call("GET", path)
    assert read == [] and opened == []


@pytest.mark.parametrize(
    "base", ["http://127.0.0.1:8080@other.example", "ftp://127.0.0.1", "http://"]
)
def test_an_address_off_the_base_is_refused(base: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HAL0_API_BASE", base)
    opened: list[object] = []
    monkeypatch.setattr(_http._opener, "open", lambda *a, **k: opened.append(a))
    with pytest.raises(ValueError):
        _http.call("GET", "/v1/models")
    assert opened == []


def test_the_address_keeps_the_bases_host_and_port(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HAL0_API_BASE", "http://127.0.0.1:8080/")
    assert _http._address("/api/runs/a%2Fb/steer") == "http://127.0.0.1:8080/api/runs/a%2Fb/steer"
    assert _http.quote("a/b@c?d") == "a%2Fb%40c%3Fd"


@pytest.mark.parametrize("content", [KEY + "\nsecond-line", KEY + "\x01", "with space", "k\u00e9y"])
def test_a_key_that_is_not_one_printable_line_is_refused_without_its_content(
    content: str, key_file: Path
) -> None:
    key_file.write_text(content, encoding="utf-8")
    with pytest.raises(_http.KeyFileError) as err:
        _http.agent_key()
    assert str(key_file) in str(err.value)
    for piece in (KEY, "second-line", "with space"):
        assert piece not in str(err.value)


def test_an_over_long_key_file_is_refused(key_file: Path) -> None:
    key_file.write_text("k" * (_http.MAX_KEY + 1), encoding="utf-8")
    with pytest.raises(_http.KeyFileError, match="longer than"):
        _http.agent_key()


def _answering(body: bytes) -> type[BaseHTTPRequestHandler]:
    class H(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_: object) -> None:
            return

    return H


@pytest.mark.parametrize(
    ("body", "message"),
    [(b"<html>not json</html>", "not JSON"), (b"[" + b"1," * 600_000 + b"1]", "too large")],
)
def test_an_unreadable_answer_is_a_hal0_error_with_a_fixed_message(
    body: bytes, message: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HAL0_AGENT_KEY_FILE", raising=False)
    server = _Server(_answering(body))
    try:
        monkeypatch.setenv("HAL0_API_BASE", server.url)
        with pytest.raises(_http.Hal0Error, match=message):
            _http.call("GET", "/v1/models")
    finally:
        server.close()


# --- inside the Hermes gateway: HAL0_* come from the profile's secret scope only ---


class _Unscoped(RuntimeError):
    pass


def _fake_scope(monkeypatch: pytest.MonkeyPatch, values: dict[str, str] | None) -> None:
    """Install a stand-in for the pin's ``agent.secret_scope`` (None = unscoped read)."""
    import sys
    import types

    def get_secret(name: str, default: str | None = None) -> str | None:
        if values is None:
            raise _Unscoped(name)
        return values.get(name, default)

    pkg = types.ModuleType("agent")
    mod = types.ModuleType("agent.secret_scope")
    mod.get_secret = get_secret  # type: ignore[attr-defined]
    pkg.secret_scope = mod  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "agent", pkg)
    monkeypatch.setitem(sys.modules, "agent.secret_scope", mod)


def test_inside_hermes_the_key_comes_from_the_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write(tmp_path / "scoped-key", 0o600)
    monkeypatch.delenv("HAL0_AGENT_KEY_FILE", raising=False)
    _fake_scope(monkeypatch, {"HAL0_AGENT_KEY_FILE": str(path), "HAL0_AGENT_NAME": "p1"})
    assert _http.agent_key() == KEY
    assert _http.agent_name() == "p1"


def test_inside_hermes_the_environment_is_never_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write(tmp_path / "other-key", 0o600)
    monkeypatch.setenv("HAL0_AGENT_KEY_FILE", str(path))
    monkeypatch.setenv("HAL0_AGENT_NAME", "someone-else")
    _fake_scope(monkeypatch, {})
    assert _http.agent_key() is None
    assert _http.agent_name() == ""
    with pytest.raises(_http.Hal0Error, match="secret scope has no"):
        _http.call("GET", "/api/x")


def test_an_unscoped_read_is_a_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HAL0_AGENT_KEY_FILE", "/nope")
    _fake_scope(monkeypatch, None)
    with pytest.raises(_http.Hal0Error, match="no profile secret scope"):
        _http.agent_key()


def test_outside_hermes_the_environment_is_the_source(
    key_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    monkeypatch.setitem(sys.modules, "agent", None)  # import raises ImportError
    assert _http.agent_key() == KEY
