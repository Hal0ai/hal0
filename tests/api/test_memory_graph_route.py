"""Integration tests for ``/api/memory/graph/*`` (ADR-0023).

Builds a bare FastAPI app + a stub wrapper so we don't have to spin up a full
hal0 lifespan or a real memory engine. Pins the contract the
``hal0 memory graph`` CLI + the dashboard Memory tab depend on:

  - ``GET /graph/status`` returns ``extraction_slot`` , ``slot_resolves``, and ``available_slots``.
  - ``PUT /graph`` validates ``extraction_slot`` against the live enabled-llm
    slot set, rejecting an unknown slot with 422 and NOT flipping the gate.
  - ``PUT /graph`` propagates a slot change to hindsight-api (drop-in + restart)
    and echoes a ``propagation`` block.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import tomli_w
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hal0.api.middleware import error_codes
from hal0.api.routes import memory as memory_routes
from hal0.memory.extraction_env import ExtractionLimits


class StubWrapper:
    """Minimal duck-type matching the provider ``graph_*`` surface (ADR-0023)."""

    def __init__(self, *, enabled: bool = False, extraction_slot: str = "utility") -> None:
        self.enabled = enabled
        self.extraction_slot = extraction_slot
        self.set_calls: list[tuple[bool, str | None]] = []

    def graph_status(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "extraction_slot": self.extraction_slot,
            "in_flight": 0,
            "builds_ok": 0,
            "errors": 0,
            "last_built_at": None,
            "last_error": None,
        }

    def set_graph_enabled(self, enabled: bool, extraction_slot: str | None = None) -> None:
        self.set_calls.append((enabled, extraction_slot))
        self.enabled = enabled
        if extraction_slot is not None:
            self.extraction_slot = extraction_slot


def _slot_manager(*names: str) -> MagicMock:
    """A slot_manager whose iter_configs returns the given enabled llm slots."""
    mgr = MagicMock()
    mgr.iter_configs = AsyncMock(
        return_value=[
            {"name": n, "type": "llm", "enabled": True, "model_id": f"model-{n}"} for n in names
        ]
    )
    return mgr


@pytest.fixture
def hal0_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point loader at a tmp HAL0_HOME with a minimal hal0.toml."""
    home = tmp_path / "hal0-home"
    etc = home / "etc" / "hal0"
    etc.mkdir(parents=True)
    (home / "var-lib").mkdir(parents=True)
    (etc / "hal0.toml").write_text(
        tomli_w.dumps(
            {
                "meta": {"schema_version": 3},
                "memory": {"graph": {"extraction_slot": "utility"}},
            }
        )
    )
    monkeypatch.setenv("HAL0_HOME", str(home))
    return home


@pytest.fixture
def stub_wrapper() -> StubWrapper:
    return StubWrapper()


