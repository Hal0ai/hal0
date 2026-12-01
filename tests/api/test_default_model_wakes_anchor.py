"""#2666 — a chat request with no ``model``, or an empty one, wakes the anchor.

``hal0/agent`` already cold-loads the ``agent`` anchor when it has a model bound.
A chat request that names no model (omitted or ``""``) is meant to
take the same route (ADR-0023: the anchor is the default), but it skipped the
resolver, so the backend-aware load saw no model and the dispatcher answered 404
``dispatch.no_route`` while the anchor stayed offline.

``"default"`` is not part of this: it is an unknown model name like any other.

These route tests drive ``POST /v1/chat/completions`` with nothing loaded.
"""

from __future__ import annotations

from typing import Any

import pytest

import hal0.api as hal0_api
from hal0.slots.state import SlotState

_MESSAGES = [{"role": "user", "content": "hi"}]
_UNSET = object()


class _ColdSlotManager:
    """Every slot is offline (or ``slot_state``); ``load`` calls are recorded."""

    def __init__(self, slot_state: SlotState = SlotState.OFFLINE) -> None:
        self.loaded: list[str] = []
        self._state = slot_state

    async def load(self, slot_name: str, model_id: str | None = None) -> None:
        self.loaded.append(slot_name)

    def state(self, slot_name: str) -> SlotState:
        return self._state

    async def iter_configs(self) -> list[dict[str, Any]]:
        return []


def _run(
    monkeypatch: pytest.MonkeyPatch,
    slots: dict[str, str],
    model: Any,
    slot_state: SlotState = SlotState.OFFLINE,
    dispatcher: Any = None,
    raw: bytes | None = None,
) -> tuple[Any, _ColdSlotManager]:
    """``slots`` maps name -> bound model; ``model`` is the request value or ``_UNSET``."""
    from fastapi.testclient import TestClient

    from hal0.api import create_app

    bound = {n: m for n, m in slots.items() if m}

    async def _alias_map(_sm: Any) -> dict[str, str]:
        return dict(bound)

    async def _views(_sm: Any, _registry: Any = None) -> list[dict[str, Any]]:
        return [
            {"name": n, "device": "gpu-vulkan", "model_id": m, "context_length": 8192}
            for n, m in slots.items()
        ]

    monkeypatch.setattr(hal0_api, "hal0_chat_slot_alias_map", _alias_map)
    monkeypatch.setattr(hal0_api, "hal0_llm_slot_views", _views)

    body: dict[str, Any] = {"messages": _MESSAGES}
    if model is not _UNSET:
        body["model"] = model

    sm = _ColdSlotManager(slot_state)
    app = create_app()
    with TestClient(app) as client:
        app.state.slot_manager = sm
        if dispatcher is not None:
            app.state.dispatcher = dispatcher
        if raw is not None:
            r = client.post(
                "/v1/chat/completions",
                content=raw,
                headers={"content-type": "application/json"},
            )
        else:
            r = client.post("/v1/chat/completions", json=body)
    return r, sm


@pytest.mark.parametrize("model", [_UNSET, ""], ids=["omitted", "empty"])
def test_default_marker_wakes_a_bound_offline_anchor(
    monkeypatch: pytest.MonkeyPatch,
    tmp_hal0_home: str,
    model: Any,
) -> None:
    _r, sm = _run(monkeypatch, {"agent": "qwen3.8-27b-ud-q4-k-xl"}, model)
    assert sm.loaded == ["agent"]


def test_explicit_anchor_name_wakes_the_same_slot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_hal0_home: str,
) -> None:
    """The reference behaviour the marker must match."""
    _r, sm = _run(monkeypatch, {"agent": "qwen3.8-27b-ud-q4-k-xl"}, "hal0/agent")
    assert sm.loaded == ["agent"]


