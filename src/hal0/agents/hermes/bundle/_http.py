"""One small HTTP seam to hal0-api, shared by every piece of the bundle.

Standard library only. The key is read from the file named by
``HAL0_AGENT_KEY_FILE``, after checks on the opened file: a regular file,
owned by the calling account, with no group or other permission bits. It is
sent only to the configured hal0 address, only in the ``Authorization``
header. Redirects are errors.
"""

from __future__ import annotations

import json
import os
import stat
import urllib.error
import urllib.request
from typing import Any

DEFAULT_BASE = "http://127.0.0.1:8080"
MAX_BODY = 1_000_000


class Hal0Error(Exception):
    """hal0 answered with an error. ``message`` is hal0's own reason, verbatim."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class KeyFileError(Exception):
    """The key file failed a check; the message names the check and the path."""


def base_url() -> str:
    return os.environ.get("HAL0_API_BASE", DEFAULT_BASE).rstrip("/")


def agent_name() -> str:
    return os.environ.get("HAL0_AGENT_NAME", "")


def run_id() -> str | None:
    return os.environ.get("HAL0_RUN_ID") or None


def project() -> str | None:
    return os.environ.get("HAL0_PROJECT") or None


def agent_key() -> str | None:
    """The key from the key file, or ``None`` when no key file is configured."""
    path = os.environ.get("HAL0_AGENT_KEY_FILE")
    if not path:
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        raise KeyFileError(
            f"key file check failed (cannot open without following links): {path}"
        ) from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise KeyFileError(f"key file check failed (not a regular file): {path}")
        if info.st_uid != os.geteuid():
            raise KeyFileError(f"key file check failed (not owned by the calling account): {path}")
        if info.st_mode & 0o077:
            raise KeyFileError(
                f"key file check failed (group or other permission bits set): {path}"
            )
        with os.fdopen(fd, encoding="utf-8", closefd=False) as fh:
            return fh.read().strip() or None
    finally:
        os.close(fd)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_: Any, **__: Any) -> None:
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _reason(raw: bytes, status: int, key: str | None) -> str:
    try:
        data = json.loads(raw)
    except ValueError:
        text = raw.decode("utf-8", "replace")[:500] or f"HTTP {status}"
    else:
        text = f"HTTP {status}"
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict) and isinstance(err.get("message"), str):
                text = err["message"]
            elif isinstance(data.get("detail"), str):
                text = data["detail"]
            else:
                text = json.dumps(data)[:500]
    return text.replace(key, "***") if key else text


def call(
    method: str, path: str, body: dict[str, Any] | None = None, *, timeout: float = 5.0
) -> Any:
    """Send one request. Raises :class:`Hal0Error` for an HTTP error (a redirect
    included), :class:`KeyFileError` for a failed key check, ``OSError`` when
    hal0 cannot be reached."""
    key = agent_key()
    headers = {"Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(base_url() + path, data=data, method=method, headers=headers)
    try:
        with _opener.open(req, timeout=timeout) as resp:
            raw = resp.read(MAX_BODY)
    except urllib.error.HTTPError as exc:
        raise Hal0Error(exc.code, _reason(exc.read(MAX_BODY), exc.code, key)) from None
    except OSError as exc:
        raise OSError(f"hal0 unreachable ({type(exc).__name__})") from None
    return json.loads(raw) if raw else None
