"""#4017: a request is never answered across model families, and strict mode refuses the rest.

A ``/v1`` request that names a model the slot it lands on does not serve used to
be answered by that slot's own model with a normal 200. Two rules now hold at
the dispatch choke point:

* whatever ``[dispatcher].unknown_model`` says, an embeddings or transcription
  request is never answered by another model than the one it names, and a
  transcription request never lands on a slot that cannot transcribe;
* with ``unknown_model = "error"``, any other request naming a model its slot
  does not serve gets ``404 model_not_found``. The default, ``"fallback"``,
  keeps the old answer for those (ADR-0023's chat fallback).
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.requests import Request

from hal0.config.schema import DispatcherConfig
from hal0.dispatcher.router import Dispatcher
from hal0.errors import Hal0Error
from hal0.upstreams.registry import Upstream, UpstreamRegistry

EMBED = "/v1/embeddings"
CHAT = "/v1/chat/completions"
STT = "/v1/audio/transcriptions"
RERANK = "/v1/rerank"

_EMBED_MODEL = "bge-m3-q8_0"
_CHAT_MODEL = "qwen3-8b-q4_k_m"
_STT_MODEL = "whisper-large-v3-turbo"
_RERANK_MODEL = "bge-reranker-v2-m3-q4_k_m"


class _Registry(UpstreamRegistry):
    def __init__(self, upstreams: list[Upstream]) -> None:
        super().__init__()
        self._fake = {u.name: u for u in upstreams}

    def get(self, name: str) -> Upstream | None:  # type: ignore[override]
        return self._fake.get(name)

    def list(self) -> list[Upstream]:  # type: ignore[override]
        return list(self._fake.values())


class _SlotManager:
    def __init__(self, configs: list[dict[str, Any]]) -> None:
        self._configs = configs

    async def iter_configs(self) -> list[dict[str, Any]]:
        return self._configs


def _slot(name: str, port: int) -> Upstream:
    return Upstream(name=name, kind="slot", url=f"http://127.0.0.1:{port}/v1", slot_name=name)


_CONFIGS: list[dict[str, Any]] = [
    {"name": "agent", "type": "llm", "provider": "llama-server", "model": {"default": _CHAT_MODEL}},
    {"name": "embed", "type": "embedding", "model": {"default": _EMBED_MODEL}},
    {"name": "rerank", "type": "reranking", "model": {"default": _RERANK_MODEL}},
    {"name": "stt", "type": "transcription", "model": {"default": _STT_MODEL}},
    {"name": "flm", "type": "llm", "provider": "flm", "device": "npu"},
]
_ADVERTISED: dict[str, list[str]] = {
    "agent": [_CHAT_MODEL],
    "embed": [_EMBED_MODEL],
    "rerank": [_RERANK_MODEL],
    "stt": [_STT_MODEL],
    "flm": ["qwen3:4b"],
}


def _dispatcher(routes: dict[str, str] | None = None) -> Dispatcher:
    ups = [
        _slot("agent", 8081),
        _slot("embed", 8082),
        _slot("rerank", 8083),
        _slot("stt", 8084),
        _slot("flm", 8085),
    ]
    # ModelRegistry.route_for answers the bound upstream's name.
    registry = SimpleNamespace(route_for=lambda model_id: (routes or {}).get(model_id))
    return Dispatcher(
        upstream_registry=_Registry(ups),
        model_registry=registry,  # type: ignore[arg-type]
        cached_models=lambda name: _ADVERTISED.get(name, []),
        slot_manager=_SlotManager(_CONFIGS),  # type: ignore[arg-type]
    )


def _request(path: str, unknown_model: str | None = None) -> Request:
    dispatcher_cfg = SimpleNamespace(unknown_model=unknown_model) if unknown_model else None
    state = SimpleNamespace(hal0_config=SimpleNamespace(dispatcher=dispatcher_cfg))
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": path,
            "headers": [],
            "query_string": b"",
            "app": SimpleNamespace(state=state) if unknown_model else None,
        }
    )


async def _refused(
    path: str, model: str | None, *, unknown_model: str | None = None, routes: Any = None
) -> Hal0Error:
    body: dict[str, Any] = {"input": "x"} if model is None else {"model": model, "input": "x"}
    with pytest.raises(Hal0Error) as exc:
        await _dispatcher(routes).dispatch(_request(path, unknown_model), body=body)
    return exc.value


async def _routed(
    path: str, model: str | None, *, unknown_model: str | None = None, routes: Any = None
) -> Any:
    body: dict[str, Any] = {"input": "x"} if model is None else {"model": model, "input": "x"}
    return await _dispatcher(routes).dispatch(_request(path, unknown_model), body=body)


# ── the setting ───────────────────────────────────────────────────────────────


def test_unknown_model_defaults_to_fallback_and_takes_only_its_two_values() -> None:
    assert DispatcherConfig().unknown_model == "fallback"
    assert DispatcherConfig(unknown_model="error").unknown_model == "error"
    with pytest.raises(ValueError):
        DispatcherConfig(unknown_model="strict")


# ── embeddings: never another embedding model, whatever the setting ───────────


@pytest.mark.asyncio
@pytest.mark.parametrize("unknown_model", [None, "fallback", "error"])
async def test_an_embeddings_request_naming_another_model_is_refused(
    unknown_model: str | None,
) -> None:
    exc = await _refused(EMBED, "text-embedding-3-small", unknown_model=unknown_model)
    assert exc.status == 404
    assert exc.code == "model_not_found"
    assert exc.details["model"] == "text-embedding-3-small"
    assert exc.details["slot"] == "embed"
    assert exc.details["serves"] == [_EMBED_MODEL]


@pytest.mark.asyncio
async def test_an_embeddings_request_naming_a_chat_model_is_refused() -> None:
    exc = await _refused(EMBED, _CHAT_MODEL, routes={_CHAT_MODEL: "agent"})
    assert exc.code in ("model_not_found", "dispatch.capability_mismatch")


@pytest.mark.asyncio
async def test_a_registry_binding_whose_slot_now_serves_another_embedding_model_is_refused() -> (
    None
):
    """The slot-as-truth remap would answer with the slot's model: not for embeddings."""
    exc = await _refused(EMBED, "nomic-embed-text-v1.5", routes={"nomic-embed-text-v1.5": "embed"})
    assert exc.code == "model_not_found"
    assert exc.details["model"] == "nomic-embed-text-v1.5"


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [None, _EMBED_MODEL, "embed", "hal0/embed", "nomic-embed"])
async def test_an_embeddings_request_for_the_slot_or_its_model_still_routes(
    model: str | None,
) -> None:
    call = await _routed(EMBED, model)
    assert call.slot_name == "embed"


