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
