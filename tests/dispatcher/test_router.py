"""Unit tests for ``hal0.dispatcher.router.Dispatcher``.

Covers all four resolution paths from PLAN.md §3:

    1. registry            — exact ModelRegistry binding
    2. passthrough         — upstream's cached /v1/models already has the id
    3. cold-cache prefetch — fanout + recheck (Tier 2 timeout + Tier 3 single-flight)
    4. legacy fallback     — path/name heuristics in router.resolve_by_capability

Plus the structured-envelope assertions for every ``dispatch.*`` error code
(PLAN.md §5 Tier 1 — no silent swallowing).
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.requests import Request

from hal0.api.middleware import error_codes
from hal0.dispatcher.router import (
    Dispatcher,
    LegacyResolutionFailed,
    NoRouteFound,
    RegistryLoadFailed,
    UnknownUpstream,
    UpstreamCall,
)
from hal0.errors import CapabilityMismatch
from hal0.upstreams.registry import Upstream, UpstreamRegistry

# ── test doubles ──────────────────────────────────────────────────────────────


class FakeUpstreamRegistry(UpstreamRegistry):
    """In-memory UpstreamRegistry usable as a drop-in for unit tests."""

    def __init__(self, upstreams: list[Upstream]) -> None:
        super().__init__()
        self._store: dict[str, Upstream] = {u.name: u for u in upstreams}

    def list(self) -> list[Upstream]:  # type: ignore[override]
        return list(self._store.values())

    def get(self, name: str) -> Upstream | None:  # type: ignore[override]
        return self._store.get(name)

    def __getitem__(self, name: str) -> Upstream:
        # Dispatcher Step 1 indexes the registry for a known-present name.
        return self._store[name]


class FakeModelRegistry:
    """Minimal ModelRegistry surface — only what Dispatcher uses."""

    def __init__(
        self,
        routes: dict[str, str] | None = None,
        raise_on: Exception | None = None,
    ) -> None:
        self._routes = routes or {}
        self._raise = raise_on

    def route_for(self, model_id: str) -> str | None:
        if self._raise is not None:
            raise self._raise
        return self._routes.get(model_id)


def make_request(path: str = "/v1/chat/completions", method: str = "POST") -> Request:
    """Build a minimal Starlette Request without going through a real client.

    Body parsing is short-circuited by passing ``body`` directly to
    ``Dispatcher.dispatch()``.
    """
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [
            (b"content-type", b"application/json"),
            (b"authorization", b"Bearer client-secret"),
        ],
        "scheme": "http",
        "server": ("testserver", 80),
        "client": ("127.0.0.1", 12345),
        "http_version": "1.1",
        "root_path": "",
    }
    return Request(scope)


def make_slot(name: str = "chat", url: str = "http://127.0.0.1:8081/v1") -> Upstream:
    return Upstream(name=name, kind="slot", url=url, slot_name=name)


def make_remote(name: str, url: str) -> Upstream:
    return Upstream(name=name, kind="remote", url=url)


# ── 1. registry-exact path ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_registry_exact_routes_to_bound_upstream_when_online() -> None:
    primary = make_slot("chat", "http://127.0.0.1:8081/v1")
    upstreams = FakeUpstreamRegistry([primary])
    models = FakeModelRegistry(routes={"qwen3-4b": "chat"})

    async def online(_u: Upstream) -> bool:
        return True

    dispatcher = Dispatcher(
        upstream_registry=upstreams,
        model_registry=models,
        is_online=online,
        cached_models=lambda name: ["qwen3-4b"] if name == "chat" else [],
    )

    call = await dispatcher.dispatch(
        make_request(),
        body={"model": "qwen3-4b", "messages": []},
    )

    assert isinstance(call, UpstreamCall)
    assert call.upstream_name == "chat"
    assert call.resolution_path == "registry"
    assert call.target_url == "http://127.0.0.1:8081/v1/chat/completions"
    # Body model is preserved when it matches what the slot serves.
    assert json.loads(call.body)["model"] == "qwen3-4b"


@pytest.mark.asyncio
async def test_dispatch_carries_the_request_read_timeout_onto_the_call() -> None:
    """#3347: the route layer's per-request read timeout (the memory engine's
    llm_timeout_s) reaches the call the dispatcher forwards — with the config
    key that set it, so the 504 body names the right knob (#3471)."""
    from hal0.dispatcher.lane_pin import set_read_timeout

    primary = make_slot("chat", "http://127.0.0.1:8081/v1")

    async def online(_u: Upstream) -> bool:
        return True

    dispatcher = Dispatcher(
        upstream_registry=FakeUpstreamRegistry([primary]),
        model_registry=FakeModelRegistry(routes={"qwen3-4b": "chat"}),
        is_online=online,
        cached_models=lambda name: ["qwen3-4b"] if name == "chat" else [],
    )
    plain = await dispatcher.dispatch(make_request(), body={"model": "qwen3-4b", "messages": []})
    assert plain.read_timeout_s is None
    assert plain.read_timeout_key == ""

    request = make_request()
    set_read_timeout(request, 900, config_key="[memory.graph].llm_timeout_s")
    call = await dispatcher.dispatch(request, body={"model": "qwen3-4b", "messages": []})
    assert call.read_timeout_s == 900.0
    assert call.read_timeout_key == "[memory.graph].llm_timeout_s"


@pytest.mark.asyncio
async def test_registry_remaps_body_when_requested_model_not_in_slot() -> None:
    """Slot-as-truth: rewrite body.model to what the slot actually has loaded."""
    primary = make_slot("chat")
    upstreams = FakeUpstreamRegistry([primary])
    models = FakeModelRegistry(routes={"qwen3-4b": "chat"})

    async def online(_u: Upstream) -> bool:
        return True

    # Slot advertises a DIFFERENT model from the registry binding.
    dispatcher = Dispatcher(
        upstream_registry=upstreams,
        model_registry=models,
        is_online=online,
        cached_models=lambda name: ["different-model"] if name == "chat" else [],
    )

    call = await dispatcher.dispatch(
        make_request(),
        body={"model": "qwen3-4b", "messages": []},
    )
    assert call.resolution_path == "registry"
    assert json.loads(call.body)["model"] == "different-model"


@pytest.mark.asyncio
async def test_registry_binding_to_unknown_upstream_raises_typed_error() -> None:
    upstreams = FakeUpstreamRegistry([])  # nothing registered
    models = FakeModelRegistry(routes={"qwen3-4b": "ghost-slot"})
    dispatcher = Dispatcher(upstream_registry=upstreams, model_registry=models)

    with pytest.raises(UnknownUpstream) as exc:
        await dispatcher.dispatch(make_request(), body={"model": "qwen3-4b"})
    assert exc.value.code == "dispatch.unknown_upstream"
    assert exc.value.details["upstream"] == "ghost-slot"


@pytest.mark.asyncio
async def test_registry_load_failure_raises_typed_error() -> None:
    """Tier 1: registry read errors must NOT be silently swallowed."""
    upstreams = FakeUpstreamRegistry([make_slot("chat")])
    models = FakeModelRegistry(raise_on=RuntimeError("disk on fire"))
    dispatcher = Dispatcher(upstream_registry=upstreams, model_registry=models)

    with pytest.raises(RegistryLoadFailed) as exc:
        await dispatcher.dispatch(make_request(), body={"model": "qwen3-4b"})
    assert exc.value.code == "dispatch.registry_unavailable"
    assert exc.value.status == 503


# ── 2. passthrough path ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_passthrough_when_upstream_cache_has_model() -> None:
    remote = make_remote("openrouter", "https://openrouter.ai/api/v1")
    upstreams = FakeUpstreamRegistry([make_slot("chat"), remote])
    # No registry binding for this id.
    models = FakeModelRegistry(routes={})

    cache = {"openrouter": ["meta/llama-3.1-405b"]}
    dispatcher = Dispatcher(
        upstream_registry=upstreams,
        model_registry=models,
        cached_models=lambda name: cache.get(name, []),
    )

    call = await dispatcher.dispatch(
        make_request(),
        body={"model": "meta/llama-3.1-405b"},
    )
    assert call.upstream_name == "openrouter"
    assert call.resolution_path == "passthrough:openrouter"


# ── 3. cold-cache prefetch path ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_cold_cache_prefetch_populates_then_routes() -> None:
    """Tier 3: the resolution path explicitly tags ``passthrough-prefetched``."""
    remote = make_remote("anthropic", "https://api.anthropic.com/v1")
    upstreams = FakeUpstreamRegistry([remote])
    models = FakeModelRegistry(routes={})

    # cache starts empty, fetch_models populates it.
    cache: dict[str, list[str]] = {"anthropic": []}

    async def fetch(u: Upstream) -> list[str]:
        cache[u.name] = ["claude-opus-4-7"]
        return cache[u.name]

    dispatcher = Dispatcher(
        upstream_registry=upstreams,
        model_registry=models,
        cached_models=lambda name: cache.get(name, []),
        fetch_models=fetch,
    )

    call = await dispatcher.dispatch(
        make_request(),
        body={"model": "claude-opus-4-7"},
    )
    assert call.resolution_path == "passthrough-prefetched:anthropic"
    assert call.upstream_name == "anthropic"


@pytest.mark.asyncio
async def test_prefetch_respects_configurable_timeout() -> None:
    """Tier 2: prefetch_timeout_s is configurable; we set a tight one."""
    remote = make_remote("slow", "https://slow.example.com/v1")
    upstreams = FakeUpstreamRegistry([remote])
    models = FakeModelRegistry(routes={})

    async def slow_fetch(_u: Upstream) -> list[str]:
        await asyncio.sleep(5.0)  # would hang past the timeout
        return ["never-arrives"]

    dispatcher = Dispatcher(
        upstream_registry=upstreams,
        model_registry=models,
        cached_models=lambda _name: [],
        fetch_models=slow_fetch,
        prefetch_timeout_s=0.05,
    )

    # No legacy slot upstream exists either, so we expect NoRouteFound after timeout.
    with pytest.raises(NoRouteFound) as exc:
        await dispatcher.dispatch(make_request(), body={"model": "never-arrives"})
    assert exc.value.code == "dispatch.no_route"


@pytest.mark.asyncio
async def test_prefetch_respects_parallel_cap() -> None:
    """[dispatcher].prefetch_parallel_cap bounds cold-prefetch concurrency.

    Five cold remotes with a cap of 2: the recording fetcher must never
    observe more than 2 legs in flight at once, while all legs still run
    (the semaphore serialises, not drops).
    """
    remotes = [make_remote(f"r{i}", f"https://r{i}.example.com/v1") for i in range(5)]
    upstreams = FakeUpstreamRegistry(remotes)
    models = FakeModelRegistry(routes={})

    in_flight = 0
    max_in_flight = 0
    legs_run = 0

    async def recording_fetch(_u: Upstream) -> list[str]:
        nonlocal in_flight, max_in_flight, legs_run
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        legs_run += 1
        await asyncio.sleep(0.01)
        in_flight -= 1
        return []

    dispatcher = Dispatcher(
        upstream_registry=upstreams,
        model_registry=models,
        cached_models=lambda _name: [],
        fetch_models=recording_fetch,
        prefetch_timeout_s=5.0,
        prefetch_parallel_cap=2,
    )

    with pytest.raises(NoRouteFound):
        await dispatcher.dispatch(make_request(), body={"model": "nowhere"})

    assert legs_run == 5, "every cold remote must still be prefetched"
    assert max_in_flight <= 2, f"cap of 2 exceeded: saw {max_in_flight} concurrent legs"


# ── #2919: an upstream-only request never falls through to a slot ───────────
#
# The memory engine's `hal0/memory` alias rewrites to a bare upstream model id
# at the route layer and marks the request upstream-only. When no remote
# advertises that id (cold cache, provider offline, id typo) the request must
# fail loudly — never land on the agent anchor or the flm slot via step 4,
# which would silently run memory extraction on the operator's chat lane.


@pytest.mark.asyncio
async def test_upstream_only_request_fails_instead_of_falling_through_to_a_slot() -> None:
    from hal0.dispatcher.lane_pin import set_upstream_only
    from hal0.dispatcher.router import UpstreamUnavailable

    anchor = make_slot("agent")
    remote = make_remote("minimax", "https://api.minimax.io/v1")
    upstreams = FakeUpstreamRegistry([anchor, remote])
    models = FakeModelRegistry(routes={})

    async def fetch(_u: Upstream) -> list[str]:
        raise RuntimeError("offline")

    dispatcher = Dispatcher(
        upstream_registry=upstreams,
        model_registry=models,
        cached_models=lambda name: [],
        fetch_models=fetch,
    )
    request = make_request()
    set_upstream_only(request, "MiniMax-M2.5")
    with pytest.raises(UpstreamUnavailable) as ei:
        await dispatcher.dispatch(request, body={"model": "MiniMax-M2.5"})
    assert ei.value.details["model"] == "MiniMax-M2.5"
    assert ei.value.details["upstream_only"] is True


@pytest.mark.asyncio
async def test_upstream_only_request_still_routes_to_its_remote_when_advertised() -> None:
    from hal0.dispatcher.lane_pin import set_upstream_only

    anchor = make_slot("agent")
    remote = make_remote("minimax", "https://api.minimax.io/v1")
    upstreams = FakeUpstreamRegistry([anchor, remote])
    models = FakeModelRegistry(routes={})
    cache = {"minimax": ["MiniMax-M2.5"]}
    dispatcher = Dispatcher(
        upstream_registry=upstreams,
        model_registry=models,
        cached_models=lambda name: cache.get(name, []),
    )
    request = make_request()
    set_upstream_only(request, "MiniMax-M2.5")
    call = await dispatcher.dispatch(request, body={"model": "MiniMax-M2.5"})
    assert call.upstream_name == "minimax"
    assert call.resolution_path == "passthrough:minimax"


@pytest.mark.asyncio
async def test_upstream_only_colon_id_never_lands_on_the_npu_slot() -> None:
    """Rule 5 sends any ``a:b`` id to the flm slot; an upstream-only
    ``vendor/model:free`` must not take that exit either."""
    from hal0.dispatcher.lane_pin import set_upstream_only
    from hal0.dispatcher.router import UpstreamUnavailable

    flm = make_slot("flm", "http://127.0.0.1:8088/v1")
    anchor = make_slot("agent")
    remote = make_remote("openrouter", "https://openrouter.ai/api/v1")
    dispatcher = Dispatcher(
        upstream_registry=FakeUpstreamRegistry([flm, anchor, remote]),
        model_registry=FakeModelRegistry(routes={}),
        cached_models=lambda name: [],
        fetch_models=lambda _u: _async_empty(),
    )
    request = make_request()
    set_upstream_only(request, "minimax/minimax-m3:free")
    with pytest.raises(UpstreamUnavailable):
        await dispatcher.dispatch(request, body={"model": "minimax/minimax-m3:free"})


async def _async_empty() -> list[str]:
    return []


# ── 4. legacy fallback path ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_legacy_fallback_routes_to_primary_when_nothing_else_matches() -> None:
    # ADR-0023: the fallback anchor is the `agent` slot (was `chat`).
    anchor = make_slot("agent")
    upstreams = FakeUpstreamRegistry([anchor])
    models = FakeModelRegistry(routes={})  # no binding

    dispatcher = Dispatcher(upstream_registry=upstreams, model_registry=models)
    call = await dispatcher.dispatch(
        make_request(),
        body={"model": "some-unknown-model"},
    )
    assert call.resolution_path == "legacy_slot:agent"
    assert call.upstream_name == "agent"


@pytest.mark.asyncio
async def test_legacy_fallback_routes_embeddings_to_embed_slot() -> None:
    embed = make_slot("embed", "http://127.0.0.1:8082/v1")
    upstreams = FakeUpstreamRegistry([embed])
    models = FakeModelRegistry(routes={})

    dispatcher = Dispatcher(upstream_registry=upstreams, model_registry=models)
    call = await dispatcher.dispatch(
        make_request(path="/v1/embeddings"),
        body={"input": "hello"},
    )
    assert call.resolution_path == "legacy_slot:embed"
    assert call.upstream_name == "embed"


@pytest.mark.asyncio
async def test_legacy_fallback_routes_colon_model_to_npu_slot() -> None:
    """Rule 5: an FLM tag-style ``name:tag`` model id routes to the flm slot.

    Locks the capability/path heuristic that pins ``qwen3:0.6b`` (and any
    ``name:tag`` id) to the ``flm`` slot when the registry and warm caches
    have nothing to say — the last-resort step in ``dispatch()``.
    """
    flm = make_slot("flm", "http://127.0.0.1:8089/v1")
    upstreams = FakeUpstreamRegistry([flm])
    models = FakeModelRegistry(routes={})

    dispatcher = Dispatcher(upstream_registry=upstreams, model_registry=models)
    call = await dispatcher.dispatch(
        make_request(),
        body={"model": "qwen3:0.6b"},
    )
    assert call.resolution_path == "legacy_slot:flm"
    assert call.upstream_name == "flm"


@pytest.mark.asyncio
async def test_legacy_fallback_chat_request_naming_embed_model_raises_typed_mismatch() -> None:
    """#1894: a chat/completions request naming an embed/rerank-hinted model
    must raise a typed ``CapabilityMismatch`` (409) instead of being silently
    forwarded to the embed slot — which can never serve a chat request and
    would otherwise leak that slot's raw upstream 500 to the client.
    """
    embed = make_slot("embed", "http://127.0.0.1:8082/v1")
    upstreams = FakeUpstreamRegistry([embed])
    models = FakeModelRegistry(routes={})

    dispatcher = Dispatcher(upstream_registry=upstreams, model_registry=models)
    with pytest.raises(CapabilityMismatch) as exc:
        await dispatcher.dispatch(
            make_request(path="/v1/chat/completions"),
            body={"model": "bge-m3-embed", "messages": [{"role": "user", "content": "hi"}]},
        )
    assert exc.value.code == "dispatch.capability_mismatch"
    assert exc.value.status == 409
    assert exc.value.details["model"] == "bge-m3-embed"
    assert exc.value.details["slot"] == "embed"


@pytest.mark.asyncio
async def test_legacy_fallback_chat_request_naming_rerank_model_raises_typed_mismatch() -> None:
    """Same gate for the ``rerank`` name hint (#1894)."""
    embed = make_slot("embed", "http://127.0.0.1:8082/v1")
    upstreams = FakeUpstreamRegistry([embed])
    models = FakeModelRegistry(routes={})

    dispatcher = Dispatcher(upstream_registry=upstreams, model_registry=models)
    with pytest.raises(CapabilityMismatch) as exc:
        await dispatcher.dispatch(
            make_request(path="/v1/chat/completions"),
            body={"model": "bge-rerank-v2", "messages": [{"role": "user", "content": "hi"}]},
        )
    assert exc.value.code == "dispatch.capability_mismatch"
    assert exc.value.details["slot"] == "embed"


@pytest.mark.asyncio
async def test_warm_cache_passthrough_chat_request_to_embed_slot_raises_typed_mismatch() -> None:
    """#1894's stated repro: the embed slot is LOADED and advertises its model.

    The warm-cache passthrough step resolves the request long before the
    capability/path heuristics run, so the gate must sit at the dispatch
    choke point — a chat request naming the slot's own advertised model
    (the NORMAL prod state per known-issues.yaml) gets the typed 409, not
    the embed server's raw upstream 500.
    """
    embed = make_slot("embed", "http://127.0.0.1:8082/v1")
    upstreams = FakeUpstreamRegistry([embed])
    models = FakeModelRegistry(routes={})

    dispatcher = Dispatcher(
        upstream_registry=upstreams,
        model_registry=models,
        cached_models=lambda name: ["nomic-embed-text-v1.5"] if name == "embed" else [],
    )
    with pytest.raises(CapabilityMismatch) as exc:
        await dispatcher.dispatch(
            make_request(path="/v1/chat/completions"),
            body={
                "model": "nomic-embed-text-v1.5",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
    assert exc.value.code == "dispatch.capability_mismatch"
    assert exc.value.status == 409
    assert exc.value.details["slot"] == "embed"
    assert exc.value.details["resolution_path"] == "passthrough:embed"
    # The resolved call rides on the exception so the metrics seam
    # (RequestSeam.record_error) can attribute the failed request.
    assert exc.value.upstream_call.upstream_name == "embed"
    assert exc.value.upstream_call.resolved_model == "nomic-embed-text-v1.5"


@pytest.mark.asyncio
async def test_registry_bound_chat_request_to_embed_slot_raises_typed_mismatch() -> None:
    """#1894 via the registry step: an explicit model→embed binding must not
    smuggle a chat request past the capability gate either.
    """
    embed = make_slot("embed", "http://127.0.0.1:8082/v1")
    upstreams = FakeUpstreamRegistry([embed])
    models = FakeModelRegistry(routes={"nomic-embed-text-v1.5": "embed"})

    dispatcher = Dispatcher(
        upstream_registry=upstreams,
        model_registry=models,
        cached_models=lambda name: ["nomic-embed-text-v1.5"] if name == "embed" else [],
    )
    with pytest.raises(CapabilityMismatch) as exc:
        await dispatcher.dispatch(
            make_request(path="/v1/chat/completions"),
            body={
                "model": "nomic-embed-text-v1.5",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
    assert exc.value.code == "dispatch.capability_mismatch"
    assert exc.value.details["resolution_path"] == "registry"


@pytest.mark.asyncio
async def test_container_backed_embed_slot_chat_request_raises_typed_mismatch() -> None:
    """#1894 via Step 0 container preemption: a container-backed embed slot
    (kind="remote" with slot_name) advertising the model hits the same gate.
    """
    embed_container = Upstream(
        name="embed",
        kind="remote",
        url="http://127.0.0.1:8082/v1",
        slot_name="embed",
    )
    upstreams = FakeUpstreamRegistry([embed_container])
    models = FakeModelRegistry(routes={})

    dispatcher = Dispatcher(
        upstream_registry=upstreams,
        model_registry=models,
        cached_models=lambda name: ["nomic-embed-text-v1.5"] if name == "embed" else [],
    )
    with pytest.raises(CapabilityMismatch) as exc:
        await dispatcher.dispatch(
            make_request(path="/v1/chat/completions"),
            body={
                "model": "nomic-embed-text-v1.5",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
    assert exc.value.code == "dispatch.capability_mismatch"
    assert exc.value.details["resolution_path"] == "container:embed"


@pytest.mark.asyncio
async def test_embed_offline_unknown_embed_named_model_keeps_clean_no_route_404() -> None:
    """Offline contract (regressions.yaml): with NO embed slot registered, an
    unknown model that merely contains "embed" must keep returning the clean
    typed ``dispatch.no_route`` 404 — NOT a 409 asserting a capability hal0
    never disclosed.
    """
    upstreams = FakeUpstreamRegistry([])
    models = FakeModelRegistry(routes={})

    dispatcher = Dispatcher(upstream_registry=upstreams, model_registry=models)
    with pytest.raises(NoRouteFound) as exc:
        await dispatcher.dispatch(
            make_request(path="/v1/chat/completions"),
            body={
                "model": "totally-made-up-embedder",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
    assert exc.value.code == "dispatch.no_route"
    assert exc.value.status == 404


@pytest.mark.asyncio
async def test_embeddings_request_to_loaded_embed_slot_still_routes() -> None:
    """Non-regression for the gate: the embed slot's OWN endpoint shape is
    untouched — /v1/embeddings naming the advertised model still resolves and
    forwards normally.
    """
    embed = make_slot("embed", "http://127.0.0.1:8082/v1")
    upstreams = FakeUpstreamRegistry([embed])
    models = FakeModelRegistry(routes={})

    dispatcher = Dispatcher(
        upstream_registry=upstreams,
        model_registry=models,
        cached_models=lambda name: ["nomic-embed-text-v1.5"] if name == "embed" else [],
    )
    call = await dispatcher.dispatch(
        make_request(path="/v1/embeddings"),
        body={"model": "nomic-embed-text-v1.5", "input": "hi"},
    )
    assert call.upstream_name == "embed"
    assert call.resolution_path == "passthrough:embed"
    assert call.target_url == "http://127.0.0.1:8082/v1/embeddings"


@pytest.mark.asyncio
async def test_legacy_fallback_with_no_primary_raises_typed_no_route() -> None:
    """When even legacy resolution can't find a slot, raise typed NoRouteFound."""
    upstreams = FakeUpstreamRegistry([])  # nothing registered
    models = FakeModelRegistry(routes={})

    dispatcher = Dispatcher(upstream_registry=upstreams, model_registry=models)
    with pytest.raises(NoRouteFound) as exc:
        await dispatcher.dispatch(make_request(), body={"model": "anything"})
    assert exc.value.code == "dispatch.no_route"
    assert isinstance(exc.value.__cause__, LegacyResolutionFailed)


# ── path defaults ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_missing_model_id_uses_path_default_for_embeddings() -> None:
    embed = make_slot("embed")
    upstreams = FakeUpstreamRegistry([embed])
    models = FakeModelRegistry(routes={"embed": "embed"})

    async def online(_u: Upstream) -> bool:
        return True

    dispatcher = Dispatcher(
        upstream_registry=upstreams,
        model_registry=models,
        is_online=online,
        cached_models=lambda name: ["embed"] if name == "embed" else [],
    )
    call = await dispatcher.dispatch(
        make_request(path="/v1/embeddings"),
        body={"input": "x"},
    )
    assert call.upstream_name == "embed"
    assert call.resolution_path == "registry"


# ── structured error envelope ────────────────────────────────────────────────


def test_dispatch_errors_render_structured_envelope() -> None:
    """Assert every dispatch.* error round-trips through the error middleware
    into the documented ``{"error": {"code": "dispatch.*", ...}}`` envelope.
    """
    app = FastAPI()
    error_codes.install(app)

    from hal0.dispatcher.router import (
        DispatchError,
        NoRouteFound,
        RegistryLoadFailed,
        UnknownUpstream,
    )

    @app.get("/raises/no-route")
    async def _no_route() -> None:
        raise NoRouteFound("nothing found", details={"model": "x"})

    @app.get("/raises/unknown")
    async def _unknown() -> None:
        raise UnknownUpstream("bad bind", details={"upstream": "ghost"})

    @app.get("/raises/regfail")
    async def _regfail() -> None:
        raise RegistryLoadFailed("registry down")

    @app.get("/raises/base")
    async def _base() -> None:
        raise DispatchError("generic dispatch error")

    client = TestClient(app)

    cases: list[tuple[str, int, str]] = [
        ("/raises/no-route", 404, "dispatch.no_route"),
        ("/raises/unknown", 400, "dispatch.unknown_upstream"),
        ("/raises/regfail", 503, "dispatch.registry_unavailable"),
        ("/raises/base", 500, "dispatch.error"),
    ]
    for path, status, code in cases:
        resp = client.get(path)
        assert resp.status_code == status, (path, resp.json())
        payload: dict[str, Any] = resp.json()
        assert "error" in payload, payload
        assert payload["error"]["code"] == code
        assert "message" in payload["error"]
        assert "details" in payload["error"]
        assert payload["error"]["code"].startswith("dispatch.")


# ── decision logging ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_decision_logging_runs_on_every_resolution() -> None:
    """Tier 2: every dispatch decision emits one structured log line.

    We don't pin the exact log content — just verify the logger fires.
    """
    import structlog

    from hal0.dispatcher import router as router_module

    captured: list[tuple[str, dict[str, Any]]] = []

    def _capture(logger: Any, method_name: str, event_dict: dict[str, Any]) -> dict[str, Any]:
        captured.append((event_dict.get("event", ""), dict(event_dict)))
        # Raise DropEvent so structlog short-circuits before hitting the default
        # PrintLogger (which can't handle structured kwargs).
        raise structlog.DropEvent

    old = structlog.get_config()
    structlog.configure(processors=[_capture], cache_logger_on_first_use=False)
    # If a previously-loaded module (Cognee in tests/memory) ran
    # ``structlog.configure(cache_logger_on_first_use=True)``, the
    # dispatcher's module-level BoundLoggerLazyProxy has cached its
    # ``.bind`` to the *old* processor list — our re-configure above
    # does NOT retroactively rebind cached proxies. Drop the cached
    # bind so the next ``log.info`` call materializes a fresh
    # BoundLogger that picks up our ``_capture`` processor.
    cached_bind = router_module.log.__dict__.pop("bind", None)
    try:
        anchor = make_slot("agent")
        upstreams = FakeUpstreamRegistry([anchor])
        models = FakeModelRegistry(routes={})
        dispatcher = Dispatcher(upstream_registry=upstreams, model_registry=models)
        await dispatcher.dispatch(make_request(), body={"model": "anything"})
    finally:
        # Restore the dispatcher's prior cached bind (if any) before
        # restoring the global config, so subsequent tests see the
        # same proxy state they would have seen without this test.
        if cached_bind is not None:
            router_module.log.bind = cached_bind  # type: ignore[method-assign]
        structlog.configure(**old)

    events = [e for e, _ in captured]
    assert "dispatch.decision" in events


# ── B1: backend-aware lazy-load on forward() (ADR-0022) ────────────────────────


class _FakeSlotManager:
    """Minimal SlotManager surface for the forward() lazy-load gate.

    Tracks whether ``load`` was called and reports a fixed slot state via
    ``_current_state`` / the #696 public interface (``state`` /
    ``is_ready_for_dispatch``) so we can drive both the cold-miss and
    already-loaded branches of ``_ensure_slot_loaded_backend_aware``.
    """

    _DISPATCHABLE = frozenset(["ready", "serving", "idle"])

    def __init__(self, state: Any) -> None:
        self._state = state
        self.load_calls: list[str] = []

    def _current_state(self, name: str) -> Any:
        return self._state

    def state(self, name: str) -> Any:
        """Public #696 wrapper — delegates to _current_state."""
        return self._current_state(name)

    def is_ready_for_dispatch(self, name: str) -> bool:
        """Public #696 ready-set check."""
        s = self._current_state(name)
        return getattr(s, "value", str(s)) in self._DISPATCHABLE

    async def load(self, slot_name: str, model_id: str | None = None) -> None:
        self.load_calls.append(slot_name)
        # Stays in the same (non-ready) state — emulates a load still in
        # flight so the subsequent ready-check raises SlotLoading.

    def serving(self, slot_name: str):
        manager = self

        class _Ctx:
            async def __aenter__(self) -> None:
                return None

            async def __aexit__(self, *a: Any) -> None:
                return None

        _ = manager
        return _Ctx()


@pytest.mark.asyncio
async def test_forward_cold_miss_kicks_backend_aware_load_then_raises_loading() -> None:
    """Slot resolved + model NOT loaded → SlotManager.load called, SlotLoading raised."""
    from hal0.dispatcher.router import SlotLoading
    from hal0.slots.state import SlotState

    sm = _FakeSlotManager(state=SlotState.OFFLINE)
    dispatcher = Dispatcher(slot_manager=sm)  # type: ignore[arg-type]
    call = UpstreamCall(
        upstream_name="chat",
        target_url="http://127.0.0.1:8081/v1/chat/completions",
        body=json.dumps({"model": "chat"}).encode(),
        slot_name="chat",
    )
    with pytest.raises(SlotLoading):
        await dispatcher.forward(call)
    # The backend-aware load was kicked on the cold miss.
    assert sm.load_calls == ["chat"]
    # And the body was NOT mutated (no llamacpp_backend injection).
    assert json.loads(call.body) == {"model": "chat"}


@pytest.mark.asyncio
async def test_forward_already_loaded_skips_load_and_forwards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Model already loaded (slot READY) → no load call, normal forward."""
    from hal0.dispatcher import router as router_mod
    from hal0.slots.state import SlotState

    sm = _FakeSlotManager(state=SlotState.READY)
    dispatcher = Dispatcher(slot_manager=sm)  # type: ignore[arg-type]
    call = UpstreamCall(
        upstream_name="chat",
        target_url="http://127.0.0.1:8081/v1/chat/completions",
        body=json.dumps({"model": "chat"}).encode(),
        slot_name="chat",
    )

    forwarded: dict[str, Any] = {}

    async def _fake_forward_with_serving(self: Any, c: UpstreamCall):
        forwarded["called"] = True
        forwarded["body"] = c.body
        from fastapi.responses import Response

        return Response(content=b"ok", status_code=200)

    monkeypatch.setattr(router_mod.Dispatcher, "_forward_with_serving", _fake_forward_with_serving)
    resp = await dispatcher.forward(call)
    assert resp.status_code == 200
    # No load on the warm path.
    assert sm.load_calls == []
    assert forwarded.get("called") is True
    # Body never carries an injected llamacpp_backend.
    assert json.loads(forwarded["body"]) == {"model": "chat"}


@pytest.mark.asyncio
async def test_forward_crash_looping_slot_surfaces_retryable_503() -> None:
    """Issue i4: SlotCrashLooping from the crash-loop breaker surfaces as-is
    (503 + retry_after_s) — never re-wrapped into the non-retryable
    SlotLoadFailed 502 (#987)."""
    from hal0.slots.state import SlotCrashLooping, SlotState

    class _CrashLoopingSlotManager(_FakeSlotManager):
        async def load(self, slot_name: str, model_id: str | None = None) -> None:
            self.load_calls.append(slot_name)
            raise SlotCrashLooping(
                f"slot {slot_name!r} failed 3 consecutive load(s)",
                details={"slot": slot_name, "failures": 3, "retry_after_s": 20},
            )

    sm = _CrashLoopingSlotManager(state=SlotState.ERROR)
    dispatcher = Dispatcher(slot_manager=sm)  # type: ignore[arg-type]
    call = UpstreamCall(
        upstream_name="utility",
        target_url="http://127.0.0.1:8085/v1/chat/completions",
        body=json.dumps({"model": "utility"}).encode(),
        slot_name="utility",
    )
    with pytest.raises(SlotCrashLooping) as exc_info:
        await dispatcher.forward(call)
    assert exc_info.value.status == 503
    assert exc_info.value.details["retry_after_s"] == 20
    assert sm.load_calls == ["utility"]


# ── container-slot preemption over a stale registry binding ────────────────────


@pytest.mark.asyncio
async def test_container_slot_preempts_stale_registry_binding() -> None:
    """A loaded container slot is authoritative for its advertised model.

    A registry binding pointed at some other/unreachable upstream must not
    win over a live container slot advertising the same model id: when a
    container remote (kind="remote" + slot_name) advertises the id, it MUST
    win at Step 0 — else requests for a container-backed model dead-end on
    the stale binding and 404 (cutover #662 regression).
    """
    stale = Upstream(name="stale", kind="remote", url="http://127.0.0.1:8080/v1")
    chat = Upstream(name="chat", kind="remote", url="http://127.0.0.1:8102/v1", slot_name="chat")
    upstreams = FakeUpstreamRegistry([stale, chat])
    # Registry binds the model to the stale upstream (the live bug condition).
    models = FakeModelRegistry(routes={"qwopus3.6-27b-v2": "stale"})

    async def online(_u: Upstream) -> bool:
        return True

    cache = {"stale": ["qwopus3.6-27b-v2"], "chat": ["qwopus3.6-27b-v2"]}
    dispatcher = Dispatcher(
        upstream_registry=upstreams,
        model_registry=models,
        is_online=online,
        cached_models=lambda name: cache.get(name, []),
    )

    call = await dispatcher.dispatch(
        make_request(),
        body={"model": "qwopus3.6-27b-v2", "messages": []},
    )

    assert call.upstream_name == "chat"
    assert call.container_slot_name == "chat"
    assert call.target_url == "http://127.0.0.1:8102/v1/chat/completions"


# ── DR-12: capability heuristics extraction — public surface preservation ─────


def test_resolve_by_capability_reexported_from_router() -> None:
    """DR-12: resolve_by_capability lives in _capability_resolve but stays
    re-exported from router (same object, in __all__) so every existing
    call site and importer keeps working unchanged after the extraction."""
    import hal0.dispatcher.router as r
    from hal0.dispatcher import _capability_resolve as cr

    assert r.resolve_by_capability is cr.resolve_by_capability
    assert "resolve_by_capability" in r.__all__
    # LegacyResolutionFailed is raised by the extracted function and imported
    # by external callers from router — the identity must be preserved too.
    assert r.LegacyResolutionFailed is cr.LegacyResolutionFailed
    assert "LegacyResolutionFailed" in r.__all__


# ── enabled=False gating (operator kill-switch) ───────────────────────────────


@pytest.mark.asyncio
async def test_disabled_remote_skipped_on_warm_cache() -> None:
    """A disabled remote must not win passthrough even with a warm cache."""
    import dataclasses

    remote = dataclasses.replace(
        make_remote("openrouter", "https://openrouter.ai/api/v1"), enabled=False
    )
    upstreams = FakeUpstreamRegistry([remote])
    models = FakeModelRegistry(routes={})
    dispatcher = Dispatcher(
        upstream_registry=upstreams,
        model_registry=models,
        cached_models=lambda name: ["meta/llama-3.1-405b"] if name == "openrouter" else [],
    )

    with pytest.raises((NoRouteFound, LegacyResolutionFailed)):
        await dispatcher.dispatch(
            make_request(), body={"model": "meta/llama-3.1-405b", "messages": []}
        )


@pytest.mark.asyncio
async def test_registry_binding_to_disabled_upstream_falls_through() -> None:
    """An explicit ModelRegistry binding to a disabled upstream behaves like
    an offline one — fall through, not UnknownUpstream."""
    import dataclasses

    slot = make_slot("chat")
    remote = dataclasses.replace(
        make_remote("openrouter", "https://openrouter.ai/api/v1"), enabled=False
    )
    upstreams = FakeUpstreamRegistry([slot, remote])
    models = FakeModelRegistry(routes={"meta/llama-3.1-405b": "openrouter"})
    dispatcher = Dispatcher(
        upstream_registry=upstreams,
        model_registry=models,
        # Slot cache warm so Step 2 can still route slot-served models.
        cached_models=lambda name: ["qwen3-4b"] if name == "chat" else [],
    )

    with pytest.raises((NoRouteFound, LegacyResolutionFailed)):
        await dispatcher.dispatch(
            make_request(), body={"model": "meta/llama-3.1-405b", "messages": []}
        )


@pytest.mark.asyncio
async def test_enabled_remote_still_routes() -> None:
    """Control: the same setup with enabled=True routes via passthrough."""
    remote = make_remote("openrouter", "https://openrouter.ai/api/v1")
    upstreams = FakeUpstreamRegistry([remote])
    models = FakeModelRegistry(routes={})
    dispatcher = Dispatcher(
        upstream_registry=upstreams,
        model_registry=models,
        cached_models=lambda name: ["meta/llama-3.1-405b"] if name == "openrouter" else [],
    )

    call = await dispatcher.dispatch(
        make_request(), body={"model": "meta/llama-3.1-405b", "messages": []}
    )
    assert call.upstream_name == "openrouter"
    assert call.resolution_path == "passthrough:openrouter"


@pytest.mark.asyncio
async def test_disabled_remote_excluded_from_cold_prefetch() -> None:
    """Step 3 must not fan /v1/models fetches out to disabled remotes."""
    import dataclasses

    fetched: list[str] = []
    remote = dataclasses.replace(
        make_remote("openrouter", "https://openrouter.ai/api/v1"), enabled=False
    )
    upstreams = FakeUpstreamRegistry([remote])
    models = FakeModelRegistry(routes={})

    async def fetch(u: Upstream) -> list[str]:
        fetched.append(u.name)
        return ["meta/llama-3.1-405b"]

    dispatcher = Dispatcher(
        upstream_registry=upstreams,
        model_registry=models,
        fetch_models=fetch,
        cached_models=lambda name: [],
    )

    with pytest.raises((NoRouteFound, LegacyResolutionFailed)):
        await dispatcher.dispatch(
            make_request(), body={"model": "meta/llama-3.1-405b", "messages": []}
        )
    assert fetched == []
