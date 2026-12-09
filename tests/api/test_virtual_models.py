"""GET /v1/models does NOT advertise hal0/* virtual names.

PR #1153 removed canonical virtual name advertising from /v1/models.
The per-slot alias entries cover every enabled llm slot, and dispatch
resolves the canonical names on-demand via the LiveSlotResolver.
Keeping virtual names would double-list the same slot (once as its
alias, once as hal0/<alias>).

This test verifies that hal0/agent, hal0/npu, hal0/utility, hal0/chat,
and hal0/primary are NOT present in the /v1/models response, even when a
matching slot exists. The bare slot names (e.g., "agent") ARE advertised
through hal0_slot_alias_models.
"""

from __future__ import annotations

import pytest


class _FakeSlotManager:
    """Returns a single enabled llm slot named ``agent`` with model ``big``."""

    async def iter_configs(self):
        return [
            {
                "name": "agent",
                "type": "llm",
                "model": {"default": "big"},
                # ADR-0029: the window is the profile's (the agent seed: 65536).
                "profile": "agent",
                "device": "gpu-vulkan",
            }
        ]


class _FakeModelRegistry:
    """Simple registry that returns a display name."""

    def get(self, model_id):
        return _FakeModelEntry(model_id)


class _FakeModelEntry:
    def __init__(self, model_id):
        self.name = model_id

    def model_dump(self):
        # The window resolver converts a registry entry via model_dump()
        # (mirrors the real pydantic Model); the native window is 262144.
        return {"metadata": {"context_length": 262144}}


@pytest.fixture
def configured_client(isolated_client, monkeypatch):
    """TestClient with a slot_manager and model_registry on app state."""
    sm = _FakeSlotManager()
    mr = _FakeModelRegistry()
    # Attach to the lifespan-created app state
    with isolated_client as client:
        app = client.app
        app.state.slot_manager = sm
        app.state.model_registry = mr
        # Prevent the composite upstream from adding raw model ids
        monkeypatch.setattr("hal0.api.hal0_chat_slot_model_ids", lambda sm: {"big"})
        yield client


def test_virtual_names_not_advertised(client, monkeypatch):
    """hal0/agent, hal0/npu, hal0/utility are not in /v1/models (removed in #1153)."""
    sm = _FakeSlotManager()
    mr = _FakeModelRegistry()
    monkeypatch.setattr(client.app, "state", client.app.state)
    client.app.state.slot_manager = sm
    client.app.state.model_registry = mr
    monkeypatch.setattr("hal0.api.hal0_chat_slot_model_ids", lambda sm: {"big"})

    data = client.get("/v1/models").json()["data"]
    ids = {r["id"] for r in data}
    assert "hal0/agent" not in ids, "virtual hal0/agent must not be advertised"
    assert "hal0/npu" not in ids, "virtual hal0/npu must not be advertised"
    assert "hal0/utility" not in ids, "virtual hal0/utility must not be advertised"


def test_slot_alias_names_advertised(client, monkeypatch):
    """Bare slot names (e.g. 'agent') ARE advertised via hal0_slot_alias_models."""
    sm = _FakeSlotManager()
    mr = _FakeModelRegistry()
    client.app.state.slot_manager = sm
    client.app.state.model_registry = mr
    monkeypatch.setattr("hal0.api.hal0_chat_slot_model_ids", lambda sm: {"big"})

    data = client.get("/v1/models").json()["data"]
    by_id = {r["id"]: r for r in data}
    assert "agent" in by_id, "slot alias 'agent' must be advertised"
    row = by_id["agent"]
    assert row["context_length"] == 65536
    assert row["owned_by"] == "hal0"
    assert "big" in row["name"]


def test_virtual_rows_do_not_duplicate(client, monkeypatch):
    """Slot aliases do not duplicate in /v1/models."""
    sm = _FakeSlotManager()
    mr = _FakeModelRegistry()
    client.app.state.slot_manager = sm
    client.app.state.model_registry = mr
    monkeypatch.setattr("hal0.api.hal0_chat_slot_model_ids", lambda sm: {"big"})

    ids = [r["id"] for r in client.get("/v1/models").json()["data"]]
    assert ids.count("agent") == 1


def test_legacy_primary_virtual_name_is_hidden(client, monkeypatch):
    """#654: hal0/primary was removed — it must NOT be advertised in /v1/models."""
    sm = _FakeSlotManager()
    mr = _FakeModelRegistry()
    client.app.state.slot_manager = sm
    client.app.state.model_registry = mr
    monkeypatch.setattr("hal0.api.hal0_chat_slot_model_ids", lambda sm: {"big"})

    ids = [r["id"] for r in client.get("/v1/models").json()["data"]]
    assert "hal0/primary" not in ids


def test_hal0_chat_not_advertised(client, monkeypatch):
    """hal0/chat was retired — never advertised in /v1/models."""
    sm = _FakeSlotManager()
    mr = _FakeModelRegistry()
    client.app.state.slot_manager = sm
    client.app.state.model_registry = mr
    monkeypatch.setattr("hal0.api.hal0_chat_slot_model_ids", lambda sm: {"big"})

    ids = [r["id"] for r in client.get("/v1/models").json()["data"]]
    assert "hal0/chat" not in ids


