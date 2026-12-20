"""Memory endpoints — graph-extraction gate + status.

Mounted under ``/api/memory/*``. The dashboard's Memory tab + the
``hal0 memory graph {enable,disable,status}`` CLI both read + write
through this surface; there is no other writer for ``[memory.graph]``
so a swap-flip from either client lands atomically through the same
``hal0_config_txn`` pipeline.

The actual graph-extraction dispatch lives in the active memory provider
(:class:`hal0.memory.MemoryProvider`); this module is the thin HTTP
veneer that:

  - Returns ``graph_status()`` (enabled / extraction_slot / counters / last-built).
  - Validates the toggle payload against :class:`MemoryGraphConfig`.
  - Persists to ``hal0.toml`` via the existing atomic writer.
  - Flips the live wrapper so callers don't need a restart.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import logging
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from fastapi import APIRouter, Request
from pydantic import ValidationError

from hal0.api._audit import record_action
from hal0.api.auth import judged_principal
from hal0.api.middleware.error_codes import BadRequest, Forbidden, Hal0Error
from hal0.config.loader import hal0_config_txn, load_hal0_config
from hal0.config.schema import MemoryGraphConfig
from hal0.errors import MemoryEngineUnavailable
from hal0.memory import extraction_env as _ee
from hal0.memory.context import build_memory_context
from hal0.memory.extraction_env import MEMORY_ALIAS, ExtractionLimits, memory_engine_target
from hal0.memory.hindsight_provider import bank_to_namespace
from hal0.memory.layout2 import is_agent_bank
from hal0.memory.namespace import (
    DEFAULT_DATASET,
    DOCUMENT_ID_PATTERN,
    MemoryNamespaceError,
    resolve_read_datasets,
    resolve_write_dataset,
)
from hal0.memory.retain_chunk_guard import ChunkAudit, audit_bank_chunks
from hal0.memory.write_gate import require_writes_allowed
from hal0.upstreams.catalog import curated_model_ids

router = APIRouter()

log = logging.getLogger(__name__)

# The engine's own vocabularies (Hindsight RetainRequest / ReflectRequest),
# checked here so a typo is a 400 from hal0 and not an engine 422.
_UPDATE_MODES = ("replace", "append")
_REFLECT_BUDGETS = ("low", "mid", "high")
_TAGS_MATCH_MODES = ("any", "all", "any_strict", "all_strict", "exact")


# ── identity + namespace helpers ────────────────────────────────────────
#
# Auth was removed, so hal0-api is open on 0.0.0.0:8080; agent identity
# flows on the ``X-hal0-Agent`` header (NOT Bearer — auth surface was
# removed).
# Private-mode opt-in flows on ``X-hal0-Private`` to match the MCP mount
# (:mod:`hal0.api.mcp_mount`); the same toggle gates the same namespace
# promotion rule across both surfaces (issue #317).
#
# AUTH POSTURE (#1302, ratified — perimeter-only for *identity*). The
# agent header is self-asserted and hal0 does not authenticate it: KB-1's
# optional key auth gates whether a caller may reach these routes at all
# (tier), but no per-agent credential exists to bind the id to (ADR-0012
# dropped per-agent auth and TLS platform wide, not just here). We
# validate the header's *shape* and refuse a body-supplied
# ``source`` so audit can never disagree with the namespace a write landed
# in — but a caller who can already reach these routes can claim any agent
# id. Therefore ``private:<agent>`` is an ISOLATION boundary between
# cooperating agents on one host, NOT a security boundary against a hostile
# LAN caller; the reverse proxy is the auth boundary, and a multi-tenant
# deployment must inject ``X-hal0-Agent`` there from an authenticated
# identity (overwriting any client value). Documented for operators in
# ``docs/concepts/security.mdx`` §"What X-hal0-Agent is and is not".
#
# Independent of the header, destructive calls carry their own layer:
# bulk delete (>1 id) gates through the approval queue on BOTH MCP mounts
# (:func:`hal0.mcp.admin.is_gated` owns the classification), and bank
# delete requires ``?confirm=<bank_id>``.


_AGENT_HEADER = "x-hal0-agent"
_PRIVATE_HEADER = "x-hal0-private"
#: The project a write belongs to, for a client that sets it once per session
#: and not per call. The body's ``project`` field wins over it.
_PROJECT_HEADER = "x-hal0-project"
_TRUTHY = frozenset({"1", "true", "yes", "on"})

# Security hardening: agent identity feeds the
# ``private:<agent>`` dataset name AND the audit log's ``source``
# field. We allow alnum + ``-`` + ``_`` only, up to 64 chars — keeps
# the resolved namespace path-traversal-free, sql-quotable, and
# bounded. Matches the convention used by other hal0 identity headers
# (slot names, capability ids).
_AGENT_ID_PATTERN = re.compile(r"^[a-zA-Z0-9_\-]{1,64}$")


class MemoryNamespaceInvalid(Hal0Error):
    """The caller's headers + body produced an unresolvable namespace.

    Distinct from a body-shape error so the dashboard can paint a
    different toast ("you asked for private without an agent identity")
    vs a generic 400.
    """

    code = "memory.namespace_invalid"
    status = 400


class MemoryAgentIdInvalid(Hal0Error):
    """The ``X-hal0-Agent`` header value failed the
    identity-shape check.

    Distinct from :class:`MemoryNamespaceInvalid` so the dashboard
    can render a focused message ("agent id must be alnum/-/_, ≤64
    chars, no ``private:`` prefix") rather than a generic namespace
    error.
    """

    code = "memory.agent_id_invalid"
    status = 400


class MemoryAgentNameReserved(Hal0Error):
    """``X-hal0-Agent`` names a reserved identity and carries no matching key (#3569).

    The same code a bridge key under a reserved client name is refused with
    (``bridge.client_name_reserved``, #3560): both are a caller trying to act
    as one of hal0's own agents without that agent's credential.
    """

    code = "bridge.client_name_reserved"
    status = 403


def _agent_id(request: Request) -> str:
    """Return the caller's memory identity: a verified ``X-hal0-Agent`` or ``"anonymous"``.

    Mirrors :func:`hal0.api.mcp_mount.client_id_resolver` for the REST
    surface — both translate the absence of an identity into the same
    sentinel so audit + dataset resolution stay consistent.

    The identity names the ``private:<id>`` namespace a private write lands
    in and the owner whose ``visibility:private`` notes a read may see, so a
    header alone does not establish it (#3569). The ``X-hal0-Agent`` value is
    the identity only when ``X-hal0-Agent-Key`` carries that agent's identity
    key (:mod:`hal0.agent_identity`). A reserved name (``hermes``,
    ``hermes__<profile>``, ``pi``, ...) without its key is refused with
    :class:`MemoryAgentNameReserved` (403). Any other unkeyed name is an
    audit label (``hal0.api._audit`` still records it) and the caller is
    ``"anonymous"``: shared memory only, and a private write is a 400.

    Validation (hardening surfaced by PR #366 review):

      - Empty / whitespace → ``"anonymous"`` (back-compat with
        unauthenticated callers).
      - Values starting with ``private:`` are REJECTED so a caller
        cannot manufacture ``private:private:bob`` by smuggling the
        prefix through the header. The ``private`` toggle is the
        only path to the namespace.
      - Values must match ``^[a-zA-Z0-9_\\-]{1,64}$`` — agent ids
        flow into the memory dataset name + the audit log's
        ``source`` field. Path-traversal candidates (``../etc``),
        control chars, and over-long values are all rejected here.
    """
    raw = request.headers.get(_AGENT_HEADER)
    if raw is None:
        return "anonymous"
    candidate = raw.strip()
    if not candidate:
        return "anonymous"
    if candidate.startswith("private:"):
        raise MemoryAgentIdInvalid(
            "X-hal0-Agent must not be prefixed with 'private:' — the "
            "private namespace is reached via X-hal0-Private: 1, not by "
            "embedding the prefix in the identity header",
            details={"header": "X-hal0-Agent"},
        )
    if not _AGENT_ID_PATTERN.match(candidate):
        raise MemoryAgentIdInvalid(
            "X-hal0-Agent must match [a-zA-Z0-9_-]{1,64}",
            details={"header": "X-hal0-Agent"},
        )
    from hal0.agent_identity import (
        AGENT_KEY_HEADER,
        CLAIM_RESERVED,
        CLAIM_VERIFIED,
        RESERVED_CLAIM_MESSAGE,
        judge_claim,
    )

    verdict = judge_claim(candidate, request.headers.get(AGENT_KEY_HEADER))
    if verdict == CLAIM_VERIFIED:
        return candidate
    if verdict == CLAIM_RESERVED:
        raise MemoryAgentNameReserved(RESERVED_CLAIM_MESSAGE, details={"header": "X-hal0-Agent"})
    return "anonymous"


def _is_private(request: Request) -> bool:
    """Return whether the caller opted into ``--private`` mode."""
    raw = request.headers.get(_PRIVATE_HEADER, "")
    return raw.strip().lower() in _TRUTHY


class MemoryGraphConfigInvalid(Hal0Error):
    """Schema validation failure for ``[memory.graph]``."""

    code = "config.memory_graph_invalid"
    status = 400


class MemoryGraphSlotInvalid(Hal0Error):
    """Enable rejected: ``extraction_slot`` is not an enabled llm slot.

    ADR-0023 — graph extraction is dispatched to a local llm slot. A slot that
    doesn't exist (or isn't type=llm/enabled) is rejected with the list of valid
    slots so the dashboard + CLI can fail fast without flipping the gate on.
    """

    code = "config.memory_graph_slot_invalid"
    status = 422


#: The largest ``extraction_max_tokens`` the schema allows, read from the
#: field so there is one owner of the number (#3595).
_MAX_TOKENS_CEILING: int = next(
    m.le
    for m in MemoryGraphConfig.model_fields["extraction_max_tokens"].metadata
    if getattr(m, "le", None) is not None
)


class MemoryGraphMaxTokensBelowChunk(Hal0Error):
    """Rejected: the new ``extraction_max_tokens`` does not clear a bank's
    retain chunk size (#3595).

    hindsight-api refuses every retain into a bank whose resolved
    ``retain_chunk_size`` is not strictly below the completion cap hal0
    renders from this key. Saving such a cap turned every write into that
    bank into a failed operation, with nothing on the Health page to say why.
    ``details`` carries the banks, their chunk sizes and the smallest value
    that clears them all.
    """

    code = "config.memory_graph_max_tokens_below_chunk"
    status = 422


class MemoryGraphModelInvalid(Hal0Error):
    """Rejected: ``extraction_model`` is not a model any upstream advertises.

    #2919 — the memory engine's upstream target must be an id hal0's own
    ``/v1`` routes; an id no configured upstream lists would 404 every
    engine call. Rejected with the pickable ids so the dashboard + CLI fail
    fast and the config is left as it was.
    """

    code = "config.memory_graph_model_invalid"
    status = 422


class MemoryExtractionCtxTooSmall(Hal0Error):
    """The resolved extraction slot's effective window can't fit the extraction prompt (#1903).

    Hindsight builds its graph via its own extraction LLM call, dispatched to
    ``hal0/<extraction_slot>`` regardless of ``[memory.graph].enabled``
    (reporting-only on this engine — see :meth:`HindsightProvider.graph_status`).
    Nothing preflighted that dispatch's window before this: an undersized slot
    used to answer ``/add`` with HTTP 200 + a document id, then either dropped
    the retain entirely (``retain_extract_facts`` 500 "Context size has been
    exceeded", the document never actually stored) or — worse — persisted the
    extraction prompt's own scaffolding as a "fact" with no grounding check.
    Failing fast here, before the retain is even attempted, means a caller
    never gets back an id for a document write that was always going to be
    dropped.
    """

    code = "memory.extraction_ctx_too_small"
    status = 503


class MemoryUnavailable(Hal0Error):
    """The memory engine failed to initialise at boot.

    Returned when the API got far enough to mount the router but the
    underlying memory engine isn't usable — e.g. the Hindsight daemon is
    unreachable on a stripped-down install. Letting this surface as a 503
    instead of a generic 500 means the dashboard can paint a clear
    "Memory engine unavailable" state rather than a red toast.
    """

    code = "memory.unavailable"
    status = 503


class MemoryReflectFailed(Hal0Error):
    """The engine answered a namespace reflect with an error, or not in time."""

    code = "memory.reflect_failed"
    status = 502


class MemoryContextTimeout(Hal0Error):
    """Recall for ``POST /api/memory/context`` outlasted its server-side cap."""

    code = "memory.context_timeout"
    status = 504


#: A chat's Filter gives up well before this. The cap is what stops recalls it
#: abandoned from piling up on the engine.
_CONTEXT_TIMEOUT_S = 15.0
_CONTEXT_MAX_QUERY_CHARS = 4000


async def _enabled_llm_slots(request: Request) -> list[str]:
    """Return the names of enabled ``type=llm`` slots (valid extraction targets)."""
    slot_manager = getattr(request.app.state, "slot_manager", None)
    if slot_manager is None:
        return []
    from hal0.api import hal0_chat_slot_alias_map

    try:
        alias_map = await hal0_chat_slot_alias_map(slot_manager)
    except Exception:
        return []
    return sorted(alias_map.keys())


async def _extraction_served_by(request: Request, slot: str | None) -> str | None:
    """The slot that serves ``hal0/<slot>``, or ``None`` when nothing does.

    Asks the dispatcher's own resolver (``normalize.resolver.resolve_chain``)
    over the same ordered slot views the request path uses, so the answer holds
    for the last-resort primary too. A model-less ``memory`` slot is waiting
    (#4591), not served by the agent: ``None``.
    """
    if not slot:
        return None
    return await _resolved_serving_slot(request, slot)


async def _extraction_slot_resolves(request: Request, slot: str | None) -> bool:
    """Whether the dispatcher can serve the extraction slot (last resort included)."""
    return await _extraction_served_by(request, slot) is not None


def _extraction_mode(graph_cfg: MemoryGraphConfig, available: list[str]) -> str:
    """``dedicated`` | ``shared`` | ``custom``, for graph status and memory health.

    Configuration and model binding define the mode, never live readiness.
    Custom slots/upstreams remain visible without rewriting operator intent.
    """
    if graph_cfg.extraction_model or graph_cfg.extraction_slot not in {"memory", "agent"}:
        return "custom"
    if graph_cfg.extraction_slot == "memory" and "memory" in available:
        return "dedicated"
    return "shared"


#: Last warm attempt per upstream name (monotonic seconds): an offline
#: provider is re-fetched at most once per :data:`_WARM_RETRY_S`, not on
#: every status poll.
_WARM_ATTEMPTS: dict[str, float] = {}
_WARM_RETRY_S = 60.0


async def _warm_cold_catalogs(
    request: Request, upstreams: list[Any], cache: dict[str, list[str]]
) -> None:
    """Fill empty model-cache buckets for eligible remotes (#2926 follow-up).

    The shared cache is written only by the dispatcher's cold prefetch on a
    dispatch miss, so after a hal0-api restart every remote bucket is empty
    and the engine picker had nothing to offer. Uses the same fetch-and-merge
    helper as the dispatcher (``app.state.fetch_and_cache``), concurrently,
    each fetch bounded by the registry's own timeouts. The route is ADMIN
    (``security/exposure.py``), so this never runs for an unauthenticated
    caller on an auth-on box.
    """
    fetch = getattr(request.app.state, "fetch_and_cache", None)
    registry = getattr(request.app.state, "upstreams", None)
    now = time.monotonic()
    cold = [
        u
        for u in upstreams
        if not cache.get(u.name) and now - _WARM_ATTEMPTS.get(u.name, -1e9) >= _WARM_RETRY_S
    ]
    if not cold:
        return
    for u in cold:
        _WARM_ATTEMPTS[u.name] = now

    async def _one(u: Any) -> None:
        try:
            if getattr(u, "curated", False):
                curated_model_ids(u, cache)  # the enabled list, never the network
            elif fetch is not None:
                await fetch(u)
            elif registry is not None and hasattr(registry, "fetch_models"):
                models = await registry.fetch_models(u.name)
                if models:
                    cache[u.name] = list(models)
        except Exception:  # best-effort, status must not fail
            log.debug("memory.graph_status.warm_failed upstream=%s", u.name)

    await asyncio.gather(*(_one(u) for u in cold))


async def _available_upstream_models(request: Request) -> list[dict[str, str]]:
    """Upstream model ids the operator may run the memory engine on (#2919).

    Exactly the ids ``/v1/models`` would list for a remote, non-pinned,
    enabled upstream that advertises models, after its ``model_filters`` —
    drawn from the dispatcher's models cache, so no upstream round trip. A
    slot-backed upstream is already a slot (pick it as one); a pinned
    upstream is an agent (Hermes) whose ids are not engine LLMs. Two id
    shapes are dropped even when advertised: ``hal0/…`` virtuals (a LAN
    hal0 peer's), which the schema refuses, and ids equal to a local slot
    name, which the route layer would rewrite back to the LOCAL slot while
    status said "upstream". Sorted by owner then id so the picker is stable.
    """
    from hal0.upstreams.filters import apply_filters

    upstreams = getattr(request.app.state, "upstreams", None)
    # Not ``or {}``: an empty dict is the live shared cache on a fresh process,
    # and swapping it for a private copy would discard what warming writes.
    cache = getattr(request.app.state, "upstream_models", None)
    if cache is None:
        cache = {}
    if upstreams is None:
        return []
    local_names = set(await _enabled_llm_slots(request))
    rows: list[dict[str, str]] = []
    try:
        eligible = [
            up
            for up in upstreams.list()
            if getattr(up, "kind", "") == "remote"
            and not getattr(up, "slot_name", None)
            and not getattr(up, "pinned", False)
            and getattr(up, "enabled", True) is not False
            and getattr(up, "advertise_models", True) is not False
        ]
        await _warm_cold_catalogs(request, eligible, cache)
        for up in eligible:
            ids = [m for m in (cache.get(up.name, []) or []) if isinstance(m, str) and m]
            for model_id in apply_filters(ids, getattr(up, "model_filters", None)):
                if model_id.startswith("hal0/") or model_id in local_names:
                    continue
                rows.append({"id": model_id, "owned_by": up.name})
    except Exception:  # pragma: no cover — defensive, status must not 500
        return []
    rows.sort(key=lambda row: (row["owned_by"], row["id"]))
    return rows


def _read_project(value: Any, path: str) -> dict[str, Any]:
    """The ``project`` keyword a read passes to the provider, or nothing.

    A read's ``project`` (ADR-0058 decision 7b) narrows it to that project
    plus global memory; ``"*"`` or no field reads every project. It is
    passed on only when the caller sent one, so a provider without projects
    is not handed a keyword it does not know.
    """
    if value is None:
        return {}
    if not isinstance(value, str):
        raise BadRequest(
            "'project' must be a string, or '*' for every project", details={"path": path}
        )
    value = value.strip()
    return {"project": value} if value else {}


def _wrapper(request: Request) -> Any:
    """Return the live memory provider or raise 503."""
    wrapper = getattr(request.app.state, "memory_provider", None)
    if wrapper is None:
        raise MemoryUnavailable("memory engine is not available on this hal0 instance")
    return wrapper


def _validation_error_details(exc: ValidationError) -> dict[str, str]:
    out: dict[str, str] = {}
    for err in exc.errors():
        loc = ".".join(str(p) for p in err.get("loc", ()))
        out[loc or "<root>"] = err.get("msg", "invalid")
    return out


# ── GET /api/memory/graph/status ───────────────────────────────────────────


@router.get("/graph/status")
async def graph_status(request: Request) -> dict[str, Any]:
    """Return live graph-extraction state (ADR-0023).

    Response shape (stable contract — the dashboard depends on every
    key being present)::

        {
          "enabled":         bool,
          "extraction_slot": str,            # the local llm slot used for extraction
          "mode":            str,            # dedicated | shared | custom
          "slot_resolves":   bool,           # does the extraction slot (or memory fallback) have a model?
          "available_slots": [str, ...],     # enabled llm slots the operator can pick
          "in_flight":       int,
          "builds_ok":       int,
          "errors":          int,
          "last_built_at":   iso8601 | None,
          "last_error":      str | None,
          "chunk_check":     dict | None,    # #3326: ChunkAudit of the failing banks
        }
    """
    wrapper = _wrapper(request)
    status = wrapper.graph_status()
    available = await _enabled_llm_slots(request)
    status["available_slots"] = available
    served_by = await _extraction_served_by(request, status.get("extraction_slot"))
    status["slot_resolves"] = served_by is not None
    status["served_by"] = served_by
    # llm_timeout_s and the extraction limits (#1834) live in hal0.toml (not
    # on the provider) — echo them so the dashboard's graph panel can edit
    # them without a second config fetch.
    graph_cfg = load_hal0_config().memory.graph
    status["mode"] = _extraction_mode(graph_cfg, available)
    status["llm_timeout_s"] = graph_cfg.llm_timeout_s
    status["extraction_limits"] = ExtractionLimits.from_config(graph_cfg).as_dict()
    # #3347: the extraction slot's --parallel and the limits actually rendered
    # into the drop-in (max_concurrent held to it), so a clamp is visible.
    from hal0.api.routes.v1 import _effective_extraction_slot, _memory_alias_target

    kind, target_model = await _memory_alias_target(request)
    serving_slot = target_model.removeprefix("hal0/")
    slot_parallel = await asyncio.to_thread(
        functools.partial(_ee.extraction_slot_parallel, graph_cfg, slot=serving_slot)
    )
    # #4535: which slot is in effect, and why (additive).
    pick = await _effective_extraction_slot(request)
    if pick is not None:
        status["extraction_serving"], status["extraction_reason"] = pick.serving, pick.reason
    elif kind == "upstream":
        status["extraction_serving"], status["extraction_reason"] = target_model, "upstream model"
    else:
        status["extraction_serving"], status["extraction_reason"] = serving_slot, "explicit slot"
    status["extraction_slot_parallel"] = slot_parallel
    status["effective_extraction_limits"] = _ee.clamp_to_parallel(
        ExtractionLimits.from_config(graph_cfg), slot_parallel
    ).as_dict()
    status["concurrency_warning"] = _ee.concurrency_clamp_warning(graph_cfg, slot_parallel)
    status["throughput"] = _cached_throughput(request, status.get("extraction_slot"), graph_cfg)
    # #2919: what hal0/memory resolves to, and what else it could — the picker.
    status["extraction_model"] = graph_cfg.extraction_model
    status["target"] = {"kind": kind, "model": target_model, "alias": MEMORY_ALIAS}
    status["available_models"] = await _available_upstream_models(request)
    # #2918: the LLM the engine really loads — a hindsight-llm.env override of
    # provider/base_url/model beats every drop-in and must not stay hidden.
    status["engine_llm"] = await asyncio.to_thread(_ee.effective_engine_llm)
    # #3388/#3389: whether the unit env carries what hal0 renders now — a
    # later-sorting drop-in, or a stale --parallel clamp, shows up as drift.
    env_report = await asyncio.to_thread(
        _ee.engine_env_report, load_hal0_config().memory, slot=serving_slot
    )
    status["engine_env"] = {
        "checked": env_report.get("checked", False),
        "drift": env_report.get("drift") or [],
        "legacy_drop_in": env_report.get("legacy_drop_in"),
        "warning": _ee.engine_env_warning(env_report),
    }
    await _augment_build_counters(request, status)
    # #3326: why the failing banks fail, when the cap is the reason. Additive;
    # ``None`` when nothing is failing or the engine cannot be read.
    status["chunk_check"] = await _status_chunk_check(
        request,
        graph_cfg.extraction_max_tokens,
        set((status.get("failed_by_bank") or {}).keys()),
    )
    return status


# ── extraction throughput preflight (#2353) ────────────────────────────────


async def _resolved_serving_slot(request: Request, slot: str) -> str | None:
    """Name of the slot the dispatcher routes ``hal0/<slot>`` to, or ``None``.

    Same chain as the request path. ``memory`` with no model bound is waiting
    (#4591): it does not fall back to the ``agent`` anchor, so it serves from
    no slot and this returns ``None``. Other model-less targets are measured
    where their extraction calls actually land (#3837).
    """
    from hal0.api.routes.v1 import _normalize_slot_views
    from hal0.normalize.resolver import _configured_primary, resolve_chain

    try:
        views = await _normalize_slot_views(request)
        res = resolve_chain(f"hal0/{slot}", views, set())
    except Exception:
        return None
    if res is None or not res.model_id:
        return None
    if res.matched_name:
        for view in views:
            if view.model_id == res.model_id and view.name.lower() == res.matched_name.lower():
                return view.name
        return res.matched_name
    primary = _configured_primary(views)
    return primary.name if primary is not None else None


async def _extraction_slot_target(
    request: Request, slot: str
) -> tuple[int, str | None, str | None]:
    """Port, model and serving slot of ``slot``, unknown as ``(0, None, None)``.

    ``slot`` may be an alias. A target with no model bound is not what serves
    extraction: it resolves through the dispatcher's fallback chain, and the
    serving slot's port and model are returned (#3837). The third item is the
    serving slot's name when it differs from ``slot``, else ``None``.
    """
    slot_manager = getattr(request.app.state, "slot_manager", None)
    if slot_manager is None:
        return 0, None, None
    from hal0.slots._cfg_helpers import _cfg_port, _model_default
    from hal0.slots.manager import SLOT_ALIASES

    try:
        cfgs = await slot_manager.iter_configs()
    except Exception:
        return 0, None, None

    def _lookup(name: str | None) -> tuple[int, str | None] | None:
        for cfg in cfgs:
            if name and cfg.get("name") == name:
                try:
                    return _cfg_port(cfg), _model_default(cfg) or None
                except (TypeError, ValueError):
                    return 0, None
        return None

    found: tuple[int, str | None] | None = None
    for name in (slot, SLOT_ALIASES.get(slot)):
        found = _lookup(name)
        if found is not None:
            break
    if found is None:
        return 0, None, None
    if found[1]:
        return found[0], found[1], None
    served = await _resolved_serving_slot(request, slot)
    resolved = _lookup(served)
    if served is None or resolved is None:
        return found[0], found[1], None
    return resolved[0], resolved[1], (served if served != slot else None)


async def _measure_throughput(request: Request, slot: str, graph_cfg: MemoryGraphConfig) -> Any:
    """Run the bounded measurement against ``slot`` and cache the result.

    One estimate is cached per process (``app.state.extraction_throughput``),
    for the slot it measured; :func:`_cached_throughput` reports it only while
    that slot is still the extraction slot.
    """
    from dataclasses import replace

    from hal0.memory import extraction_env

    port, model, served_by = await _extraction_slot_target(request, slot)
    estimate = await extraction_env.measure_extraction_throughput(
        slot,
        port,
        model=model,
        timeout_s=graph_cfg.llm_timeout_s,
        max_tokens=graph_cfg.extraction_max_tokens,
    )
    if served_by:
        estimate = replace(estimate, served_by=served_by)
    request.app.state.extraction_throughput = estimate
    if estimate.verdict == "too_slow":
        log.warning("memory.extraction_slot_too_slow %s", estimate.message())
    return estimate


def _cached_throughput(
    request: Request, slot: str | None, graph_cfg: MemoryGraphConfig
) -> dict[str, Any] | None:
    """The cached estimate for ``slot``, projected onto the current config, or ``None``."""
    cached = getattr(request.app.state, "extraction_throughput", None)
    if cached is None or not slot or cached.slot != slot:
        return None
    return cached.reproject(
        timeout_s=graph_cfg.llm_timeout_s, max_tokens=graph_cfg.extraction_max_tokens
    ).as_dict()


@router.get("/graph/throughput")
async def graph_throughput(request: Request) -> dict[str, Any]:
    """The last extraction-throughput estimate (#2353). Never probes the slot.

    ``{"throughput": null}`` until something has measured the current
    extraction slot (``PUT /graph`` enabling it, or ``POST`` here).
    """
    wrapper = _wrapper(request)
    graph_cfg = load_hal0_config().memory.graph
    slot = getattr(wrapper, "extraction_slot", None) or graph_cfg.extraction_slot
    return {"throughput": _cached_throughput(request, slot, graph_cfg)}


@router.post("/graph/throughput")
async def measure_graph_throughput(request: Request) -> dict[str, Any]:
    """Measure whether the extraction slot finishes one extraction in time (#2353).

    Reads the slot's llama-server metrics, else runs one completion of at most
    512 prompt + 32 decode tokens capped at 30 s. Caches and returns the
    estimate; a ``too_slow`` verdict is a warning, never a refusal.
    """
    wrapper = _wrapper(request)
    graph_cfg = load_hal0_config().memory.graph
    slot = getattr(wrapper, "extraction_slot", None) or graph_cfg.extraction_slot
    estimate = await _measure_throughput(request, slot, graph_cfg)
    return {"throughput": estimate.as_dict()}


async def _all_banks(client: Any) -> list[Any] | None:
    """Every bank entry, walking hindsight's paginated list when it is one.

    hindsight-api >= 0.9 pages ``/v1/default/banks`` (default ``limit=100``,
    real count in ``total``); 0.8.x ignores the paging params and returns the
    whole list with no ``total``. One shape handles both: keep fetching pages
    while ``total`` says there is more, stop immediately when the response
    carries no ``total`` (unpaginated engine — the first response was
    everything). Raises nothing; returns ``None`` when the first page fails.
    """
    page = 100
    banks: list[Any] = []
    offset = 0
    while True:
        try:
            resp = await client.request_json(
                "GET", f"/v1/default/banks?limit={page}&offset={offset}"
            )
        except Exception:
            return banks or None
        chunk = resp.get("banks") if isinstance(resp, dict) else resp
        if not isinstance(chunk, list):
            return banks or None
        banks += chunk
        total = resp.get("total") if isinstance(resp, dict) else None
        if total is None or len(banks) >= int(total) or not chunk:
            return banks
        offset += page


async def _audit_retain_chunks(
    request: Request, max_tokens: int, *, only_banks: set[str] | None = None
) -> ChunkAudit | None:
    """Check every bank's retain chunk size against ``max_tokens`` (#3215).

    ``only_banks`` narrows the audit to those bank ids (the status payload checks
    just the banks that have failures).

    ``None`` when the engine is unreachable or its bank list cannot be read, so
    callers skip the check rather than report a clean result they did not earn.
    """
    provider = getattr(request.app.state, "memory_provider", None)
    client = getattr(provider, "hindsight_client", None) if provider is not None else None
    if client is None:
        return None
    if only_banks is not None:
        return await audit_bank_chunks(client.request_json, sorted(only_banks), max_tokens)
    banks = await _all_banks(client)
    if not banks:
        return None
    ids = [
        str(b.get("bank_id") if isinstance(b, dict) else b)
        for b in banks
        if (b.get("bank_id") if isinstance(b, dict) else b)
    ]
    return await audit_bank_chunks(client.request_json, ids, max_tokens)


#: How long ``GET /graph/status`` reuses a chunk audit. The dashboard polls the
#: status every few seconds, and the audit reads one config per failing bank.
_CHUNK_CHECK_TTL_S = 30.0


async def _status_chunk_check(
    request: Request, max_tokens: int, failing_banks: set[str]
) -> dict[str, Any] | None:
    """The chunk audit of the failing banks, for the status payload (#3326).

    ``None`` when no bank has failures (nothing to explain) or the engine could
    not be read. Remembered for :data:`_CHUNK_CHECK_TTL_S` per (cap, banks).
    """
    if not failing_banks:
        return None
    key = (max_tokens, tuple(sorted(failing_banks)))
    cache = getattr(request.app.state, "chunk_check_cache", None)
    now = time.monotonic()
    if cache is not None and cache[0] == key and now - cache[1] < _CHUNK_CHECK_TTL_S:
        return cache[2]
    audit = await _audit_retain_chunks(request, max_tokens, only_banks=failing_banks)
    result = audit.as_dict() if audit is not None else None
    request.app.state.chunk_check_cache = (key, now, result)
    return result


@router.get("/graph/chunk-check")
async def graph_chunk_check(request: Request) -> dict[str, Any]:
    """Does ``extraction_max_tokens`` clear every bank's retain chunk size? (#3215)

    Read-only, never writes: warns about banks the engine would refuse every
    retain into. ``{"chunk_check": null}`` when the engine is unreachable.
    """
    max_tokens = load_hal0_config().memory.graph.extraction_max_tokens
    audit = await _audit_retain_chunks(request, max_tokens)
    return {"chunk_check": audit.as_dict() if audit is not None else None}


async def _augment_build_counters(request: Request, status: dict[str, Any]) -> None:
    """Replace the provider's placeholder ``0``/``None`` build counters with
    real extraction/consolidation activity aggregated from Hindsight's
    per-bank ``/stats`` (``operations_by_status``, ``pending_operations``,
    ``failed_operations``, ``last_consolidated_at``).

    Extraction runs inside the Hindsight daemon, so hal0 keeps no in-process
    counter — we read it back. Best-effort: on any error the provider's
    placeholder values are left intact, so the endpoint never fails.
    """
    provider = getattr(request.app.state, "memory_provider", None)
    client = getattr(provider, "hindsight_client", None) if provider is not None else None
    if client is None:
        return

    async def _get(path: str) -> Any | None:
        try:
            return await client.request_json("GET", path)
        except Exception:
            return None

    banks = await _all_banks(client)
    if not isinstance(banks, list):
        return

    in_flight = builds_ok = errors = 0
    failed_by_bank: dict[str, int] = {}
    last_built: str | None = None
    saw_stats = False
    for entry in banks:
        bank_id = entry.get("bank_id") if isinstance(entry, dict) else entry
        if not bank_id:
            continue
        st = await _get(f"/v1/default/banks/{bank_id}/stats")
        if not isinstance(st, dict):
            continue
        saw_stats = True
        by_status = st.get("operations_by_status") or {}
        in_flight += int(st.get("pending_operations") or 0)
        in_flight += int(by_status.get("processing") or 0) + int(by_status.get("claimed") or 0)
        builds_ok += int(by_status.get("completed") or 0)
        bank_failed = int(st.get("failed_operations") or by_status.get("failed") or 0)
        errors += bank_failed
        if bank_failed > 0:
            failed_by_bank[str(bank_id)] = bank_failed
        built = st.get("last_consolidated_at")
        if built and (last_built is None or built > last_built):
            last_built = built

    if saw_stats:
        status["in_flight"] = in_flight
        status["builds_ok"] = builds_ok
        status["errors"] = errors
        # Additive (#3241): which banks the summed ``errors`` came from, so the
        # dashboard can name them. Only banks with failures appear.
        status["failed_by_bank"] = failed_by_bank
        status["last_built_at"] = last_built


# ── POST /api/memory/graph/retry ────────────────────────────────────────────


async def _bank_failed_op_ids(client: Any, bank_id: str, *, page: int, cap: int) -> list[str]:
    """Page the Hindsight ledger for ``bank_id`` and collect failed op ids.

    The list endpoint caps ``limit`` (empties out above ~100), so we walk it
    in ``page``-sized windows up to ``cap`` (a backstop against a runaway
    ledger). Best-effort: a page that fails to fetch ends the walk.
    """
    ids: list[str] = []
    offset = 0
    while offset < cap:
        try:
            resp = await client.request_json(
                "GET", f"/v1/default/banks/{bank_id}/operations?limit={page}&offset={offset}"
            )
        except Exception:
            break
        ops = resp.get("operations") if isinstance(resp, dict) else None
        if not ops:
            break
        ids += [o["id"] for o in ops if str(o.get("status")).lower() == "failed" and o.get("id")]
        if len(ops) < page:
            break
        offset += page
    return ids


@router.post("/graph/retry")
async def retry_failed_extractions(request: Request) -> dict[str, Any]:
    """Requeue every failed extraction/consolidation operation across banks.

    Graph extraction runs inside the Hindsight daemon; when the extraction
    slot is mis-pointed (ADR-0023) the ops pile up as ``failed``. Once the
    slot resolves again, this re-runs them (failed→completed) — rebuilding the
    graph for those memories and clearing the health panel's error count.

    Best-effort and idempotent: each failed op is re-POSTed to Hindsight's
    ``/operations/{id}/retry``; ops it declines (already running / no payload)
    count as ``skipped``. Returns a per-bank tally so the dashboard can toast
    ``N requeued``.
    """
    import asyncio

    # #3518: a retry is a write; refused while an embedder switch runs.
    require_writes_allowed()
    provider = getattr(request.app.state, "memory_provider", None)
    client = getattr(provider, "hindsight_client", None) if provider is not None else None
    if client is None:
        raise MemoryUnavailable("memory engine is not available on this hal0 instance")

    _PAGE = 100
    _CAP = 2000  # backstop; far above any real failed-op count

    banks = await _all_banks(client)
    if not isinstance(banks, list):
        raise MemoryUnavailable("could not enumerate memory banks")

    async def _retry_one(bank_id: str, op_id: str) -> bool:
        try:
            res = await client.request_json(
                "POST", f"/v1/default/banks/{bank_id}/operations/{op_id}/retry"
            )
        except Exception:
            return False
        # Hindsight replies {success: true, ...}; treat a 2xx with no explicit
        # success flag as queued too.
        return not isinstance(res, dict) or bool(res.get("success", True))

    per_bank: dict[str, dict[str, int]] = {}
    total_queued = total_skipped = 0

    async with record_action(
        request, category="memory", action="memory.graph.retry_failed", target="*"
    ) as rec:
        for entry in banks:
            bank_id = entry.get("bank_id") if isinstance(entry, dict) else entry
            if not bank_id:
                continue
            failed_ids = await _bank_failed_op_ids(client, bank_id, page=_PAGE, cap=_CAP)
            queued = skipped = 0
            # Bounded concurrency: the retry POST only requeues (cheap); the
            # heavy extraction runs later in the Hindsight worker pool.
            for i in range(0, len(failed_ids), 10):
                chunk = failed_ids[i : i + 10]
                for ok in await asyncio.gather(*[_retry_one(bank_id, x) for x in chunk]):
                    if ok:
                        queued += 1
                    else:
                        skipped += 1
            per_bank[bank_id] = {"queued": queued, "skipped": skipped, "failed": len(failed_ids)}
            total_queued += queued
            total_skipped += skipped
        rec.after = {"queued": total_queued, "skipped": total_skipped}

    return {"queued": total_queued, "skipped": total_skipped, "banks": per_bank}


# ── PUT /api/memory/graph ──────────────────────────────────────────────────


async def _propagate_shielded(
    slot: str,
    timeout_s: int,
    limits: ExtractionLimits | None = None,
    memory: Any = None,
) -> dict[str, Any]:
    """Propagate an extraction-slot/timeout/limits change, safe against cancellation.

    ``asyncio.to_thread`` submits :func:`~hal0.memory.extraction_env.apply_extraction_slot`
    to a real OS thread; cancelling the awaiting coroutine (client disconnect,
    shutdown, request timeout) does NOT stop that thread — it just makes the
    ``await`` raise early while the write/restart keeps running in the
    background. This is called from inside :func:`hal0_config_txn`'s critical
    section (#1682 review): an early return there would release the lock
    while the orphaned worker could still clobber the drop-in, letting a
    second PUT's propagation interleave with it — one write wins the drop-in,
    the other wins ``hal0.toml``, and they can disagree.

    Shield the wait so the underlying task is never itself cancelled, and if
    the *caller's* await is cancelled anyway, wait out the (already-running,
    un-cancellable) worker before re-raising — so the lock is held for the
    worker's true lifetime, not just until the first cancellation.

    That cleanup wait is ALSO shielded, in a loop (#1717 review): a second
    cancellation arriving while we're waiting out the first one (e.g. a
    request timeout followed by server shutdown) must not re-propagate
    early either — an unshielded ``await task`` there would exit and
    release the lock exactly like the bug this function exists to close.
    """
    from hal0.memory.extraction_env import (
        SHOWCASE_DROP_IN_PATH,
        apply_extraction_slot,
        apply_showcase_dropin,
    )

    def _apply() -> dict[str, Any]:
        # #3492: the showcase drop-in's concurrency caps are held to the
        # extraction limit and win over it (later drop-in), so a graph change
        # re-renders it too — written without its own restart; the extraction
        # apply below does the one reload + restart for both.
        showcase = None
        if memory is not None and SHOWCASE_DROP_IN_PATH.exists():
            showcase = apply_showcase_dropin(
                models=memory.models,
                decision=memory.decision,
                lanes=memory.lanes,
                graph=memory.graph,
                restart=False,
            )
        result = apply_extraction_slot(slot, timeout_s=timeout_s, limits=limits)
        if showcase is not None:
            result["showcase_dropin"] = showcase
        return result

    task = asyncio.ensure_future(asyncio.to_thread(_apply))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.shield(task)
        raise


@router.put("/graph")
async def update_graph_config(request: Request) -> dict[str, Any]:
    """Replace the ``[memory.graph]`` section (ADR-0023).

    Body shape: any subset of :class:`MemoryGraphConfig` fields
    (``enabled``, ``extraction_slot``, ``llm_timeout_s``, the
    ``extraction_*`` limits). The merge preserves un-set fields
    (PATCH-style "flip enabled but keep the slot") because dashboards
    typically send the delta, not the whole block.

    ``extraction_slot`` is validated against the live enabled-llm-slot set and
    ``extraction_model`` against the upstream catalogs; neither change
    restarts the engine (#2919): hindsight-api calls the fixed alias
    hal0/memory and hal0's /v1 resolves it per call. A timeout or
    extraction-limit change (#1834) propagates through the systemd drop-in +
    restart, and a stale or missing drop-in is repaired on any PUT. On
    success persists ``hal0.toml`` atomically and flips the live wrapper's
    reported state.
    """
    try:
        body = await request.json()
    except Exception as exc:
        raise BadRequest(
            "request body must be valid JSON",
            code="request.invalid_json",
            details={"error": str(exc)},
        ) from exc
    if not isinstance(body, dict):
        raise BadRequest("request body must be a JSON object", code="request.invalid_json")

    wrapper = _wrapper(request)

    # #3595: a NEW completion cap must clear every bank's retain chunk size,
    # or the engine refuses every retain into the banks it does not clear.
    # Checked before anything is written, and outside the config lock like
    # the audit at the end. Only a changed value is refused: a box that
    # already carries a conflicting cap can still save its other settings
    # (the warning below keeps naming the conflict). An engine that cannot be
    # read cannot refute the value, so it stands, as it does for a slot.
    requested_cap = body.get("extraction_max_tokens")
    if (
        isinstance(requested_cap, int)
        and not isinstance(requested_cap, bool)
        and requested_cap != load_hal0_config().memory.graph.extraction_max_tokens
    ):
        cap_audit = await _audit_retain_chunks(request, requested_cap)
        if cap_audit is not None and cap_audit.conflicts:
            worst = max(c.chunk_size for c in cap_audit.conflicts)
            names = ", ".join(f"{c.bank_id} ({c.chunk_size})" for c in cap_audit.conflicts)
            # The smallest cap that clears them, if the setting allows one.
            minimum = worst + 1 if worst + 1 <= _MAX_TOKENS_CEILING else None
            advice = (
                f"Choose a value of {minimum} or more, or lower those banks' retain chunk "
                "size first."
                if minimum is not None
                else "No value this setting allows clears them: lower those banks' retain "
                "chunk size first."
            )
            raise MemoryGraphMaxTokensBelowChunk(
                f"extraction_max_tokens = {requested_cap} is not above the retain chunk "
                f"size of {len(cap_audit.conflicts)} bank(s): {names}. The engine would "
                f"refuse every retain into them, so nothing was changed. {advice}",
                details={
                    "extraction_max_tokens": requested_cap,
                    "minimum": minimum,
                    "conflicts": [
                        {"bank_id": c.bank_id, "chunk_size": c.chunk_size}
                        for c in cap_audit.conflicts
                    ],
                },
            )

    # One serialized RMW path for every hal0.toml writer (#1721): the txn takes
    # the shared in-process lock plus the cross-process advisory lock and loads
    # the config from disk inside both. The whole critical section — including
    # the propagation below — stays inside it, deliberately: an unrelated writer
    # persisting a pre-propagation snapshot mid-flight is exactly the lost
    # update #1682 found.
    async with hal0_config_txn(request) as txn:
        cfg = txn.config
        current_raw = cfg.memory.graph.model_dump(mode="python")
        merged_raw = {**current_raw, **body}

        try:
            new_cfg = MemoryGraphConfig.model_validate(merged_raw)
        except ValidationError as exc:
            raise MemoryGraphConfigInvalid(
                "memory.graph config failed schema validation",
                details=_validation_error_details(exc),
            ) from exc

        slot_changed = new_cfg.extraction_slot != cfg.memory.graph.extraction_slot
        model_changed = new_cfg.extraction_model != cfg.memory.graph.extraction_model
        target_kind, _target_model = memory_engine_target(new_cfg)
        was_enabled = cfg.memory.graph.enabled
        timeout_changed = new_cfg.llm_timeout_s != cfg.memory.graph.llm_timeout_s
        new_limits = ExtractionLimits.from_config(new_cfg)
        limits_changed = new_limits != ExtractionLimits.from_config(cfg.memory.graph)
        # #3347: hal0.toml keeps what the operator asked for; the drop-in gets
        # it held to the extraction slot's --parallel. Slot changes can move the
        # clamp without touching a limit, which the drift check below catches.
        slot_parallel = await asyncio.to_thread(_ee.extraction_slot_parallel, new_cfg)
        render_limits = _ee.clamp_to_parallel(new_limits, slot_parallel)
        clamp_warning = _ee.concurrency_clamp_warning(new_cfg, slot_parallel)

        # Validate an EXPLICIT slot change against the live slot set —
        # reject an unknown / non-llm slot with the valid options so the
        # gate never flips onto a target that can't serve extraction.
        if slot_changed:
            available = await _enabled_llm_slots(request)
            if available and new_cfg.extraction_slot not in available:
                raise MemoryGraphSlotInvalid(
                    f"extraction_slot {new_cfg.extraction_slot!r} is not an enabled llm slot",
                    details={"available_slots": ", ".join(available)},
                )

        # #2919: an EXPLICIT upstream model must be one a configured upstream
        # advertises (the dispatcher's models cache), else every engine call
        # would 404. An empty cache (no upstreams wired) cannot refute the
        # choice, so — as for a slot with no slot set known — it stands.
        if model_changed and new_cfg.extraction_model:
            pickable = [row["id"] for row in await _available_upstream_models(request)]
            if pickable and new_cfg.extraction_model not in pickable:
                raise MemoryGraphModelInvalid(
                    f"extraction_model {new_cfg.extraction_model!r} is not a model any "
                    "configured upstream advertises",
                    details={"available_models": pickable},
                )

        # Whether this PUT needs to propagate to hindsight-api (drop-in
        # rewrite + restart). Since #2919 the drop-in carries only the LLM
        # timeout and the extraction limits — its model line is the fixed
        # alias hal0/memory, which hal0's /v1 resolves per call — so:
        #
        # * a slot or model change alone never propagates (the engine picks
        #   the new target up on its next call, no 60 s cold start);
        # * a timeout or limit change always does;
        # * drift (#1682 review) is repaired on ANY PUT, gate on or off and
        #   whatever the slot set looks like: a missing or pre-#2919 drop-in
        #   leaves the engine on whatever an older base unit pins (hal0/utility before #2925), so an
        #   upstream pick would otherwise be recorded but never take effect
        #   (the fresh-install shape, where utility seeds disabled). The
        #   #1717 reason to skip — a restart could pin the engine to an
        #   unverifiable slot — is gone with the slot gone from the file; the
        #   write is still best-effort and a failure is surfaced, never
        #   raised, so a bare {"enabled": false} always succeeds.
        needs_propagation = timeout_changed or limits_changed
        if not needs_propagation:
            from hal0.memory.extraction_env import drop_in_matches

            # #3388: compare what the unit carries too, so a later-sorting
            # drop-in overriding one of these keys is repaired-or-reported
            # instead of silently passing as "no drift".
            unit_env = await asyncio.to_thread(_ee.hindsight_unit_env)
            needs_propagation = not drop_in_matches(
                new_cfg.llm_timeout_s, limits=render_limits, unit_env=unit_env
            )

        # Flip the live wrapper's reported state BEFORE persisting.
        try:
            wrapper.set_graph_enabled(new_cfg.enabled, extraction_slot=new_cfg.extraction_slot)
        except ValueError as exc:
            raise MemoryGraphConfigInvalid(str(exc)) from exc

        # Persist BEFORE propagating (#1641). The propagation awaits a ~60s
        # restart, and cancelling that await (client disconnect, shutdown,
        # request timeout) does NOT stop the worker thread — with the save
        # afterwards the daemon could end up on the new slot while hal0.toml
        # still held the old one. Config is the source of truth and the
        # propagation is documented best-effort in the other direction (a
        # restart failure is surfaced, never rolled back), so saving first is
        # the ordering that cannot produce a silent divergence.
        cfg.memory.graph = new_cfg
        try:
            # ``txn.save`` also refreshes ``app.state.hal0_config`` — this route
            # writing straight to disk and leaving that cache stale is what let
            # a later settings PUT clobber the graph section (#1717 review).
            txn.save(cfg)
        except OSError as exc:
            raise Hal0Error(
                f"could not persist hal0 config: {exc}",
                details={"error": str(exc), "errno": getattr(exc, "errno", None)},
            ) from exc

        # Propagate the extraction slot + LLM timeout to hindsight-api (drop-in
        # + restart) so the engine's native extraction LLM follows the choice.
        # ``needs_propagation`` was already computed (and validated) above.
        propagation: dict[str, Any] | None = None
        if needs_propagation:
            # Thread hop (#1641): the propagation shells out to the privileged
            # seam and then waits on a hindsight-api restart — a bounded but
            # multi-second blocking call that would otherwise stall the whole
            # event loop for the engine's cold start. Shielded against
            # cancellation (see _propagate_shielded) so this lock's critical
            # section can't be exited early while the worker is still live.
            propagation = await _propagate_shielded(
                new_cfg.extraction_slot, new_cfg.llm_timeout_s, render_limits, cfg.memory
            )

        out = new_cfg.model_dump(mode="json")
        # Echo the live status so the dashboard's optimistic-update path
        # gets the counters in the same round trip without a second fetch.
        out["status"] = wrapper.graph_status()
        # #2919: what hal0/memory resolves to after this write — the engine
        # picks it up on its next call, no restart.
        out["target"] = {"kind": target_kind, "model": _target_model, "alias": MEMORY_ALIAS}
        if propagation is not None:
            out["propagation"] = propagation

    if slot_changed or model_changed:
        # Hermes writes auxiliary targets at provision time. Reuse its tracked
        # repair path when the configured target changes; an absent Hermes is
        # normal on boxes that do not bundle it.
        try:
            from hal0.api.agents.repair import reprovision_hermes_auxiliary

            await reprovision_hermes_auxiliary(request)
        except Exception as exc:
            log.warning("memory.hermes_aux_reprovision_unavailable", error=str(exc))

    # Extraction dispatches to hal0/<extraction_slot> whether or not the
    # reporting gate is on, so a slot change measures regardless of it.
    # Throughput preflight (#2353), outside the config lock: the probe can take
    # up to 30 s and must not hold every other hal0.toml writer. Enabling the
    # gate or changing the slot measures; a timeout / limit change re-projects
    # the cached measurement without touching the slot. A slow slot is a
    # warning in the response, never a refusal.
    # #2919: the probe measures the SLOT; with an upstream target there is no
    # slot in play, so it is skipped rather than measured and reported for a
    # lane the engine is not using.
    throughput: dict[str, Any] | None = None
    if target_kind != "slot":
        pass
    elif slot_changed or (new_cfg.enabled and not was_enabled):
        throughput = (
            await _measure_throughput(request, new_cfg.extraction_slot, new_cfg)
        ).as_dict()
    elif timeout_changed or limits_changed:
        throughput = _cached_throughput(request, new_cfg.extraction_slot, new_cfg)
    if throughput is not None:
        out["throughput"] = throughput
        if throughput["verdict"] == "too_slow":
            out["warnings"] = [throughput["message"]]
    if clamp_warning:
        out["warnings"] = [*out.get("warnings", []), clamp_warning]
    # #3215: warn when the cap does not clear a bank's retain chunk size. Outside
    # the config lock for the same reason as the probe; a down engine skips it.
    audit = await _audit_retain_chunks(request, new_cfg.extraction_max_tokens)
    if audit is not None and audit.message():
        out["chunk_check"] = audit.as_dict()
        out["warnings"] = [*out.get("warnings", []), audit.message()]
    return out


# ── REST shims for /api/memory/{add,search,list,delete} (#302) ─────────────
#
# Plain-HTTP veneer over the memory provider for callers that don't speak the
# MCP protocol (Hermes bootstrap CLI, dashboard Agents > Peers tab,
# in-process scripts). The MCP transport at /mcp/memory/mcp stays
# available for proper MCP clients; these routes are a parallel path
# for the much-larger HTTP-only audience.
#
# Why: #302 surfaced that the bootstrap + CLI + dashboard were all
# POSTing to /mcp/memory as if it were one-shot JSON-RPC. Real FastMCP
# transport needs initialize + session-tagged subsequent calls — that's
# work for a future MCP-SDK-client refactor. Until then, REST shims are
# the cheapest unblock so identity cards actually get written.


async def _extraction_window(request: Request, wrapper: Any) -> Any | None:
    """Resolve the live extraction slot's effective window, or ``None`` when unprovable/N-A.

    ``None`` covers "this provider doesn't do slot-dispatched extraction at
    all" (no ``hindsight_client`` — e.g. the in-memory ``PgVectorProvider``
    fallback) alongside "the catalog lookup itself failed" — both mean the
    caller cannot make a below-floor call, so ``memory_add`` must not block
    on it (same "unknown is not a pass, but it is also not a block" rule
    :mod:`hal0.agents.anchor_window` documents for its own callers).

    Resolves fully LOCALLY, on purpose — not via ``_aggregate_models``:

    * ``_aggregate_models`` honours the *caller's* ``owned_by`` query param /
      ``X-hal0-Model-Filter`` header. Those are discovery-surface curation;
      applied to an internal safety check they let arbitrary request
      metadata empty the catalog, degrade the verdict to ``unknown``, and
      silently disable the preflight.
    * ``_aggregate_models`` also fans out a live, uncached ``fetch_models``
      HTTP round-trip to every enabled upstream — several seconds of
      connect/read timeout per offline remote, on every memory write (a hot
      path: auto-retain fires on a timer for every agent on the box).

    The preflight needs neither: ``hal0/<slot>`` only ever resolves through
    the local slot-alias rows (:func:`hal0.api.hal0_slot_alias_models` — a
    slot_manager/model_registry read, no HTTP), and
    ``_resolve_virtual_model_entry`` matches the resolver's answer against
    exactly those rows, the same way chat dispatch does.
    """
    slot = getattr(wrapper, "extraction_slot", None)
    if not slot or getattr(wrapper, "hindsight_client", None) is None:
        return None
    # #2919: with an upstream model set, hal0/memory does not resolve to the
    # slot at all — its context window is not what the engine's extraction
    # call will see, so there is nothing to preflight here. Read the
    # lifespan's cached config: this is the memory-write hot path, and a
    # disk read + parse per write (or a 500 on a corrupt hal0.toml) has no
    # place in it.
    cfg = getattr(request.app.state, "hal0_config", None)
    graph = getattr(getattr(cfg, "memory", None), "graph", None)
    if graph is not None and getattr(graph, "extraction_model", None):
        return None

    from hal0.api import hal0_slot_alias_models
    from hal0.api.routes.v1 import _resolve_virtual_model_entry
    from hal0.memory.extraction_env import extraction_model_name, resolve_extraction_window

    slot_manager = getattr(request.app.state, "slot_manager", None)
    model_registry = getattr(request.app.state, "model_registry", None)
    if slot_manager is None or model_registry is None:
        return None

    model_name = extraction_model_name(slot)
    try:
        catalog = await hal0_slot_alias_models(slot_manager, model_registry)
    except Exception:
        return None
    try:
        entry = await _resolve_virtual_model_entry(request, model_name, catalog)
    except Exception:
        entry = None

    return resolve_extraction_window(
        slot, entry=entry, catalog=catalog, endpoint="the local slot catalog"
    )


async def extraction_ctx_preflight(app: Any, wrapper: Any) -> None:
    """Refuse a memory write the extraction slot can never process (#1903, #1930).

    The ONE owner of this rule: ``POST /api/memory/add`` calls it, and so does
    the MCP ``memory_add`` tool (via :func:`make_add_preflight`), which is the
    path agents actually retain through. Raises
    :class:`MemoryExtractionCtxTooSmall` when the resolved window is
    ``below_floor``; ``unknown`` and non-slot-dispatched providers pass.

    Resolves against ``app.state`` only — a header-less synthetic request is
    handed to :func:`_extraction_window`, so no caller-supplied metadata can
    reach the resolution (the PR #1917 finding-1 property), and the MCP side,
    which has no HTTP request of its own, takes the identical path.
    """
    window = await _extraction_window(Request({"type": "http", "app": app}), wrapper)
    if window is not None and window.verdict == "below_floor":
        log.warning(
            "memory.extraction_ctx_below_floor slot=%r effective=%r floor=%r",
            window.slot,
            window.effective,
            window.floor,
        )
        raise MemoryExtractionCtxTooSmall(
            window.message(),
            details={
                "slot": window.slot,
                "effective_context": window.effective,
                "required_context": window.floor,
            },
        )


def make_add_preflight(app: Any, wrapper: Any) -> Callable[[], Awaitable[None]]:
    """Bind :func:`extraction_ctx_preflight` for the MCP ``memory_add`` tool (#1930).

    MCP tool handlers only receive the memory provider, never the app, so the
    mount site binds both here and hands the zero-arg callable to
    :func:`hal0.mcp.memory.make_dispatcher` as ``add_preflight``.
    """

    async def _preflight() -> None:
        await extraction_ctx_preflight(app, wrapper)

    return _preflight


@router.post("/add")
async def memory_add(request: Request) -> dict[str, Any]:
    """Add a memory item. Body: ``{text, dataset?, tags?, metadata?,
    document_id?, update_mode?, append_document_id?, observation_scopes?,
    project?}``.

    ``project`` names the project the caller is working in (a repository
    name, say). hal0 resolves it against ``[memory.projects]`` and tags the
    write with one ``project:<slug>``; a caller does not write that tag by
    hand. The ``X-hal0-Project`` header carries the same value for a client
    that sets it once; the body field wins. A project-tagged memory is
    readable by every shared read (ADR-0058 decision 7b).

    Returns ``{id, timestamp}`` plus ``operation_id`` when the engine
    ingests asynchronously (Hindsight retain). Reuse ``document_id``
    across calls to upsert one logical document.

    ``update_mode`` says what a reused ``document_id`` does to the document
    already stored under it: ``"replace"`` (the engine's default when the
    field is absent) deletes it and stores the new text; ``"append"`` adds
    the new text to it.

    ``append_document_id`` is the one-field form of ``document_id`` plus
    ``update_mode: "append"``, for a caller that sends one id for many
    writes (a conversation, one turn at a time). It exists because the pair
    is unsafe to send to a hal0-api from before ``update_mode``: that server
    reads ``document_id``, drops the mode, and the engine replaces the
    document on every write. An unknown field is ignored there instead, so
    the write gets a fresh id and nothing is lost. It has exactly one
    meaning, and is refused beside ``document_id`` or ``update_mode``.

    The response carries ``update_mode`` when the provider reports it sent
    that mode to the engine; the route never adds it on its own. An
    appending caller treats a response without it as "this document was not
    appended to". ``observation_scopes`` is the engine's consolidation
    scoping, passed through as sent; when absent the provider decides.

    Identity headers (issue #317):

      - ``X-hal0-Agent``: agent identity. Stamped onto
        the wrapper's ``source`` field — server-injected so callers
        cannot lie. Absent header → ``"anonymous"``.
      - ``X-hal0-Private: 1``: opt into the private namespace.
        Promotes ``dataset`` to ``private:<agent>`` regardless of the
        body value.

    The body's ``source`` field is REJECTED — clients supplying it is
    treated as an attempt to impersonate, matching the MCP rule. Use
    the ``X-hal0-Agent`` header to claim identity.

    Returns ``{id, timestamp}`` from :meth:`MemoryProvider.add`.
    """
    body = await _read_json_body(request)
    text = body.get("text")
    if not isinstance(text, str) or not text:
        # BadRequest (400), not the bare Hal0Error base (which defaults to
        # code="system.internal", status=500) — a caller sending a wrong
        # field name landed here and got told the *server* was broken
        # (#1796) when the request body was the problem.
        raise BadRequest(
            "memory_add requires 'text' (non-empty string)",
            details={"path": "/api/memory/add"},
        )
    if "source" in body:
        # Source is server-injected from the X-hal0-Agent
        # header so callers cannot impersonate another agent in the
        # audit log.
        raise BadRequest(
            "memory_add 'source' is server-injected from X-hal0-Agent and cannot be supplied",
            details={"path": "/api/memory/add"},
        )

    agent_id = _agent_id(request)
    private = _is_private(request)
    try:
        dataset = resolve_write_dataset(
            body.get("dataset"),
            private=private,
            client_id=agent_id if agent_id != "anonymous" else None,
        )
    except MemoryNamespaceError as exc:
        raise MemoryNamespaceInvalid(str(exc)) from exc

    document_id = body.get("document_id")
    if document_id is not None and (
        not isinstance(document_id, str) or not DOCUMENT_ID_PATTERN.fullmatch(document_id)
    ):
        raise BadRequest(
            "memory_add 'document_id' must match the identity grammar (alnum/-/_ ≤64 chars)",
            details={"path": "/api/memory/add"},
        )
    if document_id is not None and document_id.startswith("private:") and not private:
        raise BadRequest(
            "memory_add a private:<agent>:<id> 'document_id' needs a private write",
            details={"path": "/api/memory/add"},
        )

    # Only what the caller sent is passed on: no default for either field
    # lives here (the provider owns the scoping default, the engine the mode).
    passthrough: dict[str, Any] = {}
    update_mode = body.get("update_mode")
    append_document_id = body.get("append_document_id")
    if append_document_id is not None:
        if document_id is not None or update_mode is not None:
            raise BadRequest(
                "memory_add 'append_document_id' cannot be combined with "
                "'document_id' or 'update_mode'",
                code="memory.append_document_id_conflict",
                details={"path": "/api/memory/add"},
            )
        if not isinstance(append_document_id, str) or not DOCUMENT_ID_PATTERN.fullmatch(
            append_document_id
        ):
            raise BadRequest(
                "memory_add 'append_document_id' must match the identity grammar "
                "(alnum/-/_ ≤64 chars)",
                details={"path": "/api/memory/add"},
            )
        if append_document_id.startswith("private:") and not private:
            raise BadRequest(
                "memory_add a private:<agent>:<id> 'append_document_id' needs a private write",
                details={"path": "/api/memory/add"},
            )
        document_id, update_mode = append_document_id, "append"
    if update_mode is not None:
        if update_mode not in _UPDATE_MODES:
            raise BadRequest(
                "memory_add 'update_mode' must be 'replace' or 'append'",
                details={"path": "/api/memory/add"},
            )
        if update_mode == "append" and document_id is None:
            raise BadRequest(
                "memory_add 'update_mode' = 'append' needs a 'document_id' to append to",
                details={"path": "/api/memory/add"},
            )
        passthrough["update_mode"] = update_mode
    observation_scopes = body.get("observation_scopes")
    if observation_scopes is not None:
        if not isinstance(observation_scopes, (str, list)):
            raise BadRequest(
                "memory_add 'observation_scopes' must be a string or a list of tag lists",
                details={"path": "/api/memory/add"},
            )
        passthrough["observation_scopes"] = observation_scopes
    # The project the caller is working in (ADR-0058 decision 4a): the body
    # field, else the header. The provider resolves the name; nothing is
    # passed on when the caller named none.
    project = body.get("project")
    if project is not None and not isinstance(project, str):
        raise BadRequest(
            "memory_add 'project' must be a string",
            details={"path": "/api/memory/add"},
        )
    project = (project or "").strip() or request.headers.get(_PROJECT_HEADER, "").strip()
    if project:
        passthrough["project"] = project

    wrapper = _wrapper(request)

    # #3518: while `hal0 memory embedder switch` holds the write gate, refuse
    # with the typed 503 before any other preflight has a say.
    require_writes_allowed()

    # #1903: preflight the extraction slot's effective window against the
    # extraction prompt's own footprint BEFORE the retain is attempted. A
    # slot too small to fit the prompt can never complete extraction no
    # matter what is retained, so failing here — before a document id is
    # even minted — beats a 200 for a write the engine was always going to
    # drop (or, worse, one it answers by persisting prompt scaffolding as
    # a "fact"). ``unknown`` (no evidence either way) does not block: a
    # preflight that can't prove the slot is broken must not refuse writes
    # on a healthy box just because the catalog lookup came back thin.
    await extraction_ctx_preflight(request.app, wrapper)

    # Returned as the provider built it: ``update_mode`` is in there only when
    # the provider sent that mode to the engine (see the docstring).
    return await wrapper.add(
        text=text,
        dataset=dataset,
        tags=body.get("tags") or [],
        source=agent_id,
        metadata=body.get("metadata") or {},
        client_id=agent_id if agent_id != "anonymous" else None,
        document_id=document_id,
        **passthrough,
    )


async def _engine_read(call: Awaitable[Any]) -> Any:
    """Await a memory read; an engine that cannot be reached is the typed 503.

    A write already answers ``memory.engine_unavailable`` when the engine's
    port refuses the connection. A read used to surface the raw connection
    error as a 500. The engine is unreachable on purpose for the whole of
    ``hal0 memory embedder switch`` (#3518), so reads say so too.
    """
    try:
        return await call
    except (ConnectionError, httpx.NetworkError, httpx.ConnectTimeout) as exc:
        raise MemoryEngineUnavailable() from exc


@router.post("/search")
async def memory_search(request: Request) -> dict[str, Any]:
    """Search memory. Body: ``{query, limit?, dataset?, tags?, before?, after?,
    project?}``.

    Identity headers behave like ``/add`` — ``X-hal0-Private: 1``
    expands a default-empty ``dataset`` to ``[shared, private:<agent>]``
    so a private-mode caller sees both their own scoped
    items + the shared bucket without per-call opt-in.

    ``project`` narrows the read to one project plus global memory; with
    none, or ``"*"``, every project is read (ADR-0058 decision 7b).

    Returns ``{items: [MemoryRecord, ...]}`` — wrapped in an envelope so
    we can add ``next_cursor`` / counters later without breaking clients.
    """
    body = await _read_json_body(request)
    query = body.get("query")
    if not isinstance(query, str) or not query:
        raise BadRequest(
            "memory_search requires 'query' (non-empty string)",
            details={"path": "/api/memory/search"},
        )

    agent_id = _agent_id(request)
    private = _is_private(request)
    try:
        dataset = resolve_read_datasets(
            body.get("dataset"),
            private=private,
            client_id=agent_id if agent_id != "anonymous" else None,
        )
    except MemoryNamespaceError as exc:
        raise MemoryNamespaceInvalid(str(exc)) from exc

    project = _read_project(body.get("project"), "/api/memory/search")
    wrapper = _wrapper(request)
    items = await _engine_read(
        wrapper.search(
            query=query,
            limit=int(body.get("limit", 10)),
            dataset=dataset,
            tags=body.get("tags") or [],
            before=body.get("before"),
            after=body.get("after"),
            client_id=agent_id if agent_id != "anonymous" else None,
            **project,
        )
    )
    return {"items": items}


@router.post("/recall")
async def memory_recall(request: Request) -> dict[str, Any]:
    """Token-budgeted recall (Hindsight's preferred path).

    Body: ``{query, max_tokens?, types?, dataset?, tags?, project?}``.
    Identity + namespace resolution behave like ``/search`` (X-hal0-Agent +
    X-hal0-Private), and so does ``project``. Returns
    ``{items: [MemoryItem, ...]}`` ordered by relevance.

    Falls back to ``search`` semantics on engines without a richer recall
    (the ABC default), so this route is safe regardless of active engine.

    Contract note (#1026): this is the NAMESPACE recall — ACL-scoped,
    cross-bank fan-out, envelope ``{items}``. It is distinct from the bank
    console recall ``POST /api/memory/banks/{bank}/recall`` (single-bank
    Hindsight passthrough, envelope ``{results}``). Same verb, different scope.
    """
    body = await _read_json_body(request)
    query = body.get("query")
    if not isinstance(query, str) or not query:
        raise BadRequest(
            "memory_recall requires 'query' (non-empty string)",
            details={"path": "/api/memory/recall"},
        )
    agent_id = _agent_id(request)
    private = _is_private(request)
    try:
        dataset = resolve_read_datasets(
            body.get("dataset"),
            private=private,
            client_id=agent_id if agent_id != "anonymous" else None,
        )
    except MemoryNamespaceError as exc:
        raise MemoryNamespaceInvalid(str(exc)) from exc

    project = _read_project(body.get("project"), "/api/memory/recall")
    wrapper = _wrapper(request)
    items = await _engine_read(
        wrapper.recall(
            query=query,
            types=body.get("types"),
            max_tokens=int(body.get("max_tokens", 4096)),
            dataset=dataset,
            tags=body.get("tags") or [],
            tags_match=body.get("tags_match"),
            client_id=agent_id if agent_id != "anonymous" else None,
            **project,
        )
    )
    return {"items": items}


@router.post("/reflect")
async def memory_reflect(request: Request) -> dict[str, Any]:
    """Ask the engine to answer ``query`` from memory (LLM synthesis).

    Body: ``{query, budget?, max_tokens?, tags?, tags_match?,
    response_schema?, dataset?, project?}``. Returns the engine's answer,
    ``{text, structured_output?, usage?, ...}``, or ``{status:
    "unsupported"}`` on an engine that cannot reflect. Slow by nature: the
    engine runs an agentic loop, minutes on local hardware.

    This is the NAMESPACE reflect, the sibling of ``/recall``: identity comes
    from ``X-hal0-Agent`` and the provider picks the bank. It reads ONE bank,
    the one a write with the same headers would land in: in the two-bank
    layout ``hal0:shared``, or ``hal0:private`` when ``X-hal0-Private: 1``
    is sent; on a store still on its old layout the platform bank (which,
    unified, also holds every agent's private memories) or, split, the
    caller's own private bank. ``project`` narrows it as it narrows
    ``/recall``.

    Two rules keep other agents' private memories out of the answer, and the
    provider applies both (``HindsightProvider.reflect``), so the MCP
    ``memory_reflect`` tool gets the same ones. Facts and observations are
    filtered by tag (the visibility rule, or the caller's own ``agent:`` tag
    on ``hal0:private``). Mental models cannot be filtered that way, so on a
    bank that holds other agents' private memories the reflect runs with the
    engine's ``exclude_mental_models`` and uses none.

    The bank console's ``POST /api/memory/banks/{bank}/reflect`` is a
    different thing: a verbatim passthrough to a bank the operator names,
    with no identity and neither rule.
    """
    path = {"path": "/api/memory/reflect"}
    body = await _read_json_body(request)
    query = body.get("query")
    if not isinstance(query, str) or not query.strip():
        raise BadRequest("memory_reflect requires 'query' (non-empty string)", details=path)
    budget = body.get("budget", "low")
    if budget not in _REFLECT_BUDGETS:
        raise BadRequest("memory_reflect 'budget' must be 'low', 'mid' or 'high'", details=path)
    max_tokens = body.get("max_tokens", 4096)
    if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens < 1:
        raise BadRequest("memory_reflect 'max_tokens' must be a positive integer", details=path)
    tags = body.get("tags")
    if tags is not None and not (isinstance(tags, list) and all(isinstance(t, str) for t in tags)):
        raise BadRequest("memory_reflect 'tags' must be a list of strings", details=path)
    tags_match = body.get("tags_match")
    if tags_match is not None and tags_match not in _TAGS_MATCH_MODES:
        raise BadRequest(
            "memory_reflect 'tags_match' must be one of " + ", ".join(_TAGS_MATCH_MODES),
            details=path,
        )
    response_schema = body.get("response_schema")
    if response_schema is not None and not isinstance(response_schema, dict):
        raise BadRequest("memory_reflect 'response_schema' must be an object", details=path)

    agent_id = _agent_id(request)
    client_id = agent_id if agent_id != "anonymous" else None
    try:
        dataset = resolve_write_dataset(
            body.get("dataset"), private=_is_private(request), client_id=client_id
        )
    except MemoryNamespaceError as exc:
        raise MemoryNamespaceInvalid(str(exc)) from exc

    project = _read_project(body.get("project"), path["path"])
    wrapper = _wrapper(request)
    # The provider turns the caller's identity and tags into the engine's
    # tag filter, and leaves mental models out where the bank it reads holds
    # other agents' private memories. This route also asks for that
    # exclusion itself, from the bank this reflect actually reads: a provider
    # that cannot say is treated as sharing one, because leaving mental
    # models out costs some answer quality and using one built from another
    # agent's private notes is a leak.
    holds_others = getattr(wrapper, "holds_other_agents_private", None)
    shared_with_other_agents = bool(holds_others(dataset)) if callable(holds_others) else True
    try:
        result = await wrapper.reflect(
            query=query,
            dataset=dataset,
            client_id=client_id,
            budget=budget,
            max_tokens=max_tokens,
            tags=tags,
            tags_match=tags_match,
            exclude_mental_models=shared_with_other_agents,
            response_schema=response_schema,
            **project,
        )
    except httpx.TimeoutException as exc:
        err = MemoryReflectFailed("the memory engine did not finish the reflect in time")
        err.status = 504
        raise err from exc
    except httpx.HTTPStatusError as exc:
        upstream_status = exc.response.status_code
        err = MemoryReflectFailed(
            "the memory engine refused the reflect",
            details={"upstream_status": upstream_status},
        )
        # A request the engine calls malformed is the caller's to fix. Every
        # other engine status is a gateway failure, 404 included: this route
        # answering 404 has to keep meaning "no such route" to a client that
        # is working out whether its hal0 can reflect at all.
        if upstream_status in (400, 422):
            err.status = upstream_status
        raise err from exc
    except httpx.HTTPError as exc:
        raise MemoryEngineUnavailable() from exc
    return dict(result) if isinstance(result, dict) else {"text": str(result)}


@router.post("/context")
async def memory_context(request: Request) -> dict[str, Any]:
    """Return citation-ready, shared Hindsight context for chat RAG.

    This surface deliberately exposes no dataset, bank, tags, private-mode,
    or caller identity controls. This endpoint always uses
    the public ``shared`` namespace as anonymous; explicit private/project
    memory operations continue to go through the scoped recall/MCP surfaces.
    """
    body = await _read_json_body(request)
    query = body.get("query")
    if not isinstance(query, str) or not query.strip():
        raise BadRequest(
            "memory_context requires 'query' (non-empty string)",
            details={"path": "/api/memory/context"},
        )

    def _bounded_int(name: str, default: int, low: int, high: int) -> int:
        value = body.get(name, default)
        if isinstance(value, bool):
            raise BadRequest(f"memory_context '{name}' must be an integer")
        try:
            parsed = int(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise BadRequest(f"memory_context '{name}' must be an integer") from exc
        return min(high, max(low, parsed))

    budget = body.get("budget", "low")
    if not isinstance(budget, str) or budget not in {"low", "mid"}:
        raise BadRequest("memory_context 'budget' must be one of: low, mid")
    prefer_observations = body.get("prefer_observations", True)
    if not isinstance(prefer_observations, bool):
        raise BadRequest("memory_context 'prefer_observations' must be a boolean")
    min_scores = body.get("min_scores")
    if min_scores is not None:
        if not isinstance(min_scores, dict) or any(
            not isinstance(key, str)
            or isinstance(value, bool)
            or not isinstance(value, (int, float))
            for key, value in min_scores.items()
        ):
            raise BadRequest("memory_context 'min_scores' must map names to numeric scores")
        min_scores = {key: float(value) for key, value in min_scores.items()}

    query = query.strip()[:_CONTEXT_MAX_QUERY_CHARS]
    started = time.monotonic()
    try:
        result = await asyncio.wait_for(
            build_memory_context(
                _wrapper(request),
                query,
                fact_tokens=_bounded_int("fact_tokens", 1024, 0, 4096),
                chunk_tokens=_bounded_int("chunk_tokens", 1536, 0, 4096),
                max_sources=_bounded_int("max_sources", 8, 1, 20),
                budget=budget,
                prefer_observations=prefer_observations,
                min_scores=min_scores,
            ),
            _CONTEXT_TIMEOUT_S,
        )
    except TimeoutError as exc:
        raise MemoryContextTimeout("memory recall took too long") from exc
    log.info(
        "memory.context.completed query=%s contexts=%d facts=%d latency_ms=%d",
        hashlib.sha256(query.encode("utf-8", errors="replace")).hexdigest()[:12],
        len(result["contexts"]),
        len(result["facts"]),
        int((time.monotonic() - started) * 1000),
    )
    return result


@router.get("/list")
async def memory_list(
    request: Request,
    dataset: str | None = None,
    bank: str | None = None,
    cursor: str | None = None,
    limit: int = 50,
    project: str | None = None,
) -> dict[str, Any]:
    """Paginated list. Returns ``{items: [...], next_cursor: str | null}``.

    ``?project=`` keeps one project plus global memory, as ``/search``
    does; with none, or ``*``, every project.

    Identity rules mirror ``/search``: this is a READ route, so it resolves
    through :func:`resolve_read_datasets` like ``/search``/``/recall`` do —
    ``X-hal0-Private: 1`` with no explicit ``?dataset=`` expands to
    ``[shared, private:<client_id>]`` (not just the caller's own bucket) so
    the ``hal0 agent memory list`` CLI subcommand sees the same scope a
    search would. (#1669 fixed this route using the WRITE resolver instead,
    which — being write-shaped — also narrowed the no-``?dataset=``
    private-mode case to the private bucket alone, unlike ``/search``.)

    ``?bank=`` is a convenience alias for the dashboard's Hindsight bank
    browser: a bank id (``private__hermes``, the platform bank's own name, or
    the two-bank private bank, which answers for the caller's own
    ``private:<agent>``) is translated to the matching dataset namespace
    (``private:hermes``) when no explicit ``?dataset=`` is given. If both are
    supplied and conflict, the explicit ``dataset`` wins.

    Like every namespace resolution in this module, the alias is still
    bound by the closed-set rule (module docstring in
    ``hal0.memory.namespace``): a caller may only ever address their OWN
    ``private:<client_id>`` bucket. ``bank=private__hermes`` resolves to
    hermes's bucket only when the caller's own identity IS hermes
    (``X-hal0-Agent: hermes`` + ``X-hal0-Private: 1``); any other caller's
    private-mode request still resolves to their OWN bucket, and a
    non-private caller naming ``private__<anything>`` still 400s — the
    alias is sugar for spelling your own bank id, never a door into another
    agent's.
    """
    agent_id = _agent_id(request)
    if bank is not None:
        # The platform bank ([memory] bank, ADR-0052) answers for ``shared``
        # whatever the operator named it, and the two-bank private bank
        # ([memory] private_bank) for the caller's own ``private:<agent>``;
        # any other bank id keeps the ``private__<agent>`` ->
        # ``private:<agent>`` spelling.
        provider = getattr(request.app.state, "memory_provider", None)
        platform_bank = getattr(provider, "platform_bank", "shared")
        private_bank = getattr(provider, "private_bank", None)
        if bank == platform_bank:
            bank_dataset = "shared"
        elif isinstance(private_bank, str) and bank == private_bank:
            bank_dataset = f"private:{agent_id}"
        else:
            bank_dataset = bank_to_namespace(bank)
        if dataset is None:
            dataset = bank_dataset
        elif dataset != bank_dataset:
            log.info(
                "memory_list: ?dataset=%r overrides conflicting ?bank=%r (->%r)",
                dataset,
                bank,
                bank_dataset,
            )

    private = _is_private(request)
    try:
        resolved = resolve_read_datasets(
            dataset,
            private=private,
            client_id=agent_id if agent_id != "anonymous" else None,
        )
    except MemoryNamespaceError as exc:
        raise MemoryNamespaceInvalid(str(exc)) from exc

    scope = _read_project(project, "/api/memory/list")
    wrapper = _wrapper(request)
    return await _engine_read(
        wrapper.list_items(
            dataset=resolved,
            cursor=cursor,
            limit=limit,
            client_id=agent_id if agent_id != "anonymous" else None,
            **scope,
        )
    )


#: The code ``POST /api/memory/delete`` refuses an agent principal's body with
#: when its ``ids`` is not exactly one id (ADR-0065).
AGENT_BULK_DELETE_CODE = "memory.delete.agent_single_id"

#: The code ``POST /api/memory/delete`` refuses an agent principal's one-id
#: body with when its ``dataset`` would make the MCP ``memory_delete`` wait for
#: approval: a list, or a namespace other than ``shared`` or the caller's own
#: (:func:`hal0.mcp.admin.is_gated`, #4178).
AGENT_DATASET_DELETE_CODE = "memory.delete.agent_dataset"


@router.post("/delete")
async def memory_delete(request: Request) -> dict[str, int]:
    """Delete by id. Body: ``{ids: [...], dataset?}``. Returns ``{deleted: int}``.

    ``ids`` are the ``id`` field every read surface returns
    (``/api/memory/list``, ``/api/memory/search``, ``/units``, recall): the
    **document id** for a world/experience fact, and the unit's own id for an
    **observation**, which has no document. The engine only ever deletes
    documents, so a per-fact id (``metadata.fact_id``) resolves to its owning
    document (#1456) and an observation id resolves to the documents of its
    source facts, whose deletion cascades the observation (#2747). An
    observation with a single source document deletes that document. One
    derived from more than one document is refused with a 400
    ``memory.delete.observation_multi_source`` whose ``details.document_ids``
    lists them, so one id never deletes several documents; the caller deletes
    those ids explicitly instead. The ACL below runs against the observation
    and every source; one source the caller could not read withholds the
    whole observation.

    ``dataset`` optionally directs the engine's bank sweep (``shared`` or
    the caller's own ``private:<client_id>``; ADR 0005). It goes through
    the same ``resolve_read_datasets`` closed-set
    resolver the MCP surface uses — a list that names no addressable
    namespace is a 400, never a silent widening to ``shared`` (#1451).

    Identity headers **are** consulted: in unified-bank mode the single
    shared bank holds every agent's ``visibility:private`` docs and every
    project's docs, so the delete is gated on the same ACL the read paths
    enforce (``_deletable_ids``) — a doc the caller could not have read in
    this call is withheld. The wrapper's audit log stamps the call with the
    agent identity either way.

    A caller of the ``agent`` tier (ADR-0065) deletes one id per call: a body
    whose ``ids`` is not a list of exactly one id is refused with 403
    :data:`AGENT_BULK_DELETE_CODE`, as the admin MCP tool surface gates a
    delete of more than one id. Its one-id body is refused with 403
    :data:`AGENT_DATASET_DELETE_CODE` when its ``dataset`` would make the MCP
    ``memory_delete`` wait for approval (:func:`hal0.mcp.admin.is_gated`): a
    list, or a namespace other than ``shared`` or the caller's own.
    """
    body = await _read_json_body(request)
    ids = body.get("ids")
    is_agent = judged_principal(request).tier == "agent"
    if is_agent and not (isinstance(ids, list) and len(ids) == 1):
        raise Forbidden(
            "an agent key deletes one memory id per call",
            code=AGENT_BULK_DELETE_CODE,
            details={"path": "/api/memory/delete"},
        )
    if not isinstance(ids, list) or not ids:
        raise BadRequest(
            "memory_delete requires 'ids' (non-empty list)",
            details={"path": "/api/memory/delete"},
        )
    agent_id = _agent_id(request)
    if is_agent:
        from hal0.mcp.admin import is_gated

        if is_gated(
            "memory_delete",
            {"ids": ids, "dataset": body.get("dataset")},
            client_id=agent_id if agent_id != "anonymous" else None,
            tier="agent",
        ):
            raise Forbidden(
                "an agent key deletes from shared memory or its own private memory only",
                code=AGENT_DATASET_DELETE_CODE,
                details={"path": "/api/memory/delete"},
            )
    private = _is_private(request)
    requested = body.get("dataset")
    provider = getattr(request.app.state, "memory_provider", None)
    platform_bank = getattr(provider, "platform_bank", DEFAULT_DATASET)
    dataset: str | list[str] | None
    if requested is None or (isinstance(requested, str) and not requested.strip()):
        dataset = None
    elif (
        not is_agent
        and not private
        and agent_id == "anonymous"
        and not request.headers.get(_AGENT_HEADER)
        and isinstance(requested, str)
        and is_agent_bank(requested)
    ):
        # 2.0 operator delete from a per-agent private bank (``hal0:agent:<name>``).
        # Agent-tier callers were refused above by ``is_gated``; callers carrying
        # ``X-hal0-Agent`` still go through the closed-set namespace resolver below.
        dataset = requested
    else:
        # #1451: this branch used to forward a list verbatim
        # (``[str(d) for d in requested]``), skipping the closed-set
        # resolver the MCP surface goes through — the exact two-surface
        # drift ``hal0.memory.namespace`` exists to prevent.
        # Like ``memory_list``, an operator naming the platform bank
        # (``hal0:shared`` or custom ``[memory] bank``) addresses ``shared``.
        if not is_agent and isinstance(requested, str) and requested == platform_bank:
            effective_requested: str | list[str] = DEFAULT_DATASET
        else:
            effective_requested = requested if isinstance(requested, list) else str(requested)
        try:
            dataset = resolve_read_datasets(
                effective_requested,
                private=private,
                client_id=agent_id if agent_id != "anonymous" else None,
            )
        except MemoryNamespaceError as exc:
            raise MemoryNamespaceInvalid(str(exc)) from exc
    wrapper = _wrapper(request)
    # #1024 hardening: id-scoped delete is destructive — record it (actor +
    # ids + resolved dataset/bank + outcome) so removals are attributable.
    async with record_action(
        request,
        category="memory",
        action="memory.items.delete",
        target=",".join(str(i) for i in ids)[:200],
        before={"dataset": dataset},
    ):
        return await wrapper.delete(
            ids=ids,
            client_id=agent_id if agent_id != "anonymous" else None,
            dataset=dataset,
        )


async def _read_json_body(request: Request) -> dict[str, Any]:
    """Tolerant JSON body parser (mirrors v1.py:_read_json_body)."""
    try:
        body = await request.json()
    except Exception as exc:
        raise BadRequest(
            "request body must be valid JSON",
            code="request.invalid_json",
            details={"error": str(exc)},
        ) from exc
    if not isinstance(body, dict):
        raise BadRequest("request body must be a JSON object", code="request.invalid_json")
    return body


# ── Helper exports for tests ────────────────────────────────────────────────


__all__ = [
    "DEFAULT_DATASET",
    "MemoryAgentIdInvalid",
    "MemoryExtractionCtxTooSmall",
    "MemoryGraphConfig",
    "MemoryGraphConfigInvalid",
    "MemoryGraphSlotInvalid",
    "MemoryNamespaceInvalid",
    "MemoryUnavailable",
    "router",
]