@pytest.fixture(autouse=True)
def current_drop_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Every test starts with an on-disk drop-in that already pins hal0/memory
    at the default timeout and limits — no drift — so a PUT propagates only
    for the reason the test sets up (a stale drop-in it writes itself, or a
    timeout/limit change). Without this the dev box's missing real drop-in
    would read as drift in every test."""
    import hal0.memory.extraction_env as ee

    path = tmp_path / "current" / "extraction-model.conf"
    path.parent.mkdir(parents=True)
    path.write_text(ee.render_drop_in(300), encoding="utf-8")
    monkeypatch.setattr(ee, "DROP_IN_PATH", path)
    return path


def _build_app(stub: StubWrapper, *slot_names: str) -> FastAPI:
    app = FastAPI()
    error_codes.install(app)
    app.include_router(memory_routes.router, prefix="/api/memory", tags=["memory"])
    app.state.memory_provider = stub
    app.state.slot_manager = _slot_manager(*slot_names) if slot_names else None
    return app


@pytest.fixture
def client(stub_wrapper: StubWrapper, hal0_home: Path) -> Iterator[TestClient]:
    # Default app advertises agent + utility as enabled llm slots.
    app = _build_app(stub_wrapper, "agent", "utility")
    with TestClient(app) as c:
        yield c


def test_graph_status_default_returns_off(client: TestClient, stub_wrapper: StubWrapper) -> None:
    r = client.get("/api/memory/graph/status")
    assert r.status_code == 200
    body = r.json()
    assert body["enabled"] is False
    assert body["extraction_slot"] == "utility"
    assert "route" not in body
    assert body["builds_ok"] == 0


def test_graph_status_reports_available_slots_and_resolution(
    client: TestClient, stub_wrapper: StubWrapper
) -> None:
    r = client.get("/api/memory/graph/status")
    body = r.json()
    # available_slots is the live enabled-llm-slot alias set; it includes the
    # canonical roles plus any injected back-compat alias (agent-hermes→agent).
    assert {"agent", "utility"} <= set(body["available_slots"])
    # default extraction_slot=utility is among the enabled llm slots
    assert body["slot_resolves"] is True


def test_graph_status_reports_target_and_available_models(
    stub_wrapper: StubWrapper, hal0_home: Path
) -> None:
    """#2919: the status carries what ``hal0/memory`` resolves to, the
    upstream models the operator may pick instead of a slot (remote,
    non-pinned upstreams only — a pinned Hermes agent is not an engine LLM,
    a slot-backed upstream is already a slot), and the LLM the engine really
    runs (#2918)."""
    from types import SimpleNamespace

    from hal0.upstreams.filters import ModelFilters

    app = _build_app(stub_wrapper, "agent", "utility")
    app.state.upstreams = SimpleNamespace(
        list=lambda: [
            SimpleNamespace(name="minimax", kind="remote", slot_name=None, pinned=False),
            # Operator-curated catalog: only the m3 id is advertised on /v1/models,
            # so only it is pickable (reviewer finding I5).
            SimpleNamespace(
                name="openrouter",
                kind="remote",
                slot_name=None,
                pinned=False,
                model_filters=ModelFilters(models=("minimax/minimax-m3",)),
            ),
            SimpleNamespace(name="hermes", kind="remote", slot_name=None, pinned=True),
            SimpleNamespace(name="utility", kind="slot", slot_name="utility", pinned=False),
            SimpleNamespace(
                name="offline-provider", kind="remote", slot_name=None, pinned=False, enabled=False
            ),
            SimpleNamespace(
                name="quiet-provider",
                kind="remote",
                slot_name=None,
                pinned=False,
                advertise_models=False,
            ),
            # A LAN hal0 peer advertises its own virtuals and slot aliases —
            # neither is an engine target here (schema refuses hal0/…; a bare
            # slot name would be rewritten back to the LOCAL slot).
            SimpleNamespace(name="peer", kind="remote", slot_name=None, pinned=False),
        ]
    )
    app.state.upstream_models = {
        "minimax": ["MiniMax-M2.5", "MiniMax-M2.1"],
        "openrouter": ["minimax/minimax-m3", "deepseek/deepseek-v4-pro"],
        "hermes": ["hermes-agent"],
        "utility": ["tiel-coder"],
        "offline-provider": ["gpt-x"],
        "quiet-provider": ["gpt-y"],
        "peer": ["hal0/agent", "agent", "utility", "peer-only-model"],
    }
    engine_llm = {
        "provider": "openai",
        "base_url": "http://127.0.0.1:8080/v1",
        "model": "hal0/memory",
        "overridden": False,
        "override_file": None,
        "override_keys": [],
    }
    with (
        TestClient(app) as client,
        patch("hal0.memory.extraction_env.effective_engine_llm", return_value=engine_llm),
    ):
        r = client.get("/api/memory/graph/status")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["extraction_model"] is None
    assert body["target"] == {"kind": "slot", "model": "hal0/utility", "alias": "hal0/memory"}
    assert body["available_models"] == [
        {"id": "MiniMax-M2.1", "owned_by": "minimax"},
        {"id": "MiniMax-M2.5", "owned_by": "minimax"},
        {"id": "minimax/minimax-m3", "owned_by": "openrouter"},
        {"id": "peer-only-model", "owned_by": "peer"},
    ]
    assert body["engine_llm"] == engine_llm


def test_graph_status_warms_cold_remote_catalogs(
    stub_wrapper: StubWrapper, hal0_home: Path
) -> None:
    """The model cache is filled only by the dispatcher's cold prefetch on a
    dispatch miss, so right after a hal0-api restart every remote bucket is
    empty and the picker's Upstream models group was empty (CT105, #2926).
    The status route warms cold eligible remotes through the shared
    fetch-and-merge path, and the operator's model_filters still apply."""
    from types import SimpleNamespace

    from hal0.api.routes import memory as memory_routes
    from hal0.upstreams.filters import ModelFilters

    memory_routes._WARM_ATTEMPTS.clear()
    app = _build_app(stub_wrapper, "agent", "utility")
    app.state.upstreams = SimpleNamespace(
        list=lambda: [
            SimpleNamespace(name="minimax", kind="remote", slot_name=None, pinned=False),
            SimpleNamespace(
                name="openrouter",
                kind="remote",
                slot_name=None,
                pinned=False,
                model_filters=ModelFilters(models=("minimax/minimax-m3",)),
            ),
            SimpleNamespace(name="hermes", kind="remote", slot_name=None, pinned=True),
        ]
    )
    cache: dict[str, list[str]] = {}
    app.state.upstream_models = cache
    fetched: list[str] = []

    async def fetch_and_cache(u: Any) -> list[str]:
        fetched.append(u.name)
        cache[u.name] = {"minimax": ["MiniMax-M2.5"], "openrouter": ["minimax/minimax-m3", "x/y"]}[
            u.name
        ]
        return cache[u.name]

    app.state.fetch_and_cache = fetch_and_cache
    with (
        TestClient(app) as client,
        patch("hal0.memory.extraction_env.effective_engine_llm", return_value=_NO_ENGINE_LLM),
    ):
        body = client.get("/api/memory/graph/status").json()
    assert sorted(fetched) == ["minimax", "openrouter"]  # never the pinned agent
    assert body["available_models"] == [
        {"id": "MiniMax-M2.5", "owned_by": "minimax"},
        {"id": "minimax/minimax-m3", "owned_by": "openrouter"},
    ]


def test_graph_status_does_not_refetch_an_offline_remote_every_poll(
    stub_wrapper: StubWrapper, hal0_home: Path
) -> None:
    from types import SimpleNamespace

    from hal0.api.routes import memory as memory_routes

    memory_routes._WARM_ATTEMPTS.clear()
    app = _build_app(stub_wrapper, "agent")
    app.state.upstreams = SimpleNamespace(
        list=lambda: [SimpleNamespace(name="minimax", kind="remote", slot_name=None, pinned=False)]
    )
    app.state.upstream_models = {}
    calls: list[str] = []

    async def offline(u: Any) -> list[str]:
        calls.append(u.name)
        return []

    app.state.fetch_and_cache = offline
    with (
        TestClient(app) as client,
        patch("hal0.memory.extraction_env.effective_engine_llm", return_value=_NO_ENGINE_LLM),
    ):
        client.get("/api/memory/graph/status")
        client.get("/api/memory/graph/status")
        body = client.get("/api/memory/graph/status").json()
    assert calls == ["minimax"]  # once per 60 s, not once per poll
    assert body["available_models"] == []


def test_graph_status_route_requires_admin() -> None:
    """Warming makes outbound provider calls; the route that triggers it must
    sit behind the ADMIN tier, never OPEN or CLIENT."""
    from hal0.security.exposure import AuthClass, classify

    assert classify("GET", "/api/memory/graph/status") == AuthClass.ADMIN


def test_graph_status_without_upstreams_has_an_empty_model_list(
    client: TestClient, stub_wrapper: StubWrapper
) -> None:
    with patch(
        "hal0.memory.extraction_env.effective_engine_llm",
        return_value={
            "provider": None,
            "base_url": None,
            "model": None,
            "overridden": False,
            "override_file": None,
            "override_keys": [],
        },
    ):
        r = client.get("/api/memory/graph/status")
    body = r.json()
    assert body["available_models"] == []
    assert body["target"]["alias"] == "hal0/memory"


# ── #2919: PUT switches the engine between a local slot and an upstream model ─


def _app_with_minimax(stub_wrapper: StubWrapper) -> FastAPI:
    from types import SimpleNamespace

    app = _build_app(stub_wrapper, "agent", "utility")
    app.state.upstreams = SimpleNamespace(
        list=lambda: [SimpleNamespace(name="minimax", kind="remote", slot_name=None, pinned=False)]
    )
    app.state.upstream_models = {"minimax": ["MiniMax-M2.5", "MiniMax-M2.1"]}
    return app


_NO_ENGINE_LLM = {
    "provider": None,
    "base_url": None,
    "model": None,
    "overridden": False,
    "override_file": None,
    "override_keys": [],
    "source": "process",
}


def test_put_extraction_model_switches_to_an_upstream_without_restart(
    stub_wrapper: StubWrapper, hal0_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Picking an upstream model is a config write: the drop-in already pins
    hal0/memory, so nothing is rewritten and hindsight-api is not restarted;
    the slot throughput preflight does not run either (no slot in play)."""
    import hal0.memory.extraction_env as ee

    drop_in = tmp_path / "extraction-model.conf"
    drop_in.write_text(ee.render_drop_in(300), encoding="utf-8")
    monkeypatch.setattr(ee, "DROP_IN_PATH", drop_in)
    app = _app_with_minimax(stub_wrapper)
    with (
        TestClient(app) as client,
        patch("hal0.memory.extraction_env.apply_extraction_slot") as apply_mock,
        patch("hal0.memory.extraction_env.effective_engine_llm", return_value=_NO_ENGINE_LLM),
    ):
        r = client.put(
            "/api/memory/graph", json={"enabled": True, "extraction_model": "MiniMax-M2.5"}
        )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["extraction_model"] == "MiniMax-M2.5"
    assert body["extraction_slot"] == "utility"  # kept for the way back
    assert body["target"] == {"kind": "upstream", "model": "MiniMax-M2.5", "alias": "hal0/memory"}
    assert "propagation" not in body
    assert "throughput" not in body
    apply_mock.assert_not_called()
    assert stub_wrapper.set_calls == [(True, "utility")]


def test_put_unknown_extraction_model_rejected(stub_wrapper: StubWrapper, hal0_home: Path) -> None:
    app = _app_with_minimax(stub_wrapper)
    with TestClient(app) as client:
        r = client.put("/api/memory/graph", json={"extraction_model": "nope/unknown"})
    assert r.status_code == 422, r.text
    err = r.json()["error"]
    assert err["code"] == "config.memory_graph_model_invalid"
    assert "MiniMax-M2.5" in err["details"]["available_models"]
    assert stub_wrapper.set_calls == []


def test_put_extraction_model_accepted_when_no_catalog_is_known(
    client: TestClient, stub_wrapper: StubWrapper, hal0_home: Path
) -> None:
    """No upstreams wired (bare app) means we cannot check the id — the
    explicit operator choice stands, as it does for a slot with no slot set."""
    with patch("hal0.memory.extraction_env.effective_engine_llm", return_value=_NO_ENGINE_LLM):
        r = client.put("/api/memory/graph", json={"extraction_model": "openrouter/some-model"})
    assert r.status_code == 200, r.text
    assert r.json()["target"]["kind"] == "upstream"


def test_put_extraction_model_null_returns_to_the_slot(
    stub_wrapper: StubWrapper, hal0_home: Path
) -> None:
    app = _app_with_minimax(stub_wrapper)
    with (
        TestClient(app) as client,
        patch("hal0.memory.extraction_env.effective_engine_llm", return_value=_NO_ENGINE_LLM),
    ):
        r1 = client.put("/api/memory/graph", json={"extraction_model": "MiniMax-M2.1"})
        assert r1.json()["target"]["kind"] == "upstream"
        r2 = client.put("/api/memory/graph", json={"extraction_model": None})
    assert r2.status_code == 200, r2.text
    body = r2.json()
    assert body["extraction_model"] is None
    assert body["target"] == {"kind": "slot", "model": "hal0/utility", "alias": "hal0/memory"}


def test_put_reconciles_old_slot_drop_in_to_the_memory_alias(
    client: TestClient,
    stub_wrapper: StubWrapper,
    hal0_home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A box upgraded from the slot-carrying drop-in still has hal0/utility on
    disk; the first enabled PUT rewrites it (once) so the engine starts
    calling hal0/memory."""
    import hal0.memory.extraction_env as ee

    drop_in = tmp_path / "extraction-model.conf"
    drop_in.write_text(
        ee.render_drop_in(300).replace("hal0/memory", "hal0/utility"), encoding="utf-8"
    )
    monkeypatch.setattr(ee, "DROP_IN_PATH", drop_in)
    with (
        patch("hal0.memory.extraction_env.apply_extraction_slot") as apply_mock,
        patch("hal0.memory.extraction_env.effective_engine_llm", return_value=_NO_ENGINE_LLM),
    ):
        apply_mock.return_value = {
            "slot": "utility",
            "model": "hal0/memory",
            "written": True,
            "error": None,
        }
        r = client.put("/api/memory/graph", json={"enabled": True})
    assert r.status_code == 200, r.text
    assert r.json()["propagation"]["written"] is True
    apply_mock.assert_called_once_with("utility", timeout_s=300, limits=ExtractionLimits())


def test_put_model_change_does_not_propagate_when_drop_in_is_current(
    stub_wrapper: StubWrapper, hal0_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hal0.memory.extraction_env as ee

    drop_in = tmp_path / "extraction-model.conf"
    drop_in.write_text(ee.render_drop_in(300), encoding="utf-8")
    monkeypatch.setattr(ee, "DROP_IN_PATH", drop_in)
    app = _app_with_minimax(stub_wrapper)
    with (
        TestClient(app) as client,
        patch("hal0.memory.extraction_env.apply_extraction_slot") as apply_mock,
        patch("hal0.memory.extraction_env.effective_engine_llm", return_value=_NO_ENGINE_LLM),
    ):
        client.put("/api/memory/graph", json={"enabled": True})
        r = client.put("/api/memory/graph", json={"extraction_model": "MiniMax-M2.5"})
        r3 = client.put("/api/memory/graph", json={"extraction_model": None})
    assert r.status_code == 200 and r3.status_code == 200
    apply_mock.assert_not_called()


def test_put_enable_with_valid_slot(
    client: TestClient, stub_wrapper: StubWrapper, hal0_home: Path
) -> None:
    with patch("hal0.memory.extraction_env.apply_extraction_slot") as apply_mock:
        apply_mock.return_value = {"slot": "agent", "written": True, "error": None}
        r = client.put(
            "/api/memory/graph",
            json={"enabled": True, "extraction_slot": "agent"},
        )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["enabled"] is True
    assert body["extraction_slot"] == "agent"
    # The wrapper was flipped on with the new slot.
    assert stub_wrapper.set_calls == [(True, "agent")]
    # #2919: the drop-in pins hal0/memory whatever the slot, and hal0's /v1
    # resolves the alias per call — a slot change alone never restarts the
    # engine. (Reviewer finding I3: the restart cost ~60 s and did nothing.)
    assert "propagation" not in body
    apply_mock.assert_not_called()
    assert body["target"] == {"kind": "slot", "model": "hal0/agent", "alias": "hal0/memory"}


def test_put_persists_hal0_toml_before_propagating(
    client: TestClient, stub_wrapper: StubWrapper, hal0_home: Path
) -> None:
    """#1641 review: the propagation awaits a ~60s restart, and cancelling that
    await (client disconnect) does NOT stop the worker thread. If the save ran
    afterwards, the daemon could end up on the new slot while hal0.toml still
    held the old one. Persist first — the propagation is the best-effort half."""
    from hal0.config import paths as config_paths

    def _record(*_a: object, **_k: object) -> dict[str, object]:
        # Called from the thread hop: hal0.toml must ALREADY carry the new
        # value. (#2919: a slot change no longer propagates; the timeout does.)
        assert "llm_timeout_s = 600" in config_paths.hal0_toml().read_text()
        return {"slot": "agent", "written": True, "error": None}

    with patch("hal0.memory.extraction_env.apply_extraction_slot", side_effect=_record):
        r = client.put(
            "/api/memory/graph",
            json={"enabled": True, "extraction_slot": "agent", "llm_timeout_s": 600},
        )

    assert r.status_code == 200, r.text
    assert r.json()["propagation"]["written"] is True


async def test_propagate_shielded_does_not_resolve_until_worker_finishes() -> None:
    """#1682 review: cancelling the request that's awaiting propagation must
    not let this coroutine (and therefore the caller's HAL0_TOML_LOCK
    critical section) resolve while apply_extraction_slot's worker thread —
    which asyncio cannot actually stop once it's running — is still live.
    Otherwise a second PUT can persist + propagate a different slot while
    the orphaned worker later clobbers the drop-in back to the first one."""
    worker_started = threading.Event()
    release_worker = threading.Event()
    order: list[str] = []

    def _slow_apply(slot: str, *, timeout_s: int, limits: Any = None) -> dict[str, Any]:
        worker_started.set()
        assert release_worker.wait(timeout=5), "test bug: never released"
        order.append("worker_done")
        return {"slot": slot, "written": True, "error": None}

    with patch("hal0.memory.extraction_env.apply_extraction_slot", side_effect=_slow_apply):
        task = asyncio.ensure_future(memory_routes._propagate_shielded("agent", 300))
        await asyncio.get_running_loop().run_in_executor(None, worker_started.wait, 5)
        task.cancel()

        # Cancellation was requested a while ago, but the worker is still
        # blocked — a naive `await asyncio.to_thread(...)` would already have
        # raised CancelledError by now regardless of the worker's state.
        # The shielded helper must NOT have resolved yet.
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), timeout=0.2)
        assert order == []

        release_worker.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        # The helper only raised CancelledError AFTER the worker actually
        # finished — the lock-holding caller never sees an early release.
        assert order == ["worker_done"]


async def test_propagate_shielded_survives_a_second_cancellation() -> None:
    """#1717 review: a second cancellation arriving while we're already
    waiting out the first (request timeout, then server shutdown) must not
    re-propagate early either — an unshielded ``await task`` in the cleanup
    path would exit (and release HAL0_TOML_LOCK) exactly like the bug this
    helper exists to close, just one cancellation later."""
    worker_started = threading.Event()
    release_worker = threading.Event()
    order: list[str] = []

    def _slow_apply(slot: str, *, timeout_s: int, limits: Any = None) -> dict[str, Any]:
        worker_started.set()
        assert release_worker.wait(timeout=5), "test bug: never released"
        order.append("worker_done")
        return {"slot": slot, "written": True, "error": None}

    with patch("hal0.memory.extraction_env.apply_extraction_slot", side_effect=_slow_apply):
        task = asyncio.ensure_future(memory_routes._propagate_shielded("agent", 300))
        await asyncio.get_running_loop().run_in_executor(None, worker_started.wait, 5)

        task.cancel()
        await asyncio.sleep(0)  # let the first cancellation reach the shield
        task.cancel()  # a second cancellation, while still cleaning up from the first

        # Worker is still blocked — even with two cancellations queued, the
        # helper must not have resolved.
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), timeout=0.2)
        assert order == []

        release_worker.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert order == ["worker_done"]


