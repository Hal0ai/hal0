"""Which account a connection from the box itself comes from (ADR-0065 section 5, #4184).

This module **observes only**. Nothing in hal0's access decisions reads the
record it keeps: :func:`hal0.api.auth.resolve_principal` and every verdict are
unchanged. The record feeds the warn-only rule 1 counter
(:mod:`hal0.api.local_callers`), the ``GET /api/auth/local-callers`` report and
the ``local-attribution`` doctor row. Enforcement is a later change (#4280).

When the lookup runs
--------------------
Once per connection, when uvicorn accepts it, through :class:`Hal0HttpProtocol`,
the HTTP protocol ``hal0 serve`` runs. The protocol's own ``client`` and
``server`` are the transport's ``getpeername()`` and ``getsockname()``. Nothing
from a request has touched them: uvicorn's proxy-headers middleware rewrites
``scope["client"]`` from ``X-Forwarded-For`` for its trusted proxies (127.0.0.1
by default), so the "is this caller on the box" decision is made here, from the
transport, and never from ``scope["client"]``.

A peer is looked up when its address is loopback, equal to the connection's own
local address, or one of the box's interface addresses. Any other peer is a
network caller and costs nothing. An IPv4-mapped peer (``::ffff:127.0.0.1``) is
looked up as the IPv4 it is.

Where the answer lives
----------------------
The protocol writes the frozen :class:`Attribution` into its own copy of
uvicorn's ``app_state`` (never the shared dict). uvicorn copies that dict into
``scope["state"]`` for every request on the connection, and hands it to the
WebSocket protocol on an upgrade, so keep-alive requests, SSE, streamable
``/mcp/*`` and WebSockets all read the same record through :func:`from_scope`.
The record is never cached by address across connections.

What a lookup costs, and what a flood costs
-------------------------------------------
For a local connection the protocol stops reading, and holds back the first
bytes it already has, so no request byte is parsed before the record exists. It
submits one lookup to a dedicated pool of
:data:`MAX_CONCURRENT_LOOKUPS` threads (not the loop's default executor). A
timer of :data:`LOOKUP_LIMIT_S` (50 ms) bounds the pause: whichever of the
lookup and the timer finishes first decides, once. The accept loop never waits:
``connection_made`` only schedules work and returns.

A client cannot lengthen that. A connection opened and left idle, or a flood of
them, holds at most :data:`MAX_CONCURRENT_LOOKUPS` lookups at a time; any local
connection accepted while every slot is taken is recorded at once as
unattributed (``pool-full``), with no pause and no queue. So the most a flood of
half-open local connections costs is four pool threads, 50 ms of delay on each
connection that got a slot, at most one read's worth of held bytes per
connection while it waits, and one small frozen record per connection. A
network peer never takes a slot. A lookup that outlives its timer keeps its
slot until its own socket timeout (also 50 ms) or the bounded ``/proc`` read
ends, so slots cannot pile up behind a stuck kernel call.

What ends unattributed
----------------------
Never root, always ``unattributed`` with a reason: a socket in ``TIME_WAIT``
(uid 0 in the kernel's answer) or any other closing state, an orphaned socket
(inode 0), a peer that is gone, the overflow uid, a timeout, a full pool, an
error, no working lookup path, and no record at all (a server that was not
started by ``hal0 serve``, such as ``uvicorn hal0.api:app``).

The start-up self-test
----------------------
uvicorn runs the lifespan before it binds, so hal0-api cannot dial itself.
:func:`run_self_test` opens a throwaway loopback listener, connects to it and
asks each path who owns the client socket; the paths that answer this
process's own euid are the ones lookups use. The result is kept in process.
"""

from __future__ import annotations

import contextlib
import os
import pwd
import queue
import socket
import threading
import time
from collections import Counter, deque
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

import structlog
from uvicorn.protocols.http.auto import AutoHTTPProtocol

from hal0.security import sockowner
from hal0.security.sockowner import Endpoint, SocketOwner

