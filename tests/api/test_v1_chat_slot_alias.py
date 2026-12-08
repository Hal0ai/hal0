"""Chat-slot alias → model-id translation (hermes-role-slots).

Co-resident chat slots (``primary`` / ``agent-hermes`` / ``utility``) are
addressable by their ALIAS (= slot name). The ``/v1`` route layer rewrites
a chat-slot alias to that slot's configured model id BEFORE routing, then
the request flows down the normal dispatch path. This is a thin
translation — NOT per-slot upstream routing.

These tests cover the translation map builders + the route-layer rewrite
(including the cached-body overwrite that downstream consumers re-reading
``request.body()`` observe), without depending on a live backend.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

import hal0.api as hal0_api
from hal0.api import hal0_chat_slot_alias_map, hal0_chat_slot_model_ids


class _FakeSlotManager:
    def __init__(self, configs: list[dict[str, Any]]):
        self._configs = configs

    async def iter_configs(self) -> list[dict[str, Any]]:
        return list(self._configs)


def _three_chat_slots() -> list[dict[str, Any]]:
    return [
        {
            "name": "primary",
            "type": "llm",
            "port": 8001,
            "model": {"default": "qwen3-coder-next-reap-40b-a3b-q4kxl"},
        },
        {
            "name": "agent-hermes",
            "type": "llm",
            "port": 8001,
            "model": {"default": "hermes-4-14b-q5km"},
        },
        {
            "name": "utility",
            "type": "llm",
            "port": 8081,
            "model": {"default": "qwen3-zero-coder-v2-0.8b-f16"},
        },
        # Non-chat slot — never an alias.
        {
            "name": "embed",
            "type": "embedding",
            "port": 0,
            "model": {"default": "Qwen3-Embedding-0.6B-GGUF"},
        },
        # Model-less chat slot — excluded (#1369: no model, not addressable).
        {
            "name": "spare",
            "type": "llm",
            "port": 8082,
            "model": {"default": ""},
        },
    ]


# ── alias map + model-id set ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_alias_map_covers_model_bound_chat_slots_only() -> None:
    alias = await hal0_chat_slot_alias_map(_FakeSlotManager(_three_chat_slots()))
    assert alias == {
        "primary": "qwen3-coder-next-reap-40b-a3b-q4kxl",
        "agent-hermes": "hermes-4-14b-q5km",
        "utility": "qwen3-zero-coder-v2-0.8b-f16",
    }
    # No embed (non-chat) and no spare (disabled).
    assert "embed" not in alias
    assert "spare" not in alias


@pytest.mark.asyncio
async def test_chat_slot_model_ids_for_dedup() -> None:
    ids = await hal0_chat_slot_model_ids(_FakeSlotManager(_three_chat_slots()))
    assert ids == {
        "qwen3-coder-next-reap-40b-a3b-q4kxl",
        "hermes-4-14b-q5km",
        "qwen3-zero-coder-v2-0.8b-f16",
    }
    assert "Qwen3-Embedding-0.6B-GGUF" not in ids


# ── route-layer rewrite ─────────────────────────────────────────────────────


class _FakeApp:
    def __init__(self, slot_manager: Any):
        self.state = type("S", (), {"slot_manager": slot_manager})()


class _FakeRequest:
    """Minimal stand-in exposing the surface ``_rewrite_chat_slot_alias``
    touches: ``app.state.slot_manager`` and a settable ``_body``."""

    def __init__(self, slot_manager: Any):
        self.app = _FakeApp(slot_manager)
        self.state = type("RS", (), {})()
        self._body = b""


@pytest.mark.asyncio
async def test_rewrite_translates_alias_to_model_id_and_body() -> None:
    from hal0.api.routes.v1 import _rewrite_chat_slot_alias

    req = _FakeRequest(_FakeSlotManager(_three_chat_slots()))
    body = await _rewrite_chat_slot_alias(req, {"model": "primary", "messages": []})

    # Returned dict carries the model id, not the alias.
    assert body["model"] == "qwen3-coder-next-reap-40b-a3b-q4kxl"
    # Cached request body (re-read verbatim by any downstream consumer of
    # request.body()) is overwritten with the rewritten model name.
    assert json.loads(req._body)["model"] == "qwen3-coder-next-reap-40b-a3b-q4kxl"


@pytest.mark.asyncio
async def test_rewrite_each_alias_maps_to_its_distinct_model() -> None:
    from hal0.api.routes.v1 import _rewrite_chat_slot_alias

    sm = _FakeSlotManager(_three_chat_slots())
    for alias, expected in (
        ("primary", "qwen3-coder-next-reap-40b-a3b-q4kxl"),
        ("agent-hermes", "hermes-4-14b-q5km"),
        ("utility", "qwen3-zero-coder-v2-0.8b-f16"),
    ):
        req = _FakeRequest(sm)
        body = await _rewrite_chat_slot_alias(req, {"model": alias, "messages": []})
        assert body["model"] == expected


@pytest.mark.asyncio
async def test_rewrite_is_noop_for_bare_model_id() -> None:
    """A request already keyed on a model id (not an alias) is untouched —
    it dispatches by name unchanged."""
    from hal0.api.routes.v1 import _rewrite_chat_slot_alias

    req = _FakeRequest(_FakeSlotManager(_three_chat_slots()))
    body = await _rewrite_chat_slot_alias(req, {"model": "hermes-4-14b-q5km", "messages": []})
    assert body["model"] == "hermes-4-14b-q5km"
    assert req._body == b""  # not rewritten


@pytest.mark.asyncio
async def test_rewrite_pins_the_lane_to_the_slot_the_alias_names() -> None:
    """#2665: two slots bound to one model id — a bare alias must reach the slot
    it names, not whichever same-model slot the dispatcher ranks first. The
    rewrite collapses the alias to the model id, so it carries the slot forward
    as the same lane pin ``hal0/<slot>`` sets."""
    from hal0.api.routes.v1 import _rewrite_chat_slot_alias
    from hal0.dispatcher.lane_pin import lane_slot_pin

    shared = {"default": "lfm2.5-2.6b"}
    sm = _FakeSlotManager(
        [
            {"name": "utility", "type": "llm", "port": 8081, "model": shared},
            {"name": "brain", "type": "llm", "port": 8082, "model": shared},
        ]
    )
    for alias in ("brain", "utility"):
        req = _FakeRequest(sm)
        body = await _rewrite_chat_slot_alias(req, {"model": alias, "messages": []})
        assert body["model"] == "lfm2.5-2.6b"
        assert lane_slot_pin(req) == alias


@pytest.mark.asyncio
async def test_rewrite_pins_the_canonical_slot_for_a_legacy_slot_alias() -> None:
    from hal0.api.routes.v1 import _rewrite_chat_slot_alias
    from hal0.dispatcher.lane_pin import lane_slot_pin

    sm = _FakeSlotManager([{"name": "flm", "type": "llm", "port": 8083, "model": {"default": "m"}}])
    req = _FakeRequest(sm)
    await _rewrite_chat_slot_alias(req, {"model": "qwen3-4b", "messages": []})
    assert lane_slot_pin(req) == "flm"


@pytest.mark.asyncio
async def test_rewrite_sets_no_pin_for_a_bare_model_id() -> None:
    from hal0.api.routes.v1 import _rewrite_chat_slot_alias
    from hal0.dispatcher.lane_pin import lane_slot_pin

    req = _FakeRequest(_FakeSlotManager(_three_chat_slots()))
    await _rewrite_chat_slot_alias(req, {"model": "hermes-4-14b-q5km", "messages": []})
    assert lane_slot_pin(req) == ""


# ── hal0/memory: the memory engine's one fixed id (#2919) ────────────────────
#
# hindsight-api is always pointed at ``hal0/memory``. The chat path resolves it
# in ``_normalize_chat_body`` (covered in test_chat_normalization.py — the
# bare-alias rewrite here is a no-op for every ``hal0/`` virtual); this file
# pins the ``GET /v1/models/hal0/memory`` lookup for an upstream target.


class _FakeAppWithConfig:
    def __init__(self, slot_manager: Any, graph: Any) -> None:
        from hal0.config.schema import Hal0Config, MemoryConfig

        cfg = Hal0Config(memory=MemoryConfig(graph=graph))
        self.state = type("S", (), {"slot_manager": slot_manager, "hal0_config": cfg})()


class _FakeRequestWithConfig(_FakeRequest):
    def __init__(self, slot_manager: Any, graph: Any) -> None:
        self.app = _FakeAppWithConfig(slot_manager, graph)
        self._body = b""


@pytest.mark.asyncio
async def test_memory_alias_virtual_entry_points_at_the_upstream_row() -> None:
    """``GET /v1/models/hal0/memory`` answers with the target's catalog row,
    id rewritten back to the alias, for an upstream target too."""
    from hal0.api.routes.v1 import _resolve_virtual_model_entry
    from hal0.config.schema import MemoryGraphConfig

    req = _FakeRequestWithConfig(
        _FakeSlotManager(_three_chat_slots()),
        MemoryGraphConfig(extraction_model="MiniMax-M2.5"),
    )
    catalog = [
        {"id": "utility", "owned_by": "hal0"},
        {"id": "MiniMax-M2.5", "owned_by": "minimax"},
    ]
    row = await _resolve_virtual_model_entry(req, "hal0/memory", catalog)
    assert row == {"id": "hal0/memory", "owned_by": "minimax"}
    # An upstream id the catalog does not carry resolves to nothing — the
    # caller 404s rather than inventing a row.
    req2 = _FakeRequestWithConfig(
        _FakeSlotManager(_three_chat_slots()),
        MemoryGraphConfig(extraction_model="not/advertised"),
    )
    assert await _resolve_virtual_model_entry(req2, "hal0/memory", catalog) is None


@pytest.mark.asyncio
async def test_rewrite_is_noop_without_slot_manager() -> None:
    from hal0.api.routes.v1 import _rewrite_chat_slot_alias

    req = _FakeRequest(None)
    body = await _rewrite_chat_slot_alias(req, {"model": "primary", "messages": []})
    assert body["model"] == "primary"


# ── FLM-backed slot: catalog-id ↔ served-tag translation ────────────────────


def _npu_flm_slot() -> list[dict[str, Any]]:
    """An FLM-backed NPU chat slot whose configured model is the hal0 catalog
    id ``gemma4-it-e2b-FLM``; the FLM upstream serves the native tag
    ``gemma4-it:e2b`` (the id `flm serve` accepts and advertises)."""
    return [
        {
            "name": "npu",
            "type": "llm",
            "port": 8088,
            "model": {"default": "gemma4-it-e2b-FLM"},
        },
    ]


def _patch_flm_id_to_tag(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub the FLM catalog probe so tests don't shell out to the host FLM
    binary. Maps the one id under test to its native tag."""
    import hal0.providers.flm as flm_mod

    monkeypatch.setattr(
        flm_mod,
        "flm_id_to_tag",
        lambda mid: "gemma4-it:e2b" if mid == "gemma4-it-e2b-FLM" else None,
    )