# ── #1834: extraction limits ─────────────────────────────────────────────────


def test_graph_status_echoes_the_extraction_limits(
    client: TestClient, stub_wrapper: StubWrapper
) -> None:
    body = client.get("/api/memory/graph/status").json()
    assert body["extraction_limits"] == {
        "max_concurrent": 1,
        "max_tokens": 16384,
        "llm_retries": 1,
        "task_retries": 2,
        "retry_backoff_s": 120,
        "worker_slots": 4,
        "retain_reserved_slots": 1,
        "consolidation_reserved_slots": 2,
        "refresh_reserved_slots": 0,
    }


def test_put_limits_change_propagates_with_the_new_limits(
    client: TestClient, stub_wrapper: StubWrapper, hal0_home: Path
) -> None:
    """Changing a limit alone (slot and timeout untouched) must still rewrite
    the drop-in and restart the daemon, with the limits threaded through."""
    from hal0.memory.extraction_env import ExtractionLimits

    with patch("hal0.memory.extraction_env.apply_extraction_slot") as apply_mock:
        apply_mock.return_value = {"slot": "utility", "written": True, "error": None}
        r = client.put(
            "/api/memory/graph",
            json={"extraction_max_concurrent": 2, "extraction_max_tokens": 6000},
        )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["extraction_max_concurrent"] == 2
    assert body["extraction_max_tokens"] == 6000
    assert body["propagation"]["written"] is True
    apply_mock.assert_called_once_with(
        "utility",
        timeout_s=300,
        limits=ExtractionLimits(max_concurrent=2, max_tokens=6000),
    )
    # ...and persisted.
    assert client.get("/api/memory/graph/status").json()["extraction_limits"]["max_tokens"] == 6000