log = structlog.get_logger(__name__)

#: The ``scope["state"]`` key the connection's :class:`Attribution` is under.
#: A client cannot set it: ``scope["state"]`` is built by the server.
KEY = "hal0.local_attribution"

#: The time limit on one lookup, and on the pause before a request is read.
LOOKUP_LIMIT_S = 0.05

#: The most lookups in flight at once. A connection beyond it is unattributed.
MAX_CONCURRENT_LOOKUPS = 4

#: How long an interface-address list is used before it is read again.
_IFACE_TTL_S = 10.0
#: How soon a peer that matched no known address may cause another read.
_IFACE_MISS_RETRY_S = 1.0

_RECENT_KEPT = 32
_SAMPLES_KEPT = 256
_NAMES_KEPT = 256

Kind = Literal["attributed", "unattributed", "network"]


@dataclass(frozen=True)
class Attribution:
    """Who the kernel says owns the other end of one connection.

    ``kind`` is ``network`` for a peer that is not one of the box's addresses,
    ``attributed`` (with ``uid``) for an established socket the kernel ties to
    an account, and ``unattributed`` (with ``reason``) for everything else.
    ``peer`` and ``local`` are the transport's addresses at accept, never a
    header's.
    """

    kind: Kind
    uid: int | None = None
    reason: str = ""
    path: str = ""
    peer: tuple[str, int] | None = None
    local: tuple[str, int] | None = None
    lookup_ms: float | None = None

    @property
    def is_local(self) -> bool:
        """True for a caller on the box (attributed or not)."""
        return self.kind != "network"


NO_RECORD = Attribution("unattributed", reason="no-record")


# ── reading the record ───────────────────────────────────────────────────────


def _production_absent_record_policy(_scope: Mapping[str, Any]) -> Attribution:
    """No record on the scope: a server not started by ``hal0 serve``.

    The answer is unattributed, never a guess from ``scope["client"]``, which
    forwarding headers can rewrite. Logged once per process.
    """
    global _no_record_logged
    if not _no_record_logged:
        _no_record_logged = True
        log.warning(
            "hal0.local_attribution.no_record",
            hint="local callers are attributed only when hal0-api runs under `hal0 serve`",
        )
    return NO_RECORD


_no_record_logged = False

#: What :func:`from_scope` answers when the scope carries no record. Only the
#: test suite's own conftest replaces it; nothing in ``src/`` does, and no
#: setting or environment variable selects another.
_absent_record_policy: Callable[[Mapping[str, Any]], Attribution] = _production_absent_record_policy


def from_scope(scope: Mapping[str, Any]) -> Attribution:
    """The connection's :class:`Attribution`, read from ``scope["state"]``."""
    state = scope.get("state")
    record = state.get(KEY) if isinstance(state, Mapping) else None
    if isinstance(record, Attribution):
        return record
    return _absent_record_policy(scope)


# ── process state: self-test, path order, names, recent records ──────────────


@dataclass
class SelfTest:
    """The start-up check's result."""

    ran: bool = False
    ok: bool = False
    paths: tuple[str, ...] = ()
    detail: dict[str, str] = field(default_factory=dict)
    euid: int | None = None
    at: float | None = None


_lock = threading.Lock()
_self_test = SelfTest()
#: The lookup paths in the order they are tried. Until the self-test has run
#: both are tried; afterwards, only the ones that attributed it.
_paths: tuple[str, ...] = ("sock_diag", "proc")
_overflow_uid: int | None = None
_names: dict[int, str | None] = {}
_recent: deque[Attribution] = deque(maxlen=_RECENT_KEPT)
_samples: deque[float] = deque(maxlen=_SAMPLES_KEPT)
_outcomes: Counter[str] = Counter()
_server_config: dict[str, Any] | None = None


def _overflow() -> int:
    global _overflow_uid
    if _overflow_uid is None:
        _overflow_uid = sockowner.read_overflow_uid()
    return _overflow_uid