# ── transcription: only a slot that transcribes, and only its own model ───────


@pytest.mark.asyncio
async def test_a_transcription_request_never_lands_on_a_chat_slot() -> None:
    """An unknown name used to fall back to the agent chat slot."""
    exc = await _refused(STT, "whisper-1")
    assert exc.status == 404
    assert exc.code == "model_not_found"
    assert exc.details["slot"] == "agent"


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [_STT_MODEL, "stt"])
async def test_a_transcription_request_for_the_slot_or_its_model_still_routes(model: str) -> None:
    call = await _routed(STT, model)
    assert call.slot_name == "stt"


@pytest.mark.asyncio
async def test_a_transcription_request_for_an_flm_tag_goes_to_the_npu_slot() -> None:
    """FastFlowLM transcribes natively and picks the model from the request."""
    call = await _routed(STT, "whisper-v3:turbo")
    assert call.slot_name == "flm"


# ── everything else: the fallback by default, model_not_found in strict mode ──


@pytest.mark.asyncio
async def test_a_chat_request_for_an_unknown_model_falls_back_by_default() -> None:
    call = await _routed(CHAT, "gpt-4o")
    assert call.slot_name == "agent"


@pytest.mark.asyncio
async def test_a_chat_request_for_an_unknown_model_is_refused_in_strict_mode() -> None:
    exc = await _refused(CHAT, "gpt-4o", unknown_model="error")
    assert exc.status == 404
    assert exc.code == "model_not_found"
    assert exc.details["model"] == "gpt-4o"
    assert exc.details["unknown_model"] == "error"


