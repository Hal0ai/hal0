"""#4395: a named model that matches nothing, ending at an offline anchor, says so.

A chat request whose ``model`` no slot or upstream serves falls back to the
``agent`` anchor (ADR-0023 rule 9). With the anchor not registered it used to
end in a 404 about slot ``agent``, which says nothing about the model name the
client sent. Routing is unchanged by decision: an unknown name never wakes or
loads an offline anchor, and still falls back to a loaded one. Only the 404
text changes, and only when the request named a model that is not the anchor.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from starlette.requests import Request

from hal0.dispatcher.router import Dispatcher, NoRouteFound
from hal0.upstreams.registry import Upstream, UpstreamRegistry

OLD_MESSAGE = (
    "model {model!r} not found in registry, no upstream advertised it, "
    "and legacy slot resolution failed"
)
OLD_LEGACY = "capability routing selected slot {slot!r} but no matching slot upstream is registered"


class _Registry(UpstreamRegistry):
    def __init__(self, upstreams: list[Upstream]) -> None:
        super().__init__()
        self._store = {u.name: u for u in upstreams}

    def list(self) -> list[Upstream]:  # type: ignore[override]
        return list(self._store.values())

    def get(self, name: str) -> Upstream | None:  # type: ignore[override]
        return self._store.get(name)

    def __getitem__(self, name: str) -> Upstream:
        return self._store[name]


def _slot(name: str) -> Upstream:
    return Upstream(
        name=name,
        url="http://127.0.0.1:8081/v1",
        kind="slot",
        slot_name=name,
        enabled=True,
    )


def _dispatcher(slots: list[str]) -> Dispatcher:
    registry = SimpleNamespace(route_for=lambda _model_id: None, has=lambda _model_id: False)
    return Dispatcher(
        upstream_registry=_Registry([_slot(n) for n in slots]),
        model_registry=registry,  # type: ignore[arg-type]
        cached_models=lambda _name: [],
    )


def _dispatcher_with_model(model_id: str) -> Dispatcher:
    registry = SimpleNamespace(
        route_for=lambda _model_id: None,
        has=lambda candidate: candidate == model_id,
    )
    return Dispatcher(
        upstream_registry=_Registry([]),
        model_registry=registry,  # type: ignore[arg-type]
        cached_models=lambda _name: [],
    )


def _request(path: str = "/v1/chat/completions") -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": path,
            "headers": [],
            "query_string": b"",
        }
    )


async def _no_route(body: dict[str, Any], path: str = "/v1/chat/completions") -> NoRouteFound:
    with pytest.raises(NoRouteFound) as exc:
        await _dispatcher([]).dispatch(_request(path), body=body)
    return exc.value


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["qwen-typo", "default"])
async def test_a_named_unknown_model_is_named_in_the_404(model: str) -> None:
    exc = await _no_route({"model": model, "messages": []})
    assert exc.code == "dispatch.no_route"
    assert exc.status == 404
    assert repr(model) in exc.message
    assert "unknown" in exc.message
    assert "hal0/agent" in exc.message
    assert "omit" in exc.message
    # Existing details keys stay; the name of the model is added.
    assert exc.details["model"] == model
    assert exc.details["legacy_error"] == OLD_LEGACY.format(slot="agent")
    assert exc.details["path"] == "/v1/chat/completions"
    assert exc.details["unknown_model"] is True


@pytest.mark.asyncio
async def test_a_registered_but_unserved_model_keeps_the_old_message() -> None:
    with pytest.raises(NoRouteFound) as caught:
        await _dispatcher_with_model("catalogued-model").dispatch(
            _request(), body={"model": "catalogued-model", "messages": []}
        )
    assert caught.value.message == OLD_MESSAGE.format(model="catalogued-model")
    assert "unknown_model" not in caught.value.details


@pytest.mark.asyncio
async def test_a_slot_configured_model_keeps_the_old_message() -> None:
    dispatcher = Dispatcher(
        upstream_registry=_Registry([]),
        model_registry=SimpleNamespace(
            route_for=lambda _model_id: None, has=lambda _model_id: False
        ),  # type: ignore[arg-type]
        cached_models=lambda _name: [],
        slot_manager=SimpleNamespace(
            cached_slot_configs=lambda: [
                {"name": "offline", "model": {"default": "configured-model"}}
            ]
        ),  # type: ignore[arg-type]
    )
    with pytest.raises(NoRouteFound) as caught:
        await dispatcher.dispatch(_request(), body={"model": "configured-model", "messages": []})
    assert caught.value.message == OLD_MESSAGE.format(model="configured-model")
    assert "unknown_model" not in caught.value.details


@pytest.mark.asyncio
async def test_a_generalized_resolver_alias_keeps_the_old_message() -> None:
    dispatcher = Dispatcher(
        upstream_registry=_Registry([_slot("offline")]),
        model_registry=SimpleNamespace(
            route_for=lambda _model_id: None, has=lambda _model_id: False
        ),  # type: ignore[arg-type]
        cached_models=lambda _name: [],
        slot_manager=SimpleNamespace(
            cached_slot_configs=lambda: [
                {
                    "name": "offline",
                    "device": "gpu-vulkan",
                    "model": {"default": ""},
                }
            ]
        ),  # type: ignore[arg-type]
    )
    with pytest.raises(NoRouteFound) as caught:
        await dispatcher.dispatch(_request(), body={"model": "hal0/offline", "messages": []})
    assert caught.value.message == OLD_MESSAGE.format(model="hal0/offline")
    assert "unknown_model" not in caught.value.details


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [{"messages": []}, {"model": "", "messages": []}])
async def test_no_model_keeps_the_old_message(body: dict[str, Any]) -> None:
    exc = await _no_route(body)
    assert exc.code == "dispatch.no_route"
    assert exc.message == OLD_MESSAGE.format(model="agent")
    assert "unknown_model" not in exc.details


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model", ["agent", "hal0/agent", "hal0/memory", "hal0/utility", "hal0/npu", "hal0/brain"]
)
async def test_naming_the_anchor_keeps_the_old_message(model: str) -> None:
    exc = await _no_route({"model": model, "messages": []})
    assert exc.message == OLD_MESSAGE.format(model=model)
    assert "unknown_model" not in exc.details


@pytest.mark.asyncio
async def test_a_non_chat_path_keeps_the_old_message() -> None:
    exc = await _no_route({"model": "nomic-typo", "input": "x"}, path="/v1/embeddings")
    assert exc.message == OLD_MESSAGE.format(model="nomic-typo")
    assert "unknown_model" not in exc.details


@pytest.mark.asyncio
async def test_a_named_unknown_model_still_falls_back_to_a_loaded_anchor() -> None:
    call = await _dispatcher(["agent"]).dispatch(
        _request(), body={"model": "qwen-typo", "messages": []}
    )
    assert call.upstream_name == "agent"
    assert call.resolution_path == "legacy_slot:agent"