def _lookup_path(path: str, peer: Endpoint, local: Endpoint) -> SocketOwner:
    if path == "sock_diag":
        return sockowner.lookup_sock_diag(
            peer, local, overflow_uid=_overflow(), timeout=LOOKUP_LIMIT_S
        )
    return sockowner.lookup_proc(peer, local, overflow_uid=_overflow())


def lookup_owner(peer: Endpoint, local: Endpoint) -> SocketOwner:
    """Ask the kernel who owns the client socket, by the chosen paths. Never raises.

    A path that errors or times out hands over to the next. Before the
    self-test has picked the paths, a ``sock_diag`` "not found" also hands
    over, because it can mean the kernel has no TCP diagnostics at all.
    """
    order = _paths
    if not order:
        return sockowner.unattributed("no-path")
    decided = _self_test.ran
    got = sockowner.unattributed("no-path")
    for path in order:
        got = _lookup_path(path, peer, local)
        retry = got.reason in ("error", "timeout") or (not decided and got.reason == "not-found")
        if got.outcome == "attributed" or not retry:
            return got
    return got


#: The lookup the protocol runs. Tests replace it with a fake provider.
_provider: Callable[[Endpoint, Endpoint], SocketOwner] = lookup_owner


#: Names waiting to be resolved. Bounded: a slow account directory costs
#: names, never kernel lookups.
_NAME_QUEUE_MAX = 8
_name_queue: queue.Queue[int] = queue.Queue(maxsize=_NAME_QUEUE_MAX)
_name_pending: set[int] = set()
_name_thread: threading.Thread | None = None


def _resolve_name(uid: int) -> None:
    try:
        name: str | None = pwd.getpwuid(uid).pw_name
    except (KeyError, OverflowError):
        name = None
    with _lock:
        _name_pending.discard(uid)
        if len(_names) >= _NAMES_KEPT:
            _names.pop(next(iter(_names)))
        _names[uid] = name


def _name_worker() -> None:
    while True:
        _resolve_name(_name_queue.get())


def _prime_name(uid: int | None) -> None:
    """Ask the name thread to resolve ``uid``'s account name. Never blocks.

    The thread is its own, apart from the socket-lookup pool, and a daemon,
    so a name service that hangs cannot starve attribution or delay exit.
    Until a name arrives the label is the uid.
    """
    global _name_thread
    if uid is None:
        return
    with _lock:
        if uid in _names or uid in _name_pending:
            return
        if _name_thread is None:
            _name_thread = threading.Thread(
                target=_name_worker, name="hal0-attribution-names", daemon=True
            )
            _name_thread.start()
        try:
            _name_queue.put_nowait(uid)
        except queue.Full:
            return
        _name_pending.add(uid)


def account_label(record: Attribution) -> str:
    """A short label for the record's account: a name, ``uid N``, or a reason.

    Reads the name cache only; it never calls NSS on the request path.
    """
    if record.kind == "network":
        return "network"
    if record.kind == "unattributed" or record.uid is None:
        return f"unattributed ({record.reason or 'unknown'})"
    with _lock:
        name = _names.get(record.uid)
    return name if name else f"uid {record.uid}"


def _note(record: Attribution) -> None:
    with _lock:
        _recent.append(record)
        _outcomes[
            record.kind if record.kind != "unattributed" else f"unattributed:{record.reason}"
        ] += 1
        if record.lookup_ms is not None:
            _samples.append(record.lookup_ms)


# ── which peers are local ────────────────────────────────────────────────────