@pytest.mark.asyncio
async def test_rewrite_translates_flm_alias_to_served_tag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An FLM chat slot addressed by its alias (``npu``) rewrites to FLM's
    native served tag — NOT the hal0 ``<tag>-FLM`` catalog id, which no
    upstream advertises (→ dispatch.no_route)."""
    from hal0.api.routes.v1 import _rewrite_chat_slot_alias

    _patch_flm_id_to_tag(monkeypatch)
    req = _FakeRequest(_FakeSlotManager(_npu_flm_slot()))
    body = await _rewrite_chat_slot_alias(req, {"model": "npu", "messages": []})

    assert body["model"] == "gemma4-it:e2b"
    assert json.loads(req._body)["model"] == "gemma4-it:e2b"


@pytest.mark.asyncio
async def test_rewrite_normalizes_direct_flm_catalog_id_to_tag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request keyed directly on the hal0 ``<tag>-FLM`` catalog id (e.g. a
    consumer pinned to ``gemma4-it-e2b-FLM``) is normalized to the served tag
    so it routes to the FLM upstream instead of 404ing."""
    from hal0.api.routes.v1 import _rewrite_chat_slot_alias

    _patch_flm_id_to_tag(monkeypatch)
    req = _FakeRequest(_FakeSlotManager(_npu_flm_slot()))
    body = await _rewrite_chat_slot_alias(req, {"model": "gemma4-it-e2b-FLM", "messages": []})

    assert body["model"] == "gemma4-it:e2b"
    assert json.loads(req._body)["model"] == "gemma4-it:e2b"