# ── #3347: concurrency held to the extraction slot's --parallel ──────────────


def test_graph_status_reports_the_slot_parallel_and_the_clamped_limits(
    client: TestClient, hal0_home: Path
) -> None:
    with patch("hal0.memory.extraction_env.apply_extraction_slot") as apply_mock:
        apply_mock.return_value = {"slot": "utility", "written": True, "error": None}
        client.put("/api/memory/graph", json={"extraction_max_concurrent": 8})
    with patch("hal0.memory.extraction_env.extraction_slot_parallel", return_value=2):
        body = client.get("/api/memory/graph/status").json()
    assert body["extraction_slot_parallel"] == 2
    # The recorded value stays what the operator asked for...
    assert body["extraction_limits"]["max_concurrent"] == 8
    # ...the rendered one is held to the slot.
    assert body["effective_extraction_limits"]["max_concurrent"] == 2
    assert "--parallel 2" in body["concurrency_warning"]


def test_graph_status_has_no_warning_when_the_slot_parallel_is_unknown(client: TestClient) -> None:
    body = client.get("/api/memory/graph/status").json()
    assert body["extraction_slot_parallel"] is None
    assert body["concurrency_warning"] is None
    assert body["effective_extraction_limits"] == body["extraction_limits"]


def test_put_renders_the_clamped_concurrency_and_warns(
    client: TestClient, stub_wrapper: StubWrapper, hal0_home: Path
) -> None:
    """hal0.toml records 8; the drop-in is written with the slot's 2, and the
    response says why."""
    with (
        patch("hal0.memory.extraction_env.extraction_slot_parallel", return_value=2),
        patch("hal0.memory.extraction_env.apply_extraction_slot") as apply_mock,
    ):
        apply_mock.return_value = {"slot": "utility", "written": True, "error": None}
        r = client.put("/api/memory/graph", json={"extraction_max_concurrent": 8})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["extraction_max_concurrent"] == 8
    apply_mock.assert_called_once_with(
        "utility", timeout_s=300, limits=ExtractionLimits(max_concurrent=2)
    )
    assert any("--parallel 2" in w for w in body["warnings"])