class _InterfaceAddresses:
    """The box's interface addresses, read in a thread of their own when stale."""

    def __init__(self) -> None:
        self._addrs: frozenset[sockowner.IPAddress] = frozenset()
        self._read_at: float | None = None
        self._refreshing = False
        self._refresh_lock = threading.Lock()

    def refresh_now(self) -> None:
        addrs = sockowner.interface_addresses()
        with self._refresh_lock:
            if addrs:
                self._addrs = addrs
            self._read_at = time.monotonic()
            self._refreshing = False

    def _kick(self) -> None:
        with self._refresh_lock:
            if self._refreshing:
                return
            self._refreshing = True
        threading.Thread(target=self.refresh_now, name="hal0-iface-addrs", daemon=True).start()

    def contains(self, ip: sockowner.IPAddress) -> bool:
        now = time.monotonic()
        read_at = self._read_at
        hit = ip in self._addrs
        age = None if read_at is None else now - read_at
        stale = age is None or age > _IFACE_TTL_S
        if stale or (not hit and age is not None and age > _IFACE_MISS_RETRY_S):
            self._kick()
        return hit


_iface = _InterfaceAddresses()


def classify_peer(
    client: tuple[str, int] | None, server: tuple[str, int] | None
) -> Attribution | tuple[Endpoint, Endpoint]:
    """A final record for a peer needing no lookup, else the pair to look up."""
    if client is None or server is None:
        return Attribution("unattributed", reason="no-peer", peer=client, local=server)
    peer_ip = sockowner.normalise_ip(str(client[0]))
    local_ip = sockowner.normalise_ip(str(server[0]))
    if peer_ip is None or local_ip is None:
        return Attribution("unattributed", reason="no-peer", peer=client, local=server)
    local_peer = sockowner.is_loopback(peer_ip) or peer_ip == local_ip or _iface.contains(peer_ip)
    if not local_peer:
        return Attribution("network", peer=client, local=server)
    return Endpoint(peer_ip, int(client[1])), Endpoint(local_ip, int(server[1]))


# ── the pool ─────────────────────────────────────────────────────────────────

_pool_lock = threading.Lock()
_pool: ThreadPoolExecutor | None = None
_inflight = 0


def _acquire() -> ThreadPoolExecutor | None:
    global _pool, _inflight
    with _pool_lock:
        if _inflight >= MAX_CONCURRENT_LOOKUPS:
            return None
        if _pool is None:
            _pool = ThreadPoolExecutor(
                max_workers=MAX_CONCURRENT_LOOKUPS, thread_name_prefix="hal0-attribution"
            )
        _inflight += 1
        return _pool


def _release() -> None:
    global _inflight
    with _pool_lock:
        _inflight = max(0, _inflight - 1)


def inflight() -> int:
    with _pool_lock:
        return _inflight


# ── the protocol hook ────────────────────────────────────────────────────────


def _note_server_config(config: Any) -> None:
    global _server_config
    if _server_config is not None:
        return
    allow = getattr(config, "forwarded_allow_ips", None)
    _server_config = {
        "proxy_headers": bool(getattr(config, "proxy_headers", False)),
        "forwarded_allow_ips": list(allow) if isinstance(allow, list | tuple) else allow,
    }


