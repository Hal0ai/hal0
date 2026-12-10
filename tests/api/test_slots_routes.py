"""Tests for the /api/slots route surface (container runtime).

Covers:
  - list-merged: real SlotManager entries + synthetic upstream entries
    coexist; real wins on name collision.
  - load-success-path: POST /api/slots/{name}/load drives the SlotManager
    through STARTING → WARMING → READY against a mocked ContainerProvider.
  - state-stream-shape: GET /api/slots/{name}/state/stream emits an
    SSE ``event: state`` frame with a JSON payload carrying the slot
    name + lifecycle state.
  - config-field enrichment on /api/slots (drawer seeds, coresident
    grouping, declared backend) via ``hal0.slot_view.config_enrichment``.

Phase E (#687): SlotManager dispatches through ``ContainerProvider``;
the route tests mock the container seam (``container_provider()``)
instead of an HTTP daemon. The ``container_stub`` fixture patches the
module-level factory so SlotManager's lazy lookups find the fake.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hal0.api import create_app
from hal0.slots.manager import SlotManager
from hal0.slots.state import SlotState, SlotStateRecord
from hal0.upstreams.registry import Upstream
from tests.fixtures.model_registration import register_model_file
from tests.fixtures.slot_probe import probe_slot_name

# ── container stub ───────────────────────────────────────────────────────────


@pytest.fixture
def container_stub() -> Iterator[dict[str, Any]]:
    """Patch ``container_provider()`` with a stateful fake; yield its state.

    The fake tracks ``load_calls`` / ``unload_calls`` and maintains an
    ``active`` set so ``is_active`` reflects load/unload history —
    SlotManager's status reconciliation then behaves like a live host.
    """
    state: dict[str, Any] = {
        "active": set(),
        "load_calls": [],
        "unload_calls": [],
    }

    provider = MagicMock()

    def _load_sync(cfg: dict[str, Any], model_info: dict[str, Any]) -> None:
        state["load_calls"].append({"cfg": dict(cfg), "model_info": dict(model_info)})
        state["active"].add(str(cfg.get("name", "")))

    def _unload_sync(cfg: dict[str, Any]) -> None:
        state["unload_calls"].append(dict(cfg))
        state["active"].discard(str(cfg.get("name", "")))

    provider.load_sync = MagicMock(side_effect=_load_sync)
    provider.unload_sync = MagicMock(side_effect=_unload_sync)
    provider.wait_ready = AsyncMock(return_value=None)
    # The probes take the slot CONFIG in production (#1417 — the provider
    # derives the id-keyed instance token from it); this stub keys by name.
    provider.is_active = MagicMock(
        side_effect=lambda slot: probe_slot_name(slot) in state["active"]
    )
    provider.health = AsyncMock(side_effect=lambda port: {"ok": True, "status": "healthy"})
    provider.running_image = MagicMock(return_value=None)
    provider.running_argv = MagicMock(side_effect=lambda slot: state.get("running_argv"))
    provider.expected_argv = MagicMock(
        side_effect=lambda cfg, model_info: state.get("expected_argv")
    )
    provider.image_present = MagicMock(return_value=True)

    with patch("hal0.providers.container.container_provider", return_value=provider):
        yield state


def _seed_slot_toml(home: str, name: str, lines: list[str]) -> Path:
    root = Path(home) / "etc" / "hal0" / "slots"
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{name}.toml"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


@pytest.fixture
def slot_root(tmp_hal0_home: str) -> Path:
    """Write a chat.toml in the HAL0_HOME slot config dir."""
    root = Path(tmp_hal0_home) / "etc" / "hal0" / "slots"
    root.mkdir(parents=True, exist_ok=True)
    (root / "chat.toml").write_text(
        "\n".join(
            [
                'name = "chat"',
                "port = 8081",
                'device = "gpu-vulkan"',
                'provider = "llama-server"',
                'runtime = "container"',
                'profile = "chat"',
                "[model]",
                'default = "qwen3-4b-q4_k_m"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    return root


@pytest.fixture
def npu_trio_slot_root(tmp_hal0_home: str) -> Path:
    """Lay down the NPU FLM trio (agent + stt-npu + embed-npu) on disk."""
    root = Path(tmp_hal0_home) / "etc" / "hal0" / "slots"
    root.mkdir(parents=True, exist_ok=True)
    _seed_slot_toml(
        tmp_hal0_home,
        "agent",
        [
            'name = "agent"',
            "port = 8082",
            'device = "npu"',
            'type = "llm"',
            "[model]",
            'default = "gemma3-1b"',
        ],
    )
    _seed_slot_toml(
        tmp_hal0_home,
        "stt-npu",
        [
            'name = "stt-npu"',
            "port = 8084",
            'device = "npu"',
            'type = "transcription"',
            "[model]",
            'default = "whisper-v3"',
        ],
    )
    _seed_slot_toml(
        tmp_hal0_home,
        "embed-npu",
        [
            'name = "embed-npu"',
            "port = 8085",
            'device = "npu"',
            'type = "embedding"',
            "[model]",
            'default = "embed-gemma"',
        ],
    )
    return root


@pytest.fixture
def isolated_app(tmp_hal0_home: str) -> FastAPI:
    """A FastAPI app whose lifespan resolves paths under tmp_hal0_home.

    The shared ``client`` fixture in conftest.py builds the app *before*
    the per-test monkeypatch sets HAL0_HOME — so we instantiate inside
    the test instead, after tmp_hal0_home is in place.
    """
    return create_app()


@pytest.fixture
def isolated_client(isolated_app: FastAPI) -> Iterator[TestClient]:
    with TestClient(isolated_app) as c:
        yield c


# ── list-merged ─────────────────────────────────────────────────────────────


def test_list_merges_real_and_synthetic(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
    isolated_app: FastAPI,
) -> None:
    """Real SlotManager entries appear alongside synthetic upstream-backed ones."""
    # Inject a remote upstream so the synthesizer has something to emit.
    isolated_app.state.upstreams.upsert(
        Upstream(
            name="haloai",
            kind="remote",
            url="http://192.0.2.220:8080/v1",
            auth_style="none",
        )
    )

    r = isolated_client.get("/api/slots")
    assert r.status_code == 200, r.text
    body = r.json()
    assert isinstance(body, list)

    by_name = {entry["name"]: entry for entry in body}
    # chat is a real local slot from slot_root's chat.toml
    assert "chat" in by_name, f"chat missing from {by_name.keys()}"
    assert by_name["chat"]["kind"] == "local"
    assert by_name["chat"].get("_synthetic") is not True, "real slot must NOT carry _synthetic=True"
    # haloai is the remote upstream — synthetic until a local slot named
    # 'haloai' is installed.
    assert "haloai" in by_name
    assert by_name["haloai"]["_synthetic"] is True
    assert by_name["haloai"]["kind"] == "remote"


def test_list_slots_uses_binding_for_offline_model_id_but_keeps_loaded_model(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
    isolated_app: FastAPI,
) -> None:
    """An offline slot must not expose the model from its last state record.

    While the container is still active, however, that id describes the model
    it is actually serving even after the TOML binding has been cleared.
    """
    loaded = isolated_client.post("/api/slots/chat/load")
    assert loaded.status_code == 200, loaded.text
    model_id = loaded.json()["model_id"]
    assert model_id == "qwen3-4b-q4_k_m"

    path = slot_root / "chat.toml"
    path.write_text(
        path.read_text(encoding="utf-8").replace('default = "qwen3-4b-q4_k_m"', 'default = ""'),
        encoding="utf-8",
    )

    loaded_rows = isolated_client.get("/api/slots").json()
    loaded_chat = next(row for row in loaded_rows if row["name"] == "chat")
    assert loaded_chat["model_id"] == model_id

    container_stub["active"].discard("chat")
    isolated_app.state._slots_snapshot_cache = None
    offline_rows = isolated_client.get("/api/slots").json()
    offline_chat = next(row for row in offline_rows if row["name"] == "chat")
    assert offline_chat["status"] == "offline"
    assert offline_chat["model_id"] is None


def test_list_slots_uses_divergent_binding_for_non_serving_model_id(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
    isolated_app: FastAPI,
    tmp_hal0_home: str,
) -> None:
    """A cold slot reports its configured model, not its stale state id."""
    _seed_slot_toml(
        tmp_hal0_home,
        "chat",
        [
            'name = "chat"',
            "port = 8081",
            'device = "gpu-vulkan"',
            'provider = "llama-server"',
            'runtime = "container"',
            'profile = "chat"',
            "[model]",
            'default = "other-model-xyz"',
        ],
    )
    sm: SlotManager = isolated_app.state.slot_manager
    # Seed a prior loaded record; with the container down, status reconciles it
    # to OFFLINE and must project the TOML binding instead of this stale id.
    sm._states[sm._key("chat")] = SlotStateRecord(
        name="chat",
        state=SlotState.READY,
        model_id="qwen3-4b-q4_k_m",
        port=8081,
        updated_at=time.time(),
        message="",
        extra={},
    )

    r = isolated_client.get("/api/slots")
    assert r.status_code == 200, r.text
    chat = next(entry for entry in r.json() if entry["name"] == "chat")
    assert chat["state"] == "offline"
    assert chat["model_id"] == "other-model-xyz"


def test_list_slots_uses_divergent_binding_for_error_state_model_id(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
    isolated_app: FastAPI,
    tmp_hal0_home: str,
) -> None:
    """An errored slot reports its configured model, not its stale state id.

    ``error`` is the state a slot is in whenever a load failed — the routine
    operator path, and the one where a stale id misleads most (#3439). The
    cold-slot rule owns the field for every non-serving state, so the
    divergent binding must win here exactly as it does for ``offline``.
    """
    _seed_slot_toml(
        tmp_hal0_home,
        "chat",
        [
            'name = "chat"',
            "port = 8081",
            'device = "gpu-vulkan"',
            'provider = "llama-server"',
            'runtime = "container"',
            'profile = "chat"',
            "[model]",
            'default = "other-model-xyz"',
        ],
    )
    sm: SlotManager = isolated_app.state.slot_manager
    # Seed the record a failed load leaves behind: the id from the last
    # successful load, with the slot now in ERROR. The binding names a
    # different model, so the snapshot must project the binding.
    sm._states[sm._key("chat")] = SlotStateRecord(
        name="chat",
        state=SlotState.ERROR,
        model_id="qwen3-4b-q4_k_m",
        port=8081,
        updated_at=time.time(),
        message="load failed",
        extra={},
    )

    r = isolated_client.get("/api/slots")
    assert r.status_code == 200, r.text
    chat = next(entry for entry in r.json() if entry["name"] == "chat")
    assert chat["state"] == "error"
    assert chat["model_id"] == "other-model-xyz"


def test_list_slots_keeps_in_flight_model_id_while_loading(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
    isolated_app: FastAPI,
    tmp_hal0_home: str,
) -> None:
    """A loading slot reports the model it is pulling, not the binding.

    ``_load()`` records the resolved model while the slot pulls and warms it,
    and only persists it as the new default after the readiness wait. The
    snapshot must not replace that in-flight id with the stale binding.
    """
    _seed_slot_toml(
        tmp_hal0_home,
        "chat",
        [
            'name = "chat"',
            "port = 8081",
            'device = "gpu-vulkan"',
            'provider = "llama-server"',
            'runtime = "container"',
            'profile = "chat"',
            "[model]",
            'default = "other-model-xyz"',
        ],
    )
    sm: SlotManager = isolated_app.state.slot_manager
    sm._states[sm._key("chat")] = SlotStateRecord(
        name="chat",
        state=SlotState.WARMING,
        model_id="in-flight-model-abc",
        port=8081,
        updated_at=time.time(),
        message="",
        extra={},
    )

    r = isolated_client.get("/api/slots")
    assert r.status_code == 200, r.text
    chat = next(entry for entry in r.json() if entry["name"] == "chat")
    assert chat["state"] == "warming"
    assert chat["model_id"] == "in-flight-model-abc"


def test_list_real_wins_on_name_collision(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
    isolated_app: FastAPI,
) -> None:
    """When a real slot and a synthetic share a name, the real one wins."""
    # Register an upstream named 'chat' — same name as the local slot.
    isolated_app.state.upstreams.upsert(
        Upstream(
            name="chat",
            kind="remote",
            url="http://192.0.2.220:8080/v1",
            auth_style="none",
        )
    )

    r = isolated_client.get("/api/slots")
    assert r.status_code == 200
    body = r.json()
    primaries = [e for e in body if e["name"] == "chat"]
    assert len(primaries) == 1, f"expected exactly one 'chat' row, got {primaries}"
    # The surviving entry must be the real one.
    assert primaries[0]["kind"] == "local"
    assert primaries[0].get("_synthetic") is not True


def test_logs_synthetic_hal0_composite_returns_hint_not_404(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
    isolated_app: FastAPI,
) -> None:
    """#1905: ``GET /api/slots/hal0/logs`` 404'd with the typed
    ``slot.not_found`` envelope — identical to a genuinely nonexistent slot
    name — even though ``hal0`` is a legitimate, listable synthetic
    composite entry (see ``_UpstreamsWithHal0Composite``). It has no
    journal of its own, so it should 200 with an explanatory hint instead
    of looking indistinguishable from a typo.
    """
    r = isolated_client.get("/api/slots/hal0/logs")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["name"] == "hal0"
    assert body.get("hint")

    # A genuinely unknown slot name must still 404 with the typed envelope.
    r2 = isolated_client.get("/api/slots/definitely-not-a-slot/logs")
    assert r2.status_code == 404
    assert r2.json()["error"]["code"] == "slot.not_found"


def test_logs_real_slot_config_error_not_masked_as_synthetic(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
    isolated_app: FastAPI,
    tmp_hal0_home: str,
) -> None:
    """#1905 review (Codex, confirmed): the synthetic fall-through must catch
    ONLY SlotNotFound. Every loaded container slot registers a same-name
    ``kind="slot"`` upstream, so a broad ``except Exception`` converted a
    real slot's SlotConfigError (corrupt state.json) into a fake synthetic
    200 with "composite has no journal" — hiding a precise, actionable
    config error from the operator.
    """
    from hal0.config import paths

    # The same-name upstream _register_container_upstream would create.
    isolated_app.state.upstreams.upsert(
        Upstream(
            name="chat",
            kind="slot",
            url="http://127.0.0.1:8081/v1",
            auth_style="none",
            slot_name="chat",
        )
    )
    # Corrupt the slot's state.json so sm.status raises SlotConfigError.
    state_file = paths.slot_data_dir("chat") / "state.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text("{'not': json}", encoding="utf-8")

    r = isolated_client.get("/api/slots/chat/logs")
    assert r.status_code != 200, (
        f"config error must surface, not turn into a synthetic 200: {r.text}"
    )
    assert r.json()["error"]["code"] == "slot.config_error", r.text


async def test_logs_stream_synthetic_hal0_composite_emits_degraded_frame(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_app: FastAPI,
) -> None:
    """#1905 review (Codex, confirmed): the dashboard log viewer and
    ``hal0 slot logs --follow`` drive the STREAM route, which still 404'd
    for the synthetic ``hal0`` composite after the one-shot route was
    fixed. It must 200 with a terminal ``event: degraded`` frame (the
    client already listens for 'degraded' — see B13) instead of feeding
    EventSource.onerror an endless reconnect loop.
    """
    # The degraded stream stays OPEN after the frame (keepalives) so the
    # browser's EventSource doesn't treat stream-end as an error and
    # reconnect-loop — so consume the generator directly (same pattern as
    # test_state_stream_emits_transition_event) instead of buffering the
    # whole response.
    with TestClient(isolated_app) as client:
        from hal0.api.routes.slots import slot_logs_stream

        class _ReqShim:
            class _AppShim:
                state = isolated_app.state

            app = _AppShim()

        response = await slot_logs_stream("hal0", _ReqShim())  # type: ignore[arg-type]
        assert response.status_code == 200
        agen = response.body_iterator
        frame = await asyncio.wait_for(agen.__anext__(), timeout=1.0)
        if isinstance(frame, bytes):
            frame = frame.decode("utf-8")
        await agen.aclose()

        assert frame.startswith("event: degraded\n"), f"bad SSE prefix: {frame!r}"
        assert "journal" in frame  # the explanatory hint payload

        # A genuinely unknown slot name must still 404, typed envelope.
        r2 = client.get("/api/slots/definitely-not-a-slot/logs/stream")
        assert r2.status_code == 404
        assert r2.json()["error"]["code"] == "slot.not_found"


# ── lifespan auto-register ─────────────────────────────────────────────────


def test_lifespan_registers_no_pseudo_upstream_for_the_composite(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
    isolated_app: FastAPI,
) -> None:
    """P2-composite rebuild: no ``hal0`` Upstream is registered at startup.

    Chat dispatch fans out through hal0-api itself; registering one
    Upstream per slot (the pre-R4-H2 layout) produced duplicate registry
    entries pointing at the same URL, and ``/v1/models`` dedup credited
    whichever iterated first. R4 H2 fixed this with a single composite
    ``hal0`` Upstream — itself a fake registry entry (url pointing back at
    hal0-api's own :8080) that forced dispatch to detect-and-skip it at
    every resolution step. That composite has since been deleted: the
    aggregated catalogue is primed directly into ``model_cache["hal0"]``
    (see ``_prime_hal0_composite_cache``) with no pseudo-upstream in the
    routing table at all.
    """
    # ``slot_root`` writes /etc/hal0/slots/chat.toml with port=8081.
    assert isolated_app.state.upstreams.get("hal0") is None
    # No legacy per-slot duplicate either.
    assert isolated_app.state.upstreams.get("chat") is None
    # The direct-read catalogue is primed at startup regardless.
    assert "hal0" in isolated_app.state.model_cache


def test_lifespan_hydrate_keeps_explicit_hal0_upstream(
    slot_root: Path,
    container_stub: dict[str, Any],
    tmp_hal0_home: str,
) -> None:
    """An explicit upstreams.toml entry for ``hal0`` survives startup unchanged.

    Operator-supplied URLs (e.g. pointing at a reverse-proxy in front of
    hal0-api) must survive lifespan startup unchanged — and priming the
    direct-read composite catalogue must skip rather than clobber it.
    """
    cfg_dir = Path(tmp_hal0_home) / "etc" / "hal0"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "upstreams.toml").write_text(
        "\n".join(
            [
                "[[upstream]]",
                'name = "hal0"',
                'kind = "remote"',
                'url = "https://hal0.example.com/v1"',
                'auth_style = "none"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    app = create_app()
    with TestClient(app) as _client:
        upstream = app.state.upstreams.get("hal0")
        assert upstream is not None
        # Explicit URL survives — auto-register must have skipped this name.
        assert upstream.url == "https://hal0.example.com/v1"
        assert upstream.kind == "remote"


# ── load-success-path ──────────────────────────────────────────────────────


def test_load_success_path_dispatches_via_container(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """POST /api/slots/chat/load goes through ContainerProvider.load_sync."""
    r = isolated_client.post("/api/slots/chat/load")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["name"] == "chat"
    assert body["state"] == "ready"
    assert body["status"] == "ready"
    assert body["kind"] == "local"

    # ContainerProvider.load_sync was called with the slot's model.
    load_calls = container_stub["load_calls"]
    assert load_calls, "expected at least one load_sync call"
    assert load_calls[0]["cfg"]["name"] == "chat"
    assert load_calls[0]["model_info"]["_model_key"] == "qwen3-4b-q4_k_m"


def test_fabric_clock_refusal_maps_to_409_config_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_hal0_home: str,
    slot_root: Path,
    container_stub: dict[str, Any],
) -> None:
    """review P2-3: a real refusal through SlotManager.load() — not a direct
    `_guard_fabric_clock` call — must surface through the existing
    ``SlotConfigError`` → 409 mapping (SlotFabricClockHazard IS a
    SlotConfigError, carrying its own ``slot.fabric_clock_unheld`` code and
    the operator-facing remediation message), and the refused NPU slot must
    come back OFFLINE (not ERROR) with no load-failure counted, because the
    pairing was refused, not broken.

    ``HAL0_FABRIC_CLOCK_GUARD`` must be set, and the clock-state patch
    applied, BEFORE ``isolated_app``/``isolated_client`` construct their
    SlotManager in the app lifespan — hence the explicit local app/client
    here instead of the shared fixtures (which resolve too early for a
    policy env var set from inside the test body).
    """
    from hal0.slots import fabric_clock_guard as fcg

    monkeypatch.setenv("HAL0_FABRIC_CLOCK_GUARD", "refuse")
    not_held = fcg.FabricClockState(
        readable=True, held=False, active_index=0, top_index=7, perf_level="auto", device="card0"
    )
    monkeypatch.setattr(fcg, "read_fabric_clock", lambda *a, **k: not_held)
    _seed_slot_toml(
        tmp_hal0_home,
        "npu",
        [
            'name = "npu"',
            "port = 8088",
            'device = "npu"',
            'runtime = "container"',
            'profile = "flm"',
            "[model]",
            'default = "gemma3:4b"',
        ],
    )

    app = create_app()
    with TestClient(app) as client:
        # chat (gpu-vulkan) is already up; the clock is readable and NOT held.
        chat_r = client.post("/api/slots/chat/load")
        assert chat_r.status_code == 200, chat_r.text

        r = client.post("/api/slots/npu/load")
        assert r.status_code == 409, r.text
        assert r.json()["error"]["code"] == "slot.fabric_clock_unheld", r.text

        status_r = client.get("/api/slots/npu")
        assert status_r.status_code == 200, status_r.text
        body = status_r.json()
        assert body["state"] == "offline", body
        load_failures = body.get("load_failures") or body.get("metadata", {}).get("load_failures")
        assert not load_failures, body


def test_agent_hermes_is_no_longer_an_alias_for_agent(
    tmp_hal0_home: str,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """POST /api/slots/agent-hermes/load 404s: neither ``primary`` (ADR-0023)
    nor the Hermes-era ``agent-hermes`` redirects to the ``agent`` slot any
    more, and nothing is loaded."""
    _seed_slot_toml(
        tmp_hal0_home,
        "agent",
        [
            'name = "agent"',
            "port = 8081",
            'device = "gpu-vulkan"',
            'provider = "llama-server"',
            'runtime = "container"',
            'profile = "chat"',
            "[model]",
            'default = "qwen3-4b-q4_k_m"',
        ],
    )
    r = isolated_client.post("/api/slots/agent-hermes/load")
    assert r.status_code == 404, r.text
    assert not container_stub["load_calls"]


def test_load_unknown_slot_returns_typed_envelope(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """Loading a slot with no TOML returns the typed slot.not_found envelope."""
    r = isolated_client.post("/api/slots/nope/load")
    assert r.status_code == 404, r.text
    assert r.json()["error"]["code"] == "slot.not_found"


# ── issue #35: get_config on unknown slot → 404 not 400 ─────────────────────


def test_get_config_unknown_slot_returns_404(
    slot_root: Path,
    isolated_client: TestClient,
) -> None:
    """GET /api/slots/doesntexist/config → 404 slot.not_found.

    Pre-issue-#35 the route surfaced 400 'slot.config_error' because the
    underlying _load_slot_config conflated "missing config file" with a
    parse error. A UI distinguishing "slot doesn't exist" from "slot
    exists but config is bad" got ambiguous signals. SlotManager.get_config
    now raises SlotNotFound (404) when neither the TOML nor an in-memory
    state record exists for the slot name.
    """
    r = isolated_client.get("/api/slots/doesntexist/config")
    assert r.status_code == 404, r.text
    assert r.json()["error"]["code"] == "slot.not_found"


def test_get_config_invalid_toml_still_returns_400(
    slot_root: Path,
    isolated_client: TestClient,
) -> None:
    """An EXISTING slot with malformed TOML still surfaces 400 slot.config_error.

    Acceptance for issue #35: the SlotNotFound mapping only applies to the
    "no config and no state" branch. A real parse failure on a config that
    is present on disk is still the operator's problem to fix, and the 400
    code communicates "this slot exists but its config is broken".
    """
    # Write a syntactically broken TOML for a real slot name.
    (slot_root / "broken.toml").write_text("name = \nport = not_an_int [oops", encoding="utf-8")
    r = isolated_client.get("/api/slots/broken/config")
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "slot.config_error"


def test_unload_after_load_transitions_to_offline(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """Verifies the /unload lifecycle route reaches the SlotManager."""
    isolated_client.post("/api/slots/chat/load")
    r = isolated_client.post("/api/slots/chat/unload")
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "offline"
    # ContainerProvider.unload_sync was invoked.
    assert container_stub["unload_calls"], "expected unload_sync to be called"


# ── #1369: PUT /config is a pure config write ───────────────────────────────


def test_config_write_never_unloads_a_running_slot(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """PUT /config has no lifecycle side effect — a running slot stays running.

    The old ``enabled: false → unload()`` coupling died with the field
    (#1369): editing config and stopping a slot are separate verbs, and
    stopping is ``POST /{name}/unload`` (pin-gated per #1367). A hidden
    unload inside a config write is exactly the surprise that made the
    "disabled but running" UI escape hatch necessary.
    """
    isolated_client.post("/api/slots/chat/load")
    # Clear the load-path bookkeeping so we assert only what this write did.
    container_stub["unload_calls"].clear()

    r = isolated_client.put("/api/slots/chat/config", json={"n_gpu_layers": 12})
    assert r.status_code == 200, r.text
    assert container_stub["unload_calls"] == [], (
        "a config write must not stop the slot's container unit"
    )


def test_config_write_rejects_the_removed_enabled_key(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """A legacy ``{"enabled": ...}`` write is refused loudly, not silently kept.

    Accepting it would persist inert debris and leave the caller believing it
    changed something — the same failure mode ``_reject_unknown_config_keys``
    exists to prevent (and how the removed ``backend`` key is handled). The
    message has to name the replacement so an old client can be fixed.
    """
    r = isolated_client.put("/api/slots/chat/config", json={"enabled": False})
    assert r.status_code == 400, r.text
    body = r.json()["error"]
    assert "enabled" in body["message"]
    assert "model" in body["details"]["hint"]
    assert "unload" in body["details"]["hint"]


# ── spec-hw-slot-ownership §1: model-owned keys at the HTTP boundary ─────────
#
# ``reject_model_owned_slot_keys`` was only ever unit-tested directly, bypassing
# the routes. These pin the wiring at each of the three slot-config write
# boundaries, so removing the call from a handler fails a test instead of
# silently reopening the partition. Mirrors
# ``test_config_write_rejects_the_removed_enabled_key`` above (the sibling
# REMOVED_SLOT_KEYS case), which is route-tested and this was not.


_TUNING_BODIES = [
    ({"mtp": True}, "mtp"),
    ({"enable_thinking": True}, "enable_thinking"),
    ({"vision": True}, "vision"),
    ({"parallel": 2}, "parallel"),
    ({"ctx_size": 4096}, "ctx_size"),
    ({"chat_template": "chatml"}, "chat_template"),
    ({"model": {"default": "qwen3-4b-q4_k_m", "context_size": 4096}}, "[model].context_size"),
    ({"model": {"default": "qwen3-4b-q4_k_m", "n_gpu_layers": 40}}, "[model].n_gpu_layers"),
    ({"model": {"default": "qwen3-4b-q4_k_m", "rope_freq_base": 1e6}}, "[model].rope_freq_base"),
    ({"server": {"extra_args": "-ctk q8_0"}}, "[server].extra_args"),
]


@pytest.mark.parametrize(("body", "key"), _TUNING_BODIES)
def test_config_write_rejects_tuning_keys(
    body: dict[str, Any],
    key: str,
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """PUT /config 400s a tuning key with the actionable code (ADR-0029 §5).

    The code has to be ``slot.tuning_key_denied`` (not the generic
    ``validation.unknown_keys``) so the UI can point the operator at the
    slot's profile.
    """
    before = (slot_root / "chat.toml").read_text(encoding="utf-8")
    r = isolated_client.put("/api/slots/chat/config", json=body)
    assert r.status_code == 400, r.text
    err = r.json()["error"]
    assert err["code"] == "slot.tuning_key_denied", err
    assert "profile" in err["message"]
    assert err["details"]["keys"] == [key]
    # The slot's TOML is untouched — the guard runs before any write.
    assert (slot_root / "chat.toml").read_text(encoding="utf-8") == before


@pytest.mark.parametrize(("body", "key"), _TUNING_BODIES)
def test_create_slot_rejects_tuning_keys(
    body: dict[str, Any],
    key: str,
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """POST /api/slots refuses to BIRTH a slot carrying a tuning key."""
    create = {
        "name": "owned",
        "model": "qwen3-4b-q4_k_m",
        "device": "gpu-vulkan",
        "profile": "chat",
        **{k: v for k, v in body.items() if k != "model"},
    }
    if "model" in body:
        create["model"] = body["model"]
    r = isolated_client.post("/api/slots", json=create)
    assert r.status_code == 400, r.text
    err = r.json()["error"]
    assert err["code"] == "slot.tuning_key_denied", err
    assert key in err["details"]["keys"]
    # Nothing was created.
    assert not (slot_root / "owned.toml").exists()


def test_create_slot_without_autoload_persists_explicit_false(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
    tmp_hal0_home: str,
) -> None:
    """POST /api/slots with no ``autoload`` key persists an explicit False.

    Spec 2026-08-02: new slots never inherit the legacy implicit boot start
    — the absent-key migration shim (bound model → true) is for pre-field
    TOMLs only. A freshly created slot must not silently boot-start just
    because it has a model bound.
    """
    register_model_file(isolated_client, tmp_hal0_home, "qwen3-4b-q4_k_m")
    body = {
        "name": "fresh",
        "model": "qwen3-4b-q4_k_m",
        "device": "gpu-vulkan",
        "profile": "chat",
    }
    r = isolated_client.post("/api/slots", json=body)
    assert r.status_code == 201, r.text
    cfg = isolated_client.get("/api/slots/fresh/config").json()
    assert cfg.get("autoload") is False


def test_put_config_accepts_a_model_rebind(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
    tmp_hal0_home: str,
) -> None:
    """Sanity floor: the guards didn't break the happy path — rebinding the
    slot's model is ``PUT /config`` with ``{"model": {"default": ...}}``, and
    ``[model]`` holds only it."""
    register_model_file(isolated_client, tmp_hal0_home, "qwen3-8b")
    r = isolated_client.put("/api/slots/chat/config", json={"model": {"default": "qwen3-8b"}})
    assert r.status_code == 200, r.text
    cfg = isolated_client.get("/api/slots/chat/config").json()
    assert cfg["model"] == {"default": "qwen3-8b"}
    assert cfg["profile"] == "chat", "a model swap keeps the slot's profile"


def test_patch_defaults_route_is_gone(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """ADR-0029 section 6: ``PATCH /api/slots/{name}/defaults`` is removed with
    no alias. A model rebind is ``PUT /config`` with ``{"model": {"default": ...}}``."""
    before = (slot_root / "chat.toml").read_text(encoding="utf-8")
    r = isolated_client.patch("/api/slots/chat/defaults", json={"default": "qwen3-8b"})
    assert r.status_code in (404, 405), r.text
    assert (slot_root / "chat.toml").read_text(encoding="utf-8") == before


def test_delete_forwards_force_query_param(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """DELETE ?force=true binds + forwards to the manager and echoes ``forced``.

    'chat' is a non-seeded slot, so it deletes with or without force — this
    covers the query-param wiring; the seeded-guard bypass itself is unit-tested
    on SlotManager.delete.
    """
    r = isolated_client.delete("/api/slots/chat?force=true")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["deleted"] is True
    assert body["forced"] is True
    # The config is gone; a follow-up GET 404s.
    assert isolated_client.get("/api/slots/chat/config").status_code == 404


def test_delete_evicts_the_slots_model_id_from_the_composite_catalogue(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_app_client: tuple[FastAPI, TestClient],
) -> None:
    """#1837: DELETE must un-advertise the slot's model id immediately.

    ``SlotManager.delete`` unloads the slot (ready -> offline) and emits no
    ``ready`` event, so the event-driven composite re-prime never fires for
    it. Before the fix the id stayed in ``model_cache["hal0"]`` — which is
    what ``/v1/models`` and the dashboard's synthetic ``hal0`` tile read —
    until some UNRELATED slot went ready or hal0-api restarted, and it
    hard-404s on dispatch the whole time (no slot, no registry entry).
    """
    app, client = isolated_app_client
    cache = app.state.upstream_models
    assert "qwen3-4b-q4_k_m" in cache.get("hal0", []), "precondition: id is advertised"

    r = client.delete("/api/slots/chat")
    assert r.status_code == 200, r.text

    assert "qwen3-4b-q4_k_m" not in app.state.upstream_models.get("hal0", [])


def test_config_write_rebinding_the_model_default_evicts_the_old_id(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_app_client: tuple[FastAPI, TestClient],
    tmp_hal0_home: str,
) -> None:
    """#1837, same shape via the other mutation: PUT /config that rebinds
    ``model.default`` emits no ``ready`` event either, so the old id has to
    be evicted (and the new one advertised) on the write itself."""
    app, client = isolated_app_client
    assert "qwen3-4b-q4_k_m" in app.state.upstream_models.get("hal0", [])

    register_model_file(client, tmp_hal0_home, "qwen3-8b-q4_k_m")
    r = client.put("/api/slots/chat/config", json={"model": {"default": "qwen3-8b-q4_k_m"}})
    assert r.status_code == 200, r.text

    bucket = app.state.upstream_models.get("hal0", [])
    assert "qwen3-4b-q4_k_m" not in bucket
    assert "qwen3-8b-q4_k_m" in bucket


def test_delete_evicts_even_when_an_unrelated_slot_toml_is_malformed(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_app_client: tuple[FastAPI, TestClient],
) -> None:
    """A degraded enumeration keeps the bucket — but not the id the caller
    just deleted.

    The partial-read guard must not resurrect the #1837 ghost: with one
    unrelated malformed slot TOML on disk, the post-delete read comes back
    degraded, so the bucket is preserved wholesale — yet the deleted
    slot's model id is KNOWN dead and has to go.
    """
    app, client = isolated_app_client
    assert "qwen3-4b-q4_k_m" in app.state.upstream_models.get("hal0", [])

    (slot_root / "wrecked.toml").write_text("name = = broken\n[model\n", encoding="utf-8")

    r = client.delete("/api/slots/chat")
    assert r.status_code == 200, r.text

    assert "qwen3-4b-q4_k_m" not in app.state.upstream_models.get("hal0", [])


def test_a_degraded_eviction_self_heals_once_the_catalogue_reads_clean(
    tmp_hal0_home: str,
    slot_root: Path,
    container_stub: dict[str, Any],
) -> None:
    """Two slots can share a model id, and the degraded path can't tell.

    If the SIBLING that still binds the id is the slot whose TOML was
    skipped, the known-eviction drops an id that is still served. That
    window has to close on its own: ``/v1/models`` re-reads the catalogue
    behind its 5s TTL, so the first clean read restores the id without
    waiting for a slot-ready event or a restart.
    """
    _seed_slot_toml(
        tmp_hal0_home,
        "twin",
        [
            'name = "twin"',
            "port = 8198",
            'type = "llm"',
            'provider = "llama-server"',
            "[model]",
            'default = "qwen3-4b-q4_k_m"',  # same id as the `chat` slot
        ],
    )
    app: FastAPI = create_app()
    with TestClient(app) as client:
        assert "qwen3-4b-q4_k_m" in app.state.upstream_models.get("hal0", [])

        # `twin` is the slot that goes unreadable, so the post-delete read
        # can't see that it still binds the shared id.
        (slot_root / "twin.toml").write_text("name = = broken\n[model\n", encoding="utf-8")
        assert client.delete("/api/slots/chat").status_code == 200
        assert "qwen3-4b-q4_k_m" not in app.state.upstream_models.get("hal0", [])

        # Operator fixes the TOML. No slot event, no restart — the next
        # /v1/models re-read is what has to bring the id back.
        _seed_slot_toml(
            tmp_hal0_home,
            "twin",
            [
                'name = "twin"',
                "port = 8198",
                'type = "llm"',
                'provider = "llama-server"',
                "[model]",
                'default = "qwen3-4b-q4_k_m"',
            ],
        )
        from hal0.api import _hal0_model_cache_clear

        _hal0_model_cache_clear()  # skip the 5s TTL rather than sleeping

        assert client.get("/v1/models").status_code == 200
        assert "qwen3-4b-q4_k_m" in app.state.upstream_models.get("hal0", [])


def test_delete_of_an_flm_slot_evicts_its_multiplex_tags_on_a_degraded_read(
    tmp_hal0_home: str,
    slot_root: Path,
    container_stub: dict[str, Any],
) -> None:
    """An FLM slot serves its multiplex tags from the same process, so
    deleting it takes ``embed-gemma:300m`` / ``whisper-v3:turbo`` with it.

    On a degraded read the bucket is preserved wholesale, so those tags
    have to be named as known evictions alongside the slot's own model id
    — otherwise they keep being advertised and hard-fail on dispatch.
    """
    _seed_slot_toml(
        tmp_hal0_home,
        "flmx",
        [
            'name = "flmx"',
            "port = 8199",
            'type = "llm"',
            'device = "npu"',
            'backend = "flm"',
            "[npu]",
            "embed = true",
            "asr = true",
            "[model]",
            'default = "gemma3-1b"',
        ],
    )
    app: FastAPI = create_app()
    with TestClient(app) as client:
        bucket = app.state.upstream_models.get("hal0", [])
        assert "embed-gemma:300m" in bucket and "whisper-v3:turbo" in bucket

        (slot_root / "wrecked.toml").write_text("name = = broken\n[model\n", encoding="utf-8")

        r = client.delete("/api/slots/flmx")
        assert r.status_code == 200, r.text

        after = app.state.upstream_models.get("hal0", [])
        assert "gemma3-1b" not in after
        assert "embed-gemma:300m" not in after
        assert "whisper-v3:turbo" not in after
        # The unrelated healthy slot's model survives the degraded read.
        assert "qwen3-4b-q4_k_m" in after


# ── §21.10 operator pin: route guards + payload exposure (#1367) ────────────


def test_unload_pinned_slot_refuses_without_force(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """POST /unload on a pinned slot → 409 slot.pinned with the force hint."""
    # Insert top-level (before the [model] table — appending would land the
    # key inside [model] and the pin overlay reads the top level only).
    toml = (slot_root / "chat.toml").read_text(encoding="utf-8")
    (slot_root / "chat.toml").write_text(
        toml.replace("[model]", "pinned = true\n[model]"), encoding="utf-8"
    )
    isolated_client.post("/api/slots/chat/load")
    container_stub["unload_calls"].clear()

    r = isolated_client.post("/api/slots/chat/unload")
    assert r.status_code == 409, r.text
    err = r.json()["error"]
    assert err["code"] == "slot.pinned"
    assert "pass ?force=true to unload it anyway" in err["message"]
    assert container_stub["unload_calls"] == [], "pinned slot must not be stopped"


def test_unload_pinned_slot_force_true_succeeds(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """?force=true bypasses the pin guard and actually stops the container."""
    toml = (slot_root / "chat.toml").read_text(encoding="utf-8")
    (slot_root / "chat.toml").write_text(
        toml.replace("[model]", "pinned = true\n[model]"), encoding="utf-8"
    )
    isolated_client.post("/api/slots/chat/load")
    container_stub["unload_calls"].clear()

    r = isolated_client.post("/api/slots/chat/unload?force=true")
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "offline"
    assert container_stub["unload_calls"], "force unload must stop the container"


def test_explicitly_unpinned_default_anchor_unloads_without_force(
    tmp_hal0_home: str,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """``pinned = false`` on a default anchor (utility) disables the 409 guard."""
    _seed_slot_toml(
        tmp_hal0_home,
        "utility",
        [
            'name = "utility"',
            "port = 8090",
            'device = "gpu-vulkan"',
            'provider = "llama-server"',
            'runtime = "container"',
            "pinned = false",
            "[model]",
            'default = "qwen3-4b-q4_k_m"',
        ],
    )
    isolated_client.post("/api/slots/utility/load")
    container_stub["unload_calls"].clear()

    r = isolated_client.post("/api/slots/utility/unload")
    assert r.status_code == 200, r.text
    assert container_stub["unload_calls"], "unpinned anchor must stop without force"


def test_slot_list_exposes_effective_pinned(
    tmp_hal0_home: str,
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """GET /api/slots lifts the *effective* pin state into each entry.

    - ``utility`` with no ``pinned`` key → pinned via the default anchor set.
    - ``chat`` with no ``pinned`` key → not pinned.
    - explicit config values override both directions (covered at the
      unit level in tests/slots/test_pin_semantics.py; the route test
      pins down the payload key itself).
    """
    _seed_slot_toml(
        tmp_hal0_home,
        "utility",
        [
            'name = "utility"',
            "port = 8090",
            'device = "gpu-vulkan"',
            'provider = "llama-server"',
            'runtime = "container"',
            "[model]",
            'default = "qwen3-4b-q4_k_m"',
        ],
    )
    r = isolated_client.get("/api/slots")
    assert r.status_code == 200, r.text
    by_name = {e["name"]: e for e in r.json()}
    assert by_name["utility"]["pinned"] is True, "default anchor must surface pinned=true"
    assert by_name["chat"]["pinned"] is False, "non-anchor without config pin must be false"


def test_put_config_pinned_round_trips(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """PUT /config {pinned} persists and is echoed by GET /config."""
    r = isolated_client.put("/api/slots/chat/config", json={"pinned": True})
    assert r.status_code == 200, r.text
    cfg = isolated_client.get("/api/slots/chat/config").json()
    assert cfg.get("pinned") is True

    r = isolated_client.put("/api/slots/chat/config", json={"pinned": False})
    assert r.status_code == 200, r.text
    cfg = isolated_client.get("/api/slots/chat/config").json()
    assert cfg.get("pinned") is False


# ── autoload/priority (spec-2026-08-02): unit rerender + value validation ───


def test_put_config_autoload_triggers_unit_rerender(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PUT {autoload: false} rewrites the on-disk Quadlet unit immediately —
    otherwise a reboot before the next load still boot-starts the slot."""
    from hal0.api.routes import slots as slots_routes

    calls: list[dict] = []
    monkeypatch.setattr(
        slots_routes, "_rerender_slot_unit_best_effort", lambda cfg: calls.append(cfg)
    )
    resp = isolated_client.put("/api/slots/chat/config", json={"autoload": False})
    assert resp.status_code == 200, resp.text
    assert len(calls) == 1


def test_put_config_priority_skips_unit_rerender(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hal0.api.routes import slots as slots_routes

    calls: list[dict] = []
    monkeypatch.setattr(
        slots_routes, "_rerender_slot_unit_best_effort", lambda cfg: calls.append(cfg)
    )
    resp = isolated_client.put("/api/slots/chat/config", json={"priority": 10})
    assert resp.status_code == 200, resp.text
    assert calls == []
    cfg = isolated_client.get("/api/slots/chat/config").json()
    assert cfg.get("priority") == 10


@pytest.mark.parametrize("bad", [-1, 101, "high", 3.5, True])
def test_put_config_priority_out_of_range_rejected(
    bad: object,
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    resp = isolated_client.put("/api/slots/chat/config", json={"priority": bad})
    assert resp.status_code == 400, resp.text
    assert resp.json()["error"]["code"] == "validation.invalid_value"


def test_create_slot_priority_out_of_range_rejected(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """POST /api/slots refuses an out-of-range priority the same way PUT
    /config does (test_put_config_priority_out_of_range_rejected above) —
    the create path runs the same `_validate_autoload_priority` guard, so a
    bad value must 400 before the slot TOML is ever written, not persist and
    get silently clamped forever by the eviction helper."""
    body = {
        "name": "badprio",
        "model": "qwen3-4b-q4_k_m",
        "device": "gpu-vulkan",
        "profile": "chat",
        "priority": 101,
    }
    r = isolated_client.post("/api/slots", json=body)
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "validation.invalid_value"
    assert not (slot_root / "badprio.toml").exists()


def test_put_config_autoload_must_be_bool(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    resp = isolated_client.put("/api/slots/chat/config", json={"autoload": "yes"})
    assert resp.status_code == 400, resp.text
    assert resp.json()["error"]["code"] == "validation.invalid_value"


def test_binding_a_second_npu_model_surfaces_conflict(
    tmp_hal0_home: str,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """Binding a model to a 2nd NPU LLM anchor → 409, no write.

    Post-#1369 the model write IS the activation, so it is the write the
    exclusivity guard has to refuse (it used to be the ``enabled`` flip).
    """
    root = Path(tmp_hal0_home) / "etc" / "hal0" / "slots"
    root.mkdir(parents=True, exist_ok=True)
    for nm in ("agent", "agent2"):
        (root / f"{nm}.toml").write_text(
            "\n".join(
                [
                    f'name = "{nm}"',
                    'device = "npu"',
                    'type = "llm"',
                    "[model]",
                    f'default = "{"gemma3-1b" if nm == "agent" else ""}"',
                    "",
                ]
            ),
            encoding="utf-8",
        )
    # agent holds the anchor; giving agent2 a model would land a second one.
    r = isolated_client.put("/api/slots/agent2/config", json={"model": {"default": "qwen3-1b"}})
    assert r.status_code == 409, r.text
    assert r.json()["error"]["code"] == "slot.npu_exclusivity_violation"
    # The rejected write must not have bound a model to agent2.
    cfg = isolated_client.get("/api/slots/agent2/config").json()
    assert cfg["model"]["default"] == ""


# ── state-stream-shape ─────────────────────────────────────────────────────


def test_state_endpoint_returns_lifecycle_snapshot(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """GET /api/slots/chat/state returns the lightweight state shape."""
    isolated_client.post("/api/slots/chat/load")
    r = isolated_client.get("/api/slots/chat/state")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["name"] == "chat"
    assert body["state"] == "ready"
    assert body["port"] == 8081


async def test_state_stream_404_on_unknown_slot(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """The SSE endpoint must 404 on an unknown slot (Team I gap #2).

    Per the gap brief: "404 if slot doesn't exist." The handler calls
    sm.status() before opening the long-lived stream so the failure is
    fast + synchronous and surfaces the typed envelope.
    """
    r = isolated_client.get("/api/slots/nope/state/stream")
    assert r.status_code == 404, r.text
    assert r.json()["error"]["code"] == "slot.not_found"


async def test_state_stream_emits_transition_event(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_app: FastAPI,
) -> None:
    """Driving a state change through the manager pushes a frame to the stream.

    Subscribes to /api/slots/chat/state/stream after the slot is
    READY, then drives an unload transition and asserts the SSE consumer
    sees the OFFLINE frame. Mirrors the wire shape the dashboard's
    useSlotState composable consumes (Team I gap #2).

    Timing note: the SSE generator yields the initial snapshot eagerly,
    then awaits sm.state_stream() — which only registers a subscriber
    queue when it's first iterated. So we have to nudge the async
    scheduler past the `async for` setup before driving the transition,
    otherwise the unload broadcasts to zero subscribers and the test
    hangs on the second __anext__.
    """
    with TestClient(isolated_app):
        sm: SlotManager = isolated_app.state.slot_manager
        # Drive into READY first so we've got a concrete starting state.
        await sm.load("chat")

        from hal0.api.routes.slots import slot_state_stream

        class _ReqShim:
            class _AppShim:
                state = isolated_app.state

            app = _AppShim()

        response = await slot_state_stream("chat", _ReqShim())  # type: ignore[arg-type]
        agen = response.body_iterator
        # Drain the initial snapshot frame.
        first = await asyncio.wait_for(agen.__anext__(), timeout=1.0)
        if isinstance(first, bytes):
            first = first.decode("utf-8")
        assert "data: " in first, f"missing data line in initial frame: {first!r}"

        # Kick off the next __anext__ — this enters the `async for rec in
        # sm.state_stream()` loop, registers the subscriber queue, and
        # parks on queue.get(). We then drive the transition.
        next_frame_task = asyncio.create_task(agen.__anext__())
        # Yield until the subscriber registration has happened. Polling on
        # the subscriber count beats a fixed sleep — robust to slow CI.
        for _ in range(50):
            if len(sm._subscribers) > 0:
                break
            await asyncio.sleep(0.01)
        assert len(sm._subscribers) > 0, "subscriber never registered"

        await sm.unload("chat")

        next_frame = await asyncio.wait_for(next_frame_task, timeout=2.0)
        if isinstance(next_frame, bytes):
            next_frame = next_frame.decode("utf-8")
        await agen.aclose()

        assert next_frame.startswith("event: state\n"), f"bad SSE prefix: {next_frame!r}"
        data_line = next(line for line in next_frame.splitlines() if line.startswith("data: "))
        payload = json.loads(data_line[len("data: ") :])
        assert payload["name"] == "chat"
        # Unload runs READY → UNLOADING → OFFLINE; either intermediate
        # frame is a valid first observation depending on scheduler order.
        # What we're really asserting is "a transition fired and the
        # subscriber saw it" — the SSE wire shape carries the full
        # lifecycle metadata the UI surfaces in the slot card.
        assert payload["state"] in ("unloading", "offline"), payload
        assert "port" in payload
        assert "model_id" in payload
        assert "updated_at" in payload


async def test_state_stream_transition_uses_corrected_model_snapshot(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_app: FastAPI,
) -> None:
    """Transition SSE rows agree with the manager snapshot after binding edits."""
    with TestClient(isolated_app):
        sm: SlotManager = isolated_app.state.slot_manager
        await sm.load("chat")
        from hal0.slot_config import write_slot_toml

        cfg = await sm._load_slot_config("chat")
        cfg.setdefault("model", {})["default"] = ""
        write_slot_toml(sm._config_file("chat"), cfg)
        sm._invalidate_cfg_cache("chat")

        from hal0.api.routes.slots import slot_state_stream

        class _ReqShim:
            class _AppShim:
                state = isolated_app.state

            app = _AppShim()

        response = await slot_state_stream("chat", _ReqShim())  # type: ignore[arg-type]
        agen = response.body_iterator
        first = await asyncio.wait_for(agen.__anext__(), timeout=1.0)
        if isinstance(first, bytes):
            first = first.decode("utf-8")
        initial_payload = json.loads(first.split("data: ", 1)[1])
        assert initial_payload["model_id"] == "qwen3-4b-q4_k_m"

        next_frame_task = asyncio.create_task(agen.__anext__())
        for _ in range(50):
            if sm._subscribers:
                break
            await asyncio.sleep(0.01)
        assert sm._subscribers
        await sm._transition("chat", SlotState.ERROR, model_id="qwen3-4b-q4_k_m", force=True)
        frame = await asyncio.wait_for(next_frame_task, timeout=2.0)
        if isinstance(frame, bytes):
            frame = frame.decode("utf-8")
        await agen.aclose()
        payload = json.loads(
            next(line for line in frame.splitlines() if line.startswith("data: "))[6:]
        )
        assert payload["state"] == "error"
        assert payload["model_id"] is None


async def test_state_stream_preserves_each_queued_transition(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Backlogged frames keep their own state, message, and model binding."""
    with TestClient(isolated_app):
        sm: SlotManager = isolated_app.state.slot_manager
        await sm.load("chat")
        from hal0.slot_config import write_slot_toml

        cfg = await sm._load_slot_config("chat")
        cfg.setdefault("model", {})["default"] = ""
        write_slot_toml(sm._config_file("chat"), cfg)
        sm._invalidate_cfg_cache("chat")

        queue: asyncio.Queue[Any] = asyncio.Queue()

        async def queued_stream() -> Any:
            while True:
                yield await queue.get()

        monkeypatch.setattr(sm, "state_stream", queued_stream)
        from hal0.api.routes.slots import slot_state_stream

        class _ReqShim:
            class _AppShim:
                state = isolated_app.state

            app = _AppShim()

        response = await slot_state_stream("chat", _ReqShim())  # type: ignore[arg-type]
        agen = response.body_iterator
        await asyncio.wait_for(agen.__anext__(), timeout=1.0)  # initial snapshot

        error = await sm._transition("chat", SlotState.ERROR, message="load failed", force=True)
        offline = await sm._transition(
            "chat", SlotState.OFFLINE, message="container stopped", force=True
        )
        queue.put_nowait(error)
        queue.put_nowait(offline)

        payloads = []
        for _ in range(2):
            frame = await asyncio.wait_for(agen.__anext__(), timeout=2.0)
            if isinstance(frame, bytes):
                frame = frame.decode("utf-8")
            payloads.append(
                json.loads(
                    next(line for line in frame.splitlines() if line.startswith("data: "))[6:]
                )
            )
        await agen.aclose()

        assert [(row["state"], row["message"]) for row in payloads] == [
            ("error", "load failed"),
            ("offline", "container stopped"),
        ]
        assert [row["model_id"] for row in payloads] == [None, None]


async def test_error_snapshot_clears_model_id_when_binding_empty(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_app: FastAPI,
) -> None:
    with TestClient(isolated_app):
        sm: SlotManager = isolated_app.state.slot_manager
        await sm.load("chat")
        from hal0.slot_config import write_slot_toml

        cfg = await sm._load_slot_config("chat")
        cfg.setdefault("model", {})["default"] = ""
        write_slot_toml(sm._config_file("chat"), cfg)
        sm._invalidate_cfg_cache("chat")
        await sm._transition("chat", SlotState.ERROR, model_id="qwen3-4b-q4_k_m", force=True)

        snap = await sm.status("chat")
        assert snap.state == SlotState.ERROR
        assert snap.model_id is None
        assert "has no model assigned" in snap.metadata["message"]


async def test_state_stream_subscriber_cleaned_up_on_close(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_app: FastAPI,
) -> None:
    """Closing the SSE generator deregisters the SlotManager subscriber.

    The state machine fans transitions out to a list of asyncio.Queues —
    if an aborted SSE consumer doesn't clean up, the queue leaks and a
    QueueFull eventually starves transitions for everyone (Tier-3 risk).
    """
    with TestClient(isolated_app):
        sm: SlotManager = isolated_app.state.slot_manager
        await sm.load("chat")
        from hal0.api.routes.slots import slot_state_stream

        class _ReqShim:
            class _AppShim:
                state = isolated_app.state

            app = _AppShim()

        before = len(sm._subscribers)
        response = await slot_state_stream("chat", _ReqShim())  # type: ignore[arg-type]
        agen = response.body_iterator
        # The generator yields the initial snapshot eagerly; the subscriber
        # only registers on the next __anext__ when the inner `async for`
        # runs. Schedule that, wait until the queue appears in the list,
        # then close cleanly.
        await asyncio.wait_for(agen.__anext__(), timeout=1.0)  # initial snapshot
        next_task = asyncio.create_task(agen.__anext__())
        for _ in range(50):
            if len(sm._subscribers) == before + 1:
                break
            await asyncio.sleep(0.01)
        assert len(sm._subscribers) == before + 1, (
            f"subscriber not registered: {len(sm._subscribers)} (was {before})"
        )
        # Cancel the pending __anext__ so closing the generator doesn't
        # raise from a still-awaiting queue.get().
        next_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, StopAsyncIteration):
            await next_task
        await agen.aclose()
        assert len(sm._subscribers) == before, (
            f"subscriber leaked: {len(sm._subscribers)} (was {before})"
        )


async def test_state_stream_emits_sse_event_shape(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_app: FastAPI,
) -> None:
    """The SSE stream's first frame is the current snapshot in the expected shape.

    Uses the SlotManager + the route handler directly rather than the
    TestClient, because TestClient blocks on a non-terminating SSE stream
    and there's no clean way to read N events from it without spawning a
    thread per frame. Driving the handler in-process keeps the test
    deterministic.
    """
    # Lifespan-driven init wires app.state.slot_manager.
    with TestClient(isolated_app):
        sm: SlotManager = isolated_app.state.slot_manager

        # Pre-load so the snapshot reflects READY.
        await sm.load("chat")

        from hal0.api.routes.slots import slot_state_stream

        # Build a Request-like shim with the only attribute the handler uses.
        class _ReqShim:
            class _AppShim:
                state = isolated_app.state

            app = _AppShim()

        response = await slot_state_stream("chat", _ReqShim())  # type: ignore[arg-type]
        # Pull the first event off the async generator.
        agen = response.body_iterator
        first = await asyncio.wait_for(agen.__anext__(), timeout=1.0)
        # Some StreamingResponse generators yield bytes; some yield str.
        if isinstance(first, bytes):
            first = first.decode("utf-8")
        assert first.startswith("event: state\n"), f"unexpected SSE prefix: {first!r}"
        # Extract the data: line and JSON-parse it.
        data_line = next(line for line in first.splitlines() if line.startswith("data: "))
        payload = json.loads(data_line[len("data: ") :])
        assert payload["name"] == "chat"
        assert payload["state"] == "ready"
        assert payload["port"] == 8081
        # Close the generator so the SlotManager removes its subscriber.
        await agen.aclose()


# ── _scrape_llama_metrics — Prometheus + /slots synthesis ────────────────────


class _StubResponse:
    """Minimal httpx.Response stand-in for the scrape tests.

    Implements just the surface ``_scrape_llama_metrics`` reaches into:
    ``status_code``, ``text``, ``json()``. Using a hand-rolled stub keeps
    these tests free of network shims and lets us swap the httpx client
    out with a one-line monkeypatch.
    """

    def __init__(
        self,
        *,
        status_code: int = 200,
        text: str = "",
        json_data: Any = None,
    ) -> None:
        self.status_code = status_code
        self.text = text
        self._json = json_data

    def json(self) -> Any:
        if isinstance(self._json, Exception):
            raise self._json
        return self._json


def _patch_httpx(monkeypatch: pytest.MonkeyPatch, metrics: _StubResponse, slots: _StubResponse):
    """Patch httpx.AsyncClient used inside slots._scrape_llama_metrics.

    Routes the two URLs the scrape hits to the supplied stubs and leaves
    every other call short-circuited so an accidentally widened scrape
    fails loudly in the test.
    """

    class _Client:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        async def __aenter__(self) -> _Client:
            return self

        async def __aexit__(self, *_exc: Any) -> None:
            return None

        async def get(self, url: str) -> _StubResponse:
            if url.endswith("/metrics"):
                return metrics
            if url.endswith("/slots"):
                return slots
            raise AssertionError(f"unexpected scrape URL: {url}")

    import httpx

    monkeypatch.setattr(httpx, "AsyncClient", _Client)


@pytest.mark.asyncio
async def test_scrape_llama_metrics_synthesises_kv_from_slots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Newer llama-server (b9279+) drops kv_cache_usage_ratio from
    /metrics but still exposes per-slot n_prompt_tokens + n_ctx in
    /slots; the scrape should synthesise ``kv_cache_usage`` as
    max(n_prompt_tokens) / n_ctx."""
    from hal0.api.routes.slots import _scrape_llama_metrics

    metrics_text = (
        "# HELP llamacpp:requests_processing gauge\n"
        "# TYPE llamacpp:requests_processing gauge\n"
        "llamacpp:requests_processing 1\n"
        "llamacpp:requests_deferred 0\n"
    )
    slots_json = [
        {"id": 0, "n_ctx": 4096, "is_processing": False},
        {"id": 1, "n_ctx": 4096, "is_processing": True, "n_prompt_tokens": 2048},
    ]
    _patch_httpx(
        monkeypatch,
        _StubResponse(text=metrics_text),
        _StubResponse(json_data=slots_json),
    )

    out = await _scrape_llama_metrics(8081)
    assert out["requests_processing"] == 1
    assert out["requests_deferred"] == 0
    # 2048 / 4096 = 0.5
    assert out["kv_cache_usage"] == pytest.approx(0.5)


@pytest.mark.asyncio
async def test_scrape_llama_metrics_prefers_native_ratio_when_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If a future llama.cpp reintroduces ``llamacpp:kv_cache_usage_ratio``
    we use the native gauge as-is and skip the /slots synthesis."""
    from hal0.api.routes.slots import _scrape_llama_metrics

    metrics_text = (
        "llamacpp:requests_processing 0\n"
        "llamacpp:requests_deferred 0\n"
        "llamacpp:kv_cache_usage_ratio 0.73\n"
    )
    # /slots would otherwise synthesise 0.25; the native gauge should win.
    slots_json = [{"id": 0, "n_ctx": 4096, "n_prompt_tokens": 1024}]
    _patch_httpx(
        monkeypatch,
        _StubResponse(text=metrics_text),
        _StubResponse(json_data=slots_json),
    )

    out = await _scrape_llama_metrics(8081)
    assert out["kv_cache_usage"] == pytest.approx(0.73)


@pytest.mark.asyncio
async def test_scrape_llama_metrics_omits_kv_when_slots_idle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Idle /slots payload (no n_prompt_tokens on any sub-slot) leaves
    ``kv_cache_usage`` absent so the UI renders '—' rather than 0%."""
    from hal0.api.routes.slots import _scrape_llama_metrics

    metrics_text = "llamacpp:requests_processing 0\nllamacpp:requests_deferred 0\n"
    slots_json = [
        {"id": 0, "n_ctx": 4096, "is_processing": False},
        {"id": 1, "n_ctx": 4096, "is_processing": False},
    ]
    _patch_httpx(
        monkeypatch,
        _StubResponse(text=metrics_text),
        _StubResponse(json_data=slots_json),
    )

    out = await _scrape_llama_metrics(8081)
    assert out.get("requests_processing") == 0
    assert "kv_cache_usage" not in out


@pytest.mark.asyncio
async def test_scrape_llama_metrics_clamps_overrun(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """n_prompt_tokens can briefly exceed n_ctx during shift; clamp the
    synthesised ratio at 1.0 instead of surfacing >100%."""
    from hal0.api.routes.slots import _scrape_llama_metrics

    metrics_text = "llamacpp:requests_processing 1\n"
    slots_json = [{"id": 0, "n_ctx": 4096, "n_prompt_tokens": 5000}]
    _patch_httpx(
        monkeypatch,
        _StubResponse(text=metrics_text),
        _StubResponse(json_data=slots_json),
    )

    out = await _scrape_llama_metrics(8081)
    assert out["kv_cache_usage"] == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_scrape_llama_metrics_surfaces_ctx_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fullest sub-slot's used tokens surface as ``ctx`` so the card's
    "used / max" context readout gets a live numerator (it read '—'
    forever because nothing produced the key)."""
    from hal0.api.routes.slots import _scrape_llama_metrics

    metrics_text = "llamacpp:requests_processing 1\n"
    slots_json = [
        {"id": 0, "n_ctx": 4096, "n_prompt_tokens": 512},
        {"id": 1, "n_ctx": 4096, "n_prompt_tokens": 2048},
    ]
    _patch_httpx(
        monkeypatch,
        _StubResponse(text=metrics_text),
        _StubResponse(json_data=slots_json),
    )

    out = await _scrape_llama_metrics(8081)
    assert out["ctx"] == 2048


@pytest.mark.asyncio
async def test_scrape_llama_metrics_omits_ctx_when_idle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Idle /slots payload leaves ``ctx`` absent — the UI renders '—',
    not a fabricated 0."""
    from hal0.api.routes.slots import _scrape_llama_metrics

    metrics_text = "llamacpp:requests_processing 0\n"
    slots_json = [{"id": 0, "n_ctx": 4096, "is_processing": False}]
    _patch_httpx(
        monkeypatch,
        _StubResponse(text=metrics_text),
        _StubResponse(json_data=slots_json),
    )

    out = await _scrape_llama_metrics(8081)
    assert "ctx" not in out


def test_tps_from_events_single_event_smears_over_window() -> None:
    """One in-window event (a non-streaming completion's whole token count)
    yields tokens/window_s instead of 0 — steady non-streaming traffic
    used to read 0 tok/s forever while the history endpoint showed real
    throughput from the same store."""
    import time

    from hal0.slots.metrics_collect import tps_from_events

    now = time.monotonic()
    assert tps_from_events([(now - 1.0, 600)], window_s=30.0) == pytest.approx(20.0)


def test_tps_from_events_all_aged_out_decays_to_zero() -> None:
    import time

    from hal0.slots.metrics_collect import tps_from_events

    now = time.monotonic()
    assert tps_from_events([(now - 120.0, 600)], window_s=30.0) == 0.0


@pytest.mark.asyncio
async def test_scrape_llama_metrics_501_returns_empty_and_warns_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1810: a slot launched without ``--metrics`` gets llama-server's canned
    501. The scrape still degrades to {} (callers merge unconditionally), but
    logs a one-shot debug notice per port instead of staying fully silent —
    a second scrape on the same port must NOT log again."""
    from hal0.slots import metrics_collect
    from hal0.slots.metrics_collect import llama_metrics

    metrics_collect._metrics_501_warned.clear()
    resp_501 = _StubResponse(
        status_code=501,
        text='{"error":{"code":501,"message":"This server does not support metrics '
        'endpoint. Start it with `--metrics`"}}',
    )
    slots_json = [{"id": 0, "n_ctx": 4096, "is_processing": False}]
    _patch_httpx(monkeypatch, resp_501, _StubResponse(json_data=slots_json))

    caplog_records: list[str] = []

    class _Recorder:
        def debug(self, msg: str, *_a: Any, **_kw: Any) -> None:
            caplog_records.append(msg)

    monkeypatch.setattr(metrics_collect, "log", _Recorder())

    out1 = await llama_metrics(8087)
    out2 = await llama_metrics(8087)

    assert out1 == {}
    assert out2 == {}
    assert caplog_records.count("slot.metrics_endpoint_disabled") == 1


@pytest.mark.asyncio
async def test_scrape_llama_metrics_200_resets_501_warned_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slot that later reloads WITH ``--metrics`` clears the warned-port
    memo, so a future regression on the same port logs again instead of
    staying muted forever."""
    from hal0.slots import metrics_collect

    metrics_collect._metrics_501_warned.clear()
    metrics_collect._metrics_501_warned.add(8087)

    metrics_text = "llamacpp:requests_processing 0\nllamacpp:requests_deferred 0\n"
    _patch_httpx(monkeypatch, _StubResponse(text=metrics_text), _StubResponse(json_data=[]))

    await metrics_collect.llama_metrics(8087)

    assert 8087 not in metrics_collect._metrics_501_warned


# ── synthetic composite slot: truthful "serving" status ─────────────────────


def test_synthetic_composite_slot_offline_when_nothing_loaded(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
    isolated_app: FastAPI,
) -> None:
    """The synthetic composite ``hal0`` slot must derive ``status`` from
    the live loaded set (dispatchable slots' model ids), NOT from
    catalogue-cache cardinality.

    Regression: the catalogue cache lists every configured chat model, so
    the old ``"serving" if models else "offline"`` rule reported the
    composite as serving forever — even when every slot was stopped.
    The dashboard then showed models "loaded" that were not resident.
    With nothing loaded, the slot must read ``offline``.
    """
    # Catalogue still advertises a chat model ...
    isolated_app.state.model_cache["hal0"] = ["qwen3-4b-q4_k_m"]
    # ... but no slot is running (container stub reports everything inactive).

    r = isolated_client.get("/api/slots")
    assert r.status_code == 200, r.text
    by_name = {e["name"]: e for e in r.json()}
    assert "hal0" in by_name, f"composite hal0 slot missing: {sorted(by_name)}"
    hal0 = by_name["hal0"]
    assert hal0.get("_synthetic") is True
    assert hal0["advertised_models"] >= 1, "catalogue should still advertise the model"
    assert hal0["status"] == "offline"


def test_synthetic_composite_slot_serving_when_model_loaded(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
    isolated_app: FastAPI,
) -> None:
    """Counterpart to the offline case: when a dispatchable slot holds the
    catalogued model, the composite slot reads ``serving``."""
    isolated_app.state.model_cache["hal0"] = ["qwen3-4b-q4_k_m"]
    # Drive the chat slot READY so its model joins the live loaded set.
    r0 = isolated_client.post("/api/slots/chat/load")
    assert r0.status_code == 200, r0.text

    r = isolated_client.get("/api/slots")
    assert r.status_code == 200, r.text
    by_name = {e["name"]: e for e in r.json()}
    assert "hal0" in by_name, f"composite hal0 slot missing: {sorted(by_name)}"
    assert by_name["hal0"]["status"] == "serving"


def test_put_config_model_rebind_preserves_slot_fields(
    slot_root: Path,
    isolated_client: TestClient,
    tmp_hal0_home: str,
) -> None:
    """Regression: a ``PUT /config`` model rebind must not wipe the rest of
    the slot.

    A shallow merge once replaced the whole ``[model]`` table, silently
    dropping ``[model].default``. The partial update touches only the keys it
    carries: the model swap lands and every other slot field survives.
    """
    before = isolated_client.get("/api/slots/chat/config")
    assert before.status_code == 200, before.text
    assert before.json()["model"]["default"] == "qwen3-4b-q4_k_m"

    register_model_file(isolated_client, tmp_hal0_home, "qwen3-8b")
    r = isolated_client.put("/api/slots/chat/config", json={"model": {"default": "qwen3-8b"}})
    assert r.status_code == 200, r.text

    after = isolated_client.get("/api/slots/chat/config").json()
    assert after["model"]["default"] == "qwen3-8b"
    for key in ("name", "port", "device", "provider", "profile"):
        assert after[key] == before.json()[key], key


# ── config-field enrichment (ported from the retired enrichment suite) ──────
#
# /api/slots enriches every entry with TOML-derived fields via
# ``hal0.slot_view.config_enrichment``: drawer seeds (n_gpu_layers,
# rope_freq_base, idle_timeout_s, workers, llamacpp_args), persona-surface
# fields (type, model_default, labels), the normalized ``declared_backend``
# token, and ``coresident_group`` for the NPU FLM trio. ``model_default``
# doubles as the activation signal (#1369) — there is no ``enabled`` key.


# ── coresident_group field ──────────────────────────────────────────────────


def test_list_slots_emits_coresident_group_for_npu_trio(
    npu_trio_slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """When the NPU LLM anchor has a model bound, every trio slot gets coresident_group."""
    r = isolated_client.get("/api/slots")
    assert r.status_code == 200, r.text
    by_name = {e["name"]: e for e in r.json()}
    for slot_name in ("agent", "stt-npu", "embed-npu"):
        assert by_name[slot_name].get("coresident_group") == "npu-flm-trio", (
            f"slot {slot_name} missing coresident_group: {by_name[slot_name]}"
        )


def test_list_slots_coresident_group_uses_device_not_legacy_names(
    tmp_hal0_home: str,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """coresident_group must key off device==npu, not the legacy slot names.

    Deployment uses the real names ``npu``/``stt``/``embed`` (not the seed
    names ``agent``/``stt-npu``/``embed-npu``). The dead ``_FLM_TRIO_SLOTS``
    frozenset only matched the seed names, so the trio badge never rendered
    in production. Device-based detection fixes that.
    """
    _seed_slot_toml(
        tmp_hal0_home,
        "npu",
        [
            'name = "npu"',
            "port = 8082",
            'device = "npu"',
            'type = "llm"',
            "[model]",
            'default = "gemma3-4b-FLM"',
        ],
    )
    _seed_slot_toml(
        tmp_hal0_home,
        "stt",
        [
            'name = "stt"',
            "port = 8084",
            'device = "npu"',
            'type = "transcription"',
            "[model]",
            'default = "whisper-v3"',
        ],
    )
    _seed_slot_toml(
        tmp_hal0_home,
        "embed",
        [
            'name = "embed"',
            "port = 8085",
            'device = "npu"',
            'type = "embedding"',
            "[model]",
            'default = "embed-gemma"',
        ],
    )
    r = isolated_client.get("/api/slots")
    by_name = {e["name"]: e for e in r.json()}
    for slot_name in ("npu", "stt", "embed"):
        assert by_name[slot_name].get("coresident_group") == "npu-flm-trio", (
            f"slot {slot_name} missing coresident_group: {by_name[slot_name]}"
        )


def test_list_slots_no_coresident_group_when_npu_anchor_has_no_model(
    tmp_hal0_home: str,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """A model-less NPU LLM anchor → no trio markers on the siblings (#1369).

    This is the shipped ``flm`` seed's shape: the trio isn't real until the
    operator binds an FLM model to the anchor.
    """
    _seed_slot_toml(
        tmp_hal0_home,
        "agent",
        [
            'name = "agent"',
            "port = 8082",
            'device = "npu"',
            'type = "llm"',
            "[model]",
            'default = ""',
        ],
    )
    _seed_slot_toml(
        tmp_hal0_home,
        "stt-npu",
        [
            'name = "stt-npu"',
            "port = 8084",
            'device = "npu"',
            'type = "transcription"',
            "[model]",
            'default = "whisper-v3"',
        ],
    )
    r = isolated_client.get("/api/slots")
    by_name = {e["name"]: e for e in r.json()}
    assert by_name["stt-npu"].get("coresident_group") is None


def test_list_slots_marks_every_sibling_of_a_live_anchor(
    tmp_hal0_home: str,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """#1369: membership follows the anchor, with no per-sibling opt-out.

    The shadows are records for the anchor's single FLM process and always
    carry a placeholder model, so a "disabled sibling" (the case this test
    used to pin) is no longer representable — the anchor's ``[npu]`` table is
    where a modality is turned off.
    """
    _seed_slot_toml(
        tmp_hal0_home,
        "agent",
        [
            'name = "agent"',
            "port = 8082",
            'device = "npu"',
            'type = "llm"',
            "[model]",
            'default = "gemma3-1b"',
        ],
    )
    _seed_slot_toml(
        tmp_hal0_home,
        "stt-npu",
        [
            'name = "stt-npu"',
            "port = 8084",
            'device = "npu"',
            'type = "transcription"',
            "[model]",
            'default = "whisper-v3"',
        ],
    )
    r = isolated_client.get("/api/slots")
    by_name = {e["name"]: e for e in r.json()}
    assert by_name["agent"].get("coresident_group") == "npu-flm-trio"
    assert by_name["stt-npu"].get("coresident_group") == "npu-flm-trio"


# ── config-field exposure (Spec 1 / Component 1) ───────────────────────────
#
# The slot-edit panel seeds its card + drawer controls from the slot list
# payload, so the UI doesn't have to fetch /config per slot: ``n_gpu_layers``
# (from [model]) and ``model_default`` (which is also the activation signal
# since #1369 — there is no ``enabled`` key to lift). ``enable_thinking`` moved off the slot (spec-hw-slot-ownership
# §1 — it is the profile's ``enable_thinking`` now) and is deliberately no
# longer lifted here, even when a pre-migration TOML still carries the key.


def test_list_slots_exposes_n_gpu_layers(
    tmp_hal0_home: str,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """A slot's top-level ``n_gpu_layers`` (placement, ADR-0029) rides along
    in the payload."""
    _seed_slot_toml(
        tmp_hal0_home,
        "chat",
        [
            'name = "chat"',
            "port = 8081",
            'device = "gpu-rocm"',
            'type = "llm"',
            "n_gpu_layers = 99",
            "[model]",
            'default = "qwen3"',
        ],
    )
    r = isolated_client.get("/api/slots")
    assert r.status_code == 200, r.text
    by_name = {e["name"]: e for e in r.json()}
    primary = by_name["chat"]
    assert primary["n_gpu_layers"] == 99
    assert "enabled" not in primary


def test_list_slots_omits_enable_thinking_even_when_pre_migration_debris_present(
    tmp_hal0_home: str,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """spec-hw-slot-ownership §1: a stray slot-level ``enable_thinking`` (pre-
    migration debris: the raw listing path ignores a key it does not read)
    must NOT be lifted onto the /api/slots payload — reasoning is model-owned
    now, read from /api/models instead."""
    _seed_slot_toml(
        tmp_hal0_home,
        "chat",
        [
            'name = "chat"',
            "port = 8081",
            'device = "gpu-rocm"',
            'type = "llm"',
            "enable_thinking = true",
            "[model]",
            'default = "qwen3"',
        ],
    )
    r = isolated_client.get("/api/slots")
    by_name = {e["name"]: e for e in r.json()}
    primary = by_name["chat"]
    assert "enable_thinking" not in primary
    # n_gpu_layers absent from [model] → field still present, default sentinel
    assert "n_gpu_layers" in primary


# ── Spec 1 / Component 2 (issue #587) ──────────────────────────────────────
#
# The slot-edit drawer seeds idle_timeout_s / workers / llamacpp_args from
# the list payload. Before #587 the list omitted all three so the drawer
# used hardcoded constants (900 / 1 / "--flash-attn on --no-mmap") and
# clobbered the on-disk values on every Save. After the fix the payload
# carries the slot's real on-disk values so the drawer (and its dirty-
# tracking) can leave untouched fields alone.


def test_list_slots_exposes_idle_timeout_and_no_removed_tuning_fields(
    tmp_hal0_home: str,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """``idle_timeout_s`` rides along on /api/slots; the removed slot tuning
    fields (ADR-0029 §6: ``workers``, ``llamacpp_args``, ``rope_freq_base``,
    ``ctx_max``, ``chat_template``, ``parallel``) are gone from the payload —
    the profile owns the tune."""
    _seed_slot_toml(
        tmp_hal0_home,
        "chat",
        [
            'name = "chat"',
            "port = 8081",
            'device = "gpu-rocm"',
            'type = "llm"',
            'profile = "chat"',
            "idle_timeout_s = 1200",
            "[model]",
            'default = "qwen3"',
        ],
    )
    r = isolated_client.get("/api/slots")
    assert r.status_code == 200, r.text
    primary = {e["name"]: e for e in r.json()}["chat"]
    assert primary["idle_timeout_s"] == 1200
    for removed in (
        "workers",
        "llamacpp_args",
        "rope_freq_base",
        "ctx_max",
        "chat_template",
        "parallel",
    ):
        assert removed not in primary, removed


# ── Per-slot endpoint enrichment ───────────────────────────────────────────


def test_get_slot_includes_config_enrichment(
    npu_trio_slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """GET /api/slots/{name} is enriched same shape as the list endpoint."""
    r = isolated_client.get("/api/slots/agent")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["coresident_group"] == "npu-flm-trio"
    assert body["type"] == "llm"
    assert body["model_default"] == "gemma3-1b"


def test_get_slot_by_name_matches_get_slot(
    npu_trio_slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """GET /api/slots/by-name/{name} serves the same payload as GET /api/slots/{name}."""
    plain = isolated_client.get("/api/slots/agent")
    by_name = isolated_client.get("/api/slots/by-name/agent")
    assert by_name.status_code == 200, by_name.text
    assert by_name.json() == plain.json()
    assert by_name.json()["coresident_group"] == "npu-flm-trio"


@pytest.mark.parametrize("name", ["agent", "stt-npu", "embed-npu"])
def test_get_slot_by_id_matches_name_lookups(
    name: str,
    npu_trio_slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """Stable-id reads include the same enrichment as both name-keyed routes."""
    plain = isolated_client.get(f"/api/slots/{name}")
    assert plain.status_code == 200, plain.text
    body = plain.json()
    by_name = isolated_client.get(f"/api/slots/by-name/{name}")
    by_id = isolated_client.get(f"/api/slots/by-id/{body['id']}")
    assert by_name.status_code == 200, by_name.text
    assert by_id.status_code == 200, by_id.text
    assert by_id.json() == by_name.json() == body
    assert body["coresident_group"] == "npu-flm-trio"
    assert body["runtime"] == "container"
    assert "tune_effective" in body
    if name != "stt-npu":
        assert "ctx_effective" in body
        assert "ctx_source" in body


def test_get_slot_by_id_unknown_id(
    npu_trio_slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """An unresolvable id keeps the SlotManager's typed not-found error."""
    response = isolated_client.get("/api/slots/by-id/999999")
    assert response.status_code == 404, response.text
    error = response.json()["error"]
    assert error["code"] == "slot.not_found"
    assert error["message"] == "no slot with id=999999"
    assert error["details"] == {"id": 999999}


class _FakeCtxModel:
    """A registry row whose file declares ``native`` tokens of context."""

    def __init__(self, native: int | None) -> None:
        self._native = native

    def model_dump(self) -> dict[str, Any]:
        md = {"context_length": self._native} if self._native else {}
        return {"metadata": md}


class _FakeCtxRegistry:
    def __init__(self, models: dict[str, Any]) -> None:
        self._models = models

    def get(self, model_id: str) -> Any:
        if model_id not in self._models:
            raise KeyError(model_id)
        return self._models[model_id]


#: Not in the curated catalogue, so an unknown native window really is unknown
#: (the resolver backfills a registry row without metadata from the catalogue).
_CTX_MODEL = "uncatalogued-ctx-test-model"


def _seed_ctx_slot(home: str, *, profile: str, slot_type: str = "llm") -> None:
    _seed_slot_toml(
        home,
        "chat",
        [
            'name = "chat"',
            "port = 8081",
            'device = "gpu-vulkan"',
            'provider = "llama-server"',
            'runtime = "container"',
            f'type = "{slot_type}"',
            f'profile = "{profile}"',
            "[model]",
            f'default = "{_CTX_MODEL}"',
        ],
    )


@pytest.mark.parametrize(
    ("profile", "native", "expected"),
    [
        # The profile sets ctx_size: it wins outright.
        ("agent", 8000, (65536, "profile")),
        # No profile window: the model's native window...
        ("chat", 8000, (8000, "native")),
        # ...dense-capped at 32768...
        ("chat", 262144, (32768, "native")),
        # ...else the 8192 fallback when the file declares none.
        ("chat", None, (8192, "fallback")),
    ],
)
def test_slot_detail_and_list_carry_ctx_effective_and_source(
    profile: str,
    native: int | None,
    expected: tuple[int, str],
    tmp_hal0_home: str,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
    isolated_app: FastAPI,
) -> None:
    """ADR-0029 §6: slot responses carry ``ctx_effective`` and ``ctx_source``
    from the one resolver the launch path uses — on the detail route and the
    list route alike."""
    _seed_ctx_slot(tmp_hal0_home, profile=profile)
    isolated_app.state.model_registry = _FakeCtxRegistry({_CTX_MODEL: _FakeCtxModel(native)})

    detail = isolated_client.get("/api/slots/chat")
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert (body["ctx_effective"], body["ctx_source"]) == expected
    assert "ctx_max" not in body

    listed = {e["name"]: e for e in isolated_client.get("/api/slots").json()}["chat"]
    assert (listed["ctx_effective"], listed["ctx_source"]) == expected


def test_slot_detail_carries_tune_and_tune_effective(
    tmp_hal0_home: str,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
    isolated_app: FastAPI,
) -> None:
    """ADR-0045: the detail routes (`/{name}`, `/by-name/{name}`) carry the raw
    ``tune`` and the merged ``tune_effective``, same as the list snapshot."""
    _seed_slot_toml(
        tmp_hal0_home,
        "chat",
        [
            'name = "chat"',
            "port = 8081",
            'device = "gpu-vulkan"',
            'provider = "llama-server"',
            'runtime = "container"',
            'type = "llm"',
            'profile = "chat"',
            "[model]",
            f'default = "{_CTX_MODEL}"',
            "[tune]",
            "ctx_size = 4096",
            'vision = "off"',
        ],
    )
    isolated_app.state.model_registry = _FakeCtxRegistry({_CTX_MODEL: _FakeCtxModel(8000)})
    listed = {e["name"]: e for e in isolated_client.get("/api/slots").json()}["chat"]
    for url in ("/api/slots/chat", "/api/slots/by-name/chat"):
        body = isolated_client.get(url).json()
        assert body["tune"] == {"ctx_size": 4096, "vision": "off"}, url
        assert body["tune_effective"]["ctx_size"] == 4096, url
        assert body["tune_effective"]["vision"] == "off", url
        assert body["tune_effective"]["sources"]["vision"] == "slot", url
        assert (body["ctx_effective"], body["ctx_source"]) == (4096, "slot"), url
        assert body["tune_effective"] == listed["tune_effective"], url


def test_non_llm_slot_detail_has_no_tune_effective(
    tmp_hal0_home: str,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    _seed_slot_toml(
        tmp_hal0_home,
        "voice",
        [
            'name = "voice"',
            "port = 8083",
            'device = "cpu"',
            'provider = "kokoro"',
            'runtime = "container"',
            'type = "tts"',
            'profile = "kokoro"',
            "[model]",
            'default = "kokoro-v1"',
        ],
    )
    body = isolated_client.get("/api/slots/voice").json()
    assert body["tune_effective"] is None


def test_slot_naming_a_missing_profile_has_no_effective_window(
    tmp_hal0_home: str,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
    isolated_app: FastAPI,
) -> None:
    """A missing profile refuses to launch, so there is no window to report."""
    _seed_ctx_slot(tmp_hal0_home, profile="no-such-profile")
    isolated_app.state.model_registry = _FakeCtxRegistry({_CTX_MODEL: _FakeCtxModel(8000)})
    body = isolated_client.get("/api/slots/chat").json()
    assert body["ctx_effective"] is None
    assert body["ctx_source"] is None


def test_non_llm_slot_carries_no_context_window(
    tmp_hal0_home: str,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
    isolated_app: FastAPI,
) -> None:
    """#1859: a TTS slot has no context-window concept — no ctx fields."""
    _seed_slot_toml(
        tmp_hal0_home,
        "voice",
        [
            'name = "voice"',
            "port = 8083",
            'device = "cpu"',
            'provider = "kokoro"',
            'runtime = "container"',
            'type = "tts"',
            'profile = "kokoro"',
            "[model]",
            'default = "kokoro-v1"',
        ],
    )
    isolated_app.state.model_registry = _FakeCtxRegistry({"kokoro-v1": _FakeCtxModel(8000)})
    body = isolated_client.get("/api/slots/voice").json()
    assert "ctx_effective" not in body
    assert "ctx_source" not in body


def test_get_slot_includes_config_drift_when_requested(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """#863: single-slot status includes argv drift without burdening list()."""
    isolated_client.post("/api/slots/chat/load")
    container_stub["running_argv"] = ["--ctx-size", "4096", "-b", "512"]
    container_stub["expected_argv"] = ["--ctx-size", "131072", "-b", "2048"]

    r = isolated_client.get("/api/slots/chat")

    assert r.status_code == 200, r.text
    drift = r.json()["config_drift"]
    assert drift["drifted"] is True
    assert drift["diffs"] == [
        {"key": "--ctx-size", "running": "4096", "rendered": "131072"},
        {"key": "-b", "running": "512", "rendered": "2048"},
    ]


# ── Backwards compatibility ────────────────────────────────────────────────


def test_legacy_fields_still_present(
    npu_trio_slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """v0.1.x clients consuming /api/slots see every legacy key unchanged."""
    r = isolated_client.get("/api/slots")
    by_name = {e["name"]: e for e in r.json()}
    legacy_keys = {"name", "status", "port", "model_id", "backend", "kind"}
    for slot in ("agent", "stt-npu", "embed-npu"):
        present = set(by_name[slot].keys())
        missing = legacy_keys - present
        assert not missing, f"slot {slot} missing legacy keys: {missing}"


# ── PR-18 persona-surface fields ───────────────────────────────────────────


def test_list_slots_emits_type_and_model_default_for_persona_dropdown(
    npu_trio_slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """PR-18: each entry carries ``type`` + ``model_default``.

    The dashboard's persona dropdown filters /api/slots to ``type=llm``
    rows and uses ``model_default`` as the value posted in
    ``body.model``. Without these fields the dropdown would need a
    second per-slot config fetch — adding them at the list level keeps
    page-load to a single round trip.
    """
    r = isolated_client.get("/api/slots")
    assert r.status_code == 200
    by_name = {e["name"]: e for e in r.json()}

    # The chat anchor is type=llm with a default model.
    agent = by_name["agent"]
    assert agent["type"] == "llm"
    assert agent["model_default"] == "gemma3-1b"
    assert "enabled" not in agent

    # The transcription sibling is type=transcription — the dashboard's
    # persona dropdown filters this row OUT.
    stt = by_name["stt-npu"]
    assert stt["type"] == "transcription"
    assert stt["model_default"] == "whisper-v3"


def test_list_slots_emits_labels_for_tool_calling_gate(
    tmp_hal0_home: str,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """PR-18: ``labels`` is lifted from ``[model] labels = [...]``.

    The dashboard's OmniRouter toggle is auto-enabled when the active
    persona's model advertises ``tool-calling``. The label list arrives
    on the list endpoint so the UI doesn't need a per-slot /config
    fetch to decide whether to show the toggle.
    """
    _seed_slot_toml(
        tmp_hal0_home,
        "chat",
        [
            'name = "chat"',
            "port = 8081",
            'type = "llm"',
            "[model]",
            'default = "qwen3-4b"',
            'labels = ["tool-calling", "vision"]',
        ],
    )
    r = isolated_client.get("/api/slots")
    by_name = {e["name"]: e for e in r.json()}
    assert by_name["chat"]["labels"] == ["tool-calling", "vision"]
    assert by_name["chat"]["type"] == "llm"
    assert by_name["chat"]["model_default"] == "qwen3-4b"


def test_list_slots_omits_labels_when_none_declared(
    npu_trio_slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """Labels list is omitted (not empty) when the slot config has no
    ``model.labels`` entry. Keeps the wire payload tight and matches
    the existing pattern of only emitting fields with content.
    """
    r = isolated_client.get("/api/slots")
    by_name = {e["name"]: e for e in r.json()}
    # The NPU trio TOMLs in the fixture don't carry a labels field.
    assert "labels" not in by_name["agent"]


def test_list_degrades_when_container_probe_fails(
    npu_trio_slot_root: Path,
    isolated_client: TestClient,
) -> None:
    """A failing container health probe doesn't break /api/slots.

    The enrichment swallows provider errors and degrades the entry to
    ``container_status="stopped"`` / ``container_health=False`` rather
    than surfacing a 500.
    """
    with (
        patch(
            "hal0.providers.container.ContainerProvider.is_active",
            return_value=True,
        ),
        patch(
            "hal0.providers.container.ContainerProvider.health",
            new_callable=AsyncMock,
            side_effect=OSError("podman exploded"),
        ),
    ):
        r = isolated_client.get("/api/slots")
    assert r.status_code == 200
    body = r.json()
    assert isinstance(body, list)
    by_name = {e["name"]: e for e in body}
    assert "agent" in by_name
    assert by_name["agent"]["container_status"] == "stopped"
    assert by_name["agent"]["container_health"] is False


# ── B2: declared backend enrichment (ADR-0022) ──────────────────────────────


def test_list_slots_emits_declared_backend_from_device(
    tmp_hal0_home: str,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """A slot carries declared_backend (normalized token) derived from its
    configured ``device`` — regardless of load state. Image facts
    (``actual_image`` / ``image_mismatch``) only appear when a container
    is actually running, so they're absent here."""
    _seed_slot_toml(
        tmp_hal0_home,
        "chat",
        [
            'name = "chat"',
            "port = 8081",
            'device = "gpu-vulkan"',
            'type = "llm"',
            "[model]",
            'default = "qwen3-4b"',
        ],
    )
    r = isolated_client.get("/api/slots")
    by_name = {e["name"]: e for e in r.json()}
    primary = by_name["chat"]
    assert primary["declared_backend"] == "vulkan"
    # No running container → actual_image + image_mismatch are absent (not null).
    assert "actual_image" not in primary
    assert "image_mismatch" not in primary


def test_list_slots_declared_backend_flm_for_npu_device(
    npu_trio_slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """device=npu slots surface declared_backend='flm' (the FLM recipe)."""
    r = isolated_client.get("/api/slots")
    by_name = {e["name"]: e for e in r.json()}
    assert by_name["agent"]["declared_backend"] == "flm"


def test_list_slots_omits_declared_backend_when_no_device(
    tmp_hal0_home: str,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """A slot with no ``device`` in TOML carries no declared_backend key."""
    _seed_slot_toml(
        tmp_hal0_home,
        "chat",
        [
            'name = "chat"',
            "port = 8081",
            'type = "llm"',
            "[model]",
            'default = "qwen3-4b"',
        ],
    )
    r = isolated_client.get("/api/slots")
    by_name = {e["name"]: e for e in r.json()}
    assert "declared_backend" not in by_name["chat"]


def test_json_serialisation_roundtrips(
    npu_trio_slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """The enriched body must be valid JSON (no exotic types leaked)."""
    r = isolated_client.get("/api/slots")
    # text + parsing both succeed → no infinite floats or set leaks
    body = json.loads(r.text)
    assert isinstance(body, list)


def test_config_profile_change_keeps_slot_owned_device_via_route(
    tmp_hal0_home: str,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """PUT /config with a new profile does not re-derive device (drawer path).

    Hardware is slot-owned in the 1.0 pivot. Re-pointing a vulkan slot at a
    profile changes only the template binding; device remains the slot's typed
    hardware fact.
    """
    _seed_slot_toml(
        tmp_hal0_home,
        "utility",
        [
            'name = "utility"',
            "port = 8081",
            'device = "gpu-vulkan"',
            'provider = "llama-server"',
            'runtime = "container"',
            'profile = "vulkan"',
            "[model]",
            'default = "m"',
        ],
    )

    r = isolated_client.put("/api/slots/utility/config", json={"profile": "rocm"})
    assert r.status_code == 200, r.text

    cfg = isolated_client.get("/api/slots/utility/config").json()
    assert cfg["profile"] == "rocm"
    assert cfg["device"] == "gpu-vulkan"


# ── spec-hw-slot-ownership §2/§4: HW-grid round-trip + fit-check warn ─────────


def test_put_config_round_trips_hw_grid_fields(
    tmp_hal0_home: str,
    isolated_client: TestClient,
) -> None:
    """The slot HW grid (NGL / THREADS / BINARY / image_pin) is top-level slot
    config: a PUT /config write persists it and both /config and the serialized
    /api/slots read surface it (config_enrichment lift)."""
    _seed_slot_toml(
        tmp_hal0_home,
        "hw",
        [
            'name = "hw"',
            "port = 8081",
            'device = "gpu-rocm"',
            'provider = "llama-server"',
            'runtime = "container"',
            "[model]",
            'default = "m"',
        ],
    )
    body = {
        "n_gpu_layers": 99,
        "threads": 8,
        "binary": "standard",
        "image_pin": "ghcr.io/owner/repo:dbg",
    }
    r = isolated_client.put("/api/slots/hw/config", json=body)
    assert r.status_code == 200, r.text

    # Raw TOML round-trips every field.
    cfg = isolated_client.get("/api/slots/hw/config").json()
    assert cfg["n_gpu_layers"] == 99
    assert cfg["threads"] == 8
    assert cfg["binary"] == "standard"
    assert cfg["image_pin"] == "ghcr.io/owner/repo:dbg"

    # The serialized slot read (config_enrichment lift) surfaces them too, so
    # the UI edit-drawer + card seed from /api/slots without a /config fetch.
    view = isolated_client.get("/api/slots/hw").json()
    assert view["n_gpu_layers"] == 99
    assert view["threads"] == 8
    assert view["binary"] == "standard"
    assert view["image_pin"] == "ghcr.io/owner/repo:dbg"


def test_put_config_fit_check_warns_on_incompatible_pair(
    tmp_hal0_home: str,
    isolated_client: TestClient,
) -> None:
    """spec-hw-slot-ownership §4: a (device, BINARY) pair whose device backend
    is not in the runner's supported_backends WARNS (non-blocking) — the write
    still succeeds (200) and the response carries a ``fit_warning``."""
    _seed_slot_toml(
        tmp_hal0_home,
        "mismatch",
        [
            'name = "mismatch"',
            "port = 8081",
            'device = "gpu-rocm"',
            'provider = "llama-server"',
            'runtime = "container"',
            "[model]",
            'default = "m"',
        ],
    )
    # binary "cpu" supports only ("cpu",); device gpu-rocm → backend rocm ∉ that.
    r = isolated_client.put("/api/slots/mismatch/config", json={"binary": "cpu"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert "fit_warning" in out
    assert "cpu" in out["fit_warning"]
    assert "rocm" in out["fit_warning"]


def test_put_config_no_fit_warning_when_compatible(
    tmp_hal0_home: str,
    isolated_client: TestClient,
) -> None:
    """A compatible (device, BINARY) pair carries no fit_warning key."""
    _seed_slot_toml(
        tmp_hal0_home,
        "ok",
        [
            'name = "ok"',
            "port = 8081",
            'device = "gpu-rocm"',
            'provider = "llama-server"',
            'runtime = "container"',
            "[model]",
            'default = "m"',
        ],
    )
    # standard supports ("rocm", "vulkan") → gpu-rocm fits.
    r = isolated_client.put("/api/slots/ok/config", json={"binary": "standard"})
    assert r.status_code == 200, r.text
    assert "fit_warning" not in r.json()


# ── pure fit-check helpers ───────────────────────────────────────────────────


def test_device_backend_strips_gpu_prefix() -> None:
    from hal0.api.routes.slots import _device_backend

    assert _device_backend("gpu-rocm") == "rocm"
    assert _device_backend("gpu-vulkan") == "vulkan"
    assert _device_backend("gpu-cuda") == "cuda"
    assert _device_backend("cpu") == "cpu"
    assert _device_backend("npu") == "npu"
    assert _device_backend("") == ""
    assert _device_backend(None) == ""


def test_fit_check_warning_paths() -> None:
    from hal0.api.routes.slots import _fit_check_warning

    # standard supports rocm+vulkan → gpu-rocm/gpu-vulkan fit, cpu does not.
    assert _fit_check_warning("gpu-rocm", "standard") is None
    assert _fit_check_warning("gpu-vulkan", "standard") is None
    warn = _fit_check_warning("cpu", "standard")
    assert warn is not None and "cpu" in warn
    # Empty BINARY = HW-gated default from device → no check.
    assert _fit_check_warning("gpu-rocm", "") is None
    assert _fit_check_warning("gpu-rocm", None) is None
    # Unknown BINARY key → no check (launch path reports its own error).
    assert _fit_check_warning("gpu-rocm", "does-not-exist") is None


def test_fit_check_refuses_a_rocm_only_runner_on_a_vulkan_device() -> None:
    """A ROCm-only runner (``qwen3tts``: ``supported_backends == ("rocm",)``)
    on a ``gpu-vulkan`` slot trips the EXISTING fit-check with no extra code."""
    from hal0.api.routes.slots import _fit_check_warning
    from hal0.runners import RUNNER_IMAGES

    assert RUNNER_IMAGES["qwen3tts"].supported_backends == ("rocm",)

    warn = _fit_check_warning("gpu-vulkan", "qwen3tts")
    assert warn is not None
    assert "vulkan" in warn
    assert "qwen3tts" in warn
    assert "rocm" in warn  # names the backend it DOES support

    # the sibling half: its own backend fits, and cpu is refused too
    assert _fit_check_warning("gpu-rocm", "qwen3tts") is None
    assert _fit_check_warning("cpu", "qwen3tts") is not None


def test_fit_check_does_not_resolve_retired_runner_keys() -> None:
    """The alias keys are gone from the registry (ADR-0028): ``vulkanfpx`` /
    ``rocmfpx`` are unknown BINARY keys, which the fit-check leaves to the
    launch path to report rather than folding them onto ``standard``."""
    from hal0.api.routes.slots import _fit_check_warning

    for retired in ("vulkanfpx", "rocmfpx", "strix", "promptforge"):
        assert _fit_check_warning("cpu", retired) is None


# ── GET /api/slots/{name}/resolved: dispatch-aware (ADR-0029) ────────────────


def test_resolved_is_null_for_a_non_llama_slot(
    tmp_hal0_home: str,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """A Kokoro slot is not launched by llama-server: no argv is invented."""
    _seed_slot_toml(
        tmp_hal0_home,
        "voice",
        [
            'name = "voice"',
            "port = 8085",
            'device = "cpu"',
            'type = "tts"',
            "[model]",
            'default = "kokoro-82m"',
        ],
    )
    r = isolated_client.get("/api/slots/voice/resolved")
    assert r.status_code == 200, r.text
    assert r.json() == {
        "name": "voice",
        "argv": None,
        "provenance": [],
        "removed": 0,
        "footprint": None,
    }


def test_resolved_is_null_for_an_npu_slot(
    npu_trio_slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    r = isolated_client.get("/api/slots/agent/resolved")
    assert r.status_code == 200, r.text
    assert r.json() == {
        "name": "agent",
        "argv": None,
        "provenance": [],
        "removed": 0,
        "footprint": None,
    }


def test_resolved_for_a_llama_slot_still_returns_argv_and_provenance(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    r = isolated_client.get("/api/slots/chat/resolved")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["name"] == "chat"
    assert isinstance(body["argv"], list) and "--model" in body["argv"]
    assert body["provenance"]
    assert {"base", "profile"} <= {p["source"] for p in body["provenance"]}
    assert body["footprint"] is None


def test_resolved_states_the_speculation_in_effect(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-0031 §5: the drawer's Speculation line reads ``speculation`` —
    here a LiLiCorr drafter the pinned runner image is too old to run."""
    monkeypatch.setenv(
        "HAL0_RUNNER_IMAGE_STANDARD", "ghcr.io/hal0ai/hal0-runner-standard:b11596-r6d1fb9e"
    )
    info = {
        "_model_key": "qwen3-4b-q4_k_m",
        "path": "/models/qwen.gguf",
        "draft": "/models/qwen-dflash.gguf",
        "draft_kind": "dflash",
        "metadata": {"draft": {"variant": "lilicorr", "block_size": 8}},
    }
    monkeypatch.setattr(
        "hal0.providers.container._best_effort_model_info", lambda *_a, **_k: dict(info)
    )
    r = isolated_client.get("/api/slots/chat/resolved")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["speculation"] == {
        "mode": "none",
        "kind": None,
        "variant": None,
        "unavailable_reason": "drafter needs llama.cpp b11669 or newer; this runner image is b11596",
    }
    assert "--spec-type" not in body["argv"]


# ── model ↔ runtime agreement (halogen) ──────────────────────────────────────

_RUNTIME_MISMATCH = "slot.model_runtime_mismatch"


def _register_halogen_model(
    client: TestClient, home: str, model_id: str = "flash-next", *, size_bytes: int | None = None
) -> None:
    """Register a halogen checkpoint the way ``detect`` classifies a ``.hgn``.

    ``size_bytes`` is the checkpoint size the registry row claims, for a provider
    that sizes its memory from it (the row otherwise reads 0).
    """
    path = Path(home) / "models" / f"{model_id}.hgn"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"HGN1" + b"\x00" * 12)
    row: dict[str, Any] = {
        "id": model_id,
        "path": str(path),
        "backends": ["halogen"],
        "provider": "halogen",
    }
    if size_bytes:
        row["size_bytes"] = size_bytes
    r = client.post("/api/models", json=row)
    assert r.status_code == 201, r.text


def _halogen_slot(home: str, name: str = "flash") -> Path:
    """A slot whose profile runs the halogen runner, bound to nothing yet."""
    etc = Path(home) / "etc" / "hal0"
    (etc / "slots").mkdir(parents=True, exist_ok=True)
    (etc / "profiles.toml").write_text('[profile.hgn]\nrunner = "halogen"\n', encoding="utf-8")
    toml = etc / "slots" / f"{name}.toml"
    toml.write_text(
        f'name = "{name}"\nport = 8097\ndevice = "gpu-rocm"\ntype = "llm"\n'
        'runtime = "container"\nprofile = "hgn"\n',
        encoding="utf-8",
    )
    return toml


def test_halogen_model_on_agent_slot_is_refused(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
    tmp_hal0_home: str,
) -> None:
    """PUT a halogen checkpoint onto a llama slot: 400, nothing written."""
    _register_halogen_model(isolated_client, tmp_hal0_home)
    r = isolated_client.put("/api/slots/chat/config", json={"model": {"default": "flash-next"}})
    assert r.status_code == 400, r.text
    err = r.json()["error"]
    assert err["code"] == _RUNTIME_MISMATCH
    assert "'flash-next'" in err["message"]
    assert "'chat'" in err["message"]
    assert "llama-server runtime" in err["message"]
    assert "flash-next" not in (slot_root / "chat.toml").read_text()


@pytest.mark.parametrize("verb", ["load", "swap"])
def test_halogen_model_load_or_swap_onto_llama_slot_is_refused(
    verb: str,
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
    tmp_hal0_home: str,
) -> None:
    _register_halogen_model(isolated_client, tmp_hal0_home)
    r = isolated_client.post(f"/api/slots/chat/{verb}", json={"model_id": "flash-next"})
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == _RUNTIME_MISMATCH
    assert container_stub["load_calls"] == []


def test_create_llama_slot_with_halogen_model_is_refused(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
    tmp_hal0_home: str,
) -> None:
    _register_halogen_model(isolated_client, tmp_hal0_home)
    r = isolated_client.post(
        "/api/slots",
        json={"name": "fresh", "device": "gpu-vulkan", "profile": "chat", "model": "flash-next"},
    )
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == _RUNTIME_MISMATCH
    assert not (slot_root / "fresh.toml").exists()


def test_gguf_on_halogen_slot_is_refused(
    container_stub: dict[str, Any],
    isolated_client: TestClient,
    tmp_hal0_home: str,
) -> None:
    """PUT a GGUF onto a slot whose profile runs halogen: 400, nothing written."""
    toml = _halogen_slot(tmp_hal0_home)
    register_model_file(isolated_client, tmp_hal0_home, "qwen3-8b")
    r = isolated_client.put("/api/slots/flash/config", json={"model": {"default": "qwen3-8b"}})
    assert r.status_code == 400, r.text
    err = r.json()["error"]
    assert err["code"] == _RUNTIME_MISMATCH
    assert "'qwen3-8b'" in err["message"]
    assert "'flash'" in err["message"]
    assert "halogen runtime" in err["message"]
    assert "qwen3-8b" not in toml.read_text()


def test_halogen_model_on_halogen_slot_passes_the_guard(
    container_stub: dict[str, Any],
    isolated_client: TestClient,
    tmp_hal0_home: str,
) -> None:
    toml = _halogen_slot(tmp_hal0_home)
    _register_halogen_model(isolated_client, tmp_hal0_home)
    r = isolated_client.put("/api/slots/flash/config", json={"model": {"default": "flash-next"}})
    assert r.status_code == 200, r.text
    assert 'default = "flash-next"' in toml.read_text()


def test_put_config_judges_the_post_write_pair(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
    tmp_hal0_home: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Moving a slot onto a halogen profile AND a halogen model in one write is
    judged on the final pair (the guard sees the merged config), so it is not
    refused as a halogen model on the llama slot the slot used to be."""
    monkeypatch.setattr("hal0.providers._gpu.kfd_present", lambda *a, **k: True)
    monkeypatch.setattr("hal0.providers._gpu.render_node_present", lambda *a, **k: True)
    (Path(tmp_hal0_home) / "etc" / "hal0" / "profiles.toml").write_text(
        '[profile.hgn]\nrunner = "halogen"\n', encoding="utf-8"
    )
    _register_halogen_model(isolated_client, tmp_hal0_home)
    r = isolated_client.put(
        "/api/slots/chat/config",
        json={"profile": "hgn", "model": {"default": "flash-next"}},
    )
    assert r.status_code == 200, r.text


# ── GET /api/slots/{name}/resolved: halogen live memory readout ──────────────
#
# The drawer's "This layout: ~N GiB resident" line. The arithmetic is the
# provider's ``footprint_mb`` hook over ``hal0.slots.capacity`` (ADR-0039); the
# route only gathers the slot's model and window, asks, and sets the answer
# beside the host's free pool. The hook is stubbed here: its figure is pinned in
# ``test_capacity_halogen``, this pins what the route does with one.

_GIB = 1024.0


def _stub_halogen_footprint(
    monkeypatch: pytest.MonkeyPatch, gib: float | None
) -> list[dict[str, Any]]:
    """Make the halogen provider answer ``gib`` GiB; the model_info it was asked about."""
    from hal0.providers.halogen import HalogenProvider

    asked: list[dict[str, Any]] = []

    def _hook(self: Any, model_info: Any, slot_cfg: Any, profile: Any) -> float | None:
        asked.append(dict(model_info))
        return None if gib is None else gib * _GIB

    monkeypatch.setattr(HalogenProvider, "footprint_mb", _hook)
    return asked


def _host_gtt(app: FastAPI, *, total_gib: float | None, used_gib: float | None) -> None:
    """Pin the pool sample the readout reads; ``None`` counters model a host without GTT."""
    from types import SimpleNamespace

    from hal0.hardware.gpu_view import GPUMemorySample

    sample = GPUMemorySample(
        vendor="amd",
        is_uma=True,
        vram_total_mb=None,
        gtt_total_mb=None if total_gib is None else total_gib * _GIB,
        total_mb=None if total_gib is None else total_gib * _GIB,
        vram_used_mb=None,
        gtt_used_mb=None if used_gib is None else used_gib * _GIB,
        used_mb=None if used_gib is None else used_gib * _GIB,
        gpu_busy=None,
        util_is_forced_high=False,
    )
    app.state.hardware_stats = SimpleNamespace(gpu_sample=lambda: sample)


def _bound_halogen_slot(
    client: TestClient, home: str, name: str = "flash", *, size_bytes: int | None = None
) -> None:
    """A slot on the halogen runner with the registered checkpoint bound to it."""
    _halogen_slot(home, name)
    _register_halogen_model(client, home, size_bytes=size_bytes)
    r = client.put(f"/api/slots/{name}/config", json={"model": {"default": "flash-next"}})
    assert r.status_code == 200, r.text


def test_resolved_footprint_previews_draft_without_saving(
    container_stub: dict[str, Any],
    isolated_app: FastAPI,
    isolated_client: TestClient,
    tmp_hal0_home: str,
) -> None:
    _bound_halogen_slot(isolated_client, tmp_hal0_home, size_bytes=53 * 2**30)
    _host_gtt(isolated_app, total_gib=128.0, used_gib=20.0)
    url = "/api/slots/flash/resolved"
    saved = isolated_client.get(url).json()["footprint"]["resident_mb"]
    preview = isolated_client.get(url, params={"flags": "HALOGEN_KV_POOL_POSITIONS=524288"})
    assert preview.status_code == 200, preview.text
    assert preview.json()["footprint"]["resident_mb"] > saved
    assert isolated_client.get(url).json()["footprint"]["resident_mb"] == saved


def test_resolved_footprint_for_a_halogen_slot(
    container_stub: dict[str, Any],
    isolated_app: FastAPI,
    isolated_client: TestClient,
    tmp_hal0_home: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The provider's 72 GiB, the 10 GiB lookup-table advisory kept apart from it,
    and the pool's free MiB beside them."""
    from hal0.runners.knobs import HALOGEN_NATIVE_CTX

    _bound_halogen_slot(isolated_client, tmp_hal0_home)
    asked = _stub_halogen_footprint(monkeypatch, 72.0)
    _host_gtt(isolated_app, total_gib=128.0, used_gib=20.0)
    r = isolated_client.get("/api/slots/flash/resolved")
    assert r.status_code == 200, r.text
    assert r.json()["footprint"] == {
        "resident_mb": 72.0 * _GIB,
        "advisory_cache_mb": 10 * 1024,
        "host_free_mb": 108.0 * _GIB,
        "verdict": "fits",
    }
    # The hook was asked about the slot's bound checkpoint and the window it is booked for.
    assert len(asked) == 1
    assert asked[0]["_model_key"] == "flash-next"
    assert asked[0]["ctx_tokens"] == HALOGEN_NATIVE_CTX


def test_resolved_footprint_through_the_providers_own_hook(
    container_stub: dict[str, Any],
    isolated_app: FastAPI,
    isolated_client: TestClient,
    tmp_hal0_home: str,
) -> None:
    """Nothing stubbed: the readout is the provider's figure for a registry row with a
    real ``size_bytes``, at the slot's own layout and window, beside the pool. (A row
    with no size reads ``footprint: null``, as the stubbed no-figure test pins.)"""
    from hal0.runners.knobs import HALOGEN_NATIVE_CTX
    from hal0.slots.capacity import halogen_footprint_mb

    checkpoint_bytes = 53 * 2**30
    _bound_halogen_slot(isolated_client, tmp_hal0_home, size_bytes=checkpoint_bytes)
    _host_gtt(isolated_app, total_gib=128.0, used_gib=20.0)
    r = isolated_client.get("/api/slots/flash/resolved")
    assert r.status_code == 200, r.text
    fp = r.json()["footprint"]
    assert fp is not None
    # The seed layout: the profile names no knob, so every one is at its default,
    # and the pool is booked at the larger of itself and the native window.
    assert fp["resident_mb"] == pytest.approx(
        halogen_footprint_mb(
            checkpoint_bytes=checkpoint_bytes,
            pool_positions=HALOGEN_NATIVE_CTX,
            kv_slots=2,
            max_tok=16384,
            kv8=False,
            vision=False,
        )
    )
    assert fp["advisory_cache_mb"] == 10 * 1024
    assert fp["host_free_mb"] == 108.0 * _GIB
    assert fp["verdict"] == "fits"


@pytest.mark.parametrize(
    ("total_gib", "used_gib", "verdict"),
    [
        (128.0, 20.0, "fits"),  # 72 of 108 free
        (128.0, 50.0, "tight"),  # 72 of 78 free: within 10% of what is free
        (128.0, 80.0, "exceeds"),  # 72 of 48 free
        (64.0, 0.0, "exceeds_total"),  # 72 of a 64 pool: it never fits
    ],
)
def test_resolved_footprint_verdict_follows_the_pool(
    total_gib: float,
    used_gib: float,
    verdict: str,
    container_stub: dict[str, Any],
    isolated_app: FastAPI,
    isolated_client: TestClient,
    tmp_hal0_home: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _bound_halogen_slot(isolated_client, tmp_hal0_home)
    _stub_halogen_footprint(monkeypatch, 72.0)
    _host_gtt(isolated_app, total_gib=total_gib, used_gib=used_gib)
    fp = isolated_client.get("/api/slots/flash/resolved").json()["footprint"]
    assert fp["verdict"] == verdict
    assert fp["host_free_mb"] == (total_gib - used_gib) * _GIB


def _pin_slot_state(
    app: FastAPI, state: str, *, where: str = "memory", name: str = "flash"
) -> None:
    """Hold ``name`` in ``state`` where ``SlotManager.state`` reads it: the in-memory
    record, or (``where="disk"``) a ``state.json`` with no record cached yet. The unit
    is left down, so a ``status()`` reconcile would read a resident state as OFFLINE."""
    import time as _time

    from hal0.slots.state import SlotState, SlotStateRecord, write_state_atomic

    sm: SlotManager = app.state.slot_manager
    record = SlotStateRecord(
        name=name,
        state=SlotState(state),
        model_id="flash-next",
        port=8097,
        updated_at=_time.time(),
        message="pinned by test",
        extra={},
    )
    if where == "disk":
        sm._states.pop(sm._key(name), None)
        write_state_atomic(sm._state_file_for(name), record)
    else:
        sm._states[sm._key(name)] = record


@pytest.mark.parametrize(
    ("state", "where"),
    [("ready", "memory"), ("warming", "memory"), ("ready", "disk")],
)
def test_resolved_footprint_reads_loaded_for_a_resident_slot(
    state: str,
    where: str,
    container_stub: dict[str, Any],
    isolated_app: FastAPI,
    isolated_client: TestClient,
    tmp_hal0_home: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A loaded layout already holds its memory: 72 GiB against 48 GiB left is "loaded",
    not "exceeds". The figures stay as they are."""
    _bound_halogen_slot(isolated_client, tmp_hal0_home)
    _stub_halogen_footprint(monkeypatch, 72.0)
    _host_gtt(isolated_app, total_gib=128.0, used_gib=80.0)
    _pin_slot_state(isolated_app, state, where=where)
    fp = isolated_client.get("/api/slots/flash/resolved").json()["footprint"]
    assert fp == {
        "resident_mb": 72.0 * _GIB,
        "advisory_cache_mb": 10 * 1024,
        "host_free_mb": 48.0 * _GIB,
        "verdict": "loaded",
    }


def test_resolved_footprint_never_probes_the_slot_for_its_state(
    container_stub: dict[str, Any],
    isolated_app: FastAPI,
    isolated_client: TestClient,
    tmp_hal0_home: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The state is the manager's own record: ``status()`` and ``list()`` probe the
    unit and reconcile, and the drawer's readout must not trigger either."""
    _bound_halogen_slot(isolated_client, tmp_hal0_home)
    _stub_halogen_footprint(monkeypatch, 72.0)
    _host_gtt(isolated_app, total_gib=128.0, used_gib=80.0)
    _pin_slot_state(isolated_app, "ready")

    async def _probed(self: Any, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the resolved readout probed the slot")

    monkeypatch.setattr(SlotManager, "status", _probed)
    monkeypatch.setattr(SlotManager, "list", _probed)
    fp = isolated_client.get("/api/slots/flash/resolved").json()["footprint"]
    assert fp["verdict"] == "loaded"


def test_resolved_reads_no_slot_state_for_a_llama_slot(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The state is read only once the slot is known to be halogen: a llama drawer
    must not read ``state.json`` (and fill the cache) for a figure it never shows."""
    asked: list[str] = []
    real = SlotManager.state

    def _spy(self: Any, name: str) -> Any:
        asked.append(name)
        return real(self, name)

    monkeypatch.setattr(SlotManager, "state", _spy)
    r = isolated_client.get("/api/slots/chat/resolved")
    assert r.status_code == 200, r.text
    assert r.json()["footprint"] is None
    assert asked == []


def test_resolved_reads_the_slot_state_once_for_a_halogen_slot(
    container_stub: dict[str, Any],
    isolated_app: FastAPI,
    isolated_client: TestClient,
    tmp_hal0_home: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _bound_halogen_slot(isolated_client, tmp_hal0_home)
    _stub_halogen_footprint(monkeypatch, 72.0)
    _host_gtt(isolated_app, total_gib=128.0, used_gib=20.0)
    asked: list[str] = []
    real = SlotManager.state

    def _spy(self: Any, name: str) -> Any:
        asked.append(name)
        return real(self, name)

    monkeypatch.setattr(SlotManager, "state", _spy)
    r = isolated_client.get("/api/slots/flash/resolved")
    assert r.status_code == 200, r.text
    assert r.json()["footprint"]["verdict"] == "fits"
    assert asked == ["flash"]


def test_resolved_footprint_keeps_the_fit_verdict_for_an_offline_slot(
    container_stub: dict[str, Any],
    isolated_app: FastAPI,
    isolated_client: TestClient,
    tmp_hal0_home: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same pool, the slot not loaded: the layout is judged against what is free."""
    _bound_halogen_slot(isolated_client, tmp_hal0_home)
    _stub_halogen_footprint(monkeypatch, 72.0)
    _host_gtt(isolated_app, total_gib=128.0, used_gib=80.0)
    _pin_slot_state(isolated_app, "offline")
    fp = isolated_client.get("/api/slots/flash/resolved").json()["footprint"]
    assert fp["verdict"] == "exceeds"


def test_resolved_footprint_asks_the_hook_without_a_window_when_none_resolves(
    container_stub: dict[str, Any],
    isolated_app: FastAPI,
    isolated_client: TestClient,
    tmp_hal0_home: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No resolvable window: the model's own facts go to the hook untouched, with no
    ``ctx_tokens`` invented for it, and the readout still answers."""
    _bound_halogen_slot(isolated_client, tmp_hal0_home)
    asked = _stub_halogen_footprint(monkeypatch, 72.0)
    _host_gtt(isolated_app, total_gib=128.0, used_gib=20.0)
    monkeypatch.setattr(
        "hal0.providers.container.slot_effective_context", lambda cfg, registry=None: (None, None)
    )
    r = isolated_client.get("/api/slots/flash/resolved")
    assert r.status_code == 200, r.text
    assert r.json()["footprint"]["resident_mb"] == 72.0 * _GIB
    assert len(asked) == 1
    assert asked[0]["_model_key"] == "flash-next"
    assert "ctx_tokens" not in asked[0]


def test_resolved_footprint_is_unknown_when_the_host_has_no_pool_reading(
    container_stub: dict[str, Any],
    isolated_app: FastAPI,
    isolated_client: TestClient,
    tmp_hal0_home: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No GTT counters: the figure still shows, the free pool and verdict do not claim anything."""
    _bound_halogen_slot(isolated_client, tmp_hal0_home)
    _stub_halogen_footprint(monkeypatch, 72.0)
    _host_gtt(isolated_app, total_gib=None, used_gib=None)
    fp = isolated_client.get("/api/slots/flash/resolved").json()["footprint"]
    assert fp == {
        "resident_mb": 72.0 * _GIB,
        "advisory_cache_mb": 10 * 1024,
        "host_free_mb": None,
        "verdict": "unknown",
    }


def test_resolved_footprint_survives_a_failing_pool_sample(
    container_stub: dict[str, Any],
    isolated_app: FastAPI,
    isolated_client: TestClient,
    tmp_hal0_home: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    def _boom() -> None:
        raise OSError("sysfs gone")

    _bound_halogen_slot(isolated_client, tmp_hal0_home)
    _stub_halogen_footprint(monkeypatch, 72.0)
    isolated_app.state.hardware_stats = SimpleNamespace(gpu_sample=_boom)
    r = isolated_client.get("/api/slots/flash/resolved")
    assert r.status_code == 200, r.text
    fp = r.json()["footprint"]
    assert fp["resident_mb"] == 72.0 * _GIB
    assert fp["host_free_mb"] is None
    assert fp["verdict"] == "unknown"


def test_resolved_footprint_is_null_when_the_provider_has_no_figure(
    container_stub: dict[str, Any],
    isolated_app: FastAPI,
    isolated_client: TestClient,
    tmp_hal0_home: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No figure is no readout, not an error and not a guess from the file size."""
    _bound_halogen_slot(isolated_client, tmp_hal0_home)
    _stub_halogen_footprint(monkeypatch, None)
    _host_gtt(isolated_app, total_gib=128.0, used_gib=20.0)
    r = isolated_client.get("/api/slots/flash/resolved")
    assert r.status_code == 200, r.text
    assert r.json()["footprint"] is None


def test_resolved_footprint_is_null_for_a_halogen_slot_with_no_model(
    container_stub: dict[str, Any],
    isolated_app: FastAPI,
    isolated_client: TestClient,
    tmp_hal0_home: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _halogen_slot(tmp_hal0_home)
    asked = _stub_halogen_footprint(monkeypatch, 72.0)
    _host_gtt(isolated_app, total_gib=128.0, used_gib=20.0)
    r = isolated_client.get("/api/slots/flash/resolved")
    assert r.status_code == 200, r.text
    assert r.json()["footprint"] is None
    assert asked == []


@pytest.mark.parametrize("name", ["utility", "npu"])
def test_unload_missing_default_anchor_is_404_not_pinned(
    name: str,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """#3811: a default-pinned anchor with no slot config is 404, not 409 slot.pinned."""
    r = isolated_client.post(f"/api/slots/{name}/unload")
    assert r.status_code == 404, r.text
    assert r.json()["error"]["code"] == "slot.not_found"


# ── GET /api/slots/{name}/resolved never returns a credential (#4558) ────────

_CANARIES = ("sk-canary-slot-env", "sk-canary-flag", "sk-canary-keyfile", "sk-canary-upstream")


def _slot_with_credentials(home: str, *, env: bool, flags: str | None) -> None:
    lines = [
        'name = "chat"',
        "port = 8081",
        'device = "gpu-vulkan"',
        'provider = "llama-server"',
        'runtime = "container"',
        'profile = "chat"' if flags is None else 'profile = "leaky"',
        "[model]",
        'default = "qwen3-4b-q4_k_m"',
    ]
    if env:
        lines += [
            "[server.env]",
            'LLAMA_API_KEY = "sk-canary-slot-env"',
            'HF_TOKEN = "sk-canary-slot-env"',
        ]
    _seed_slot_toml(home, "chat", lines)
    if flags is not None:
        etc = Path(home) / "etc" / "hal0"
        (etc / "profiles.toml").write_text(
            f'[profile.leaky]\nrunner = "standard"\nflags = "{flags}"\n', encoding="utf-8"
        )


def _assert_no_credential(body: object, *, refusal: bool = False) -> None:
    """Scan the whole body. A refusal may name the flag it refused, never a value."""
    text = json.dumps(body).lower()
    for canary in _CANARIES:
        assert canary not in text, canary
    needles = ("api_key", "llama_api_key", "hf_token", "bearer")
    if not refusal:
        needles += ("--api-key",)
    for needle in needles:
        assert needle not in text, needle


@pytest.mark.parametrize(
    ("env", "flags", "query"),
    [
        (True, None, ""),
        (False, "--api-key sk-canary-flag", ""),
        (False, "--api-key-file /run/secrets/sk-canary-keyfile", ""),
        (False, None, "?flags=--api-key%20sk-canary-flag"),
        (False, None, "?flags=--api-key-file%20sk-canary-keyfile"),
        (True, "--api-key sk-canary-flag --api-key-file sk-canary-keyfile", ""),
    ],
)
def test_resolved_never_returns_a_credential(
    tmp_hal0_home: str,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    env: bool,
    flags: str | None,
    query: str,
) -> None:
    monkeypatch.setenv("UPSTREAM_CANARY_KEY", "sk-canary-upstream")
    _slot_with_credentials(tmp_hal0_home, env=env, flags=flags)
    isolated_client.app.state.upstreams.upsert(  # type: ignore[attr-defined]
        Upstream(
            name="remote",
            kind="remote",
            url="https://example.invalid/v1",
            auth_style="bearer",
            auth_value_env="UPSTREAM_CANARY_KEY",
        )
    )

    r = isolated_client.get(f"/api/slots/chat/resolved{query}")

    # The two flags are refused by name; any other answer must carry no credential at all.
    if r.status_code == 400:
        assert r.json()["error"]["code"] == "slot.host_owned_flag_denied", r.text
        _assert_no_credential(r.json(), refusal=True)
    else:
        assert r.status_code == 200, r.text
        _assert_no_credential(r.json())


def test_unload_pinned_slot_force_in_body_succeeds(
    slot_root: Path,
    container_stub: dict[str, Any],
    isolated_client: TestClient,
) -> None:
    """#4634: the admin tool sends force in the JSON body; the route honours it."""
    toml = (slot_root / "chat.toml").read_text(encoding="utf-8")
    (slot_root / "chat.toml").write_text(
        toml.replace("[model]", "pinned = true\n[model]"), encoding="utf-8"
    )
    isolated_client.post("/api/slots/chat/load")
    container_stub["unload_calls"].clear()

    # Only the JSON value true counts.
    r = isolated_client.post("/api/slots/chat/unload", json={"force": "yes"})
    assert r.status_code == 409, r.text
    r = isolated_client.post("/api/slots/chat/unload", json={"force": True})
    assert r.status_code == 200, r.text
    assert container_stub["unload_calls"], "force unload must stop the container"
