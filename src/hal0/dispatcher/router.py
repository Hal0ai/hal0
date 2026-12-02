"""Dispatcher — registry-aware request router.

The :class:`Dispatcher` reads the model registry and upstream list to
decide where to forward each OpenAI-compatible request.  It does not
start or stop slots; if a slot is offline, it returns a structured
dispatch error and leaves slot management to the caller.

Resolution order (PLAN.md §3, ported from haloai ``lib/dispatcher.py``):

  0. **pinned** — an id in a ``pinned`` upstream's ``owned_models`` (never
     merely its models cache) goes to that upstream or fails with
     :class:`UpstreamUnavailable`; it never falls through to another lane.
     Runs after the container-slot preemption and before the registry.
  1. **registry** — exact :class:`ModelRegistry` binding for the requested
     model id (or path-default for ``/embeddings``, ``/rerank``, and ``/rerankings``).  If
     the bound upstream is online, forward there.
  2. **passthrough** — pick any upstream whose cached ``/v1/models``
     already advertises the requested model id.
  3. **cold-cache prefetch** — fan out ``/v1/models`` against remote
     upstreams whose caches are empty (with a configurable timeout —
     Tier 2), then re-check passthrough.  The prefetch fanout is wrapped
     in :class:`SingleFlightGroup` (Tier 3) so 100 concurrent identical
     prefetches share a single upstream call.
  4. **capability/path routing** — :func:`resolve_by_capability`
     path-and-name heuristics (embed/rerank/tts/image path pins, FLM
     ``name:tag`` → npu, image-model prefixes, and operator slot-name
     addressing via ``SLOT_ALIASES``).  Absorbed from the retired
     ``dispatcher.proxy`` module (haloai ``lib/proxy.py``); this is the
     last-resort step when the registry and warm caches have nothing.

Decision logging: every routing decision emits one structured log line
to journald with ``SYSLOG_IDENTIFIER=hal0-dispatch`` (PLAN.md §5 Tier 2),
carrying ``{request_id, model, resolution_path, upstream, cache_state,
latency_ms}``.

Port targets: haloai ``lib/dispatcher.py`` (617 lines), ``lib/proxy.py``.
See PLAN.md §3 and §5 Tier 1+2+3.
"""

from __future__ import annotations

import asyncio
import json
import math
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import httpx
import structlog
from fastapi.responses import Response, StreamingResponse

from hal0.dispatcher._capability_resolve import (
    _CHAT_SHAPED_PATHS,
    _DEFAULT_MODEL,
    _EMBED_PATHS,
    _IMAGE_PATHS,
    _RERANK_PATHS,
    _STT_PATHS,
    _TTS_PATHS,
    UNKNOWN_MODEL_FALLBACK,
    LegacyResolutionFailed,
    guard_capability_mismatch,
    guard_chat_slot_capability,
    guard_model_substitution,
    resolve_by_capability,
    select_slot_by_type,
    slot_type_of,
)
from hal0.dispatcher.admission import REGISTRY as _ADMISSION_REGISTRY
from hal0.dispatcher.admission import AdmissionTimeout
from hal0.dispatcher.lane_pin import (
    lane_slot_pin,
    rank_slot_name,
    read_timeout_key,
    read_timeout_override,
    upstream_only_model,
)
from hal0.dispatcher.single_flight import SingleFlightGroup
from hal0.errors import Hal0Error
from hal0.forwarded_headers import forwardable_request_headers
from hal0.http_client import async_client
from hal0.normalize.resolver import DEFAULT_CHAINS
from hal0.services.models_service import is_alias
from hal0.slots.activation import slot_model_id
from hal0.slots.state import SlotCrashLooping, SlotNotReady, SlotNpuConflict, SlotState
from hal0.upstreams.catalog import NotEnabled, Resolved, participates, resolve_requested_model
from hal0.upstreams.registry import Upstream, UpstreamRegistry

if TYPE_CHECKING:
    from fastapi import Request

    from hal0.registry.store import ModelRegistry
    from hal0.slots.manager import SlotManager