def test_get_model_resolves_virtual_name(client, monkeypatch):
    """#1795 item 4: GET /v1/models/hal0/agent resolves instead of 404ing.

    hal0/agent isn't listed in /v1/models (by design — see module docstring),
    but hermes probes exactly this route via ``GET /v1/models/{model.default}``
    on every session start. Before the fix this logged a dispatch.no_route
    error every session even though the very next chat turn resolved the
    same virtual name fine via the identical LiveSlotResolver path.
    """
    sm = _FakeSlotManager()
    mr = _FakeModelRegistry()
    client.app.state.slot_manager = sm
    client.app.state.model_registry = mr
    monkeypatch.setattr("hal0.api.hal0_chat_slot_model_ids", lambda sm: {"big"})

    response = client.get("/v1/models/hal0/agent")
    assert response.status_code == 200, response.text
    row = response.json()
    # The requested virtual name round-trips as the id even though the
    # resolved catalog row underneath is the physical "agent" slot alias.
    assert row["id"] == "hal0/agent"
    assert row["owned_by"] == "hal0"


def test_get_model_memory_alias_is_404_while_the_memory_slot_has_no_model(client, monkeypatch):
    """#4591: with no model on the memory slot ``hal0/memory`` cannot serve, so it
    is not answered as a model (it used to resolve to the agent's row)."""
    client.app.state.slot_manager = _FakeSlotManager()
    client.app.state.model_registry = _FakeModelRegistry()
    monkeypatch.setattr("hal0.api.hal0_chat_slot_model_ids", lambda sm: {"big"})

    assert client.get("/v1/models/hal0/memory").status_code == 404
    listed = [m["id"] for m in client.get("/v1/models").json()["data"]]
    assert "hal0/memory" not in listed


class _WithMemorySlot(_FakeSlotManager):
    async def iter_configs(self):
        return [
            *await super().iter_configs(),
            {
                "name": "memory",
                "type": "llm",
                "model": {"default": "small"},
                "profile": "agent",
                "device": "gpu-vulkan",
            },
        ]


def test_get_model_resolves_the_memory_alias_to_a_bound_memory_slot(client, monkeypatch):
    """#2919: hindsight-api probes ``hal0/memory``; a bound memory slot answers,
    id round-tripped."""
    client.app.state.slot_manager = _WithMemorySlot()
    client.app.state.model_registry = _FakeModelRegistry()
    monkeypatch.setattr("hal0.api.hal0_chat_slot_model_ids", lambda sm: {"big", "small"})

    response = client.get("/v1/models/hal0/memory")
    assert response.status_code == 200, response.text
    row = response.json()
    assert row["id"] == "hal0/memory"
    assert row["owned_by"] == "hal0"


def test_get_model_unresolvable_virtual_name_still_404s(client, monkeypatch):
    """A virtual name with no matching slot still 404s (no false positives)."""
    sm = _FakeSlotManager()
    mr = _FakeModelRegistry()
    client.app.state.slot_manager = sm
    client.app.state.model_registry = mr
    monkeypatch.setattr("hal0.api.hal0_chat_slot_model_ids", lambda sm: {"big"})

    response = client.get("/v1/models/hal0/does-not-exist")
    assert response.status_code == 404


class _TwoSlotsOneModelManager:
    """Two enabled llm slots (``brain`` first, ``utility`` second) on ONE model."""

    async def iter_configs(self):
        return [
            {
                "name": name,
                "type": "llm",
                "model": {"default": "big"},
                "profile": "agent",
                "device": "gpu-vulkan",
            }
            for name in ("brain", "utility")
        ]


def test_get_model_virtual_name_answers_with_the_matched_slot_row(client, monkeypatch):
    """#2676: with two slots on one model, ``hal0/utility`` answers with the
    utility slot's row, not the first catalog row that owns the model."""
    client.app.state.slot_manager = _TwoSlotsOneModelManager()
    client.app.state.model_registry = _FakeModelRegistry()
    monkeypatch.setattr("hal0.api.hal0_chat_slot_model_ids", lambda sm: {"big"})

    row = client.get("/v1/models/hal0/utility").json()
    assert row["id"] == "hal0/utility"
    assert row["name"].startswith("utility"), row["name"]
    row = client.get("/v1/models/hal0/brain").json()
    assert row["name"].startswith("brain"), row["name"]


def test_get_model_by_a_chat_slots_raw_model_id(client, monkeypatch):
    """#3880: chat completions route a chat slot's raw model id, so the by-id
    lookup answers it too (the catalog lists the slot under its alias only)."""
    client.app.state.slot_manager = _FakeSlotManager()
    client.app.state.model_registry = _FakeModelRegistry()
    monkeypatch.setattr("hal0.api.hal0_chat_slot_model_ids", lambda sm: {"big"})

    response = client.get("/v1/models/big")
    assert response.status_code == 200, response.text
    row = response.json()
    assert row["id"] == "big"
    assert row["owned_by"] == "hal0"
    assert row["context_length"] == 65536


def test_get_model_unknown_raw_id_still_404s(client, monkeypatch):
    """#3880 adds no catch-all: an id no chat slot binds stays a 404."""
    client.app.state.slot_manager = _FakeSlotManager()
    client.app.state.model_registry = _FakeModelRegistry()
    monkeypatch.setattr("hal0.api.hal0_chat_slot_model_ids", lambda sm: {"big"})

    assert client.get("/v1/models/not-bound").status_code == 404