@pytest.mark.asyncio
async def test_a_registry_binding_answered_by_another_chat_model_is_refused_in_strict_mode() -> (
    None
):
    routes = {"qwen3-14b": "agent"}
    call = await _routed(CHAT, "qwen3-14b", routes=routes)
    assert call.slot_name == "agent"
    exc = await _refused(CHAT, "qwen3-14b", unknown_model="error", routes=routes)
    assert exc.code == "model_not_found"


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [None, _CHAT_MODEL, "agent", "hal0/agent"])
async def test_strict_mode_still_routes_a_request_for_the_slot_or_its_model(
    model: str | None,
) -> None:
    call = await _routed(CHAT, model, unknown_model="error")
    assert call.slot_name == "agent"


@pytest.mark.asyncio
async def test_strict_mode_leaves_a_slot_that_picks_its_model_from_the_request() -> None:
    """FastFlowLM loads the tag a request names; nothing is substituted."""
    call = await _routed(CHAT, "llama3.2:1b", unknown_model="error")
    assert call.slot_name == "flm"


@pytest.mark.asyncio
async def test_a_rerank_request_for_an_unknown_model_follows_the_setting() -> None:
    call = await _routed(RERANK, "rerank-english-v3.0")
    assert call.slot_name == "rerank"
    exc = await _refused(RERANK, "rerank-english-v3.0", unknown_model="error")
    assert exc.code == "model_not_found"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "model", "served"),
    [
        (RERANK, "rerank-english-v3.0", _RERANK_MODEL),
        (RERANK, None, _RERANK_MODEL),
        (EMBED, "embed", _EMBED_MODEL),
    ],
)
async def test_legacy_slot_path_names_the_serving_model_not_the_clients(
    path: str, model: str | None, served: str
) -> None:
    """#2663: llama-server's embeddings and rerank handlers echo the request's
    ``model``, so a name the client made up came back as the model that answered.
    The legacy-slot call carries the slot's own advertised model instead."""
    call = await _routed(path, model)
    assert call.resolution_path.startswith("legacy_slot:")
    assert call.resolved_model == served
    assert json.loads(call.body)["model"] == served
    # The label the client sent is still on record for the logs and metrics.
    assert call.requested_model == (model or "")


@pytest.mark.asyncio
async def test_legacy_slot_path_leaves_a_slot_that_advertises_several_models() -> None:
    """With no single model to name, the client's own label goes through untouched."""
    dispatcher = _dispatcher()
    dispatcher._cached_models = lambda name: ["a", "b"] if name == "rerank" else []
    call = await dispatcher.dispatch(_request(RERANK), body={"model": "x", "input": "x"})
    assert json.loads(call.body)["model"] == "x"


# ── fix round: case, safety valves, the production path, two embed slots ─────

from hal0.dispatcher._capability_resolve import guard_model_substitution  # noqa: E402


@pytest.mark.asyncio
async def test_an_embeddings_request_names_the_slots_model_in_any_case() -> None:
    call = await _routed(EMBED, _EMBED_MODEL.upper())
    assert call.slot_name == "embed"


def test_a_transcription_request_names_the_slots_model_in_any_case() -> None:
    guard_model_substitution(
        path=STT,
        requested=_STT_MODEL.upper(),
        slot="stt",
        slot_cfg={"name": "stt", "type": "transcription"},
        served={_STT_MODEL},
        substituted=False,
    )