# Hop-by-hop response headers that must not be forwarded to the client.
# httpx already decompresses content; content-length must be recomputed; and
# Transfer-Encoding/Connection are conn-scoped per RFC 7230.
_HOP_BY_HOP_RESPONSE_HEADERS = frozenset(
    {
        "connection",
        "content-encoding",
        "content-length",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)

# NOTE: structlog binds via contextvars in the request_id middleware, so
# this logger automatically carries {request_id} on every emitted line.
log = structlog.get_logger("hal0-dispatch")


def _resolve_target_url(upstream: Upstream, request_path: str) -> str:
    """Build the forward URL for ``upstream`` given the incoming request path.

    Every upstream forwards to its own ``url`` via :func:`_join_url`.
    """
    return _join_url(upstream.url, request_path)


# Transport-layer errors that indicate the upstream's child process is gone
# rather than a request-level failure:
#   - ConnectError: TCP connect refused (port closed before the request).
#   - RemoteProtocolError: peer dropped the connection mid-request.
#
# systemd ``Restart=`` policy owns process recovery for container slots;
# the dispatcher's only job on a dead port is the GpuArbiter image-mode
# guard (a dead llm-group port during image mode is the arbiter's doing
# and must surface as the structured ``gpu.image_mode`` 503).
# Read/Write timeouts are intentionally excluded — those usually mean the
# child is alive but overloaded.
_DEAD_PORT_TRANSPORT_ERRORS = (
    httpx.ConnectError,
    httpx.RemoteProtocolError,
)

# Deadline errors: the upstream was reached but did not answer in time, so
# they surface as a 504 ``UpstreamTimeout`` instead of the 502 "unreachable"
# a refused connect gets (#2282) — a slow slot must not look like a dead one
# to clients or to anything keying retries/health on the status code.
# ``httpx.ConnectTimeout`` is deliberately absent: never reaching the upstream
# *is* unreachable.  The builtin ``TimeoutError`` is the ``asyncio.wait_for``
# bound on the streaming header wait; it is an ``OSError`` subclass, so this
# clause must run before the generic one.
_DEADLINE_ERRORS = (
    httpx.ReadTimeout,
    httpx.WriteTimeout,
    TimeoutError,
)
# ``httpx.PoolTimeout`` is hal0's *own* client pool saturating (no free
# connection within the pool deadline) — not the upstream missing a deadline —
# so it is a 503 ``DispatcherPoolExhausted`` with a Retry-After hint.
_TIMEOUT_ERRORS = (*_DEADLINE_ERRORS, httpx.PoolTimeout)

# Path defaults used only for routing — never written back into the body.
# Mirrors haloai lib/dispatcher.py:_DEFAULT_MODEL etc.  ``_DEFAULT_MODEL`` (the
# ADR-0023 `agent` anchor) now lives in ``dispatcher._capability_resolve`` and
# is imported above so the router and the capability step share one source.
_EMBED_DEFAULT = "embed"
# Phase C: /rerank paths now route to a dedicated rerank slot (vulkan llama-
# server with --reranking, port 8083). Previously this pointed at "embed".
_RERANK_DEFAULT = "rerank"
_TTS_DEFAULT = "tts"
# Phase D: model-less /v1/images/* requests default to the img slot (ComfyUI).
_IMAGE_DEFAULT = "img"

# Dispatcher HTTP client connection limits — mirrors the bounded pattern in
# src/hal0/upstreams/registry.py.  Keeps the dispatcher pool from starving
# new requests when many slow upstream calls are in-flight (#415).
_DISPATCHER_MAX_CONNECTIONS: int = 64
_DISPATCHER_MAX_KEEPALIVE: int = 16
# How long a request waits for a free pooled connection before PoolTimeout.
_DISPATCHER_POOL_TIMEOUT_S: float = 5.0

# The config key the dispatcher's own non-streaming read deadline comes from.
# Named in the 504 body so the operator is sent to the knob that set the
# deadline (#3471).
_DIRECT_READ_TIMEOUT_KEY = "[dispatcher].direct_read_timeout_s"

# Non-streaming (direct) read timeout.  300 s was too generous: a stuck
# upstream could hold a connection slot for 5 min, rapidly exhausting the
# pool under even modest sustained load.  60 s is still well above the
# longest expected non-streaming completion time.  Streaming requests
# override this per-request (see ``_forward_streaming``): while the stall
# guard is active the httpx read timeout is disabled so the guard owns the
# bound; with the guard fully disabled this read timeout is the per-read
# transport backstop (httpx applies ``read`` to every body read, streaming
# included, and raises ``httpx.ReadTimeout`` — NOT the builtin
# ``TimeoutError``).
_DIRECT_READ_TIMEOUT_S: float = 60.0

# Streaming stall guard (#1893).  Before the guard, the only bound on an open
# stream was httpx's per-read timeout, which tears the socket with a bare
# ``httpx.ReadTimeout`` — no terminal frame, no ``[DONE]`` — and does nothing
# at all against a *chatty* never-terminating upstream (the shape the Vulkan
# garbage-token defect produces, ``finish_reason`` forever null): each read
# resets the timer, so the stream was relayed forever.  The client (Hermes
# ``--cli``, the dashboard, any OpenAI-compat caller) sat on an open socket
# with no output and no diagnostic for as long as the operator waited.  Two
# independent bounds close that:
#
#   * total   — wall clock from first byte of the response to end of stream.
#   * idle    — the gap between two consecutive upstream chunks.
#
# Both are deliberately generous: prompt processing on a cold CPU-only slot is
# genuinely silent for minutes, and a long agentic turn genuinely runs for
# minutes.  The guard exists to convert "hangs forever" into "ends with a named
# reason", not to police slow-but-working inference.  ``0`` disables a bound.
_STREAM_TOTAL_TIMEOUT_S: float = 900.0
_STREAM_IDLE_TIMEOUT_S: float = 300.0

# Content types that get the operator-visible terminal frame.  Anything else
# (binary audio, image bytes) is cut off silently — injecting SSE into a
# non-SSE body would corrupt it.
_SSE_CONTENT_TYPE = "text/event-stream"

# Outgoing upstream path rewrites applied before forwarding.
# Key: incoming /v1/* path (as-is from the client).
# Value: replacement path to use in the upstream URL.
#
# /v1/rerankings → /v1/rerank
#   hal0's public reranking route is /v1/rerankings (OpenAI-compat shape).
#   llama-server's native reranking endpoint is POST /rerank (not /rerankings).
#   The embed slot never served /v1/rerankings — this rewrite only fires for
#   the dispatcher-selected rerank upstream.
_UPSTREAM_PATH_REWRITES: dict[str, str] = {
    "/v1/rerankings": "/v1/rerank",
}


# NOTE: the capability/path routing constants (``_EMBED_PATHS``,
# ``_RERANK_PATHS``, ``_TTS_PATHS``, ``_IMAGE_PATHS``, ``_EMBED_NAME_HINTS``)
# and the ``resolve_by_capability`` step (Step 4) they feed now live in ``hal0.dispatcher._capability_resolve`` (finding DR-12).
# ``resolve_by_capability`` and ``LegacyResolutionFailed`` are imported above and
# re-exported here (see ``__all__``) so existing call sites and importers are
# unaffected.


_CONTEXT_EXCEEDED_MARKER = b"context size has been exceeded"

# A streaming 500 is an error body, not an event stream; read at most this much
# of it before deciding whether it is a context overflow (#2786).
_ERROR_BODY_CAP_BYTES = 64 * 1024


def _context_exceeded_from_body(raw: bytes, call: UpstreamCall) -> ContextExceeded | None:
    """Map llama-server's context-overflow 500 body to :class:`ContextExceeded`.

    The shared-pool overflow is llama-server's ``ERROR_TYPE_SERVER`` 500, whose
    body carries only the message: ``n_ctx`` and ``n_prompt_tokens`` are added
    for the separate per-request 400 (``ERROR_TYPE_EXCEED_CONTEXT_SIZE``), so
    there is no budget to relay here.
    """
    if _CONTEXT_EXCEEDED_MARKER not in raw.lower():
        return None
    details: dict[str, Any] = {"upstream": call.upstream_name}
    return ContextExceeded(
        f"request exceeds the context window of upstream {call.upstream_name!r}"
        " (the slot's shared context pool overflowed)",
        details=details,
    )


async def _replay_bytes(raw: bytes) -> AsyncIterator[bytes]:
    yield raw


# ── Typed errors ──────────────────────────────────────────────────────────────


class DispatchError(Hal0Error):
    """Base for any failure the dispatcher itself raises.

    All subclasses use the ``dispatch.*`` namespace so the structured
    error envelope identifies them as routing failures rather than
    upstream errors.
    """

    code = "dispatch.error"
    status = 500


class NoRouteFound(DispatchError):
    """No upstream could be found for the requested model id."""

    code = "dispatch.no_route"
    status = 404


class UnknownUpstream(DispatchError):
    """Registry binds the model to an upstream that is not registered."""

    code = "dispatch.unknown_upstream"
    status = 400


class RegistryLoadFailed(DispatchError):  # TIER1
    """Reading the registry raised — surface it instead of silently swallowing.

    Replaces the haloai ``lib/dispatcher.py:115-120`` ``except Exception``
    that returned an empty dict on failure (silently degrading every
    subsequent dispatch to passthrough-only).  Now: log WARN, raise typed.
    """

    code = "dispatch.registry_unavailable"
    status = 503


class UpstreamUnavailable(DispatchError):
    """The chosen upstream couldn't be reached (timeout, connection refused, etc.).

    Distinct from a 5xx response body — those are passed through verbatim
    so the client sees the real upstream error envelope.  This error means
    we never got an HTTP response at all.
    """

    code = "dispatch.upstream_unavailable"
    status = 502


class UpstreamTimeout(UpstreamUnavailable):
    """The upstream was reached but did not answer within the deadline.

    A slow model (a long non-streaming generation, an overloaded slot) is not
    a dead one, so this is a 504 rather than the 502 "unreachable" of
    :class:`UpstreamUnavailable` (#2282).  It subclasses it because, as there,
    no HTTP response was received.  ``details`` adds ``timeout`` (``read``
    or ``write``) and ``timeout_s`` (``None`` when unknown).
    """

    code = "dispatch.upstream_timeout"
    status = 504


class ContextExceeded(DispatchError):
    """The request outgrew the slot's context pool (llama-server's 500).

    llama-server reports a KV-pool overflow (``--parallel`` sequences sharing
    ``--ctx-size``) as HTTP 500 ``Context size has been exceeded``.  That is a
    capacity condition the caller can act on, not a crashed upstream, so it is
    surfaced as a 400 (#2786).  The 500 body carries no ``n_ctx`` or prompt
    token count, so ``details`` names only the upstream.
    """

    code = "context.exceeded"
    status = 400


class DispatcherPoolExhausted(DispatchError):
    """hal0's own upstream connection pool had no free connection in time.

    ``httpx.PoolTimeout`` on the dispatcher client: every pooled connection
    was busy for the whole pool deadline, so the request never left hal0.
    That is local back-pressure, not an upstream fault — a retryable 503
    whose ``details.retry_after_s`` the error middleware promotes to a
    ``Retry-After`` header (#2282).
    """

    code = "dispatch.pool_exhausted"
    status = 503


class AdmissionQueueTimeout(DispatchError):
    """A request waited too long in a slot's serial admission queue.

    Slots with ``[slot].max_inflight`` set (hal0.dispatcher.admission) serve
    one request at a time (FastFlowLM's NPU constraint); a request that
    doesn't get a turn within ``[dispatcher].admission_wait_timeout_s`` gets
    this instead of hanging forever behind a busy or stuck backend. Carries
    ``retry_after_s`` in ``details`` so the error middleware sets
    ``Retry-After``, same convention as :class:`DispatcherPoolExhausted`.
    """

    code = "dispatch.admission_timeout"
    status = 503


class SlotLoading(DispatchError):
    """The target slot is mid-swap — model is starting/loading/unloading.

    Raised by ``Dispatcher.forward`` before attempting the HTTP forward
    when the slot is in any non-ready state.  Without this gate, requests
    in the swap window either ConnectError (port not bound) → 502, or the
    inner llama-server returns its own raw 503 ("still loading the
    model"), leaving clients with a 5xx and no Retry-After hint.

    The envelope carries a ``progress`` block under ``details`` so the
    dashboard can render a "model loading…" chip instead of a generic
    error, and ``retry_after_s`` so OpenAI-compatible SDKs back off
    correctly (the error middleware promotes it to a real HTTP header).
    """

    code = "slot.loading"
    status = 503


class SlotLoadFailed(DispatchError):
    """The target slot encountered a hard load failure (``SlotState.ERROR``).

    Raised by ``Dispatcher._check_slot_ready_for_dispatch`` when the slot
    is in the terminal ``ERROR`` state rather than a transient loading
    state.  Unlike :class:`SlotLoading`, this error is **non-retryable**:
    the slot will not recover on its own, so clients must not retry.

    Deliberately carries no ``retry_after_s`` in ``details`` so the error
    middleware never emits a ``Retry-After`` header.  Status 502 (Bad
    Gateway) signals a hard backend failure distinct from the 503 +
    Retry-After that a loading slot emits.
    """

    code = "slot.load_failed"
    status = 502


# NOTE: ``LegacyResolutionFailed`` (raised by the capability/path Step 4) now
# lives in ``hal0.dispatcher._capability_resolve`` and is imported + re-exported
# above (finding DR-12).


# ── UpstreamCall ──────────────────────────────────────────────────────────────


@dataclass
class UpstreamCall:
    """A fully-resolved routing decision ready to be forwarded.

    Mirrors the shape in haloai ``lib/dispatcher.py``, adapted for hal0's
    typed :class:`Upstream` model.
    """

    upstream_name: str
    """Name of the selected upstream (slot name or remote provider id)."""

    target_url: str
    """Fully-qualified URL to forward the request to, including path."""

    headers: dict[str, str] = field(default_factory=dict)
    """Auth and content headers to inject before forwarding."""

    body: bytes = b""
    """Re-encoded request body (may differ from original if model was remapped)."""

    streaming: bool = False
    """Whether the upstream response should be streamed."""

    method: str = "POST"
    """HTTP method to use when forwarding."""

    resolved_model: str = ""
    """Model identifier as the upstream expects it (may differ from requested_model)."""

    requested_model: str = ""
    """Original model field from the client request body."""

    resolution_path: str = ""
    """Debug breadcrumb describing how this routing decision was made.

    Examples: ``registry``, ``passthrough:openrouter``,
    ``passthrough-prefetched:anthropic``, ``legacy_slot:primary``.
    """

    substituted: bool = False
    """True when resolution rewrote the request's model to the one the slot serves.

    The registry's slot-as-truth remap does this when the bound slot no longer
    advertises the requested id. :func:`guard_model_substitution` reads it
    (#4017). Unreachable with today's registry: ``SqliteModelRegistry.route_for``
    answers a stored ``upstream_url`` that nothing in hal0 writes, so the
    registry step never routes, and the substitutions the guard sees come from
    capability routing.
    """

    slot_name: str = ""
    """Local slot name when the upstream is ``kind=slot``, empty otherwise.

    ``Dispatcher.forward`` wraps the HTTP round-trip in
    :meth:`SlotManager.serving` for the duration of the request when this
    is non-empty, so the slot moves READY/IDLE → SERVING → READY around
    each /v1 call.  Remote upstreams (OpenAI, OpenRouter, …) leave this
    empty — they have no local slot to mark.
    """

    container_slot_name: str = ""
    """Slot name when the upstream is a container-backed ``kind=remote`` entry.

    Set by ``_container_slot_name_of`` when the remote upstream carries a
    ``slot_name`` marker (written by ``SlotManager._register_container_upstream``).
    Non-empty triggers a live readiness preflight in ``Dispatcher.forward()``
    (systemctl is-active + /health probe) *before* forwarding so that a
    down or still-starting container returns a structured ``slot.loading``
    503 instead of a raw 502 ConnectError.

    Deliberately separate from ``slot_name`` — container remotes must NOT
    enter the ``_ensure_slot_loaded_backend_aware`` path (no auto-load).
    They DO enter ``_forward_with_serving`` so the slot transitions
    READY → SERVING → READY around each request and ``last_used_at`` is
    bumped correctly (#746).
    """

    latency_ms: float = 0.0
    """Time spent in routing logic (not including the upstream round-trip)."""

    read_timeout_s: float | None = None
    """Per-request non-streaming read timeout from the route layer (#3347), or
    ``None`` for the dispatcher default. Only ever lengthens
    ``[dispatcher].direct_read_timeout_s`` (see :meth:`Dispatcher._forward_direct`).
    Admission queue wait (hal0.dispatcher.admission) happens before this
    clock starts, so it is never counted against it."""

    read_timeout_key: str = ""
    """The config key that set :attr:`read_timeout_s` (#3471).

    The dispatcher names it in the 504 body, so the operator is sent to the
    knob that produced the deadline — ``[memory.graph].llm_timeout_s`` for a
    ``hal0/memory`` request — and not to ``[dispatcher].direct_read_timeout_s``,
    which did not set it. Empty when the deadline is the dispatcher's own."""

    priority: int = 1
    """Admission priority (hal0.dispatcher.admission.PRIORITY_*).

    Only consulted for slots with ``[slot].max_inflight`` set; ignored
    otherwise. ``PRIORITY_DECISION`` (0) for ``POST /v1/systemone``,
    ``PRIORITY_DEFAULT`` (1, the dataclass default) for everything else."""


# ── Hook protocols (cross-subtree stubs) ──────────────────────────────────────
#
# `cached_models`, `is_online`, and `fetch_models` are owned by Agent J's
# upstreams subtree.  Until that lands, the Dispatcher accepts them as
# injectable callables and falls back to safe defaults (empty cache,
# best-effort fetch via UpstreamRegistry.fetch_models()).  This keeps the
# Dispatcher testable in isolation while preserving the haloai algorithm.

CachedModelsFn = Callable[[str], list[str]]
"""Return the cached /v1/models list for an upstream by name (may be empty)."""

IsOnlineFn = Callable[[Upstream], Awaitable[bool]]
"""Async predicate: is this upstream reachable right now?"""

FetchModelsFn = Callable[[Upstream], Awaitable[list[str]]]
"""Async fetcher: pull /v1/models from the upstream, updating its cache."""


def _default_cached_models(_name: str) -> list[str]:
    # NOTE: until Agent J wires the cache, every cache lookup is empty so
    # passthrough never short-circuits.  Cold-cache prefetch still triggers.
    return []


async def _default_is_online(_upstream: Upstream) -> bool:
    # NOTE: pessimistic default — Agent J's health probe will replace this.
    return False


async def _default_fetch_models(_upstream: Upstream) -> list[str]:
    return []


# ── Dispatcher ────────────────────────────────────────────────────────────────


class Dispatcher:
    """Routes incoming OpenAI-compatible requests to an upstream or slot.

    Instantiated once in the API lifespan and injected via FastAPI
    ``Depends()``.  Thread/async-safe: all state is either immutable or
    confined to per-call locals / asyncio primitives.

    Dependencies are constructor-injected so unit tests can mock them
    cleanly:

    Args:
        upstream_registry:  Registry of routing targets.
        model_registry:     Source of truth for model→upstream bindings.
        prefetch_timeout_s: Cold-cache prefetch fanout timeout
                            (PLAN.md §5 Tier 2 — was hardcoded 4s, now 8s).
        direct_read_timeout_s: Non-streaming upstream read timeout in seconds.
                            Configurable via [dispatcher].direct_read_timeout_s.
        stream_total_timeout_s: Max wall-clock duration of a relayed stream
                            before the stall guard cuts it off (#1893).
                            ``0`` disables the bound.
        stream_idle_timeout_s: Max gap between two upstream chunks before the
                            stall guard cuts the stream off.  ``0`` disables.
        prefetch_parallel_cap: Max concurrent cold-prefetch legs
                            ([dispatcher].prefetch_parallel_cap, default 4).
        cached_models:      Returns the cached /v1/models for an upstream.
        is_online:          Health probe predicate.
        fetch_models:       Async /v1/models fetcher.
        single_flight:      Coalescing group for prefetch fanouts (Tier 3).
    """

    def __init__(
        self,
        upstream_registry: UpstreamRegistry | None = None,
        model_registry: ModelRegistry | None = None,
        *,
        prefetch_timeout_s: float = 8.0,  # TIER2 — configurable (was hardcoded 4s)
        direct_read_timeout_s: float = _DIRECT_READ_TIMEOUT_S,
        stream_total_timeout_s: float = _STREAM_TOTAL_TIMEOUT_S,
        stream_idle_timeout_s: float = _STREAM_IDLE_TIMEOUT_S,
        prefetch_parallel_cap: int = 4,  # max concurrent cold-prefetch legs
        cached_models: CachedModelsFn | None = None,
        is_online: IsOnlineFn | None = None,
        fetch_models: FetchModelsFn | None = None,
        single_flight: SingleFlightGroup | None = None,
        http_client: httpx.AsyncClient | None = None,
        slot_manager: SlotManager | None = None,
        admission_wait_timeout_s: float = 1800.0,
    ) -> None:
        self._upstreams = upstream_registry or UpstreamRegistry()
        self._models = model_registry
        # TIER2 — prefetch timeout is configurable.  Default 8s (haloai had 4s).
        self.prefetch_timeout_s: float = prefetch_timeout_s
        # Cap on concurrent cold-prefetch legs ([dispatcher].prefetch_parallel_cap).
        self._prefetch_parallel_cap: int = max(1, int(prefetch_parallel_cap))
        self._cached_models: CachedModelsFn = cached_models or _default_cached_models
        self._is_online: IsOnlineFn = is_online or _default_is_online
        self._fetch_models: FetchModelsFn = fetch_models or _default_fetch_models
        # TIER3 — every cold-cache prefetch goes through this group.
        self._single_flight: SingleFlightGroup = single_flight or SingleFlightGroup()
        # Shared HTTP client for forward().  Lazy-init so unit tests that
        # only exercise dispatch() don't open sockets.
        self._http_client: httpx.AsyncClient | None = http_client
        self._owns_http_client: bool = http_client is None
        # Non-streaming read timeout — configurable via TOML (default 300s).
        self._direct_read_timeout_s: float = direct_read_timeout_s
        # Streaming stall guard bounds (#1893) — configurable via TOML.
        # Negative is coerced to 0 ("disabled") so a bad value can never make
        # every stream cut off instantly.
        self._stream_total_timeout_s: float = max(0.0, stream_total_timeout_s)
        self._stream_idle_timeout_s: float = max(0.0, stream_idle_timeout_s)
        # SlotManager — when supplied, forward() wraps slot-kind calls in
        # SlotManager.serving() so the slot transitions READY/IDLE →
        # SERVING → READY around each /v1 request (task #10 SERVING).
        # Optional so unit tests that only exercise dispatch() can omit it.
        self._slot_manager: SlotManager | None = slot_manager
        # hal0.dispatcher.admission — only slots with [slot].max_inflight
        # configured ever enter the queue; everything else is unaffected.
        self._admission_wait_timeout_s: float = admission_wait_timeout_s
        self._admission = _ADMISSION_REGISTRY

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client is None:
            # Short connect/write/pool; read capped at _direct_read_timeout_s.
            # httpx applies ``read`` to *every* body read, streaming included —
            # streaming requests therefore override it per-request in
            # _forward_streaming so the stall guard owns the bound (#1893).
            # Connection limits match registry.py to prevent pool starvation
            # under sustained slow-upstream load (#415).
            #
            # This one client serves both local slots (loopback) and remote
            # providers. async_client mounts loopback on a direct transport
            # with these same limits, so a slot request never reaches
            # HTTP(S)_PROXY / ALL_PROXY, prompt and all, while remote
            # providers keep the proxy environment (#2585).
            self._http_client = async_client(
                timeout=httpx.Timeout(
                    connect=5.0,
                    read=self._direct_read_timeout_s,
                    write=10.0,
                    pool=_DISPATCHER_POOL_TIMEOUT_S,
                ),
                limits=httpx.Limits(
                    max_connections=_DISPATCHER_MAX_CONNECTIONS,
                    max_keepalive_connections=_DISPATCHER_MAX_KEEPALIVE,
                ),
                follow_redirects=False,
            )
        return self._http_client

    async def aclose(self) -> None:
        """Close the shared httpx client.  Safe to call multiple times."""
        if self._http_client is not None and self._owns_http_client:
            await self._http_client.aclose()
            self._http_client = None

    # ── public API ────────────────────────────────────────────────────────

    async def dispatch(
        self,
        request: Request,
        body: dict[str, Any] | None = None,
    ) -> UpstreamCall:
        """Resolve a request to an :class:`UpstreamCall`.

        Args:
            request: The incoming FastAPI Request object.
            body:    Parsed JSON body dict.  If None, the body is read
                     from ``request.body()`` internally.

        Returns:
            A populated :class:`UpstreamCall` ready for forwarding.

        Raises:
            NoRouteFound: No upstream could serve the request.
            UnknownUpstream: Registry pointed at a non-existent upstream.
            RegistryLoadFailed: Reading the registry raised.
            CapabilityMismatch: The request resolved to a capability-only
                slot (embed/rerank/tts/img) that structurally cannot serve
                its chat/completions-shaped path (#1894).
        """
        call = await self._resolve(request, body)
        # ── Capability-mismatch choke point (#1894) ──────────────────────
        # Every resolution branch above (container preemption, registry,
        # warm-cache passthrough, cold-prefetch passthrough, capability/path
        # routing) converges here, so the gate covers all of them at once: a
        # chat/completions-shaped request that resolved to an embed/rerank/
        # tts/img slot gets a typed 409 BEFORE any upstream call, instead of
        # forward()'s verbatim passthrough leaking that server's raw 500.
        # When nothing resolves (embed offline / fresh install), _resolve
        # already raised the documented clean dispatch.no_route 404 — the
        # gate never sees it, so that contract is preserved untouched.
        # Both gates key on the resolved slot's declared type (#3807), so a
        # custom-named capability slot is gated like the stock one.
        slot_cfg = await self._resolved_slot_cfg(request.url.path, call)
        try:
            guard_capability_mismatch(
                call.slot_name or call.container_slot_name,
                request.url.path,
                slot_type=slot_type_of(slot_cfg),
                model=call.requested_model or call.resolved_model,
                resolution_path=call.resolution_path,
            )
            # Reverse direction (#2672, #3807): embeddings/rerank landing on a
            # chat slot or on a capability slot that cannot serve them.
            guard_chat_slot_capability(
                slot_cfg,
                request.url.path,
                model=call.requested_model or call.resolved_model,
                resolution_path=call.resolution_path,
            )
        except Hal0Error as exc:
            log.warning(
                "dispatch.capability_mismatch",
                model=call.requested_model or call.resolved_model,
                slot=call.slot_name or call.container_slot_name,
                path=request.url.path,
                resolution_path=call.resolution_path,
                error=exc.message,
            )
            # Resolution DID complete before the gate fired — expose the
            # resolved call on the exception so the metrics seam
            # (RequestSeam.record_error) can attribute the failed request
            # to its slot/model instead of writing a null-attributed row.
            exc.upstream_call = call  # type: ignore[attr-defined]
            raise
        # ── Model substitution choke point (#4017) ───────────────────────
        # After the capability gates: never another model's answer for an
        # embeddings or transcription request, and none at all for any other
        # request when the operator set [dispatcher].unknown_model = "error".
        if not any(frag in request.url.path for frag in (*_TTS_PATHS, *_IMAGE_PATHS)):
            # Speech and image requests are not judged by name: kokoro answers
            # any voice name, and images resolve their own model ids.
            slot = call.slot_name or call.container_slot_name
            try:
                guard_model_substitution(
                    path=request.url.path,
                    requested=call.requested_model,
                    slot=slot,
                    slot_cfg=slot_cfg,
                    served={*self._cached_models(call.upstream_name), slot_model_id(slot_cfg)},
                    substituted=call.substituted,
                    lane_slot=lane_slot_pin(request) or "",
                    unknown_model=_unknown_model_setting(request),
                    resolution_path=call.resolution_path,
                )
            except Hal0Error as exc:
                log.warning(
                    "dispatch.model_not_served",
                    model=call.requested_model,
                    slot=slot,
                    path=request.url.path,
                    resolution_path=call.resolution_path,
                    reason=exc.details.get("reason"),
                )
                exc.upstream_call = call  # type: ignore[attr-defined]
                raise
        call.read_timeout_s = read_timeout_override(request)
        call.read_timeout_key = read_timeout_key(request)
        return call

    def _pinned_owner(self, model_id: str) -> Upstream | None:
        """First pinned upstream whose ``owned_models`` holds ``model_id``.

        Only ``owned_models`` confers ownership. An id that is merely in the
        upstream's models cache (a Hermes ``model_routes`` alias, say) resolves
        by the normal ladder, so it can never shadow a slot binding or loop a
        request back into the upstream that made it. A disabled pinned
        upstream still owns its ids: disabling it must not let the id fall
        through to another lane.
        """
        for upstream in self._upstreams.list():
            if getattr(upstream, "pinned", False) and model_id in upstream.owned_models:
                return upstream
        return None

    async def _resolve(
        self,
        request: Request,
        body: dict[str, Any] | None = None,
    ) -> UpstreamCall:
        """Run the resolution ladder (Steps 0-4) — see :meth:`dispatch`."""
        t0 = time.monotonic()
        if body is None:
            try:
                body = await request.json()
            except Exception:
                body = {}
        body = body or {}
        path = request.url.path
        method = request.method

        original_model = ""
        raw_model = body.get("model")
        if isinstance(raw_model, str):
            original_model = raw_model.strip()
        model_id = original_model or self._default_for_path(path)
        streaming = bool(body.get("stream"))
        # The ``hal0/<slot>`` lane the caller named, if the route layer resolved
        # one (#1418). The alias rewrite reduces the lane to a bare model id, so
        # without this the dispatcher cannot tell which of two slots sharing that
        # id the request actually asked for.
        lane_slot = lane_slot_pin(request)

        # Pinned ownership is decided first: an owned id never goes to a
        # container slot that happens to advertise the same id (Step 0b).
        owner = self._pinned_owner(model_id)

        # ── Step 0: container-slot preemption ────────────────────────────
        # A loaded container slot (kind="remote" + slot_name) is the
        # authoritative server for the models it advertises, and must win
        # over a stale/generic registry binding for the same id (cutover
        # #662). Only fires on a warm cache hit for a container remote.
        # Health-ordered (#1418): with two container slots advertising one
        # model, the live one wins over an ERROR-parked sibling.
        for upstream in self._upstreams_in_priority_order(lane_slot) if owner is None else ():
            if _container_slot_name_of(upstream) and model_id in self._cached_models(upstream.name):
                call = UpstreamCall(
                    upstream_name=upstream.name,
                    target_url=_resolve_target_url(upstream, path),
                    headers=self._build_headers(request, upstream),
                    body=_remap_model(body, model_id),
                    streaming=streaming,
                    method=method,
                    resolved_model=model_id,
                    requested_model=original_model,
                    resolution_path=f"container:{upstream.name}",
                    slot_name=_slot_name_of(upstream),
                    container_slot_name=_container_slot_name_of(upstream),
                )
                self._log_decision(call, t0, cache_state="warm")
                return call

        # ── Step 0b: pinned upstream ownership ───────────────────────────
        # A pinned upstream owns its ``owned_models`` ids: route there or fail
        # loudly, never fall through to the registry / capability ladder (which
        # would land on the agent slot). The cache only decides live vs. not
        # advertised below; it never confers ownership.
        if owner is not None:
            if getattr(owner, "enabled", True) is False:
                raise UpstreamUnavailable(
                    f"model {model_id!r} is owned by upstream {owner.name!r}, which is disabled",
                    details={"model": model_id, "upstream": owner.name, "disabled": True},
                )
            cache_state = "warm"
            if model_id not in self._cached_models(owner.name):
                try:
                    await self._single_flight.do(
                        f"prefetch:{owner.name}", self._fetch_models, owner
                    )
                except Exception as exc:  # TIER1 — log, then fail below
                    log.warning(
                        "dispatch.pinned_fetch_failed",
                        upstream=owner.name,
                        model=model_id,
                        error=str(exc),
                    )
                    cache_state = "fetch_failed"
                    fetch_error = True
                else:
                    cache_state = "fetched"
                    fetch_error = False
                cached = self._cached_models(owner.name)
                if model_id not in cached:
                    if fetch_error:
                        raise UpstreamUnavailable(
                            f"model {model_id!r} is served only by upstream "
                            f"{owner.name!r}, which is offline",
                            details={"model": model_id, "upstream": owner.name},
                        )
                    raise UpstreamUnavailable(
                        f"model {model_id!r} is owned by upstream {owner.name!r}, "
                        "which is up but does not advertise it",
                        details={
                            "model": model_id,
                            "upstream": owner.name,
                            "advertised": list(cached),
                        },
                    )
            call = UpstreamCall(
                upstream_name=owner.name,
                target_url=_resolve_target_url(owner, path),
                headers=self._build_headers(request, owner),
                body=_remap_model(body, model_id),
                streaming=streaming,
                method=method,
                resolved_model=model_id,
                requested_model=original_model,
                resolution_path=f"pinned:{owner.name}",
                slot_name=_slot_name_of(owner),
                container_slot_name=_container_slot_name_of(owner),
            )
            self._log_decision(call, t0, cache_state=cache_state)
            return call

        # ── Step 1: registry lookup ──────────────────────────────────────
        registry_entry = self._registry_route_for(model_id)
        if registry_entry is not None:
            upstream_name, upstream_model = registry_entry
            upstream = self._upstreams.get(upstream_name)
            if upstream is not None and not getattr(upstream, "enabled", True):
                # Operator kill-switch: a disabled upstream behaves like an
                # offline one — fall through rather than erroring.
                log.info(
                    "registry binding disabled; falling through",
                    upstream=upstream.name,
                    model=model_id,
                )
                upstream = None
                registry_entry = None
            if registry_entry is not None and upstream is None:
                # Explicit binding to a missing upstream — config error, not a
                # silent fallthrough.  Mirrors haloai's UnknownUpstream raise.
                raise UnknownUpstream(
                    f"model {model_id!r} maps to upstream {upstream_name!r} "
                    f"which is not registered in upstreams.toml",
                    details={"model": model_id, "upstream": upstream_name},
                )

        if registry_entry is not None:
            upstream_name, upstream_model = registry_entry
            upstream = self._upstreams.get(upstream_name)
            assert upstream is not None  # guarded by the resolution block above
            advertised = self._cached_models(upstream.name)
            online = bool(advertised) or await self._is_online(upstream)
            if not online and upstream.kind == "slot":
                # Slot caches can be cold even when healthy.  Try one fresh
                # fetch before declaring it offline.
                try:
                    await self._fetch_models(upstream)
                    advertised = self._cached_models(upstream.name)
                    online = bool(advertised)
                except Exception as exc:  # TIER1 — log, don't swallow silently
                    log.warning(
                        "registry-bound slot fetch failed",
                        upstream=upstream.name,
                        model=model_id,
                        error=str(exc),
                    )

            if online and self._outranked_by_a_healthier_slot(upstream, model_id, lane_slot):
                # #1418: the binding is stale-by-health. Two slots can advertise
                # one model id; committing to the bound one because it is
                # "online" sent every request for that model at an ERROR-parked
                # slot (whose next load could only fail again — a hard
                # ``slot.load_failed`` 502) while its healthy sibling was
                # already generating. Fall through to the health-ordered
                # passthrough step rather than to the readiness gate.
                log.info(
                    "registry binding outranked by a healthier slot; falling through",
                    upstream=upstream.name,
                    model=model_id,
                    lane_slot=lane_slot or None,
                )
            elif online:
                # Slot-as-truth body remap: if the requested model id isn't
                # in the slot's advertised set, rewrite to what the slot
                # actually has loaded (required for strict backends like vLLM).
                effective_body = body
                resolved = upstream_model
                substituted = False
                if advertised and model_id not in advertised:
                    actual = next(iter(advertised))
                    effective_body = {**body, "model": actual}
                    resolved = actual
                    substituted = True
                call = UpstreamCall(
                    upstream_name=upstream.name,
                    target_url=_resolve_target_url(upstream, path),
                    headers=self._build_headers(request, upstream),
                    body=json.dumps(effective_body).encode("utf-8"),
                    streaming=streaming,
                    method=method,
                    resolved_model=resolved,
                    requested_model=original_model,
                    resolution_path="registry",
                    substituted=substituted,
                    slot_name=_slot_name_of(upstream),
                    container_slot_name=_container_slot_name_of(upstream),
                )
                self._log_decision(call, t0, cache_state="warm" if advertised else "probed")
                return call
            else:
                # Registry-bound slot offline → fall through.
                log.info(
                    "registry binding offline; falling through",
                    upstream=upstream.name,
                    model=model_id,
                )

        # ── Step 1b: curated-upstream catalog ────────────────────────────
        # A curated upstream serves only the models its operator enabled, read
        # from stored rows (never the network). An enabled row routes here,
        # after container preemption, pinned ownership and registry binding (a
        # local model wins). ModelAmbiguous propagates at once. A "not enabled"
        # answer is held back as ``not_enabled`` and raised only if the steps
        # below route nothing (see the check before Step 4). An upstream outside
        # the catalog (slot, uncurated remote, agent-managed) whose warm cache
        # holds the exact string skips this step, so an existing row keeps
        # routing as before.
        not_enabled: NotEnabled | None = None
        if not self._held_by_a_non_catalog_upstream(model_id, lane_slot):
            resolved = resolve_requested_model(
                model_id, self._upstreams_in_priority_order(lane_slot)
            )
            if isinstance(resolved, NotEnabled):
                not_enabled = resolved
            elif isinstance(resolved, Resolved):
                upstream = resolved.upstream
                call = UpstreamCall(
                    upstream_name=upstream.name,
                    target_url=_resolve_target_url(upstream, path),
                    headers=self._build_headers(request, upstream),
                    body=_remap_model(body, resolved.model_id),
                    streaming=streaming,
                    method=method,
                    resolved_model=resolved.model_id,
                    requested_model=original_model,
                    resolution_path=f"catalog:{upstream.name}",
                    slot_name=_slot_name_of(upstream),
                    container_slot_name=_container_slot_name_of(upstream),
                )
                self._log_decision(call, t0, cache_state="catalog")
                return call

        # ── Step 2: passthrough on warm caches ───────────────────────────
        # Backend-aware loading for slot-backed models is handled at the
        # route layer before dispatch (#430), independent of which upstream
        # wins here.
        for upstream in self._upstreams_in_priority_order(lane_slot):
            if participates(upstream):
                continue  # curated: the catalog step above is its only way in
            if model_id in self._cached_models(upstream.name):
                call = UpstreamCall(
                    upstream_name=upstream.name,
                    target_url=_resolve_target_url(upstream, path),
                    headers=self._build_headers(request, upstream),
                    body=_remap_model(body, model_id),
                    streaming=streaming,
                    method=method,
                    resolved_model=model_id,
                    requested_model=original_model,
                    resolution_path=f"passthrough:{upstream.name}",
                    slot_name=_slot_name_of(upstream),
                    container_slot_name=_container_slot_name_of(upstream),
                )
                self._log_decision(call, t0, cache_state="warm")
                return call

        # ── Step 3: cold-cache prefetch ──────────────────────────────────
        cold_remotes = [
            u
            for u in self._upstreams_in_priority_order(lane_slot)
            if u.kind == "remote" and not participates(u) and not self._cached_models(u.name)
        ]
        if cold_remotes:
            await self._cold_prefetch(cold_remotes)  # TIER2 + TIER3
            for upstream in self._upstreams_in_priority_order(lane_slot):
                if participates(upstream):
                    continue
                if model_id in self._cached_models(upstream.name):
                    call = UpstreamCall(
                        upstream_name=upstream.name,
                        target_url=_resolve_target_url(upstream, path),
                        headers=self._build_headers(request, upstream),
                        body=_remap_model(body, model_id),
                        streaming=streaming,
                        method=method,
                        resolved_model=model_id,
                        requested_model=original_model,
                        resolution_path=f"passthrough-prefetched:{upstream.name}",
                        slot_name=_slot_name_of(upstream),
                        container_slot_name=_container_slot_name_of(upstream),
                    )
                    self._log_decision(call, t0, cache_state="prefetched")
                    return call

        # ── #2919: an upstream-only request stops here ───────────────────
        # The memory engine's ``hal0/memory`` alias was rewritten to a bare
        # upstream model id and marked upstream-only at the route layer. No
        # remote advertises it right now (cold cache, provider offline, id
        # typo), and the step-4 heuristics below would land it on the agent
        # anchor or — for an ``a:b`` id — the flm slot: memory extraction
        # silently running on the operator's chat lane. Fail loudly instead.
        if upstream_only_model(request):
            raise UpstreamUnavailable(
                f"model {model_id!r} is the memory engine's upstream target and no "
                "configured upstream advertises it right now",
                details={"model": model_id, "upstream_only": True},
            )

        # ── Step 1b, deferred: a curated "not enabled" ───────────────────
        # Nothing above routed the request. A ``provider/model`` the caller
        # named is a 404 now. A bare id is too, unless the local heuristics
        # below route by path (embeddings, rerank, speech, transcription,
        # images) or the id is a hal0 alias such as ``tts-1``: those reach
        # the local slot as they would with no curated provider at all.
        if not_enabled is not None and (
            not_enabled.canonical or not _local_heuristics_own(path, model_id)
        ):
            raise not_enabled.error

        # ── Step 4: capability/path routing ──────────────────────────────
        try:  # TIER1 — narrow exception handling; log + re-raise typed errors
            slot_upstream = resolve_by_capability(
                path,
                body,
                self._upstreams,
                tts_slot=await self._tts_slot_for(path, original_model),
                embed_slot=await self._embed_slot_for(path, original_model),
            )
        except LegacyResolutionFailed as exc:
            # Bubble the typed error up after logging the decision point.
            log.warning(
                "capability routing exhausted",
                model=model_id,
                path=path,
                error=exc.message,
            )
            message = (
                f"model {model_id!r} not found in registry, no upstream advertised it, "
                f"and legacy slot resolution failed"
            )
            details: dict[str, Any] = {
                "model": model_id,
                "path": path,
                "legacy_error": exc.message,
            }
            broken = self._broken_slot_detail(exc)
            if broken is not None:
                # #3502: the slot capability routing picked is in ERROR (an
                # admission refusal, a crashed load). Name it, its state and
                # its load error, in the SlotLoadFailed vocabulary, instead of
                # a "not found" that reads like a caller typo.
                slot = broken["slot"]
                message = (
                    f"capability routing selected slot {slot!r}, which is in "
                    f"{broken['state']}: {broken['load_error'] or 'no load error recorded'}"
                )
                details.update(broken)
            elif self._named_unknown_at_anchor(exc, path, original_model, lane_slot):
                # #4395: the request named a model nothing serves and ended at
                # the anchor fallback with no anchor registered. Say the name
                # is unknown instead of talking about a slot the client never
                # asked for. Routing is unchanged: the name never wakes the
                # anchor.
                message = (
                    f"model {original_model!r} is unknown: no slot or upstream serves it. "
                    f"To use the default model, omit `model` or send "
                    f"`hal0/{_DEFAULT_MODEL}`"
                )
                details["unknown_model"] = True
            raise NoRouteFound(message, details=details) from exc
        except Hal0Error:
            # Typed errors are caller-meaningful: re-raise unchanged.
            raise
        except Exception as exc:  # TIER1 — was: silent swallow at haloai dispatcher.py:291
            log.warning(
                "legacy fallback raised unexpectedly",
                model=model_id,
                path=path,
                error=str(exc),
                error_type=type(exc).__name__,
            )
            raise NoRouteFound(
                f"model {model_id!r}: legacy slot resolution raised {type(exc).__name__}",
                details={"model": model_id, "path": path, "error": str(exc)},
            ) from exc

        # #2663: llama-server's embeddings and rerank handlers echo the request's
        # ``model`` back, so forwarding the client's label would name a model
        # that never answered. Name the slot's one advertised model instead, as
        # the registry path does; with none or several there is nothing to name.
        serving_model = original_model
        if any(frag in path for frag in (*_EMBED_PATHS, *_RERANK_PATHS)):
            advertised = self._cached_models(slot_upstream.name)
            if len(advertised) == 1:
                serving_model = advertised[0]
        call = UpstreamCall(
            upstream_name=slot_upstream.name,
            target_url=_join_url(slot_upstream.url, path),
            headers=self._build_headers(request, slot_upstream),
            body=_remap_model(body, serving_model),
            streaming=streaming,
            method=method,
            resolved_model=serving_model or model_id,
            requested_model=original_model,
            resolution_path=f"legacy_slot:{slot_upstream.name}",
            slot_name=_slot_name_of(slot_upstream),
            container_slot_name=_container_slot_name_of(slot_upstream),
        )
        self._log_decision(call, t0, cache_state="legacy")
        return call

    async def forward(self, call: UpstreamCall) -> Response:
        """Execute the HTTP forward and return a FastAPI Response.

        Two paths:

        - **Streaming** (``call.streaming``): returns a
          :class:`StreamingResponse` that pipes the upstream's chunks
          straight to the client.  Suitable for SSE
          (``text/event-stream``) and raw binary (e.g. Kokoro's
          ``audio/wav``).
        - **Non-streaming**: reads the full upstream body and returns a
          :class:`Response` with the same status code and content.

        Upstream non-2xx responses are passed through verbatim so the
        client sees the upstream's error envelope (matters for
        OpenAI-compat error shapes).  Network-level failures (timeout,
        connection refused, DNS) raise :class:`UpstreamUnavailable` so
        the error middleware emits a structured ``dispatch.upstream_unavailable``
        envelope.

        Slot upstreams (``call.slot_name`` set) are wrapped in
        :meth:`SlotManager.serving` so the slot moves READY/IDLE →
        SERVING → READY around the request.  For streaming responses the
        context is held open until the iterator drains, so SERVING is
        only released after the stream closes (task #10 SERVING).

        Mirrors haloai ``lib/dispatcher.py``'s ``_forward_direct`` and
        ``_forward_streaming`` (PLAN.md §3).
        """
        if self._slot_manager is not None and (call.slot_name or call.container_slot_name):
            # Phase D (spec §7): exclusive-GPU image-mode guard. Fires
            # BEFORE the lazy-load + readiness gates so an llm-group slot
            # refused during image mode surfaces the gpu.image_mode 503
            # envelope (with its own Retry-After) instead of slot.loading —
            # and so the backend-aware lazy-load below can never pull an
            # LLM model back onto the GPU while the arbiter holds it for
            # the img slot. An LLM request that finds image mode idle first
            # ends it and waits for the reload (_make_room_for_llm). That await
            # sits before the guard, so the guard → enter_dispatch pair below
            # stays await-free (DR-2).
            await self._make_room_for_llm(call)
            try:
                self._guard_gpu_image_mode(call)
            finally:
                # Same synchronous step as the ticket below: a switch waiting
                # on this request's demand lease sees the ticket next.
                self._release_demand_lease()
            # DR-2: take a dispatch ticket SYNCHRONOUSLY here — right after the
            # guard, BEFORE the first await below — so the arbiter's drain sees
            # any request that has passed the image-mode guard even in the
            # window before ``serving()`` increments its own counter. Because
            # both guard_dispatch and enter_dispatch are sync, no other task
            # (incl. ensure_img, which persists IMG mode before draining) can
            # interleave between the guard read and the ticket take. The ticket
            # is released on EVERY exit path via the try/finally. getattr keeps
            # light test stand-ins that don't model the ticket surface working
            # (mirrors the arbiter getattr opt-out above); the real SlotManager
            # always exposes enter_dispatch/exit_dispatch.
            effective_slot = call.slot_name or call.container_slot_name
            enter_dispatch = getattr(self._slot_manager, "enter_dispatch", None)
            exit_dispatch = getattr(self._slot_manager, "exit_dispatch", None)
            if enter_dispatch is not None:
                enter_dispatch(effective_slot)
            try:
                async with self._admission_for(effective_slot, call.priority):
                    if call.slot_name:
                        # B1: backend-aware lazy-load. On a cold miss we
                        # kick SlotManager.load(slot_name) FIRST so the slot's
                        # declared device/profile drives the load, then gate on
                        # readiness.
                        await self._ensure_slot_loaded_backend_aware(call)
                        # Swap-window gate: refuse to forward if the slot is
                        # loading. Without this, requests hit a dead port (502) or a
                        # still-loading llama-server (raw 503 with no Retry-After).
                        self._check_slot_ready_for_dispatch(call)
                        return await self._forward_with_serving(call)
                    # Container-slot readiness gate (#656): container slots register
                    # as kind="remote" upstreams so slot_name is empty above and the
                    # slot-kind gate never fires.  We probe the container directly
                    # (systemctl is-active + /health) before forwarding so the
                    # client gets a structured slot.loading 503 with Retry-After
                    # instead of a raw 502 ConnectError when the container is down
                    # or starting.
                    await self._check_container_slot_ready(call)
                    # Mirror the slot_name branch: wrap the forward in the serving
                    # context so the slot transitions READY → SERVING → READY and
                    # last_used_at is bumped around every request (#746).
                    return await self._forward_with_serving(call)
            except AdmissionTimeout as exc:
                raise AdmissionQueueTimeout(
                    str(exc),
                    details={
                        "retry_after_s": 5.0,
                        "slot": exc.slot_name,
                        "queue_depth": exc.queue_depth,
                        "waited_s": exc.waited_s,
                    },
                ) from exc
            finally:
                if exit_dispatch is not None:
                    exit_dispatch(effective_slot)
        self._release_demand_lease()  # not a slot upstream: nothing to hold the GPU for
        return await self._forward_plain(call)

    def _admission_for(self, slot_name: str, priority: int):
        """Admission context manager for ``slot_name`` (no-op if unconfigured).

        Reads ``max_inflight`` from ``self._slot_manager``'s cached slot
        config via a best-effort sync lookup (``get_config_sync`` if present,
        else an already-populated config cache); if neither is available we
        fall back to configuring nothing, which the registry treats as "no
        cap" (unchanged behavior) rather than guessing.
        """
        max_inflight = self._slot_max_inflight(slot_name)
        self._admission.configure(slot_name, max_inflight)
        return self._admission.acquire(slot_name, priority, self._admission_wait_timeout_s)

    def _slot_max_inflight(self, slot_name: str) -> int | None:
        """Best-effort sync lookup of ``[slot].max_inflight`` for ``slot_name``.

        ``forward()`` is on the hot path and can't await a config read here
        without restructuring the dispatch flow further than this change
        warrants, so this only consults config already cached in-process
        (e.g. ``SlotManager``'s resolved config cache, when one exists). A
        slot whose config hasn't been read yet is treated as uncapped for
        this request — it gets capped on the next request once the config
        is cached, same as any other config-cache warm-up gap elsewhere in
        this module.
        """
        if self._slot_manager is None or not slot_name:
            return None
        effective = getattr(self._slot_manager, "effective_max_inflight", None)
        if callable(effective):
            try:
                cap = effective(slot_name)
                return cap if isinstance(cap, int) else None
            except Exception:  # defensive: never let a cap lookup break forwarding
                return None
        getter = getattr(self._slot_manager, "cached_slot_config", None)
        if getter is None:
            return None
        try:
            cfg = getter(slot_name)
        except Exception:  # defensive: never let a status lookup break forwarding
            return None
        if not cfg:
            return None
        value = (
            cfg.get("max_inflight") if isinstance(cfg, dict) else getattr(cfg, "max_inflight", None)
        )
        return int(value) if value else None

    async def _make_room_for_llm(self, call: UpstreamCall) -> None:
        """Let an llm-group request end an idle image mode before the guard.

        Delegates to :meth:`GpuArbiter.make_room_for_llm`: it waits for any
        render in progress to end, restores the saved LLM set and waits for
        the reload, so the guard below lets the request through instead of a
        503. When pinned, or for any other slot, it returns at once; in LLM
        mode it returns without suspending.

        Stand-ins without ``make_room_for_llm`` opt out via the ``getattr``,
        like :meth:`_guard_gpu_image_mode`.
        """
        arbiter = getattr(self._slot_manager, "arbiter", None)
        make_room = getattr(arbiter, "make_room_for_llm", None)
        if make_room is None:
            return
        await make_room(call.slot_name or call.container_slot_name)

    def _release_demand_lease(self) -> None:
        """Release the demand lease the request holds, if any.

        :meth:`GpuArbiter.make_room_for_llm` leaves a request it waited for
        with a lease that holds off a queued switch into image mode until the
        request has its dispatch ticket. Stand-ins without
        ``release_demand_lease`` opt out via the ``getattr``.
        """
        arbiter = getattr(self._slot_manager, "arbiter", None)
        release = getattr(arbiter, "release_demand_lease", None)
        if release is not None:
            release()

    def _guard_gpu_image_mode(self, call: UpstreamCall) -> None:
        """Refuse llm-group dispatch while the GPU is in exclusive image mode.

        Delegates to :meth:`GpuArbiter.guard_dispatch`, which raises the
        typed ``GpuImageMode`` (503, code ``gpu.image_mode``, details carry
        ``retry_after_s``) for llm-group slots and no-ops for everything
        else (img slot itself, NPU/CPU slots, remote upstreams).
        The error middleware promotes ``retry_after_s`` to a ``Retry-After``
        header exactly like it does for ``SlotLoading`` — no parallel
        plumbing.

        Test stand-ins without an ``arbiter`` attribute opt out via the
        ``getattr`` (the real SlotManager always exposes the lazy property).
        """
        arbiter = getattr(self._slot_manager, "arbiter", None)
        if arbiter is None:
            return
        arbiter.guard_dispatch(call.slot_name or call.container_slot_name)

    async def _ensure_slot_loaded_backend_aware(self, call: UpstreamCall) -> None:
        """Kick a backend-aware load on a cold miss before forwarding.

        B1 — the name-based lazy-load gap. When a request
        resolves to a slot whose model is not loaded, we drive
        ``SlotManager.load(slot_name)`` here so the slot's declared
        device/profile picks the backend.

        Behaviour:
          - Slot already READY/SERVING/IDLE → no-op (model is loaded, fast
            path; no load call).
          - Otherwise → kick ``SlotManager.load(slot_name)`` (awaited so the
            load actually starts and the slot transitions out of OFFLINE).
            Control then returns to ``forward()`` whose
            ``_check_slot_ready_for_dispatch`` raises the typed
            ``SlotLoading`` 503 (with Retry-After) the client retries into —
            by which point the model is loading under the correct backend.

        Never injects into the request body. Load errors are logged and
        swallowed so the subsequent ready-check, not this helper, decides
        the client-facing outcome.
        """
        assert self._slot_manager is not None  # narrowed by forward()
        slot_name = call.slot_name
        # Ready-set: READY | SERVING | IDLE — single source per #696.
        if self._slot_manager.is_ready_for_dispatch(slot_name):
            # Model is already loaded under whatever backend it loaded with;
            # nothing to do. (A declared≠actual drift is surfaced by the
            # status enrichment, not corrected mid-request.)
            return
        # Cold miss — drive the backend-aware load. SlotManager.load is
        # idempotent (it returns early when already loaded); the slot's
        # declared device/profile picks the backend.
        try:
            await self._slot_manager.load(slot_name)
        except SlotNpuConflict:
            # An NPU refusal (#3666) is an operator decision, not a load that is
            # still running: surface the 409 rather than a retryable 503.
            raise
        except SlotNotReady as exc:
            # #4082: the slot is running and was left alone (adopted, /health
            # not answering yet). Expected at request cadence until it is
            # promoted or recovered, so not a warning; the ready check below
            # answers the usual retryable "loading" 503.
            log.debug("dispatch.backend_aware_load_not_ready", slot=slot_name, error=str(exc))
        except SlotCrashLooping:
            # Crash-loop breaker (issue i4): already a retryable 503 with
            # Retry-After — surface it as-is. Must NOT fall through to the
            # ERROR check below, which would re-wrap it into the
            # non-retryable SlotLoadFailed 502.
            raise
        except Exception as exc:
            log.warning(
                "dispatch.backend_aware_load_failed",
                slot=slot_name,
                upstream=call.upstream_name,
                error=str(exc),
                error_type=type(exc).__name__,
            )
            # Fix #987: if the slot is now in ERROR (hard load failure),
            # raise SlotLoadFailed immediately rather than deferring to the
            # ready-check — which cannot distinguish "still loading" from
            # "permanently failed" and would return a retryable 503 instead.
            if self._slot_manager.state(slot_name) == SlotState.ERROR:
                raise SlotLoadFailed(
                    f"slot {slot_name!r} failed to load — manual recovery required",
                    details={
                        "slot": slot_name,
                        "state": SlotState.ERROR.value,
                        "upstream": call.upstream_name,
                        "load_error": str(exc),
                    },
                ) from exc

    async def _check_container_slot_ready(self, call: UpstreamCall) -> None:
        """Raise :class:`SlotLoading` if a container-backed slot isn't ready.

        Delegates to :meth:`SlotManager.container_readiness_check` which
        runs two live probes:

          1. ``systemctl is-active`` — unit must be running.
          2. GET /health on the slot port — inference server must be up.

        Raises :class:`SlotLoading` (503 + Retry-After) when either probe
        fails, giving clients a retryable structured error instead of a
        raw 502 ConnectError.

        No-op when the slot is confirmed ready; forward proceeds normally.
        """
        assert self._slot_manager is not None  # narrowed by forward()
        slot_name = call.container_slot_name
        ready, reason = await self._slot_manager.container_readiness_check(slot_name)
        if not ready:
            raise SlotLoading(
                f"container slot {slot_name!r} is not ready ({reason})",
                details={
                    "slot": slot_name,
                    "state": reason,
                    "retry_after_s": 15,
                    "progress": {
                        "phase": reason,
                        "requested_model": call.requested_model,
                        "upstream": call.upstream_name,
                    },
                },
            )

    def _named_unknown_at_anchor(
        self,
        exc: LegacyResolutionFailed,
        path: str,
        original_model: str,
        lane_slot: str | None,
    ) -> bool:
        """True when a named model matched nothing and rule 9 sent it to the missing anchor (#4395).

        The request must have named a model (not omitted or empty, which take
        the path default), on a path whose default is the anchor (chat, not
        embeddings, rerank, speech or images), without a ``hal0/<slot>`` lane,
        and the name must not be the anchor itself.
        """
        if not original_model or lane_slot:
            return False
        if (exc.details or {}).get("slot") != _DEFAULT_MODEL:
            return False
        if self._default_for_path(path) != _DEFAULT_MODEL:
            return False
        if not any(fragment in path for fragment in _CHAT_SHAPED_PATHS):
            return False

        name = original_model.lower()
        # The resolver's own chain table is authoritative: aliases ending in
        # the anchor can resolve to it when their named slot is unavailable.
        if name == _DEFAULT_MODEL or any(
            name == alias.lower() and chain[-1] == _DEFAULT_MODEL
            for alias, chain in DEFAULT_CHAINS.items()
        ):
            return False
        # The resolver also supports hal0/<live-slot> dynamically. Without
        # reading the full slot inventory here, a missing alias target cannot
        # be distinguished from one that resolves through an empty slot to
        # the anchor.
        if name.startswith("hal0/"):
            return False

        # A missing route is not proof that the model name is unknown. These
        # checks are all local/in-memory except the registry's indexed SQLite
        # `has` lookup; failures conservatively preserve the established error.
        has_model = getattr(self._models, "has", None)
        if self._models is not None:
            if not callable(has_model):
                return False
            try:
                if has_model(original_model):
                    return False
            except Exception:
                return False

        try:
            upstreams = self._upstreams.list()
            advertised_or_catalogued = any(
                original_model in self._cached_models(upstream.name)
                or original_model in upstream.owned_models
                or any(model.id == original_model for model in upstream.models)
                for upstream in upstreams
            )
        except Exception:
            return False
        if advertised_or_catalogued:
            return False

        # Offline slots have no upstream row. Consult the complete inventory
        # already cached by SlotManager, never a disk read on this path.
        cached_configs = getattr(self._slot_manager, "cached_slot_configs", None)
        if self._slot_manager is not None:
            if not callable(cached_configs):
                return False
            try:
                configs = cached_configs()
            except Exception:
                return False
            if configs is None:
                return False
            if any(
                isinstance(config, dict)
                and isinstance(config.get("model"), dict)
                and config["model"].get("default") == original_model
                for config in configs
            ):
                return False
        return True

    def _broken_slot_detail(self, exc: LegacyResolutionFailed) -> dict[str, Any] | None:
        """``slot``/``state``/``load_error`` for a capability pick that is in ERROR (#3502).

        ``None`` when there is no slot manager, the pick names no slot, or the
        slot is anywhere but ERROR (offline and never-loaded keep the plain
        no-route body; #2666 owns waking those).
        """
        if self._slot_manager is None:
            return None
        slot = (exc.details or {}).get("slot")
        detail_of = getattr(self._slot_manager, "error_detail", None)
        if not isinstance(slot, str) or not slot or detail_of is None:
            return None
        try:
            detail = detail_of(slot)
        except Exception:  # a status read must never mask the routing error
            return None
        if not isinstance(detail, dict) or not detail:
            return None
        return {"slot": slot, **detail}

    def _check_slot_ready_for_dispatch(self, call: UpstreamCall) -> None:
        """Raise a typed error if the target slot isn't ready to serve.

        Ready set: ``READY``, ``SERVING``, ``IDLE`` (per #696 — single source
        in :meth:`SlotManager.is_ready_for_dispatch`).  Any other state means
        the slot is mid-lifecycle (``OFFLINE``, ``PULLING``, ``STARTING``,
        ``WARMING``, ``UNLOADING``, ``ERROR``) and forwarding would either
        ConnectError or get a raw 503 from llama-server's "still loading"
        gate.

        ``ERROR`` is treated specially (fix #987): it is a **terminal** state
        — the slot will not recover without operator intervention.  We raise
        :class:`SlotLoadFailed` (502, no ``Retry-After``) so clients get a
        non-retryable signal instead of hammering the API forever.  Every
        other non-ready state gets the retryable :class:`SlotLoading` 503.
        """
        assert self._slot_manager is not None  # narrowed by caller
        if self._slot_manager.is_ready_for_dispatch(call.slot_name):
            return

        current = self._slot_manager.state(call.slot_name)
        if current == SlotState.ERROR:
            # Terminal failure — surface as non-retryable 502 (no Retry-After).
            raise SlotLoadFailed(
                f"slot {call.slot_name!r} failed to load — manual recovery required",
                details={
                    "slot": call.slot_name,
                    "state": current.value,
                    "upstream": call.upstream_name,
                },
            )
        raise SlotLoading(
            f"slot {call.slot_name!r} is {current.value} — not ready to serve",
            details=self._build_loading_response(call, current),
        )

    def _guard_dead_port_image_mode(self, call: UpstreamCall) -> None:
        """Image-mode guard for a slot upstream whose port went dead.

        Called from ``_forward_direct`` / ``_forward_streaming`` when a
        transport error lands on a slot upstream. systemd ``Restart=``
        policy owns process recovery for container slots — the dispatcher
        never reloads on a dead port. The ONE thing it must still do
        (D4 review, NON-NEGOTIABLE): when the GpuArbiter is in exclusive
        image mode and this is an llm-group slot, the dead port is (or may
        as well be) the ARBITER's doing — it unloaded the slot to hand the
        GPU to the img slot — so the client must see the structured
        ``gpu.image_mode`` 503 envelope (Retry-After via the error
        middleware) instead of a generic UpstreamUnavailable.

        Raises:
          GpuImageMode: llm-group slot during exclusive image mode.
        """
        effective_slot = call.slot_name or call.container_slot_name
        if not (effective_slot and self._slot_manager is not None):
            return
        arbiter = getattr(self._slot_manager, "arbiter", None)
        if arbiter is not None:
            # Raises GpuImageMode for llm-group slots while mode == img;
            # no-op otherwise. Covers the race where the arbiter flipped
            # to img (and force-killed the container) mid-request.
            # Uses effective_slot so container-backed slots (#723) also fire
            # the guard — consistent with _forward_with_serving (#746).
            arbiter.guard_dispatch(effective_slot)

    def _build_loading_response(
        self,
        call: UpstreamCall,
        state: Any,  # SlotState; typed loosely to avoid an import cycle
    ) -> dict[str, Any]:
        """Shape the ``details`` block on the :class:`SlotLoading` envelope.

        Option B (UX-aware): the response includes a ``progress`` block so
        the dashboard renders a "model loading…" chip with the slot + the
        model the user asked for, while still being a clean 503 that
        OpenAI-style SDKs treat as retryable via ``Retry-After``.

        Retry cadence: Strix Halo iGPU loads typically take 15-60s
        depending on model size.  We hint 15s — enough to avoid hammering
        the API, short enough that an active user doesn't give up.
        """
        return {
            "slot": call.slot_name,
            "state": state.value,
            "retry_after_s": 15,
            "progress": {
                "phase": state.value,
                "requested_model": call.requested_model,
                "upstream": call.upstream_name,
            },
        }

    def _read_deadline(self, call: UpstreamCall) -> tuple[float, str]:
        """The non-streaming read deadline and the config key that set it.

        A per-request override only counts when it *lengthened* the
        dispatcher's own bound (see :meth:`_forward_direct`): the override
        then is the deadline, and the key that set it is the one to name.
        Every other read deadline is ``[dispatcher].direct_read_timeout_s``
        — the only source of the key the message falls back to (#3471).
        """
        override = call.read_timeout_s
        if override and override > self._direct_read_timeout_s:
            return float(override), call.read_timeout_key or _DIRECT_READ_TIMEOUT_KEY
        return self._direct_read_timeout_s, _DIRECT_READ_TIMEOUT_KEY

    def _timeout_error(
        self,
        call: UpstreamCall,
        exc: BaseException,
        *,
        read_deadline: tuple[float, str] | None = None,
    ) -> UpstreamTimeout | DispatcherPoolExhausted:
        """Map a ``_TIMEOUT_ERRORS`` member to its typed error (#2282).

        Read/write/header-wait timeouts are a 504 :class:`UpstreamTimeout`;
        a pool timeout is a 503 :class:`DispatcherPoolExhausted`.  Names the
        deadline that expired: httpx records the per-request timeouts on
        ``request.extensions["timeout"]``, so an injected client or a
        per-request override reports its real value.  The builtin
        ``TimeoutError`` is the streaming header-wait bound, which is
        ``direct_read_timeout_s`` itself.

        ``read_deadline`` is the ``(seconds, config key)`` pair that owns the
        read deadline at this call site; the message names that key (#3471),
        so a ``hal0/memory`` timeout points at ``[memory.graph].llm_timeout_s``
        — the key that set the deadline — and not at the dispatcher's own.
        """
        if isinstance(exc, httpx.WriteTimeout):
            kind = "write"
        elif isinstance(exc, httpx.PoolTimeout):
            kind = "pool"
        else:
            kind = "read"
        timeout_s: float | None = None
        if isinstance(exc, httpx.TimeoutException):
            try:
                timeout_s = exc.request.extensions["timeout"][kind]
            except (RuntimeError, KeyError, TypeError):  # no request attached
                timeout_s = None
        deadline_s, deadline_key = read_deadline or self._read_deadline(call)
        if timeout_s is None and kind == "read":
            timeout_s = deadline_s
        within = f" within {timeout_s:g}s" if timeout_s is not None else ""
        name = call.upstream_name
        details: dict[str, Any] = {
            "upstream": name,
            "target": call.target_url,
            "error": str(exc) or type(exc).__name__,
            "timeout": kind,
            "timeout_s": timeout_s,
        }
        if kind == "pool":
            # Retry after about one pool deadline (whole seconds, >= 1: the
            # middleware truncates the header value to an int).
            details["retry_after_s"] = max(
                1, math.ceil(timeout_s if timeout_s else _DISPATCHER_POOL_TIMEOUT_S)
            )
            return DispatcherPoolExhausted(
                f"no connection to upstream {name!r} became free{within} "
                "(dispatcher connection pool exhausted)",
                details=details,
            )
        if kind == "read":
            message = f"upstream {name!r} did not respond{within} ({deadline_key})"
            if not call.streaming:
                message += "; for long generations send stream: true"
        else:
            message = f"upstream {name!r} did not accept the request body{within}"
        return UpstreamTimeout(message, details=details)

    async def _forward_plain(self, call: UpstreamCall) -> Response:
        client = self._get_http_client()
        if call.streaming:
            return await self._forward_streaming(client, call)
        return await self._forward_direct(client, call)

    async def _forward_with_serving(self, call: UpstreamCall) -> Response:
        """Wrap _forward_plain in SlotManager.serving for the slot's lifetime.

        Non-streaming responses release the context before returning.
        Streaming responses keep the context alive by wrapping the
        upstream iterator so the slot stays SERVING until the client
        finishes consuming the stream (or the response is GC'd).
        """
        assert self._slot_manager is not None  # narrowed by forward()
        # Use the effective slot name: slot_name for kind=slot upstreams,
        # container_slot_name for container-backed kind=remote upstreams (#746).
        effective_slot = call.slot_name or call.container_slot_name
        ctx = self._slot_manager.serving(effective_slot)
        await ctx.__aenter__()
        released = False

        async def _release() -> None:
            nonlocal released
            if released:
                return
            released = True
            try:
                await ctx.__aexit__(None, None, None)
            except Exception as exc:  # never bury the request's outcome
                log.warning(
                    "dispatch.serving_release_failed",
                    slot=effective_slot,
                    error=str(exc),
                )

        try:
            client = self._get_http_client()
            if call.streaming:
                resp = await self._forward_streaming(client, call)
                inner = resp.body_iterator

                async def _drained() -> AsyncIterator[bytes]:
                    try:
                        async for chunk in inner:
                            yield chunk if isinstance(chunk, bytes) else chunk.encode()
                    finally:
                        await _release()

                resp.body_iterator = _drained()
                return resp
            try:
                return await self._forward_direct(client, call)
            finally:
                await _release()
        except BaseException:
            await _release()
            raise

    async def _forward_direct(
        self,
        client: httpx.AsyncClient,
        call: UpstreamCall,
    ) -> Response:
        # #3347: a caller that states a longer budget than the dispatcher default
        # (the memory engine's llm_timeout_s) gets it; a shorter one never
        # shrinks the default.
        deadline_s, deadline_key = self._read_deadline(call)
        extra: dict[str, Any] = {}
        if deadline_s > self._direct_read_timeout_s:
            extra["timeout"] = httpx.Timeout(
                connect=5.0,
                read=deadline_s,
                write=10.0,
                pool=_DISPATCHER_POOL_TIMEOUT_S,
            )
        try:
            resp = await client.request(
                call.method,
                call.target_url,
                content=call.body or None,
                headers=call.headers,
                **extra,
            )
        except _DEAD_PORT_TRANSPORT_ERRORS as exc:
            self._guard_dead_port_image_mode(call)
            log.warning(
                "dispatch.forward_failed",
                upstream=call.upstream_name,
                method=call.method,
                target=call.target_url,
                error=str(exc),
                error_type=type(exc).__name__,
            )
            raise UpstreamUnavailable(
                f"upstream {call.upstream_name!r} unreachable: {type(exc).__name__}",
                details={
                    "upstream": call.upstream_name,
                    "target": call.target_url,
                    "error": str(exc) or type(exc).__name__,
                },
            ) from exc
        except _TIMEOUT_ERRORS as exc:
            err = self._timeout_error(call, exc, read_deadline=(deadline_s, deadline_key))
            log.warning(
                "dispatch.forward_failed",
                upstream=call.upstream_name,
                method=call.method,
                target=call.target_url,
                error=err.message,
                error_type=type(exc).__name__,
            )
            raise err from exc
        except (httpx.HTTPError, OSError) as exc:
            log.warning(
                "dispatch.forward_failed",
                upstream=call.upstream_name,
                method=call.method,
                target=call.target_url,
                error=str(exc),
                error_type=type(exc).__name__,
            )
            raise UpstreamUnavailable(
                f"upstream {call.upstream_name!r} unreachable: {type(exc).__name__}",
                details={
                    "upstream": call.upstream_name,
                    "target": call.target_url,
                    "error": str(exc) or type(exc).__name__,
                },
            ) from exc

        if resp.status_code == 500:
            exceeded = _context_exceeded_from_body(resp.content, call)
            if exceeded is not None:
                raise exceeded

        return Response(
            content=resp.content,
            status_code=resp.status_code,
            headers=_filter_response_headers(resp.headers),
            media_type=resp.headers.get("content-type"),
        )

    async def _read_error_body(self, resp: httpx.Response, call: UpstreamCall) -> bytes:
        """Read a streaming 500's body, bounded in time and size (#2786).

        With the stall guard active the request carries no httpx read
        timeout, so this read sets its own: ``direct_read_timeout_s``, the
        same bound as the header wait, and at most ``_ERROR_BODY_CAP_BYTES``.
        A timeout maps like any other deadline; a transport error mid-body is
        :class:`UpstreamUnavailable`.  The response is always closed.
        """

        async def _read() -> bytes:
            buf = bytearray()
            async for chunk in resp.aiter_raw():
                buf += chunk
                if len(buf) >= _ERROR_BODY_CAP_BYTES:
                    break
            return bytes(buf[:_ERROR_BODY_CAP_BYTES])

        try:
            return await asyncio.wait_for(_read(), timeout=self._direct_read_timeout_s)
        except _TIMEOUT_ERRORS as exc:
            raise self._timeout_error(
                call,
                exc,
                read_deadline=(self._direct_read_timeout_s, _DIRECT_READ_TIMEOUT_KEY),
            ) from exc
        except (httpx.HTTPError, OSError) as exc:
            raise UpstreamUnavailable(
                f"upstream {call.upstream_name!r} failed mid-body: {type(exc).__name__}",
                details={
                    "upstream": call.upstream_name,
                    "target": call.target_url,
                    "error": str(exc) or type(exc).__name__,
                },
            ) from exc
        finally:
            await resp.aclose()

    async def _forward_streaming(
        self,
        client: httpx.AsyncClient,
        call: UpstreamCall,
    ) -> StreamingResponse:
        # We open the stream eagerly so connect errors surface as
        # UpstreamUnavailable instead of leaking through StreamingResponse
        # as a generator-time exception that confuses the error middleware.
        # While the stall guard is active, disable the client's per-read
        # timeout for this request so the guard owns the bound outright.
        # httpx applies ``read`` to every body read — streaming included —
        # and raises ``httpx.ReadTimeout``, which is NOT a subclass of the
        # builtin ``TimeoutError``; left in place it would race the guard
        # and tear the stream with no terminal frame.  With the guard fully
        # disabled (both bounds 0) the client's read timeout is kept as the
        # transport backstop; _guarded_stream still converts its ReadTimeout
        # into a diagnostic frame rather than a torn stream.
        timeout: httpx.Timeout | httpx._client.UseClientDefault
        total_s, idle_s = self._stream_bounds_for(call.upstream_name)
        guard_active = bool(total_s or idle_s)
        if guard_active:
            timeout = httpx.Timeout(
                connect=5.0, read=None, write=10.0, pool=_DISPATCHER_POOL_TIMEOUT_S
            )
        else:
            timeout = httpx.USE_CLIENT_DEFAULT
        try:
            req = client.build_request(
                call.method,
                call.target_url,
                content=call.body or None,
                headers=call.headers,
                timeout=timeout,
            )
            # client.send() blocks until response *headers* are on the wire,
            # even with stream=True — and it's bound by the same ``read``
            # timeout we just set.  With the guard active that's ``None``
            # (the guard's own clocks in _guarded_stream own the body bound),
            # which also disables the bound on *this* header wait.  Those
            # clocks only start after send() returns, so an upstream that
            # accepts the TCP connection and then wedges before writing a
            # status line would hang forward() forever (#1918 review,
            # blocking).  Bound the header wait explicitly, matching the
            # pre-guard direct-request timeout — asyncio.TimeoutError is the
            # builtin TimeoutError, which _TIMEOUT_ERRORS maps to the same
            # 504 UpstreamTimeout as an httpx read timeout (#2282).
            if guard_active:
                resp = await asyncio.wait_for(
                    client.send(req, stream=True), timeout=self._direct_read_timeout_s
                )
            else:
                resp = await client.send(req, stream=True)
        except _DEAD_PORT_TRANSPORT_ERRORS as exc:
            self._guard_dead_port_image_mode(call)
            log.warning(
                "dispatch.forward_stream_open_failed",
                upstream=call.upstream_name,
                method=call.method,
                target=call.target_url,
                error=str(exc),
                error_type=type(exc).__name__,
            )
            raise UpstreamUnavailable(
                f"upstream {call.upstream_name!r} unreachable: {type(exc).__name__}",
                details={
                    "upstream": call.upstream_name,
                    "target": call.target_url,
                    "error": str(exc) or type(exc).__name__,
                },
            ) from exc
        except _TIMEOUT_ERRORS as exc:
            err = self._timeout_error(
                call,
                exc,
                read_deadline=(self._direct_read_timeout_s, _DIRECT_READ_TIMEOUT_KEY),
            )
            log.warning(
                "dispatch.forward_stream_open_failed",
                upstream=call.upstream_name,
                method=call.method,
                target=call.target_url,
                error=err.message,
                error_type=type(exc).__name__,
            )
            raise err from exc
        except (httpx.HTTPError, OSError) as exc:
            log.warning(
                "dispatch.forward_stream_open_failed",
                upstream=call.upstream_name,
                method=call.method,
                target=call.target_url,
                error=str(exc),
                error_type=type(exc).__name__,
            )
            raise UpstreamUnavailable(
                f"upstream {call.upstream_name!r} unreachable: {type(exc).__name__}",
                details={
                    "upstream": call.upstream_name,
                    "target": call.target_url,
                    "error": str(exc) or type(exc).__name__,
                },
            ) from exc

        if resp.status_code == 500:
            raw = await self._read_error_body(resp, call)
            exceeded = _context_exceeded_from_body(raw, call)
            if exceeded is not None:
                raise exceeded
            return StreamingResponse(
                _replay_bytes(raw),
                status_code=resp.status_code,
                headers=_filter_response_headers(resp.headers),
                media_type=resp.headers.get("content-type"),
            )

        return StreamingResponse(
            self._guarded_stream(resp, call),
            status_code=resp.status_code,
            headers=_filter_response_headers(resp.headers),
            media_type=resp.headers.get("content-type"),
        )

    async def _guarded_stream(
        self,
        resp: httpx.Response,
        call: UpstreamCall,
    ) -> AsyncIterator[bytes]:
        """Relay ``resp`` to the client under the stall guard (#1893).

        Chunks pass through byte-for-byte.  What changes is that the relay is
        now *bounded*: it ends when the upstream ends, when the total
        wall-clock budget is spent, or when the gap since the last chunk
        exceeds the idle budget — whichever comes first.  A stream that trips
        a bound is closed and, if it is an OpenAI-compatible SSE stream,
        terminated with one chunk naming the cutoff plus ``data: [DONE]``, so
        the client's stream loop exits cleanly with the partial output it
        already received instead of waiting forever on a socket that will
        never close.
        """
        total_s, idle_s = self._stream_bounds_for(call.upstream_name)
        started = time.monotonic()
        source = resp.aiter_raw().__aiter__()
        stall: str | None = None
        try:
            while True:
                budget = self._next_chunk_budget(started, total_s, idle_s)
                if budget is not None and budget <= 0.0:
                    stall = "total"
                    break
                try:
                    if budget is None:
                        chunk = await source.__anext__()
                    else:
                        chunk = await asyncio.wait_for(source.__anext__(), timeout=budget)
                except StopAsyncIteration:
                    return
                except TimeoutError:
                    stall = self._stall_reason(started, total_s)
                    break
                except httpx.ReadTimeout:
                    # Transport-level per-read timeout.  Reached only when the
                    # guard is fully disabled (both bounds 0, so the client's
                    # read timeout was kept) or when an injected http_client
                    # carries its own read bound.  ``httpx.ReadTimeout`` is
                    # NOT a subclass of builtin ``TimeoutError``; without this
                    # clause it would escape after response headers are on the
                    # wire — a torn stream with no diagnostic, the exact
                    # outcome #1893 is about.
                    stall = "read"
                    break
                yield chunk
        finally:
            await resp.aclose()

        elapsed = round(time.monotonic() - started, 3)
        log.warning(
            "dispatch.stream_stall_guard_tripped",
            upstream=call.upstream_name,
            target=call.target_url,
            reason=stall,
            elapsed_s=elapsed,
            total_timeout_s=total_s,
            idle_timeout_s=idle_s,
        )
        content_type = (resp.headers.get("content-type") or "").lower()
        if content_type.startswith(_SSE_CONTENT_TYPE):
            yield _stall_sse_frames(
                reason=stall or "total",
                elapsed_s=elapsed,
                upstream=call.upstream_name,
                total_timeout_s=total_s,
                idle_timeout_s=idle_s,
                endpoint=call.target_url,
            )

    def _stream_bounds_for(self, upstream_name: str) -> tuple[float, float]:
        """``(total, idle)`` stall bounds for ``upstream_name``.

        An upstream's non-``None`` override wins over the dispatcher global;
        an unknown upstream gets the globals.  ``0`` still disables a bound.
        """
        total = self._stream_total_timeout_s
        idle = self._stream_idle_timeout_s
        upstream = self._upstreams.get(upstream_name)
        if upstream is not None:
            if upstream.stream_total_timeout_s is not None:
                total = max(0.0, upstream.stream_total_timeout_s)
            if upstream.stream_idle_timeout_s is not None:
                idle = max(0.0, upstream.stream_idle_timeout_s)
        return total, idle

    @staticmethod
    def _next_chunk_budget(started: float, total_s: float, idle_s: float) -> float | None:
        """Seconds to wait for the next chunk, or ``None`` when unbounded."""
        idle = idle_s or None
        if not total_s:
            return idle
        remaining_total = total_s - (time.monotonic() - started)
        if idle is None:
            return remaining_total
        return min(idle, remaining_total)

    @staticmethod
    def _stall_reason(started: float, total_s: float) -> str:
        """Classify which bound a timed-out read hit."""
        if not total_s:
            return "idle"
        if (time.monotonic() - started) >= total_s:
            return "total"
        return "idle"

    # ── internals ────────────────────────────────────────────────────────

    async def _resolved_slot_cfg(self, path: str, call: UpstreamCall) -> dict[str, Any] | None:
        """Config of the slot ``call`` resolved to, for the capability gates.

        Read only on the paths a gate can act on (chat/completions-shaped,
        ``/embeddings``, ``/rerank``). ``None`` for a genuine remote, without a
        slot manager, or when the inventory read fails: the gates then fall
        back to the stock role names (chat direction) or stand aside.
        """
        slot = call.slot_name or call.container_slot_name
        if not slot or self._slot_manager is None:
            return None
        if not any(
            frag in path
            for frag in (*_CHAT_SHAPED_PATHS, *_EMBED_PATHS, *_RERANK_PATHS, *_STT_PATHS)
        ):
            return None
        try:
            configs = await self._slot_manager.iter_configs()
            return next(
                (c for c in configs if isinstance(c, dict) and c.get("name") == slot),
                None,
            )
        except Exception:  # TIER2 — inventory is best-effort; never block a request on it
            log.warning("dispatch.chat_slot_inventory_failed", slot=slot, path=path)
            return None

    async def _embed_slot_for(self, path: str, model: str) -> str | None:
        """Serving ``type = "embedding"`` slot bound to ``model``, for an embeddings request (#4017).

        Matches the slot's configured model, not only its warm ``/v1/models``
        cache, so a box with two embedding slots routes a request for the second
        one's model there while its cache is still cold. ``None`` off the
        embeddings path, without a slot manager, when no model was named or no
        serving slot qualifies: rule 1 then keeps the seeded ``embed`` name.
        """
        if (
            not model
            or not any(frag in path for frag in _EMBED_PATHS)
            or self._slot_manager is None
        ):
            return None
        try:
            configs = await self._slot_manager.iter_configs()
        except Exception:  # TIER2 — slot inventory is best-effort; keep the name pin
            log.warning("dispatch.embed_slot_inventory_failed", path=path)
            return None
        is_ready = getattr(self._slot_manager, "is_ready_for_dispatch", None)
        if not callable(is_ready):
            return None
        return select_slot_by_type(
            configs,
            "embedding",
            model,
            seeded_name="embed",
            is_serving=is_ready,
            advertised=lambda name: self._cached_models(name),
        )

    async def _tts_slot_for(self, path: str, model: str) -> str | None:
        """Serving ``type = "tts"`` slot for a speech request, picked by type (#2784).

        ``None`` off the speech path or when there is no slot manager / no
        qualifying slot, which leaves rule 3 on the seeded ``tts`` name.
        """
        if "/audio/speech" not in path or self._slot_manager is None:
            return None
        try:
            configs = await self._slot_manager.iter_configs()
        except Exception:  # TIER2 — slot inventory is best-effort; keep the name pin
            log.warning("dispatch.tts_slot_inventory_failed", path=path)
            return None
        return select_slot_by_type(
            configs,
            "tts",
            model,
            seeded_name=_TTS_DEFAULT,
            is_serving=self._slot_manager.is_ready_for_dispatch,
            advertised=lambda name: self._cached_models(name),
        )

    def _default_for_path(self, path: str) -> str:
        if "/embeddings" in path:
            return _EMBED_DEFAULT
        if "/rerank" in path:
            return _RERANK_DEFAULT
        if "/audio/speech" in path:
            return _TTS_DEFAULT
        if "/images/" in path:
            return _IMAGE_DEFAULT
        return _DEFAULT_MODEL

    def _registry_route_for(self, model_id: str) -> tuple[str, str] | None:
        """Look up a registry binding for a model id.

        Returns (upstream_name, upstream_model) or None if the model isn't
        in the registry or the registry isn't available.  A registry
        load failure raises :class:`RegistryLoadFailed` — never silently
        returns None (PLAN.md §5 Tier 1 against haloai dispatcher.py:115-120).
        """
        if self._models is None:
            return None
        try:  # TIER1 — was: bare except returning {} at haloai dispatcher.py:115-120
            route = self._models.route_for(model_id)
        except NotImplementedError:
            # Cross-subtree stub: Agent I/B hasn't shipped the registry yet.
            # NOTE: treated as "no binding" rather than fatal so the dispatcher
            # remains useful in unit tests against partial stubs.
            return None
        except Hal0Error:
            raise
        except Exception as exc:  # narrow, typed re-raise
            log.warning(
                "registry load failed",
                model=model_id,
                error=str(exc),
                error_type=type(exc).__name__,
            )
            raise RegistryLoadFailed(
                "model registry unavailable",
                details={"error": str(exc)},
            ) from exc

        if route is None:
            return None
        # route_for returns a URL by interface; for now treat the URL as the
        # upstream identifier and rely on the model registry's richer API once
        # Agent I finalises it.  In tests we mock _registry_route_for directly.
        # NOTE: until ModelRegistry exposes (upstream_name, upstream_model)
        # tuple natively, this method may be monkey-patched in tests.
        return (route, model_id)

    def _outranked_by_a_healthier_slot(
        self,
        bound: Upstream,
        model_id: str,
        lane_slot: str = "",
    ) -> bool:
        """Does another upstream advertising ``model_id`` beat ``bound`` on health?

        The registry binds a model id to ONE upstream, but several slots can
        serve that id (#1418). This is the "is the binding stale-by-health"
        question: True only when some other upstream already advertises the same
        model AND its slot ranks strictly better (a serving slot over an
        ERROR-parked one, or the caller's own ``hal0/<slot>`` lane). Warm-cache
        evidence only — never probes, so the hot path is unchanged.

        False whenever there is nothing to compare: no slot manager, a bound
        remote with no slot behind it, or a single-candidate model. The
        single-slot case therefore keeps its existing behaviour, including the
        readiness gate's retry/recover envelope.
        """
        if self._slot_manager is None:
            return False
        bound_slot = _slot_of(bound)
        if not bound_slot:
            return False
        bound_key = rank_slot_name(self._slot_manager, bound_slot, lane_slot=lane_slot)
        for upstream in self._upstreams_in_priority_order(lane_slot):
            if upstream.name == bound.name:
                continue
            slot_name = _slot_of(upstream)
            if not slot_name or model_id not in self._cached_models(upstream.name):
                continue
            if rank_slot_name(self._slot_manager, slot_name, lane_slot=lane_slot) < bound_key:
                return True
        return False

    def _held_by_a_non_catalog_upstream(self, model_id: str, lane_slot: str = "") -> bool:
        """Does an upstream outside the catalog advertise ``model_id`` (warm cache)?"""
        return any(
            not participates(u) and model_id in self._cached_models(u.name)
            for u in self._upstreams_in_priority_order(lane_slot)
        )

    def _upstreams_in_priority_order(self, lane_slot: str = "") -> list[Upstream]:
        """Routable upstreams, most-preferred first.

        Registration order is the base priority. Slot-backed upstreams are then
        re-ordered by the health of the slot behind them (#1418): two slots can
        advertise the SAME model id, and picking the first-registered one sent
        every request for that model at an ERROR-parked slot while its healthy
        sibling was serving. A ``lane_slot`` pin (the ``hal0/<slot>`` the caller
        actually named) wins over both. Non-slot upstreams keep their relative
        order and are never demoted — this only breaks ties the old ordering
        resolved arbitrarily.
        """
        try:
            # Disabled upstreams are invisible to routing (operator
            # kill-switch). getattr-guard keeps cross-subtree stubs working.
            upstreams = [u for u in self._upstreams.list() if getattr(u, "enabled", True)]
        except NotImplementedError:
            # Cross-subtree stub fallback.
            return []
        if self._slot_manager is None:
            return upstreams
        # Permute ONLY the slot-backed entries, in place among the positions
        # they already occupy: a genuine remote (OpenAI, OpenRouter…) keeps its
        # exact priority slot, so this can only change which of two slots wins.
        positions = [i for i, u in enumerate(upstreams) if _slot_of(u)]
        if len(positions) < 2:
            return upstreams
        ranked = sorted(
            # (health/lane key, original position) — position is the final
            # tiebreak, so equally-healthy slots keep registration order.
            (rank_slot_name(self._slot_manager, _slot_of(upstreams[i]), lane_slot=lane_slot), i)
            for i in positions
        )
        out = list(upstreams)
        for position, (_key, source) in zip(positions, ranked, strict=True):
            out[position] = upstreams[source]
        return out

    def _build_headers(self, request: Request, upstream: Upstream) -> dict[str, str]:
        """Allowlisted client headers, plus the upstream's own auth (#2538).

        Only :data:`hal0.forwarded_headers.FORWARDABLE_REQUEST_HEADERS` are
        copied from the client. The ``hal0_session`` cookie (an admin login),
        ``Authorization``, ``X-API-Key`` and ``X-hal0-*`` authenticate the
        caller to *hal0*; copying them would hand them to whichever upstream
        the request resolves to, a remote cloud provider included. No slot
        child reads any of them: the ``X-hal0-*`` headers are consumed by
        hal0's own routes (memory, MCP, model listing).

        ``accept-encoding`` is pinned to ``identity`` rather than copied:
        :meth:`_guarded_stream` relays ``aiter_raw()`` bytes and
        ``_filter_response_headers`` drops the upstream ``content-encoding``,
        so a compressed stream would reach the client as undeclared gzip.
        Non-streaming bodies are decoded by httpx either way.
        """
        out = forwardable_request_headers(request.headers)
        out["accept-encoding"] = "identity"
        # Inject upstream auth (bearer/anthropic/header) for remote providers
        # that declare an auth_value_env. Local slot upstreams use auth_style
        # "none" so this is a no-op for them.
        out.update(self._upstreams.auth_headers(upstream))
        return out

    async def _cold_prefetch(self, cold_remotes: list[Upstream]) -> None:  # TIER2 + TIER3
        """Fan out /v1/models against cold remote upstreams, single-flighted.

        All concurrent prefetches for the same upstream share one HTTP call
        (Tier 3).  The total fanout is bounded by ``prefetch_timeout_s``
        (Tier 2, configurable; was hardcoded 4s in haloai) and its
        concurrency by ``prefetch_parallel_cap`` — a leg waiting on the
        semaphore still counts against the timeout, so a small cap over
        many cold remotes trades tail legs for bounded connection churn.
        """
        sem = asyncio.Semaphore(self._prefetch_parallel_cap)

        async def _one(u: Upstream) -> None:
            key = f"prefetch:{u.name}"
            try:
                async with sem:
                    await self._single_flight.do(key, self._fetch_models, u)
            except Exception as exc:  # TIER1 — log, don't crash the fanout
                # Errors in cold prefetch are *expected* (remotes go offline).
                # We swallow at this granularity ONLY because the call sites
                # (passthrough recheck below) treat missing cache as no-route.
                log.debug(
                    "cold prefetch leg failed",
                    upstream=u.name,
                    error=str(exc),
                    error_type=type(exc).__name__,
                )

        try:
            await asyncio.wait_for(
                asyncio.gather(*(_one(u) for u in cold_remotes), return_exceptions=True),
                timeout=self.prefetch_timeout_s,
            )
        except TimeoutError:
            log.info(
                "cold-cache prefetch timed out",
                remotes=len(cold_remotes),
                timeout_s=self.prefetch_timeout_s,
            )

    def _log_decision(self, call: UpstreamCall, t0: float, *, cache_state: str) -> None:
        """Emit one structured log line per dispatch decision (Tier 2)."""
        latency_ms = (time.monotonic() - t0) * 1000.0
        call.latency_ms = latency_ms
        # TIER2 — structlog with hal0-dispatch identifier (set by app logging config).
        log.info(
            "dispatch.decision",
            model=call.resolved_model or call.requested_model,
            resolution_path=call.resolution_path,
            upstream=call.upstream_name,
            cache_state=cache_state,
            latency_ms=round(latency_ms, 3),
        )


# ── helpers ───────────────────────────────────────────────────────────────────


# Paths whose local slot the Step 4 heuristics pick by path, not by model name.
# Transcription is routed by the multipart route layer and lands here with the
# form's model field; its slot, too, is chosen by capability, not by that id.
_PATH_ROUTED_CAPABILITY_PATHS = (
    *_EMBED_PATHS,
    *_RERANK_PATHS,
    *_TTS_PATHS,
    *_IMAGE_PATHS,
    "/audio/transcriptions",
)


def _unknown_model_setting(request: Request) -> str:
    """``[dispatcher].unknown_model`` from the live config, ``"fallback"`` when unreadable.

    Read per request, so a settings save applies to the next one.
    """
    app = request.scope.get("app")
    config = getattr(getattr(app, "state", None), "hal0_config", None)
    value = getattr(getattr(config, "dispatcher", None), "unknown_model", None)
    return value if isinstance(value, str) else UNKNOWN_MODEL_FALLBACK


def _local_heuristics_own(path: str, model_id: str) -> bool:
    """Should a bare id a curated provider has not enabled still reach Step 4?

    True for a path-routed capability request and for a hal0 alias name: the
    local slot serves those whatever id a provider happens to store.
    """
    return is_alias(model_id) or any(frag in path for frag in _PATH_ROUTED_CAPABILITY_PATHS)


def _remap_model(body: dict[str, Any], new_model: str) -> bytes:
    """Set ``body["model"] = new_model`` and re-serialise to bytes."""
    if new_model:
        body = {**body, "model": new_model}
    return json.dumps(body).encode("utf-8")


def _slot_name_of(upstream: Upstream) -> str:
    """Return the local slot name for ``upstream`` (empty for remotes).

    ``UpstreamCall.slot_name`` carries this through to ``forward()``,
    which uses it to gate the SERVING transition.  Falls back to
    ``upstream.name`` when ``slot_name`` is unset — autoregistered slots
    use the same value for both, but explicit upstreams.toml entries can
    override.
    """
    if upstream.kind != "slot":
        return ""
    return upstream.slot_name or upstream.name


def _container_slot_name_of(upstream: Upstream) -> str:
    """Return the container slot name for a ``kind=remote`` container-backed upstream.

    Container slots register via ``SlotManager._register_container_upstream``
    as ``kind="remote"`` entries, and since #656 they carry ``slot_name`` set
    to the slot's name.  This distinguishes them from genuine external remotes
    (OpenAI, OpenRouter…) that have ``slot_name=None``.

    The returned name is stored in ``UpstreamCall.container_slot_name`` and
    triggers ``Dispatcher._check_container_slot_ready()`` before forwarding,
    returning a structured ``slot.loading`` 503 instead of a raw 502
    ConnectError when the container is down or still starting.
    """
    if upstream.kind != "remote":
        return ""
    # slot_name is set only for container-backed remotes (see _register_container_upstream)
    return upstream.slot_name or ""


def _slot_of(upstream: Upstream) -> str:
    """The local slot behind ``upstream`` — container-backed or ``kind="slot"``.

    ``""`` for a genuine remote. One accessor for "is there a slot whose health
    should influence selection here" (#1418).
    """
    return _container_slot_name_of(upstream) or _slot_name_of(upstream)


def _join_url(upstream_url: str, request_path: str) -> str:
    """Map ``/v1/<path>`` onto ``<upstream_url>/<path>``.

    Upstream URLs end in ``/v1`` by convention (per upstreams.toml).  The
    incoming request path is ``/v1/chat/completions`` etc., so we strip
    the leading ``/v1`` before joining to avoid ``/v1/v1/...``.

    Before joining, applies ``_UPSTREAM_PATH_REWRITES`` so that e.g.
    ``/v1/rerankings`` is rewritten to ``/v1/rerank`` for llama-server
    backends (which serve POST ``/rerank`` natively, not ``/rerankings``).
    """
    # Apply path rewrites before stripping /v1 — rewrites operate on the full
    # incoming path so both the key and value already carry the /v1 prefix.
    effective_path = _UPSTREAM_PATH_REWRITES.get(request_path, request_path)
    base = upstream_url.rstrip("/")
    suffix = effective_path[3:] if effective_path.startswith("/v1") else effective_path
    if not suffix.startswith("/"):
        suffix = "/" + suffix
    return base + suffix


def _filter_response_headers(headers: httpx.Headers) -> dict[str, str]:
    """Drop hop-by-hop and length headers so Starlette can recompute them."""
    return {k: v for k, v in headers.items() if k.lower() not in _HOP_BY_HOP_RESPONSE_HEADERS}


_STALL_MESSAGES = {
    "total": (
        "upstream stream exceeded the {total_timeout_s:g}s total budget "
        "without terminating (stall guard)"
    ),
    "idle": ("upstream stream sent nothing for {idle_timeout_s:g}s (stall guard)"),
    "read": ("upstream stream read timed out at the transport (stall guard)"),
}


def _stall_sse_frames(
    *,
    reason: str,
    elapsed_s: float,
    upstream: str,
    total_timeout_s: float,
    idle_timeout_s: float,
    endpoint: str = "",
) -> bytes:
    """Build the terminal SSE frames for a stall-guard cutoff (#1893).

    Shaped as a normal stream chunk for the endpoint being relayed — a
    ``chat.completion.chunk`` with ``choices[].delta`` for
    ``/chat/completions``, a ``text_completion`` chunk with ``choices[].text``
    for the pre-chat ``/completions`` — so every OpenAI-compatible client
    handles it without special-casing:

    * the content field carries a human-readable line — the operator sees
      *something* rather than a silent terminal, which is the whole point.
    * ``finish_reason`` is ``"length"``, the closest standard enum member for
      "cut off at a limit"; clients that branch on the enum terminate cleanly.
      The precise cause lives in the ``x_hal0_stall`` extension so nothing is
      lost to that approximation.
    * ``data: [DONE]`` ends the stream loop for clients that wait for the
      sentinel rather than for the socket to close.

    The frames start with a blank line: ``aiter_raw()`` yields transport
    chunks, not complete SSE events, so the upstream may have stalled midway
    through a ``data:`` line.  The leading separator terminates any such
    partial event so the diagnostic frame always parses on its own; before a
    complete event a stray blank line is a no-op for every SSE parser.
    """
    detail = _STALL_MESSAGES.get(reason, _STALL_MESSAGES["total"]).format(
        total_timeout_s=total_timeout_s,
        idle_timeout_s=idle_timeout_s,
    )
    text = (
        f"\n\n[hal0] stall guard: {detail} after {elapsed_s:g}s "
        f"(upstream {upstream!r}). Output above is partial."
    )
    x_hal0_stall = {
        "reason": reason,
        "elapsed_s": elapsed_s,
        "upstream": upstream,
        "total_timeout_s": total_timeout_s,
        "idle_timeout_s": idle_timeout_s,
        "detail": detail,
    }
    # Legacy /v1/completions streams carry ``choices[].text``; everything else
    # SSE-shaped through this dispatcher is chat-completions-compatible.
    legacy_completions = "/completions" in endpoint and "/chat/completions" not in endpoint
    chunk: dict[str, Any]
    if legacy_completions:
        chunk = {
            "id": "hal0-stall-guard",
            "object": "text_completion",
            "created": int(time.time()),
            "model": "",
            "choices": [
                {
                    "index": 0,
                    "text": text,
                    "logprobs": None,
                    "finish_reason": "length",
                }
            ],
            "x_hal0_stall": x_hal0_stall,
        }
    else:
        chunk = {
            "id": "hal0-stall-guard",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": "",
            "choices": [
                {
                    "index": 0,
                    "delta": {"role": "assistant", "content": text},
                    "finish_reason": "length",
                }
            ],
            "x_hal0_stall": x_hal0_stall,
        }
    return (f"\n\ndata: {json.dumps(chunk, separators=(',', ':'))}\n\ndata: [DONE]\n\n").encode()


__all__ = [
    "ContextExceeded",
    "DispatchError",
    "Dispatcher",
    "DispatcherPoolExhausted",
    "LegacyResolutionFailed",
    "NoRouteFound",
    "RegistryLoadFailed",
    "SlotLoadFailed",
    "SlotLoading",
    "UnknownUpstream",
    "UpstreamCall",
    "UpstreamTimeout",
    "UpstreamUnavailable",
    "resolve_by_capability",
]