def test_put_repairs_a_drop_in_that_a_slot_parallel_change_made_stale(
    client: TestClient, stub_wrapper: StubWrapper, hal0_home: Path, current_drop_in: Path
) -> None:
    """Nothing in the PUT changed a limit, but the slot now serves fewer
    sequences than the drop-in on disk assumes: the next PUT rewrites it."""
    import hal0.memory.extraction_env as ee

    with patch("hal0.memory.extraction_env.apply_extraction_slot") as apply_mock:
        apply_mock.return_value = {"slot": "utility", "written": True, "error": None}
        client.put("/api/memory/graph", json={"extraction_max_concurrent": 4})
    current_drop_in.write_text(
        ee.render_drop_in(300, limits=ExtractionLimits(max_concurrent=4)), encoding="utf-8"
    )
    with (
        patch("hal0.memory.extraction_env.extraction_slot_parallel", return_value=2),
        patch("hal0.memory.extraction_env.apply_extraction_slot") as apply_mock,
    ):
        apply_mock.return_value = {"slot": "utility", "written": True, "error": None}
        r = client.put("/api/memory/graph", json={"enabled": False})
    assert r.status_code == 200, r.text
    apply_mock.assert_called_once_with(
        "utility", timeout_s=300, limits=ExtractionLimits(max_concurrent=2)
    )


def test_put_out_of_range_limit_is_rejected_before_anything_changes(
    client: TestClient, stub_wrapper: StubWrapper
) -> None:
    with patch("hal0.memory.extraction_env.apply_extraction_slot") as apply_mock:
        r = client.put("/api/memory/graph", json={"extraction_max_tokens": 1000})
    assert r.status_code == 400, r.text
    assert "extraction_max_tokens" in r.text
    apply_mock.assert_not_called()
    assert stub_wrapper.set_calls == []


# ── #3700: worker-slot reservations ──────────────────────────────────────────


def test_put_reservation_change_propagates_with_the_new_reservations(
    client: TestClient, stub_wrapper: StubWrapper, hal0_home: Path
) -> None:
    with patch("hal0.memory.extraction_env.apply_extraction_slot") as apply_mock:
        apply_mock.return_value = {"slot": "utility", "written": True, "error": None}
        r = client.put(
            "/api/memory/graph",
            json={
                "extraction_worker_slots": 6,
                "retain_reserved_slots": 2,
                "refresh_reserved_slots": 1,
            },
        )
    assert r.status_code == 200, r.text
    apply_mock.assert_called_once_with(
        "utility",
        timeout_s=300,
        limits=ExtractionLimits(worker_slots=6, retain_reserved_slots=2, refresh_reserved_slots=1),
    )
    limits = client.get("/api/memory/graph/status").json()["extraction_limits"]
    assert (limits["retain_reserved_slots"], limits["refresh_reserved_slots"]) == (2, 1)


def test_put_lowering_the_slots_below_the_reservations_is_refused(
    client: TestClient, stub_wrapper: StubWrapper
) -> None:
    """The PUT merges onto the stored section, so 3 slots against the stored
    retain 1 + consolidation 2 leaves no shared slot: 400, nothing applied."""
    with patch("hal0.memory.extraction_env.apply_extraction_slot") as apply_mock:
        r = client.put("/api/memory/graph", json={"extraction_worker_slots": 3})
    assert r.status_code == 400, r.text
    assert "leave no shared slot" in r.text
    apply_mock.assert_not_called()
    assert stub_wrapper.set_calls == []


def test_put_enable_with_unknown_slot_rejected(
    client: TestClient, stub_wrapper: StubWrapper, hal0_home: Path
) -> None:
    # ADR-0023 — extraction_slot must name an enabled llm slot. An unknown slot
    # is rejected (422) and the gate stays off.
    r = client.put(
        "/api/memory/graph",
        json={"enabled": True, "extraction_slot": "does-not-exist"},
    )
    assert r.status_code == 422, r.text
    assert r.json()["error"]["code"] == "config.memory_graph_slot_invalid"
    assert stub_wrapper.set_calls == []
    assert stub_wrapper.enabled is False


def test_put_enable_without_slot_change_keeps_default(
    client: TestClient, stub_wrapper: StubWrapper, hal0_home: Path
) -> None:
    # Flipping enabled with no extraction_slot keeps the default (utility) and
    # does NOT trigger propagation when the on-disk drop-in already matches
    # (nothing to reconcile).
    with patch("hal0.memory.extraction_env.drop_in_matches", return_value=True):
        r = client.put("/api/memory/graph", json={"enabled": True})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["enabled"] is True
    assert body["extraction_slot"] == "utility"
    assert "propagation" not in body
    assert stub_wrapper.set_calls == [(True, "utility")]