class _AttributionMixin:
    """Attribute the connection at accept; see the module docstring.

    Uses these uvicorn protocol attributes, which the real-server tests exercise:
    ``client``, ``server``, ``flow``, ``loop``, ``transport``, ``app_state``.
    """

    client: tuple[str, int] | None
    server: tuple[str, int] | None
    flow: Any
    loop: Any
    transport: Any
    app_state: dict[str, Any]

    def __init__(self, config: Any, *args: Any, **kwargs: Any) -> None:
        super().__init__(config, *args, **kwargs)  # type: ignore[call-arg]
        self._hal0_done = False
        self._hal0_timer: Any = None
        self._hal0_held: list[bytes] = []
        _note_server_config(config)

    def data_received(self, data: bytes) -> None:
        """Hold bytes that arrive before the record, and stop reading until it exists.

        Pausing in ``connection_made`` is not enough: uvloop starts reading
        right after ``connection_made`` returns, whatever it asked for. So the
        first bytes are held here (one read's worth, since reading pauses at
        once) and replayed when :meth:`_hal0_finish` runs.
        """
        if self._hal0_done:
            super().data_received(data)  # type: ignore[misc]
            return
        self._hal0_held.append(data)
        # On the transport itself: uvicorn's flow control already reads as
        # paused, so its own pause_reading() would do nothing here.
        self.transport.pause_reading()

    def eof_received(self) -> None:
        if not self._hal0_done:
            # The client half-closed before the lookup returned: decide now, so
            # the bytes it already sent reach uvicorn before its EOF does.
            self._hal0_finish(
                Attribution(
                    "unattributed", reason="eof-before-lookup", peer=self.client, local=self.server
                )
            )
        super().eof_received()  # type: ignore[misc]

    def connection_made(self, transport: Any) -> None:
        super().connection_made(transport)  # type: ignore[misc]
        try:
            self._hal0_attribute()
        except Exception as exc:  # never fail a connection over a report
            log.debug("hal0.local_attribution.hook_error", error=type(exc).__name__)
            if not self._hal0_done:
                self._hal0_finish(Attribution("unattributed", reason="error"))

    def _hal0_attribute(self) -> None:
        decided = classify_peer(self.client, self.server)
        if isinstance(decided, Attribution):
            self._hal0_finish(decided)
            return
        peer, local = decided
        pool = _acquire()
        if pool is None:
            self._hal0_finish(
                Attribution("unattributed", reason="pool-full", peer=self.client, local=self.server)
            )
            return
        self.flow.pause_reading()  # asyncio honours this; uvloop does not (see data_received)
        loop = self.loop
        client, server = self.client, self.server
        started = time.monotonic()
        self._hal0_timer = loop.call_later(
            LOOKUP_LIMIT_S,
            self._hal0_finish,
            Attribution(
                "unattributed",
                reason="timeout",
                peer=client,
                local=server,
                lookup_ms=LOOKUP_LIMIT_S * 1000.0,
            ),
        )

        def work() -> None:
            try:
                try:
                    owner = _provider(peer, local)
                except Exception:
                    owner = sockowner.unattributed("error")
                elapsed = (time.monotonic() - started) * 1000.0
                if owner.outcome == "attributed":
                    record = Attribution(
                        "attributed",
                        uid=owner.uid,
                        path=owner.path,
                        peer=client,
                        local=server,
                        lookup_ms=elapsed,
                    )
                else:
                    record = Attribution(
                        "unattributed",
                        reason=owner.reason or "unknown",
                        path=owner.path,
                        peer=client,
                        local=server,
                        lookup_ms=elapsed,
                    )
                with contextlib.suppress(RuntimeError):  # the loop has closed
                    loop.call_soon_threadsafe(self._hal0_finish, record)
                _prime_name(owner.uid)
            finally:
                _release()

        try:
            pool.submit(work)
        except RuntimeError:  # the pool is shutting down
            _release()
            self._hal0_finish(
                Attribution("unattributed", reason="error", peer=client, local=server)
            )

    def _hal0_finish(self, record: Attribution) -> None:
        if self._hal0_done:
            return
        self._hal0_done = True
        if self._hal0_timer is not None:
            self._hal0_timer.cancel()
            self._hal0_timer = None
        # A copy, never the dict every connection shares.
        self.app_state = {**self.app_state, KEY: record}
        _note(record)
        if self.transport is None or self.transport.is_closing():
            self._hal0_held.clear()
            return
        flow = self.flow
        if flow is not None and flow.read_paused:
            flow.resume_reading()
        held, self._hal0_held = self._hal0_held, []
        if held:
            super().data_received(b"".join(held))  # type: ignore[misc]

    def connection_lost(self, exc: Exception | None) -> None:
        self._hal0_done = True
        self._hal0_held.clear()
        if self._hal0_timer is not None:
            self._hal0_timer.cancel()
            self._hal0_timer = None
        super().connection_lost(exc)  # type: ignore[misc]


class Hal0HttpProtocol(_AttributionMixin, AutoHTTPProtocol):  # type: ignore[misc,valid-type]
    """uvicorn's HTTP protocol, attributing local connections at accept."""


