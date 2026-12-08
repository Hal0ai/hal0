"""One small HTTP seam to hal0-api, shared by every piece of the bundle.

Standard library only: the bundle runs inside Hermes's own environment. The
profile's key is read from a 0600 file (or the environment) at call time, sent
as a bearer token and never logged or returned.
"""

from __future__ import annotations

import json
import os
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


def base_url() -> str:
    return os.environ.get("HAL0_API_BASE", DEFAULT_BASE).rstrip("/")


def agent_name() -> str:
    return os.environ.get("HAL0_AGENT_NAME", "")


def agent_key() -> str | None:
    path = os.environ.get("HAL0_AGENT_KEY_FILE")
    if path:
        try:
            with open(path, encoding="utf-8") as fh:
                return fh.read().strip() or None
        except OSError:
            return None
    return os.environ.get("HAL0_AGENT_KEY") or None


def run_id() -> str | None:
    return os.environ.get("HAL0_RUN_ID") or None


def project() -> str | None:
    return os.environ.get("HAL0_PROJECT") or None


def _reason(raw: bytes, status: int) -> str:
    try:
        data = json.loads(raw)
    except ValueError:
        return raw.decode("utf-8", "replace")[:500] or f"HTTP {status}"
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict) and isinstance(err.get("message"), str):
            return str(err["message"])
        if isinstance(data.get("detail"), str):
            return str(data["detail"])
    return json.dumps(data)[:500]


def call(
    method: str, path: str, body: dict[str, Any] | None = None, *, timeout: float = 5.0
) -> Any:
    """Send one request. Raises :class:`Hal0Error` for an HTTP error and
    ``OSError`` when hal0 cannot be reached."""
    headers = {"Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    key = agent_key()
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(base_url() + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(MAX_BODY)
    except urllib.error.HTTPError as exc:
        raise Hal0Error(exc.code, _reason(exc.read(MAX_BODY), exc.code)) from None
    return json.loads(raw) if raw else None