def test_put_reconciles_when_toml_matches_but_drop_in_does_not(
    client: TestClient, stub_wrapper: StubWrapper, hal0_home: Path
) -> None:
    """#1682 review: a host bitten by the pre-seam write bug (or any other
    silent failure) can already have hal0.toml recording this exact slot
    while hindsight-api's drop-in was never actually written. Re-requesting
    the SAME (unchanged) slot must still propagate instead of no-op'ing on
    config equality."""
    with (
        patch("hal0.memory.extraction_env.drop_in_matches", return_value=False),
        patch("hal0.memory.extraction_env.apply_extraction_slot") as apply_mock,
    ):
        apply_mock.return_value = {"slot": "utility", "written": True, "error": None}
        # No extraction_slot in the body — merges to the existing default
        # (utility), so hal0.toml's value does not change.
        r = client.put("/api/memory/graph", json={"enabled": True})

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["extraction_slot"] == "utility"
    assert body["propagation"]["written"] is True
    apply_mock.assert_called_once_with("utility", timeout_s=300, limits=ExtractionLimits())


def test_put_reconciles_drift_even_when_the_slot_is_unavailable(
    stub_wrapper: StubWrapper, hal0_home: Path
) -> None:
    """#1717 used to skip reconciliation when the (unchanged) slot could not
    be verified, because the drop-in named that slot and a restart could pin
    the engine to a broken lane. Since #2919 the drop-in pins hal0/memory and
    the slot is resolved per call, so a stale drop-in is repaired whatever the
    slot set looks like — otherwise a box with a disabled utility slot (the
    fresh-install shape) could never move its engine to an upstream model
    (reviewer finding C2)."""
    app = _build_app(stub_wrapper, "agent")  # "utility" not available
    with (
        TestClient(app) as client,
        patch("hal0.memory.extraction_env.drop_in_matches", return_value=False),
        patch("hal0.memory.extraction_env.apply_extraction_slot") as apply_mock,
    ):
        apply_mock.return_value = {
            "slot": "utility",
            "model": "hal0/memory",
            "written": True,
            "error": None,
        }
        r = client.put("/api/memory/graph", json={"enabled": True})

    assert r.status_code == 200, r.text
    assert r.json()["propagation"]["written"] is True
    apply_mock.assert_called_once_with("utility", timeout_s=300, limits=ExtractionLimits())
    assert stub_wrapper.set_calls == [(True, "utility")]


def test_put_reconciles_drift_when_no_slots_are_known(
    stub_wrapper: StubWrapper, hal0_home: Path
) -> None:
    app = _build_app(stub_wrapper)  # no slot_manager at all
    with (
        TestClient(app) as client,
        patch("hal0.memory.extraction_env.drop_in_matches", return_value=False),
        patch("hal0.memory.extraction_env.apply_extraction_slot") as apply_mock,
    ):
        apply_mock.return_value = {
            "slot": "utility",
            "model": "hal0/memory",
            "written": True,
            "error": None,
        }
        r = client.put("/api/memory/graph", json={"enabled": True})

    assert r.status_code == 200, r.text
    apply_mock.assert_called_once()