def test_a_remote_provider_is_never_refused_for_the_model() -> None:
    """A provider that is not a slot answers for its own models."""
    for path in (EMBED, STT, CHAT):
        guard_model_substitution(
            path=path,
            requested="text-embedding-3-small",
            slot="",
            slot_cfg=None,
            served=(),
            substituted=False,
            unknown_model="error",
        )


@pytest.mark.parametrize(
    ("path", "cfg"),
    [
        (EMBED, {"name": "s", "type": "embedding"}),
        (STT, {"name": "s", "type": "transcription"}),
        (CHAT, {"name": "s", "type": "llm"}),
        (RERANK, {"name": "s", "type": "reranking"}),
    ],
)
def test_a_slot_whose_models_are_unknown_is_not_refused(path: str, cfg: dict[str, Any]) -> None:
    """A cold cache and no configured model: an inventory gap never blocks a request."""
    guard_model_substitution(
        path=path,
        requested="some-model",
        slot="s",
        slot_cfg=cfg,
        served=(),
        substituted=False,
        unknown_model="error",
    )


def test_a_transcription_request_on_a_slot_of_unknown_type_is_not_refused() -> None:
    for cfg in (None, {"name": "ears"}, {"name": "ears", "type": ""}):
        guard_model_substitution(
            path=STT,
            requested="",
            slot="ears",
            slot_cfg=cfg,
            served=(),
            substituted=False,
        )


@pytest.mark.asyncio
async def test_strict_mode_refuses_an_unknown_chat_model_on_the_production_path(
    tmp_hal0_home: str,
) -> None:
    """With the real registry, an unknown name reaches the agent slot by capability routing.

    ``SqliteModelRegistry.route_for`` answers only a stored ``upstream_url``,
    which nothing writes today, so the registry step never routes and its
    slot-as-truth remap never runs: the refusal comes from the fallback rule.
    """
    from hal0.registry.store import ModelRegistry

    dispatcher = Dispatcher(
        upstream_registry=_Registry([_slot("agent", 8081)]),
        model_registry=ModelRegistry(),
        cached_models=lambda name: _ADVERTISED.get(name, []),
        slot_manager=_SlotManager(_CONFIGS),  # type: ignore[arg-type]
    )
    with pytest.raises(Hal0Error) as exc:
        await dispatcher.dispatch(_request(CHAT, "error"), body={"model": "gpt-4o", "messages": []})
    assert exc.value.code == "model_not_found"
    assert exc.value.details["resolution_path"] == "legacy_slot:agent"
    call = await dispatcher.dispatch(_request(CHAT), body={"model": "gpt-4o", "messages": []})
    assert call.resolution_path == "legacy_slot:agent"


class _ReadySlotManager(_SlotManager):
    def is_ready_for_dispatch(self, name: str) -> bool:
        return True


@pytest.mark.asyncio
async def test_a_second_embedding_slot_answers_for_its_model_while_its_cache_is_cold() -> None:
    """Rule 1 picks the embedding slot bound to the named model, not only the seeded one."""
    configs = [
        *_CONFIGS,
        {"name": "embed2", "type": "embedding", "model": {"default": "nomic-embed-text-v1.5"}},
    ]
    dispatcher = Dispatcher(
        upstream_registry=_Registry([_slot("embed", 8082), _slot("embed2", 8092)]),
        cached_models=lambda name: _ADVERTISED.get(name, []),  # embed2's cache is cold
        slot_manager=_ReadySlotManager(configs),  # type: ignore[arg-type]
    )
    call = await dispatcher.dispatch(
        _request(EMBED), body={"model": "nomic-embed-text-v1.5", "input": "x"}
    )
    assert call.slot_name == "embed2"
    call = await dispatcher.dispatch(_request(EMBED), body={"model": _EMBED_MODEL, "input": "x"})
    assert call.slot_name == "embed"
