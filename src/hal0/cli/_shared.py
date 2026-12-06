"""Shared helpers for hal0 CLI modules."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import httpx
from rich.console import Console

_console = Console(stderr=True)

NOT_IMPLEMENTED = "not implemented yet — see PLAN.md §13"

#: TCP connect bound, kept short and independent of the per-call read budget.
#: A local hal0-api either accepts immediately or is not there.
_CONNECT_TIMEOUT_S = 5.0


def _client_timeout(timeout: float) -> httpx.Timeout:
    """Spend ``timeout`` on the read, not on connect/write/pool.

    ``httpx.Client(timeout=<float>)`` sets every phase to that value, so the
    multi-minute slot lifecycle budgets (#1832) would also let a half-open or
    wedged daemon hang the CLI for minutes before the first byte.
    """
    return httpx.Timeout(timeout, connect=min(_CONNECT_TIMEOUT_S, timeout))


def _api_base() -> str:
    """Return the hal0 API base URL, honouring HAL0_API_URL env override."""
    return os.environ.get("HAL0_API_URL", "http://127.0.0.1:8080").rstrip("/")


def _key_from_api_env() -> str | None:
    """Best-effort read of an API key from /etc/hal0/api.env (admin preferred).

    Thin back-compat wrapper over :func:`hal0.service_identity.keys_from_api_env`
    — the box-key discovery now lives in one place shared with the brain
    steward's internal self-calls so the two surfaces can't drift.
    """
    from hal0.service_identity import keys_from_api_env

    found = keys_from_api_env()
    return found.get("HAL0_ADMIN_KEY") or found.get("HAL0_CLIENT_KEY")


def _auth_headers(url: str | None = None) -> dict[str, str]:
    """Bearer header for a CLI→API call to ``url`` (halo150 O2, #2499).

    ``url`` is the request target; ``None`` means :func:`_api_base`.
    Precedence: HAL0_ADMIN_KEY env → HAL0_CLIENT_KEY env → api.env on disk.

    A key the operator exported is sent to any target — pointing
    ``HAL0_API_URL`` at another box with an explicit key is deliberate. A key
    *discovered* in api.env belongs to this box's own API, so it is attached
    only when ``url`` is loopback (:func:`hal0.service_identity.is_loopback_url`);
    otherwise ``HAL0_API_URL=http://<other-host>`` would hand that host this
    box's admin key. Empty when no key applies — loopback dev boxes stay
    keyless and the API's development-open posture handles them.
    """
    from hal0.service_identity import env_service_key, is_loopback_url, service_key

    target = _api_base() if url is None else url
    key = env_service_key(prefer="admin")
    if key is None and is_loopback_url(target):
        key = service_key(prefer="admin")
    return {"Authorization": f"Bearer {key}"} if key else {}


def _client_kwargs(url: str | None = None) -> dict[str, Any]:
    """httpx client kwargs for a CLI→API call to ``url`` (#2503).

    ``url`` is the request target; ``None`` means :func:`_api_base`. Thin
    wrapper over :func:`hal0.http_client.loopback_client_kwargs`, which holds
    the loopback no-proxy rules.
    """
    from hal0.http_client import loopback_client_kwargs

    return loopback_client_kwargs(_api_base() if url is None else url)


def _discovered_key_withheld(url: str | None = None) -> bool:
    """True when :func:`_auth_headers` left out a discovered key for ``url``
    because the target is not loopback — the case a 401 should explain."""
    from hal0.service_identity import env_service_key, is_loopback_url, keys_from_api_env

    target = _api_base() if url is None else url
    if env_service_key(prefer="admin") is not None or is_loopback_url(target):
        return False
    found = keys_from_api_env()
    return bool(found.get("HAL0_ADMIN_KEY") or found.get("HAL0_CLIENT_KEY"))


#: Appended to a 401 when :func:`_discovered_key_withheld` — never the key.
REMOTE_KEY_HINT = (
    "this box's discovered API key is only sent to a local hal0 API; "
    "set HAL0_ADMIN_KEY to authenticate to a remote one"
)


def auth_hint(status: int | None, url: str | None = None) -> str:
    """``" (<REMOTE_KEY_HINT>)"`` for a 401 caused by a withheld key, else ``""``."""
    if status == 401 and _discovered_key_withheld(url):
        return f" ({REMOTE_KEY_HINT})"
    return ""


def auth_client(*, target: str | None = None, **kwargs: Any) -> httpx.Client:
    """Build an ``httpx.Client`` with ``_auth_headers(target)`` baked into its
    default headers, so every request issued through it — one-shot or
    long-lived streaming — carries the CLI's bearer token on auth-enabled
    boxes. ``target`` is the URL the client will talk to (default
    :func:`_api_base`); a discovered key is only baked in for a loopback
    target (#2499), so use the client for that origin only. An explicit
    ``headers=`` kwarg is merged on top (a caller-set ``Authorization`` wins
    over the discovered one). Redirects are never followed, so the header
    cannot be carried to another origin, and a loopback target bypasses the
    proxy environment (:func:`_client_kwargs`, #2503).

    Use this directly (rather than :func:`api_stream`) when a call site
    needs a *persistent* client across several requests — e.g. ``hal0
    chat``'s REPL loop, which reuses one client for every turn.
    """
    headers = dict(kwargs.pop("headers", None) or {})
    if "Authorization" not in headers:
        headers.update(_auth_headers(target))
    kwargs.setdefault("follow_redirects", False)
    for key, value in _client_kwargs(target).items():
        kwargs.setdefault(key, value)
    return httpx.Client(headers=headers, **kwargs)


@contextmanager
def api_stream(
    method: str,
    path: str,
    *,
    base: str | None = None,
    timeout: float | None = None,
    params: dict[str, Any] | None = None,
) -> Iterator[httpx.Response]:
    """Open an authenticated streaming request and yield the response.

    Thin wrapper over :func:`auth_client` for the CLI's one-shot SSE tails
    (``slot logs --follow``, ``doctor logs --follow``): opens a client with
    ``_auth_headers()`` applied, issues a streaming request, and tears both
    down when the caller's ``with`` block exits. Mirrors ``httpx.stream()``'s
    call shape so existing call sites barely change — swap
    ``httpx.stream(method, url, ...)`` for ``api_stream(method, path, ...)``.

    Before this helper, these SSE tails called the module-level
    ``httpx.stream()`` directly, bypassing ``_auth_headers()`` entirely —
    they 401'd (or silently printed the JSON error envelope as if it were
    a log line) on auth-enabled boxes.
    """
    url = (base or _api_base()).rstrip("/") + (path if path.startswith("/") else "/" + path)
    with (
        auth_client(target=url, timeout=timeout) as client,
        client.stream(method, url, params=params) as resp,
    ):
        yield resp


def _iter_sse_payloads(resp: httpx.Response) -> Iterator[tuple[str | None, Any]]:
    """Parse an SSE response into ``(event_name, payload)`` pairs.

    ``event_name`` is the preceding ``event:`` field for named frames
    (e.g. ``degraded``), ``None`` for plain ``data:`` frames. Payloads are
    JSON-decoded when possible, raw text otherwise.
    """
    event: str | None = None
    for raw in resp.iter_lines():
        if not raw:
            event = None  # blank line terminates the frame
            continue
        if raw.startswith("event:"):
            event = raw[len("event:") :].strip()
            continue
        if not raw.startswith("data:"):
            continue
        payload = raw[len("data:") :].strip()
        try:
            yield event, json.loads(payload)
        except ValueError:
            yield event, payload


def follow_sse_logs(
    path: str, *, console: Console, params: dict[str, object] | None = None
) -> None:
    """Stream an SSE log tail via :func:`api_stream` and print each line.

    Shared by ``hal0 slot logs --follow`` and ``hal0 doctor logs --follow``
    — both are line-buffered passthroughs over the same ``data: ...`` SSE
    framing, just against different endpoints/params. Runs until the
    connection drops or the operator hits Ctrl-C. On 401/403 (missing or
    stale credentials on an auth-enabled box) prints one actionable line via
    :func:`die` instead of silently echoing the JSON error envelope as if it
    were log output.

    #1905: a ``degraded`` frame is terminal for the CLI. The server keeps
    the stream open with keepalives after it (so a browser EventSource
    doesn't error-reconnect), but a follow that can never produce log
    lines (synthetic slot, journalctl missing) should print the
    explanation and return rather than hang until Ctrl-C.
    """
    try:
        with api_stream("GET", path, timeout=None, params=params) as r:
            if r.status_code in (401, 403):
                die(
                    f"not authorized ({r.status_code}) — check HAL0_ADMIN_KEY/HAL0_CLIENT_KEY."
                    + auth_hint(r.status_code)
                )
                return
            for event, item in _iter_sse_payloads(r):
                if event == "degraded":
                    message = item.get("message") if isinstance(item, dict) else item
                    console.print(f"[dim]{message}[/dim]")
                    return
                console.print(item)
    except (httpx.HTTPError, KeyboardInterrupt):
        return


def _api_unreachable(url: str) -> bool:
    """Return True (and print an error) if the API is not reachable on ``url``.

    Performs a quick HEAD on /api/status so CLI commands don't hang for the
    full HTTP timeout when the daemon is down.
    """
    try:
        with httpx.Client(timeout=1.0, **_client_kwargs(url)) as client:
            r = client.head(url + "/api/status")
        if r.status_code >= 500:
            api_unreachable_print(url)
            return True
        return False
    except (httpx.HTTPError, OSError):
        api_unreachable_print(url)
        return True


def api_unreachable_print(url: str) -> None:
    _console.print(
        f"[bold red]hal0 API not running on {url}.[/bold red]"
        "  Start it with: [bold]hal0 serve[/bold]"
    )


def api_unreachable_exit(url: str) -> None:
    """Print an error and exit 1 when the API cannot be reached."""
    api_unreachable_print(url)
    sys.exit(1)


def api_get(path: str, *, base: str | None = None, timeout: float = 10.0, **kwargs: Any) -> Any:
    """GET ``path`` and return parsed JSON; raises ``CliApiError`` on non-2xx."""
    return _api_request("GET", path, base=base, timeout=timeout, **kwargs)


def api_post(
    path: str, *, base: str | None = None, json: Any = None, timeout: float = 10.0, **kwargs: Any
) -> Any:
    return _api_request("POST", path, base=base, json=json, timeout=timeout, **kwargs)


def api_put(
    path: str, *, base: str | None = None, json: Any = None, timeout: float = 10.0, **kwargs: Any
) -> Any:
    return _api_request("PUT", path, base=base, json=json, timeout=timeout, **kwargs)


def api_patch(
    path: str, *, base: str | None = None, json: Any = None, timeout: float = 10.0, **kwargs: Any
) -> Any:
    return _api_request("PATCH", path, base=base, json=json, timeout=timeout, **kwargs)


def api_delete(path: str, *, base: str | None = None, timeout: float = 10.0, **kwargs: Any) -> Any:
    return _api_request("DELETE", path, base=base, timeout=timeout, **kwargs)


def api_get_bytes(
    path: str, *, base: str | None = None, timeout: float = 60.0, **kwargs: Any
) -> tuple[bytes, str]:
    """GET ``path`` and return ``(raw_bytes, content_type)`` — for binary payloads
    (e.g. the ``document-transfer`` export ZIP) that ``api_get``'s JSON decode
    would otherwise mangle. Raises ``CliApiError`` on non-2xx, same as the
    other ``api_*`` helpers.
    """
    url = (base or _api_base()).rstrip("/") + (path if path.startswith("/") else "/" + path)
    headers = dict(kwargs.pop("headers", None) or {})
    if "Authorization" not in headers:
        headers.update(_auth_headers(url))
    if headers:
        kwargs["headers"] = headers
    try:
        with httpx.Client(timeout=timeout, follow_redirects=False, **_client_kwargs(url)) as client:
            resp = client.get(url, **kwargs)
    except httpx.HTTPError as exc:
        raise CliApiError(f"GET {url} failed: {type(exc).__name__}: {exc}") from exc
    if resp.status_code >= 400:
        try:
            body = resp.json()
            msg = body.get("error", {}).get("message") or body
        except ValueError:
            msg = resp.text[:300]
        raise CliApiError(
            f"GET {url} → HTTP {resp.status_code}: {msg}{auth_hint(resp.status_code, url)}"
        )
    return resp.content, resp.headers.get("content-type", "application/octet-stream")


def _api_request(
    method: str, path: str, *, base: str | None, timeout: float = 10.0, **kwargs: Any
) -> Any:
    """Issue a single HTTP request and decode JSON or raise CliApiError."""
    url = (base or _api_base()).rstrip("/") + (path if path.startswith("/") else "/" + path)
    # Attach discovered credentials unless the caller set their own
    # Authorization header. Fixes anonymous CLI probes on auth-on boxes
    # (halo150 O2: doctor reported every gated endpoint "unreachable").
    headers = dict(kwargs.pop("headers", None) or {})
    if "Authorization" not in headers:
        headers.update(_auth_headers(url))
    if headers:
        kwargs["headers"] = headers
    # ``timeout`` is the READ budget: the slot lifecycle call sites pass
    # minutes because the server blocks until the slot converges (#1832).
    # Widening connect to match would let a half-open daemon stall the CLI for
    # that whole budget with no output, so connect stays short.
    try:
        # Never follow a redirect: the bearer must not reach another origin
        # (#2499). httpx's default is already False; pinned here on purpose.
        # A loopback target never goes through the proxy environment (#2503).
        with httpx.Client(
            timeout=_client_timeout(timeout), follow_redirects=False, **_client_kwargs(url)
        ) as client:
            resp = client.request(method, url, **kwargs)
    except httpx.TimeoutException as exc:
        # The client's OWN read budget expired with no response at all — the
        # server may still be converging (#1832/#1870). Distinct from
        # CliApiError so a lifecycle command can print the timeout remedy
        # (``hal0 slot logs``/``journalctl``) instead of a generic error.
        raise CliApiTimeout(f"{method} {url} did not respond within {timeout:g}s") from exc
    except httpx.HTTPError as exc:
        raise CliApiError(f"{method} {url} failed: {type(exc).__name__}: {exc}") from exc
    if resp.status_code >= 400:
        code: str | None = None
        try:
            body = resp.json()
            error = body.get("error") if isinstance(body, dict) else None
            if isinstance(error, dict):
                msg = error.get("message") or body
                code = error.get("code")
            else:
                msg = body
        except ValueError:
            msg = resp.text[:300]
        # The server bounded its own seam call and answered with the typed
        # ``slot.seam_timeout`` envelope (#1869) rather than hanging until
        # OUR read timeout fired — still "the operation timed out" from the
        # operator's point of view, so it gets the same remedy treatment.
        if code == "slot.seam_timeout":
            raise CliApiTimeout(f"{method} {url} → HTTP {resp.status_code}: {msg}")
        raise CliApiError(
            f"{method} {url} → HTTP {resp.status_code}: {msg}{auth_hint(resp.status_code, url)}",
            code=code,
            status=resp.status_code,
        )
    if not resp.content:
        return None
    try:
        return resp.json()
    except ValueError:
        return resp.text


class CliApiError(RuntimeError):
    """Raised by the api_* helpers when the API returns an error.

    ``code`` (when the server answered with the hal0 error envelope) carries
    the typed ``error.code`` string — ``None`` for a transport-level failure
    or a non-enveloped response. ``status`` is the HTTP status code when the
    server answered, ``None`` for a transport-level failure.
    """

    def __init__(self, message: str, *, code: str | None = None, status: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


class CliApiTimeout(CliApiError):
    """The lifecycle call did not complete within its budget (#1869/#1870).

    Raised either when the CLI's own read timeout expires with no response
    (the server may still be converging), or when the server answered
    promptly with its own typed ``slot.seam_timeout`` (#1869) — a wedged
    ``systemctl``/podman seam call bounded server-side rather than left to
    hang. Callers print the same remedy either way: check the unit's logs.
    """


#: How often the progress line refreshes while a lifecycle call is in flight.
PROGRESS_POLL_INTERVAL_S = 2.0


def run_with_progress(
    call: Callable[[], Any],
    *,
    console: Console,
    label: str,
    timeout_s: float,
    poll_state: Callable[[], str | None] | None = None,
    json_out: bool = False,
    poll_interval_s: float = PROGRESS_POLL_INTERVAL_S,
) -> Any:
    """Run a blocking lifecycle ``call()``, printing progress while it waits (#1870).

    Before this, every mutating lifecycle verb (``hal0 slot load|unload|
    restart|swap``, ``hal0 update --restart-slots``) made ONE blocking
    ``api_post`` with a multi-minute read timeout (:mod:`hal0.slot_lifecycle_budget`)
    and printed nothing until it returned — on a slow load an operator staring
    at a silent terminal for up to ~2400s had no way to tell "still working"
    from "hung".

    On an interactive TTY (and not ``--json``, which must emit only the final
    JSON payload): runs ``call()`` on a background thread and refreshes a
    single status line — elapsed time plus, when ``poll_state`` is given, the
    slot's current state (``GET /api/slots/{name}``, best-effort: a failed
    poll just omits the state, never aborts the wait) — every
    ``poll_interval_s``. Non-TTY or ``--json``: prints one summary line up
    front (scripts/pipes get a stable, single-line transcript) and blocks.

    Re-raises whatever ``call()`` raises, after the progress line stops.
    """
    interactive = console.is_terminal and not json_out
    if not interactive:
        if not json_out:
            console.print(f"[dim]{label} (up to {timeout_s:.0f}s)…[/dim]")
        return call()

    outcome: dict[str, Any] = {}

    def _run() -> None:
        try:
            outcome["value"] = call()
        except BaseException as exc:
            outcome["error"] = exc

    worker = threading.Thread(target=_run, daemon=True)
    start = time.monotonic()
    worker.start()
    with console.status(f"{label}…") as status:
        while worker.is_alive():
            worker.join(poll_interval_s)
            elapsed = time.monotonic() - start
            state = None
            if poll_state is not None:
                try:
                    state = poll_state()
                except Exception:
                    state = None
            state_part = f" — state={state}" if state else ""
            status.update(f"{label}… {elapsed:.0f}s elapsed{state_part}")
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("value")


def plain_text(text: str, *, keep_newlines: bool = True) -> str:
    """``text`` with every control character but newline and tab replaced by
    U+FFFD, so an escape byte from a file name or a child's output never
    reaches a terminal (#4292). With ``keep_newlines=False`` a newline becomes
    " ⏎ " as well, so the text stays one line: a name with a newline in it
    cannot print a line that looks like one of hal0's own."""
    if not keep_newlines:
        text = text.replace("\r\n", "\n").replace("\n", " \u23ce ")
    return "".join(
        ch if ch in "\n\t" or (ch.isprintable() and not 0x80 <= ord(ch) < 0xA0) else "\ufffd"
        for ch in text
    )


def die(msg: str, code: int = 1, *, multiline: bool = False) -> None:
    """Print an error to stderr and exit.

    ``msg`` is printed as plain text, never read as console markup: it often
    carries a path or another program's text, and ``[memory]`` or a stray
    ``[/red]`` in it would vanish or stop the print (#4292). It is one error,
    so it is printed on one line: a newline in it is shown as " ⏎ ", and a
    file name that holds one cannot forge a second line. A caller whose own
    message is laid out over several lines passes ``multiline=True``.

    It is never wrapped at the console's width: a wrapped line would start at
    the left edge with whatever text came next, which may be a name the
    account chose (#4293), so a long line stays one line however wide the
    terminal is."""
    from rich.text import Text

    _console.print(
        Text.assemble(("Error:", "bold red"), " ", plain_text(msg, keep_newlines=multiline)),
        soft_wrap=True,
    )
    sys.exit(code)