#: What ``hal0 serve`` passes uvicorn as ``http=``.
PROTOCOL_PATH = "hal0.api.local_attribution:Hal0HttpProtocol"


# ── the start-up self-test ───────────────────────────────────────────────────


def run_self_test(*, timeout: float = 1.0) -> SelfTest:
    """Attribute a throwaway loopback connection to this process's own euid.

    Records which lookup paths work, and from then on uses only those. Never
    raises; a failure is recorded with each path's reason.
    """
    global _paths, _self_test
    euid = os.geteuid()
    detail: dict[str, str] = {}
    working: list[str] = []
    listener = client = conn = None
    try:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.settimeout(timeout)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        client = socket.create_connection(listener.getsockname()[:2], timeout=timeout)
        conn, addr = listener.accept()
        conn.settimeout(timeout)
        peer = Endpoint(sockowner.normalise_ip(addr[0]) or _never(), int(addr[1]))
        here = conn.getsockname()
        local = Endpoint(sockowner.normalise_ip(here[0]) or _never(), int(here[1]))
        for path in ("sock_diag", "proc"):
            got = _lookup_path(path, peer, local)
            if got.outcome == "attributed" and got.uid == euid:
                working.append(path)
                detail[path] = "ok"
            elif got.outcome == "attributed":
                detail[path] = f"attributed to uid {got.uid}, not {euid}"
            else:
                detail[path] = got.reason
    except (OSError, ValueError) as exc:
        detail["setup"] = type(exc).__name__
    finally:
        for sock in (conn, client, listener):
            if sock is not None:
                sock.close()
    _iface.refresh_now()
    result = SelfTest(
        ran=True, ok=bool(working), paths=tuple(working), detail=detail, euid=euid, at=time.time()
    )
    with _lock:
        _paths = tuple(working)
        _self_test = result
    log.info(
        "hal0.local_attribution.self_test",
        ok=result.ok,
        paths=list(result.paths),
        detail=detail,
    )
    return result


def _never() -> Any:
    raise ValueError("unparseable address")


# ── the report ───────────────────────────────────────────────────────────────


def _percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(q * (len(ordered) - 1))))
    return round(ordered[index], 2)


def forwarded_settings() -> dict[str, Any]:
    """uvicorn's proxy-header settings as this server runs them.

    From the running protocol's config when ``hal0 serve`` started the server,
    else uvicorn's documented defaults (``proxy_headers`` on, the trusted list
    from ``FORWARDED_ALLOW_IPS`` or ``127.0.0.1``).
    """
    if _server_config is not None:
        return {**_server_config, "source": "server"}
    return {
        "proxy_headers": True,
        "forwarded_allow_ips": os.environ.get("FORWARDED_ALLOW_IPS", "127.0.0.1"),
        "source": "environment",
    }


def snapshot() -> dict[str, Any]:
    """The self-test, the attribution outcomes and the recent records. No secrets."""
    with _lock:
        recent = list(_recent)
        samples = list(_samples)
        outcomes = dict(_outcomes)
        test = _self_test
        paths = _paths
    return {
        "self_test": asdict(test),
        "lookup_paths": list(paths),
        "outcomes": outcomes,
        "lookup_ms": {"p50": _percentile(samples, 0.5), "p99": _percentile(samples, 0.99)},
        "in_flight": inflight(),
        "recent": [{**asdict(r), "account": account_label(r)} for r in recent],
    }


__all__ = [
    "KEY",
    "LOOKUP_LIMIT_S",
    "MAX_CONCURRENT_LOOKUPS",
    "NO_RECORD",
    "PROTOCOL_PATH",
    "Attribution",
    "Hal0HttpProtocol",
    "SelfTest",
    "account_label",
    "classify_peer",
    "forwarded_settings",
    "from_scope",
    "lookup_owner",
    "run_self_test",
    "snapshot",
]
