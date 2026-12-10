"""One small HTTP seam to hal0-api, shared by every piece of the bundle.

Standard library only. The key is read from the file named by
``HAL0_AGENT_KEY_FILE``, after checks on the opened file: a regular file,
owned by the calling account, with no group or other permission bits. It is
sent only to the configured hal0 address, only in the ``Authorization``
header. A request path starts with ``/`` and the built address has the base's
scheme, host and port. Redirects are errors.
"""

from __future__ import annotations

import json
import os
import stat
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

DEFAULT_BASE = "http://127.0.0.1:8080"
MAX_BODY = 1_000_000
MAX_KEY = 512


class Hal0Error(Exception):
    """hal0 answered with an error. ``message`` is hal0's own reason, verbatim."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class KeyFileError(Exception):
    """The key file failed a check; the message names the check and the path."""


def _scope_reader() -> Any:
    """The pin's scope-aware secret reader, or ``None`` outside Hermes.

    Inside the gateway a profile's ``.env`` reaches a turn only through the
    profile's secret scope (``agent/secret_scope.py`` ``get_secret``); the
    process environment belongs to whichever home started the gateway and
    may carry another identity. So when Hermes is importable every ``HAL0_*``
    name is read from the scope alone. Outside Hermes (tests, CLI) the
    process environment is the source.
    """
    try:
        from agent.secret_scope import get_secret  # type: ignore[import-not-found]
    except ImportError:
        return None
    return get_secret


def _env(name: str) -> str | None:
    reader = _scope_reader()
    if reader is None:
        return os.environ.get(name)
    try:
        return reader(name) or None
    except Exception as exc:  # UnscopedSecretError: a read with no profile bound
        raise Hal0Error(
            401,
            f"no profile secret scope is bound, so {name} cannot be read ({type(exc).__name__})",
        ) from None


def base_url() -> str:
    return (_env("HAL0_API_BASE") or DEFAULT_BASE).rstrip("/")


def agent_name() -> str:
    return _env("HAL0_AGENT_NAME") or ""


def run_id() -> str | None:
    return _env("HAL0_RUN_ID") or None


def project() -> str | None:
    return _env("HAL0_PROJECT") or None


@dataclass(frozen=True)
class Pinned:
    """What a background thread needs from the profile, read once in a thread that has the scope.

    Inside the gateway the profile's ``HAL0_*`` names resolve only where Hermes
    has bound the profile's secret scope (a turn, plugin load); a thread started
    later has none, and on a multiplexed gateway a read there raises. The key
    itself is not held: it is read from ``key_path`` on every request, so a key
    rotated at the same path works.
    """

    base: str
    key_path: str | None
    agent: str


def pin() -> Pinned:
    """Read the base address, key file path and agent name now, through the scope."""
    return Pinned(base_url(), _env("HAL0_AGENT_KEY_FILE"), agent_name())


def agent_key() -> str | None:
    """The key from the key file, or ``None`` when no key file is configured."""
    return _read_key(_env("HAL0_AGENT_KEY_FILE"))


def _read_key(path: str | None) -> str | None:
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
        raw = os.read(fd, MAX_KEY + 1)
    finally:
        os.close(fd)
    if len(raw) > MAX_KEY:
        raise KeyFileError(f"key file check failed (longer than {MAX_KEY} bytes): {path}")
    key = raw.strip(b" \t\r\n")
    if not key:
        return None
    if any(b < 0x21 or b > 0x7E for b in key):
        raise KeyFileError(
            f"key file check failed (not one line of printable ASCII without spaces): {path}"
        )
    return key.decode("ascii")


def quote(segment: str) -> str:
    """One path segment, percent-encoded with no character left as is."""
    return urllib.parse.quote(str(segment), safe="")


def _address(path: str, base_address: str | None = None) -> str:
    """The request address for ``path``; refuses one that is not on the base."""
    base_address = base_url() if base_address is None else base_address
    if not path.startswith("/") or path.startswith("//"):
        raise ValueError("request path must start with one '/'")
    base = urllib.parse.urlsplit(base_address)
    url = urllib.parse.urlsplit(base_address + path)
    if base.scheme not in ("http", "https") or not base.hostname:
        raise ValueError("hal0 address must be http or https with a host")
    if (url.scheme, url.hostname, url.port, url.username) != (
        base.scheme,
        base.hostname,
        base.port,
        None,
    ):
        raise ValueError("request address is not on the hal0 address")
    return url.geturl()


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
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    *,
    timeout: float = 5.0,
    accept: str = "application/json",
    headers: dict[str, str] | None = None,
    pinned: Pinned | None = None,
) -> Any:
    """Send one request. With ``pinned`` the address and key path come from it and
    the profile scope is not read (for a thread that has none). Raises :class:`Hal0Error` for an HTTP error (a redirect
    included), :class:`KeyFileError` for a failed key check, ``OSError`` when
    hal0 cannot be reached, ``ValueError`` for a path or address that is refused
    (checked before the key is read)."""
    url = _address(path, pinned.base if pinned is not None else None)
    key = _read_key(pinned.key_path) if pinned is not None else agent_key()
    if key is None and (pinned is not None or _scope_reader() is not None):
        raise Hal0Error(401, "the profile's secret scope has no HAL0_AGENT_KEY_FILE")
    headers = {"Accept": accept, **(headers or {})}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with _opener.open(req, timeout=timeout) as resp:
            raw = resp.read(MAX_BODY + 1)
    except urllib.error.HTTPError as exc:
        raise Hal0Error(exc.code, _reason(exc.read(MAX_BODY), exc.code, key)) from None
    except OSError as exc:
        raise OSError(f"hal0 unreachable ({type(exc).__name__})") from None
    if not raw:
        return None
    if len(raw) > MAX_BODY:
        raise Hal0Error(502, "hal0 answer was too large")
    try:
        return json.loads(raw)
    except ValueError:
        raise Hal0Error(502, "hal0 answer was not JSON") from None