def test_put_reconciles_drift_with_the_gate_off_for_an_upstream_target(
    stub_wrapper: StubWrapper, hal0_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate is informational — the engine extracts either way — so picking
    an upstream model on Settings → Data → Memory with the gate off must still
    repoint an engine whose drop-in (or base unit) pins hal0/utility, else the
    status says "upstream" while the engine keeps calling the slot (C2)."""
    import hal0.memory.extraction_env as ee

    drop_in = tmp_path / "extraction-model.conf"
    drop_in.write_text(
        ee.render_drop_in(300).replace("hal0/memory", "hal0/utility"), encoding="utf-8"
    )
    monkeypatch.setattr(ee, "DROP_IN_PATH", drop_in)
    app = _app_with_minimax(stub_wrapper)
    with (
        TestClient(app) as client,
        patch("hal0.memory.extraction_env.apply_extraction_slot") as apply_mock,
        patch("hal0.memory.extraction_env.effective_engine_llm", return_value=_NO_ENGINE_LLM),
    ):
        apply_mock.return_value = {
            "slot": "utility",
            "model": "hal0/memory",
            "written": True,
            "error": None,
        }
        r = client.put("/api/memory/graph", json={"extraction_model": "MiniMax-M2.5"})

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["enabled"] is False
    assert body["target"]["kind"] == "upstream"
    assert body["propagation"]["written"] is True
    apply_mock.assert_called_once()


def test_put_reconciles_a_missing_drop_in_for_an_upstream_target(
    stub_wrapper: StubWrapper, hal0_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No drop-in at all (an older base unit's hal0/utility in force) + gate on
    + the configured slot not even enabled: still written once (C2)."""
    import hal0.memory.extraction_env as ee

    monkeypatch.setattr(ee, "DROP_IN_PATH", tmp_path / "never-written.conf")
    from types import SimpleNamespace

    app = _build_app(stub_wrapper, "agent")  # utility not enabled
    app.state.upstreams = SimpleNamespace(
        list=lambda: [SimpleNamespace(name="minimax", kind="remote", slot_name=None, pinned=False)]
    )
    app.state.upstream_models = {"minimax": ["MiniMax-M2.5"]}
    with (
        TestClient(app) as client,
        patch("hal0.memory.extraction_env.apply_extraction_slot") as apply_mock,
        patch("hal0.memory.extraction_env.effective_engine_llm", return_value=_NO_ENGINE_LLM),
    ):
        apply_mock.return_value = {
            "slot": "utility",
            "model": "hal0/memory",
            "written": True,
            "error": None,
        }
        r = client.put(
            "/api/memory/graph", json={"enabled": True, "extraction_model": "MiniMax-M2.5"}
        )

    assert r.status_code == 200, r.text
    apply_mock.assert_called_once()


def test_put_disable_succeeds_despite_a_stale_unavailable_configured_slot(
    stub_wrapper: StubWrapper, hal0_home: Path
) -> None:
    """#1717 review: `hal0 memory graph disable` sends only
    {"enabled": false}. Disabling must always succeed — including when the
    configured extraction slot has since been deleted/disabled and the
    drop-in is also stale — because disabling doesn't need the (unchanged,
    now-irrelevant) slot to be valid. Since #2919 a stale drop-in is repaired
    on any PUT (it no longer names the slot), so the repair is attempted here
    too, but it is best-effort: its failure never blocks the disable."""
    app = _build_app(stub_wrapper, "agent")  # "utility" not available
    with (
        TestClient(app) as client,
        patch("hal0.memory.extraction_env.drop_in_matches", return_value=False),
        patch("hal0.memory.extraction_env.apply_extraction_slot") as apply_mock,
    ):
        apply_mock.return_value = {
            "slot": "utility",
            "model": "hal0/memory",
            "written": False,
            "error": "seam: EPERM",
        }
        r = client.put("/api/memory/graph", json={"enabled": False})

    assert r.status_code == 200, r.text
    assert r.json()["propagation"]["error"] == "seam: EPERM"
    assert stub_wrapper.set_calls == [(False, "utility")]


def test_put_disable_idempotent(client: TestClient, stub_wrapper: StubWrapper) -> None:
    r = client.put("/api/memory/graph", json={"enabled": False})
    assert r.status_code == 200
    assert r.json()["enabled"] is False


def test_put_bad_slot_name_returns_400(client: TestClient, stub_wrapper: StubWrapper) -> None:
    # Grammar failure (uppercase) is a schema error → 400, distinct from the
    # 422 "valid name but not a live slot" case above.
    r = client.put("/api/memory/graph", json={"extraction_slot": "BadName"})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "config.memory_graph_invalid"


class _HindsightyWrapper(StubWrapper):
    """Wrapper that also exposes a hindsight_client, so graph/status can
    aggregate real per-bank extraction counters (#1025)."""

    def __init__(self, stats_by_bank: dict[str, Any]) -> None:
        super().__init__()
        self._stats = stats_by_bank
        parent = self

        class _Client:
            async def request_json(self, method: str, path: str) -> Any:
                if path.startswith("/v1/default/banks?") or path == "/v1/default/banks":
                    # 0.9.x paginates (limit/offset); this 0.8.x-shaped reply
                    # has no `total`, so the route stops after one page.
                    return {"banks": [{"bank_id": b} for b in parent._stats]}
                for bank, stats in parent._stats.items():
                    if path == f"/v1/default/banks/{bank}/stats":
                        return stats
                raise AssertionError(f"unexpected path {path}")

        self.hindsight_client = _Client()


def test_graph_status_aggregates_real_counters_from_hindsight(hal0_home: Path) -> None:
    # #1025: graph/status must reflect ACTUAL extraction activity read back from
    # Hindsight per-bank /stats, not the provider's 0/None placeholders.
    wrapper = _HindsightyWrapper(
        {
            "shared": {
                "operations_by_status": {"completed": 3, "processing": 1, "failed": 0},
                "pending_operations": 2,
                "failed_operations": 1,
                "last_consolidated_at": "2026-07-04T01:00:00Z",
            },
            "private__hermes": {
                "operations_by_status": {"completed": 5},
                "last_consolidated_at": "2026-07-04T02:00:00Z",
            },
        }
    )
    app = _build_app(wrapper, "utility")
    with TestClient(app) as c:
        body = c.get("/api/memory/graph/status").json()
    assert body["builds_ok"] == 8  # 3 + 5 completed
    assert body["in_flight"] == 3  # 2 pending + 1 processing
    assert body["errors"] == 1  # failed_operations on shared
    assert body["failed_by_bank"] == {"shared": 1}  # #3241: only failing banks
    assert body["last_built_at"] == "2026-07-04T02:00:00Z"  # newest across banks


def test_graph_status_names_each_failing_bank(hal0_home: Path) -> None:
    # #3241: the summed `errors` stays, and `failed_by_bank` names the banks.
    wrapper = _HindsightyWrapper(
        {
            "shared": {"operations_by_status": {"completed": 2}},
            "agent__coder": {"failed_operations": 7227},
            "private__hermes": {"operations_by_status": {"failed": 3}},
        }
    )
    app = _build_app(wrapper, "utility")
    with TestClient(app) as c:
        body = c.get("/api/memory/graph/status").json()
    assert body["errors"] == 7230
    assert body["failed_by_bank"] == {"agent__coder": 7227, "private__hermes": 3}


def test_status_unavailable_when_no_wrapper(
    hal0_home: Path,
) -> None:
    app = FastAPI()
    error_codes.install(app)
    app.include_router(memory_routes.router, prefix="/api/memory", tags=["memory"])
    app.state.memory_provider = None
    app.state.slot_manager = None
    with TestClient(app) as c:
        r = c.get("/api/memory/graph/status")
        assert r.status_code == 503
        assert r.json()["error"]["code"] == "memory.unavailable"


# ── POST /api/memory/graph/retry ─────────────────────────────────────────────


class _RetryWrapper(StubWrapper):
    """Wrapper exposing a hindsight_client that serves a (single-page) operations
    ledger and records retry POSTs, so we can drive ``POST /graph/retry``."""

    def __init__(self, ops_by_bank: dict[str, list[dict[str, Any]]]) -> None:
        super().__init__()
        self._ops = ops_by_bank
        self.retried: list[str] = []
        parent = self

        class _Client:
            async def request_json(self, method: str, path: str) -> Any:
                if method == "GET" and (
                    path.startswith("/v1/default/banks?") or path == "/v1/default/banks"
                ):
                    return {"banks": [{"bank_id": b} for b in parent._ops]}
                for bank, ops in parent._ops.items():
                    if method == "GET" and path.startswith(f"/v1/default/banks/{bank}/operations?"):
                        # A page shorter than the limit ends the walk, so return
                        # the whole ledger on offset 0 and nothing after.
                        return {"operations": ops if "offset=0" in path else []}
                    prefix = f"/v1/default/banks/{bank}/operations/"
                    if method == "POST" and path.startswith(prefix) and path.endswith("/retry"):
                        op_id = path[len(prefix) : -len("/retry")]
                        parent.retried.append(op_id)
                        return {"success": True, "operation_id": op_id}
                raise AssertionError(f"unexpected {method} {path}")

        self.hindsight_client = _Client()


def test_retry_failed_requeues_only_failed_ops(hal0_home: Path) -> None:
    # Only ``failed`` ops are requeued; completed/processing are left alone.
    wrapper = _RetryWrapper(
        {
            "shared": [
                {"id": "a", "status": "failed"},
                {"id": "b", "status": "completed"},
                {"id": "c", "status": "failed"},
            ],
            "private__hermes": [
                {"id": "d", "status": "failed"},
                {"id": "e", "status": "processing"},
            ],
        }
    )
    app = _build_app(wrapper, "utility")
    with TestClient(app) as c:
        r = c.post("/api/memory/graph/retry")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["queued"] == 3  # a, c, d
    assert body["skipped"] == 0
    assert set(wrapper.retried) == {"a", "c", "d"}
    assert body["banks"]["shared"]["queued"] == 2
    assert body["banks"]["private__hermes"]["queued"] == 1
    assert body["banks"]["private__hermes"]["failed"] == 1


def test_retry_failed_noop_when_ledger_clean(hal0_home: Path) -> None:
    wrapper = _RetryWrapper({"shared": [{"id": "x", "status": "completed"}]})
    app = _build_app(wrapper, "utility")
    with TestClient(app) as c:
        r = c.post("/api/memory/graph/retry")
    assert r.status_code == 200
    assert r.json()["queued"] == 0
    assert wrapper.retried == []


def test_retry_failed_unavailable_without_hindsight_client(hal0_home: Path) -> None:
    # Provider present but no hindsight_client → 503 (can't reach the ledger).
    app = _build_app(StubWrapper(), "utility")
    with TestClient(app) as c:
        r = c.post("/api/memory/graph/retry")
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "memory.unavailable"


@pytest.mark.parametrize(
    ("slot", "model", "bound", "expected"),
    [
        ("memory", None, False, "shared"),
        ("memory", None, True, "dedicated"),
        ("agent", None, True, "shared"),
        ("utility", None, True, "custom"),
        ("other", None, False, "custom"),
        ("memory", "vendor/model", True, "custom"),
    ],
)
def test_mode_follows_configuration_and_binding_not_readiness(
    hal0_home: Path, slot: str, model: str | None, bound: bool, expected: str
) -> None:
    config = {"memory": {"graph": {"extraction_slot": slot}}}
    if model:
        config["memory"]["graph"]["extraction_model"] = model
    (hal0_home / "etc" / "hal0" / "hal0.toml").write_text(tomli_w.dumps(config))
    app = _build_app(StubWrapper(extraction_slot=slot), "agent")
    app.state.slot_manager.iter_configs.return_value.append(
        {"name": "memory", "type": "llm", "model": {"default": "memory-model" if bound else ""}}
    )
    # No live/ready slot or upstream catalog: a cold binding is still dedicated.
    with TestClient(app) as client:
        status = client.get("/api/memory/graph/status")
    assert status.status_code == 200
    assert status.json()["mode"] == expected
    if slot == "memory" and not model and not bound:
        # #4591: an empty memory slot waits; the agent's model does not stand in.
        assert status.json()["slot_resolves"] is False
        assert status.json()["served_by"] is None


def _status_for(
    stub_wrapper: StubWrapper, slots: list[tuple[str, bool]], extraction_slot: str = "memory"
) -> dict[str, Any]:
    """Graph status with ``slots`` as ``(name, model_bound)`` in config order."""
    stub_wrapper.extraction_slot = extraction_slot
    app = _build_app(stub_wrapper, "placeholder")
    app.state.slot_manager.iter_configs.return_value = [
        {"name": n, "type": "llm", "enabled": True, "model_id": f"model-{n}" if bound else ""}
        for n, bound in slots
    ]
    with TestClient(app) as c:
        return c.get("/api/memory/graph/status").json()


def test_graph_status_waits_when_only_other_slots_are_bound(
    stub_wrapper: StubWrapper, hal0_home: Path
) -> None:
    """#4591: memory model-less means waiting, whatever else is bound."""
    for slots in (
        [("memory", False), ("agent", False), ("brain", True)],
        [("utility", True), ("brain", True)],
        [("brain", True), ("agent", True)],
        [("memory", False), ("agent", True)],
    ):
        body = _status_for(stub_wrapper, slots)
        assert body["slot_resolves"] is False
        assert body["served_by"] is None


def test_graph_status_bound_memory_slot_is_unchanged(
    stub_wrapper: StubWrapper, hal0_home: Path
) -> None:
    body = _status_for(stub_wrapper, [("agent", True), ("memory", True)])
    assert body["slot_resolves"] is True
    assert body["served_by"] == "memory"


def test_graph_status_explicit_slot_still_falls_back_to_the_agent(
    stub_wrapper: StubWrapper, hal0_home: Path
) -> None:
    body = _status_for(stub_wrapper, [("agent", True), ("brain", False)], extraction_slot="brain")
    assert body["served_by"] == "agent"


def test_graph_status_unresolved_when_nothing_is_bound(
    stub_wrapper: StubWrapper, hal0_home: Path
) -> None:
    body = _status_for(stub_wrapper, [("memory", False), ("agent", False)])
    assert body["slot_resolves"] is False
    assert body["served_by"] is None


@pytest.mark.parametrize(
    ("slots", "helper", "serving", "reason"),
    [
        ({"agent": 65536}, "", "waiting", "waiting for a memory model"),
        ({"agent": 65536, "utility": 32768}, "", "utility", "helper slot"),
        ({"agent": 65536, "memory": 32768, "utility": 32768}, "", "memory", "memory slot"),
        ({"agent": 65536, "utility": 4096}, "", "waiting", "window too small"),
    ],
)
def test_graph_status_says_which_slot_serves_extraction_and_why(
    stub_wrapper: StubWrapper,
    hal0_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    slots: dict[str, int],
    helper: str,
    serving: str,
    reason: str,
) -> None:
    from hal0.config.schema import AgentsConfig, Hal0Config, MemoryConfig, MemoryGraphConfig

    app = _build_app(stub_wrapper)
    mgr = MagicMock()
    mgr.iter_configs = AsyncMock(
        return_value=[
            {
                "name": n,
                "type": "llm",
                "enabled": True,
                "model_id": f"model-{n}",
                "context_length": ctx,
            }
            for n, ctx in slots.items()
        ]
    )
    monkeypatch.setattr(
        "hal0.providers.container.slot_effective_context",
        lambda cfg, registry=None: (cfg.get("context_length"), "test"),
    )
    app.state.slot_manager = mgr
    app.state.hal0_config = Hal0Config(
        memory=MemoryConfig(graph=MemoryGraphConfig(extraction_slot="memory")),
        agents=AgentsConfig(helper_slot=helper),
    )
    with TestClient(app) as c:
        body = c.get("/api/memory/graph/status").json()
    assert body["extraction_serving"] == serving
    assert reason in body["extraction_reason"]