@pytest.mark.asyncio
async def test_rewrite_flm_tag_passthrough_is_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request already keyed on the native FLM tag is untouched — it is what
    the FLM upstream advertises."""
    from hal0.api.routes.v1 import _rewrite_chat_slot_alias

    _patch_flm_id_to_tag(monkeypatch)
    req = _FakeRequest(_FakeSlotManager(_npu_flm_slot()))
    body = await _rewrite_chat_slot_alias(req, {"model": "gemma4-it:e2b", "messages": []})

    assert body["model"] == "gemma4-it:e2b"
    assert req._body == b""  # not rewritten


# ── dispatcher non-regression ───────────────────────────────────────────────


def test_resolve_by_capability_chat_default_raises_typed_legacy_error() -> None:
    """A chat request that reaches the legacy fallback selects the ``chat``
    default and (absent a real chat slot upstream) raises the typed legacy
    error, which the dispatcher converts to NoRouteFound — surfaced to the
    client as the 404 ``dispatch.no_route`` envelope. No per-slot chat
    upstream is matched."""
    from hal0.dispatcher.router import LegacyResolutionFailed, resolve_by_capability
    from hal0.upstreams.registry import Upstream, UpstreamRegistry

    reg = UpstreamRegistry()
    # Only the composite hal0 upstream exists (no per-slot chat upstreams).
    reg.upsert(
        Upstream(
            name="hal0",
            kind="slot",
            url="http://127.0.0.1:8080/v1",
            slot_name=None,
            auth_style="none",
        )
    )
    with pytest.raises(LegacyResolutionFailed):
        # model id form — not an alias, not a registered slot name → falls
        # to the "chat" default which has no slot upstream → legacy error.
        resolve_by_capability(
            "/v1/chat/completions",
            {"model": "hermes-4-14b-q5km", "messages": []},
            reg,
        )


def _patch_alias(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _fake(_sm: Any) -> dict[str, str]:
        return {
            "primary": "qwen3-coder-next-reap-40b-a3b-q4kxl",
            "agent-hermes": "hermes-4-14b-q5km",
            "utility": "qwen3-zero-coder-v2-0.8b-f16",
        }

    monkeypatch.setattr(hal0_api, "hal0_chat_slot_alias_map", _fake)


def test_chat_alias_is_rewritten_before_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_hal0_home: str,
) -> None:
    """End-to-end: POST /v1/chat/completions with model="primary" rewrites
    to the model id BEFORE the dispatcher routes. With nothing serving the
    model the dispatcher raises NoRouteFound, whose details carry the
    REWRITTEN model name (not the bare alias) — proving the rewrite ran
    ahead of routing."""
    from fastapi.testclient import TestClient

    from hal0.api import create_app

    _patch_alias(monkeypatch)

    with TestClient(create_app()) as client:
        r = client.post(
            "/v1/chat/completions",
            json={"model": "primary", "messages": [{"role": "user", "content": "hi"}]},
        )

    # No upstream serves the model and there is no proxy fall-through —
    # the typed envelope surfaces, keyed on the rewritten model NAME.
    assert r.status_code == 404, r.text
    body = r.json()
    assert body["error"]["code"] == "dispatch.no_route"
    assert body["error"]["details"]["model"] == "qwen3-coder-next-reap-40b-a3b-q4kxl"


def _req_with_helper(slots: list[dict[str, Any]], helper: str = "") -> Any:
    from hal0.config.schema import AgentsConfig, Hal0Config, MemoryConfig, MemoryGraphConfig

    req = _FakeRequestWithConfig(_FakeSlotManager(slots), MemoryGraphConfig())
    req.app.state.hal0_config = Hal0Config(
        memory=MemoryConfig(), agents=AgentsConfig(helper_slot=helper)
    )
    return req


@pytest.mark.asyncio
async def test_memory_alias_follows_the_helper_slot_when_memory_has_no_model() -> None:
    """#4535: no model on ``memory``, so the engine's calls go to the helper slot."""
    from hal0.api.routes.v1 import _memory_alias_target

    slots = [s for s in _three_chat_slots() if s["name"] != "memory"]
    kind, target = await _memory_alias_target(_req_with_helper(slots, "utility"))
    assert (kind, target) == ("slot", "hal0/utility")


@pytest.mark.asyncio
async def test_memory_alias_stays_on_memory_when_the_helper_is_off() -> None:
    from hal0.api.routes.v1 import _memory_alias_target

    slots = [s for s in _three_chat_slots() if s["name"] != "memory"]
    assert await _memory_alias_target(_req_with_helper(slots, "off")) == ("slot", "hal0/memory")