@pytest.mark.parametrize("model", [_UNSET, ""], ids=["omitted", "empty"])
def test_default_marker_wakes_the_anchor_not_a_sibling_sharing_its_model(
    monkeypatch: pytest.MonkeyPatch,
    tmp_hal0_home: str,
    model: Any,
) -> None:
    """The lane pin keeps the load on ``agent`` when ``utility`` binds the same model."""
    _r, sm = _run(monkeypatch, {"utility": "shared", "agent": "shared"}, model)
    assert sm.loaded == ["agent"]


@pytest.mark.parametrize("model", [_UNSET, ""], ids=["omitted", "empty"])
def test_default_marker_with_an_unbound_anchor_loads_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_hal0_home: str,
    model: Any,
) -> None:
    """By design (known issue ``model-default-marker-is-per-type-fallback``): an anchor
    with no model bound keeps its current behaviour, and no other slot is woken in its
    place."""
    _r, sm = _run(monkeypatch, {"agent": "", "utility": "gemma4-v2-q4-k-m"}, model)
    assert sm.loaded == []


@pytest.mark.parametrize("model", [_UNSET, ""], ids=["omitted", "empty"])
def test_default_marker_without_an_agent_slot_loads_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_hal0_home: str,
    model: Any,
) -> None:
    """No ``agent`` slot at all: the resolver's last-resort first-slot substitute must
    not start answering a request that named no model."""
    _r, sm = _run(monkeypatch, {"utility": "gemma4-v2-q4-k-m"}, model)
    assert sm.loaded == []


def test_a_named_model_is_unaffected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_hal0_home: str,
) -> None:
    _r, sm = _run(
        monkeypatch,
        {"agent": "big", "utility": "small"},
        "small",
    )
    assert sm.loaded == ["utility"]


def test_default_is_an_unknown_name_not_the_marker(
    monkeypatch: pytest.MonkeyPatch,
    tmp_hal0_home: str,
) -> None:
    """``"default"`` is an unknown model name like any other, a separate question from
    "no model": it loads nothing and is not rewritten to the anchor's model."""
    d = _RecordingDispatcher()
    _r, sm = _run(monkeypatch, {"agent": "big"}, "default", dispatcher=d)
    assert sm.loaded == []
    assert d.models == ["default"]


class _RecordingDispatcher:
    """Records the routed model and answers 200."""

    def __init__(self) -> None:
        self.models: list[str] = []

    async def dispatch(self, request: Any, body: dict[str, Any]) -> Any:
        from types import SimpleNamespace

        self.models.append(body.get("model"))
        return SimpleNamespace(
            upstream_name="agent", resolved_model=body.get("model"), streaming=False
        )

    async def forward(self, call: Any) -> Any:
        from fastapi.responses import JSONResponse

        return JSONResponse({"choices": []})


@pytest.mark.parametrize("model", [_UNSET, ""], ids=["omitted", "empty"])
def test_default_marker_with_a_ready_anchor_routes_like_hal0_agent(
    monkeypatch: pytest.MonkeyPatch,
    tmp_hal0_home: str,
    model: Any,
) -> None:
    """A loaded anchor is routed to by its model id, exactly as ``hal0/agent`` is; the
    only load call is the idempotent one on a ready slot."""
    ref = _RecordingDispatcher()
    _run(monkeypatch, {"agent": "big"}, "hal0/agent", SlotState.READY, ref)
    d = _RecordingDispatcher()
    r, sm = _run(monkeypatch, {"agent": "big"}, model, SlotState.READY, d)
    assert r.status_code == 200
    assert d.models == ref.models == ["big"]
    assert sm.loaded == ["agent"]


@pytest.mark.parametrize(
    "raw",
    [b"", b"{", b"[]", b"{}", b'{"messages": "hi"}'],
    ids=["empty", "malformed", "non-object", "no-messages", "messages-not-a-list"],
)
def test_a_body_that_is_not_a_chat_request_wakes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_hal0_home: str,
    raw: bytes,
) -> None:
    """An empty, malformed or non-object body is read as ``{}``; that, and an object
    with no ``messages`` list, is not a chat request and must not load the anchor."""
    _r, sm = _run(monkeypatch, {"agent": "big"}, _UNSET, raw=raw)
    assert sm.loaded == []
