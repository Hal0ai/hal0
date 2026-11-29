"""A store change and the store's other writers keep out of each other's way (#3987).

A change of ``[models].store`` moves every model. While it runs, every route that
writes in the store refuses; a change does not start while such a request is still
running or while the image editor is up. A move where only some entries move says so,
and a move that a stop cut off finishes when it is run again. Every wait is bounded:
if the code regresses, a test fails in seconds instead of hanging.
"""

from __future__ import annotations

import asyncio
import errno
import os
import threading
import tomllib
from collections.abc import Iterable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import hal0.services.models_service as models_service
from hal0.api import create_app
from hal0.config import paths as cfg_paths
from hal0.registry import model_store
from hal0.registry.store import ModelRegistry
from hal0.slots.state import SlotState

# The longest any test waits on the code under test.
_BOUND_S = 5.0

_STORE = "/api/settings/models/store"
_RUNNING = "models.store_migration_running"
_BUSY = "models.store_busy"


@pytest.fixture(autouse=True)
def _no_chat_template_seed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the lifespan's chat-template seed out of the default store."""
    monkeypatch.setattr("hal0.templates.seed_chat_templates", lambda: None)


def _seed_default_store(*names: str) -> Path:
    """Put one fake model per name in the default store, so a change of store must move them."""
    store = cfg_paths.models_dir()
    for name in names or ("Model",):
        (store / name).mkdir(parents=True, exist_ok=True)
        (store / name / "x.gguf").write_bytes(b"x" * 1024)
    return store


def _asgi_client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")


def _configured_store() -> str | None:
    toml = cfg_paths.hal0_toml()
    if not toml.exists():
        return None
    return tomllib.loads(toml.read_text(encoding="utf-8")).get("models", {}).get("store")


# ── Every writer refuses while a change holds the store ───────────────────

_WRITERS: list[tuple[str, str, Any]] = [
    ("POST", "/api/install/apply", {"tier": "hal0-Default"}),
    ("POST", "/api/install/apply-selections", {"slots": []}),
    ("PUT", "/api/settings", {"models": {"store": "/srv/elsewhere"}}),
    ("PUT", "/api/config/models", {}),
    ("POST", "/api/chat-templates", {"id": "custom", "content": "{{ messages }}"}),
    ("POST", "/api/models/scan", {}),
    ("POST", "/api/models/add-from-path", {"path": "/srv/models/x.gguf"}),
    ("POST", "/api/models", {"id": "new-model"}),
    ("PUT", "/api/models/some-model", {}),
    ("DELETE", "/api/models/some-model/draft", None),
    ("DELETE", "/api/models/some-model", None),
    ("DELETE", "/api/slots/flm/models/gemma3:1b", None),
    ("DELETE", "/api/comfyui/models/sdxl-lightning", None),
    ("DELETE", "/api/comfyui/files/checkpoints/x.safetensors", None),
]


@pytest.mark.parametrize(
    ("method", "path", "body"), _WRITERS, ids=[f"{m} {p}" for m, p, _ in _WRITERS]
)
def test_every_writer_of_the_store_is_refused_while_a_change_runs(
    client: TestClient, method: str, path: str, body: Any
) -> None:
    model_store.begin_store_change(source="/srv/old-store", target="/srv/new-store")

    r = client.request(method, path, json=body)

    assert r.status_code == 409, r.text
    assert r.json()["error"]["code"] == _RUNNING
    assert r.json()["error"]["details"] == {"source": "/srv/old-store", "target": "/srv/new-store"}


def test_a_refused_model_delete_is_recorded_like_any_other(client: TestClient) -> None:
    model_store.begin_store_change(source="/srv/old-store", target="/srv/new-store")

    r = client.delete("/api/models/some-model")

    assert r.status_code == 409, r.text
    rows = client.get("/api/activity", params={"action": "model.delete"}).json()["records"]
    assert rows, "expected a model.delete audit row"
    assert rows[0]["target"] == "some-model"
    assert rows[0]["outcome"] == "error"


def test_the_writers_hold_is_released_when_each_request_ends(client: TestClient) -> None:
    client.post("/api/chat-templates", json={"id": "custom", "content": "{{ messages }}"})
    client.delete("/api/models/some-model")

    assert dict(model_store._STORE_WRITERS) == {}


# ── A change does not start while a writer runs ───────────────────────────


@pytest.mark.asyncio
async def test_a_store_change_does_not_start_while_a_writer_request_runs(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scan that passed its check and is still working holds a change off (409 store_busy)."""
    old = _seed_default_store()
    target = tmp_path / "new-store"
    target.mkdir()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def held_scan(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        entered.set()
        await asyncio.wait_for(release.wait(), _BOUND_S)
        return {"added": [], "skipped": [], "scanned_roots": []}

    monkeypatch.setattr(models_service, "auto_scan_and_register", held_scan)
    app = create_app()
    app.state.model_registry = ModelRegistry()

    async with _asgi_client(app) as client:
        scan = asyncio.create_task(client.post("/api/models/scan", json={}))
        await asyncio.wait_for(entered.wait(), _BOUND_S)
        refused = await asyncio.wait_for(
            client.post(_STORE, json={"path": str(target), "migrate": True}), _BOUND_S
        )
        nothing_moved = (old / "Model" / "x.gguf").exists() and not (target / "Model").exists()
        release.set()
        scanned = await asyncio.wait_for(scan, _BOUND_S)
        moved = await asyncio.wait_for(
            client.post(_STORE, json={"path": str(target), "migrate": True}), _BOUND_S
        )

    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["code"] == _BUSY
    assert refused.json()["error"]["details"]["writers"] == ["POST /api/models/scan"]
    assert nothing_moved
    assert scanned.status_code == 200, scanned.text
    assert moved.status_code == 200, moved.text
    assert (target / "Model" / "x.gguf").exists()


class _Slots:
    """A slot manager double: slot configs, the ones that could not be read, and states."""

    def __init__(
        self,
        configs: Iterable[dict[str, Any]],
        states: dict[str, SlotState],
        *,
        unreadable: Iterable[str] = (),
        broken: bool = False,
    ) -> None:
        self._configs = list(configs)
        self._states = states
        self._unreadable = list(unreadable)
        self._broken = broken

    async def iter_configs_detailed(self) -> tuple[list[dict[str, Any]], list[str]]:
        if self._broken:
            raise OSError("the slots directory could not be read")
        return list(self._configs), list(self._unreadable)

    async def list(self) -> list[SimpleNamespace]:
        return [SimpleNamespace(name=n, state=s) for n, s in self._states.items()]


_EDITOR_UP = [
    pytest.param(
        _Slots([{"name": "img", "type": "image"}], {"img": SlotState.READY}),
        ["img"],
        id="image-type-ready",
    ),
    pytest.param(
        _Slots([{"name": "art", "provider": "comfyui"}], {"art": SlotState.STARTING}),
        ["art"],
        id="comfyui-provider-starting",
    ),
    pytest.param(
        _Slots([{"name": "art", "slot": {"provider": "comfyui"}}], {"art": SlotState.READY}),
        ["art"],
        id="comfyui-in-a-slot-table",
    ),
    pytest.param(
        _Slots([{"name": "img", "type": "image"}], {"img": SlotState.ERROR}),
        ["img"],
        id="error-may-still-run",
    ),
    pytest.param(
        _Slots([], {"odd": SlotState.READY}, unreadable=["odd"]),
        ["odd"],
        id="unreadable-config",
    ),
    pytest.param(
        _Slots([], {}, broken=True),
        None,
        id="slots-unreadable",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("slots", "named"), _EDITOR_UP)
async def test_a_move_does_not_start_while_the_image_editor_may_be_running(
    tmp_hal0_home: str, tmp_path: Path, slots: _Slots, named: list[str] | None
) -> None:
    old = _seed_default_store()
    target = tmp_path / "new-store"
    target.mkdir()
    app = create_app()
    app.state.slot_manager = slots

    async with _asgi_client(app) as client:
        r = await asyncio.wait_for(
            client.post(_STORE, json={"path": str(target), "migrate": True}), _BOUND_S
        )

    assert r.status_code == 409, r.text
    assert r.json()["error"]["code"] == _BUSY
    assert r.json()["error"]["details"]["image_slots"] == named
    assert (old / "Model" / "x.gguf").exists()
    assert not (target / "Model").exists()


@pytest.mark.asyncio
async def test_a_move_runs_once_the_image_editor_is_unloaded(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    _seed_default_store()
    target = tmp_path / "new-store"
    target.mkdir()
    app = create_app()
    app.state.slot_manager = _Slots(
        [{"name": "img", "type": "image"}, {"name": "chat", "type": "llm"}],
        {"img": SlotState.OFFLINE, "chat": SlotState.READY},
    )

    async with _asgi_client(app) as client:
        r = await asyncio.wait_for(
            client.post(_STORE, json={"path": str(target), "migrate": True}), _BOUND_S
        )

    assert r.status_code == 200, r.text
    assert (target / "Model" / "x.gguf").exists()


# ── How a move ends ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_move_where_some_entries_stay_behind_says_partial(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    """The store switches for what moved; what did not stays in the old store and is listed."""
    old = _seed_default_store("Moves", "Stays")
    target = tmp_path / "new-store"
    (target / "Stays").mkdir(parents=True)  # a name already taken at the target

    async with _asgi_client(create_app()) as client:
        r = await asyncio.wait_for(
            client.post(_STORE, json={"path": str(target), "migrate": True}), _BOUND_S
        )
        state = (await client.get(_STORE)).json()

    assert r.status_code == 200, r.text
    assert r.json()["status"] == "partial"
    assert r.json()["migration"]["moved"] == ["Moves"]
    assert [f["name"] for f in r.json()["migration"]["failed"]] == ["Stays"]
    assert state["last_change"]["state"] == "partial"
    assert [f["name"] for f in state["last_change"]["migration"]["failed"]] == ["Stays"]
    assert _configured_store() == str(target)
    assert (target / "Moves" / "x.gguf").exists()
    assert (old / "Stays" / "x.gguf").exists()


@pytest.mark.asyncio
async def test_a_move_a_stop_cut_off_finishes_when_run_again(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    """What a killed hal0-api leaves: one entry moved, one half-copied, the setting unchanged.

    Running the change again moves the rest, removes the half copy and switches.
    """
    old = _seed_default_store("Copying")
    target = tmp_path / "new-store"
    (target / "Moved").mkdir(parents=True)
    (target / "Moved" / "x.gguf").write_bytes(b"x" * 1024)
    half = target / ".Copying.hal0-move-partial"
    half.mkdir()
    (half / "x.gguf").write_bytes(b"x" * 10)
    assert _configured_store() is None

    async with _asgi_client(create_app()) as client:
        r = await asyncio.wait_for(
            client.post(_STORE, json={"path": str(target), "migrate": True}), _BOUND_S
        )

    assert r.status_code == 200, r.text
    assert r.json()["status"] == "ok"
    assert r.json()["migration"]["moved"] == ["Copying"]
    assert _configured_store() == str(target)
    assert sorted(p.name for p in target.iterdir()) == ["Copying", "Moved"]
    assert (target / "Copying" / "x.gguf").read_bytes() == b"x" * 1024
    assert not (old / "Copying").exists()


@pytest.mark.asyncio
async def test_a_running_change_is_reported_while_it_runs(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``running_change`` names a change while it runs, so a caller that stopped waiting can follow it."""
    _seed_default_store()
    target = tmp_path / "new-store"
    target.mkdir()
    started = threading.Event()
    release = threading.Event()
    real = model_store.execute_migration

    def held(plan: Any) -> Any:
        started.set()
        release.wait(_BOUND_S)
        return real(plan)

    monkeypatch.setattr("hal0.api.routes.settings.execute_migration", held)

    async with _asgi_client(create_app()) as client:
        before = (await client.get(_STORE)).json()
        move = asyncio.create_task(client.post(_STORE, json={"path": str(target), "migrate": True}))
        try:
            assert await asyncio.to_thread(started.wait, _BOUND_S)
            during = (await asyncio.wait_for(client.get(_STORE), _BOUND_S)).json()
        finally:
            release.set()
        done = await asyncio.wait_for(move, _BOUND_S)
        after = (await client.get(_STORE)).json()

    assert before["running_change"] is None
    assert during["running_change"] == {"source": before["effective"], "target": str(target)}
    assert done.status_code == 200, done.text
    assert after["running_change"] is None
    assert after["last_change"]["state"] == "completed"


@pytest.mark.asyncio
async def test_an_offline_editor_slot_whose_unit_runs_counts_as_running(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    """A start-up adoption that found nothing to adopt leaves ``offline`` over a live unit."""
    _seed_default_store()
    target = tmp_path / "new-store"
    target.mkdir()
    slots = _Slots([{"name": "img", "type": "image"}], {"img": SlotState.OFFLINE})

    async def unit_is_active(name: str) -> bool:
        return name == "img"

    slots.unit_is_active = unit_is_active  # type: ignore[attr-defined]
    app = create_app()
    app.state.slot_manager = slots

    async with _asgi_client(app) as client:
        r = await asyncio.wait_for(
            client.post(_STORE, json={"path": str(target), "migrate": True}), _BOUND_S
        )

    assert r.status_code == 409, r.text
    assert r.json()["error"]["details"]["image_slots"] == ["img"]


@pytest.mark.asyncio
async def test_the_last_change_outlives_a_restart(tmp_hal0_home: str, tmp_path: Path) -> None:
    """A caller told "still running" learns how the change ended after hal0-api restarts too."""
    _seed_default_store()
    target = tmp_path / "new-store"
    target.mkdir()
    async with _asgi_client(create_app()) as client:
        moved = await client.post(_STORE, json={"path": str(target), "migrate": True})
    assert moved.status_code == 200, moved.text

    async with _asgi_client(create_app()) as client:  # a new process: nothing in memory
        after = (await client.get(_STORE)).json()

    assert after["last_change"]["state"] == "completed"
    assert after["last_change"]["target"] == str(target)


@pytest.mark.asyncio
async def test_a_change_a_stop_cut_off_reads_interrupted(tmp_hal0_home: str) -> None:
    """A record still ``running`` with no change running in this process was cut off."""
    model_store.record_store_change(
        {"state": "running", "source": "/old", "target": "/new", "started_at": 1.0}
    )

    async with _asgi_client(create_app()) as client:
        state = (await client.get(_STORE)).json()

    assert state["running_change"] is None
    assert state["last_change"]["state"] == "interrupted"
    assert state["last_change"]["target"] == "/new"
    assert "run the same move again" in state["last_change"]["error"]


@pytest.mark.asyncio
async def test_a_failing_unit_probe_refuses_the_move(tmp_hal0_home: str, tmp_path: Path) -> None:
    """A probe that cannot answer is not "not running": the move is refused, the files stay."""
    old = _seed_default_store()
    target = tmp_path / "new-store"
    target.mkdir()
    slots = _Slots([{"name": "img", "type": "image"}], {"img": SlotState.OFFLINE})

    async def unit_is_active(name: str) -> bool:
        raise RuntimeError("systemctl did not answer")

    slots.unit_is_active = unit_is_active  # type: ignore[attr-defined]
    app = create_app()
    app.state.slot_manager = slots

    async with _asgi_client(app) as client:
        r = await asyncio.wait_for(
            client.post(_STORE, json={"path": str(target), "migrate": True}), _BOUND_S
        )

    assert r.status_code == 409, r.text
    assert r.json()["error"]["details"]["image_slots"] is None
    assert (old / "Model" / "x.gguf").exists()


@pytest.mark.asyncio
async def test_the_claim_ends_when_the_editor_look_fails(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    """The move claims before it looks: a look that fails answers 409 and leaves no claim."""
    _seed_default_store()
    target = tmp_path / "new-store"
    target.mkdir()
    app = create_app()
    app.state.slot_manager = _Slots([], {}, broken=True)

    async with _asgi_client(app) as client:
        r = await asyncio.wait_for(
            client.post(_STORE, json={"path": str(target), "migrate": True}), _BOUND_S
        )
        assert not model_store.store_change_running()
        app.state.slot_manager = _Slots([], {})
        again = await asyncio.wait_for(
            client.post(_STORE, json={"path": str(target), "migrate": True}), _BOUND_S
        )

    assert r.status_code == 409, r.text
    assert r.json()["error"]["details"]["image_slots"] is None
    assert again.status_code == 200, again.text


@pytest.mark.asyncio
async def test_the_claim_ends_when_the_request_is_cancelled_during_the_editor_look(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    old = _seed_default_store()
    target = tmp_path / "new-store"
    target.mkdir()
    looking = asyncio.Event()
    never = asyncio.Event()

    class _SlowSlots(_Slots):
        async def iter_configs_detailed(self) -> tuple[list[dict[str, Any]], list[str]]:
            looking.set()
            await never.wait()  # cancelled below; never set
            return [], []

    app = create_app()
    app.state.slot_manager = _SlowSlots([], {})

    async with _asgi_client(app) as client:
        request = asyncio.create_task(
            client.post(_STORE, json={"path": str(target), "migrate": True})
        )
        await asyncio.wait_for(looking.wait(), _BOUND_S)
        assert model_store.store_change_running()
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(request, _BOUND_S)

    assert not model_store.store_change_running()
    assert dict(model_store._STORE_WRITERS) == {}
    assert (old / "Model" / "x.gguf").exists()
    assert not (target / "Model").exists()


@pytest.mark.asyncio
async def test_a_change_whose_outcome_cannot_be_kept_says_so(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_default_store()
    target = tmp_path / "new-store"
    target.mkdir()
    state_dir = model_store.store_change_record_path().parent
    state_dir.parent.mkdir(parents=True, exist_ok=True)
    state_dir.write_text("a file where the state folder should be", encoding="utf-8")

    async with _asgi_client(create_app()) as client:
        r = await asyncio.wait_for(
            client.post(_STORE, json={"path": str(target), "migrate": True}), _BOUND_S
        )

    assert r.status_code == 200, r.text
    assert r.json()["outcome_kept"] is False
    assert "will not report it after a restart" in r.json()["warning"]
    assert (target / "Model" / "x.gguf").exists()


@pytest.mark.asyncio
async def test_a_move_that_leaves_an_old_copy_behind_says_partial_and_re_points(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Moved whole but the old copy stayed: reported, and the model follows the move."""
    from hal0.registry.model import Model
    from hal0.registry.store import ModelRegistry

    old = _seed_default_store()
    target = tmp_path / "new-store"
    target.mkdir()
    real_rename = os.rename

    def rename(src: Any, dst: Any) -> None:  # the two stores on two filesystems
        if Path(src).parent != Path(dst).parent:
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        real_rename(src, dst)

    monkeypatch.setattr(model_store.os, "rename", rename)
    monkeypatch.setattr(model_store, "_drop_source", lambda entry: "Permission denied")
    registry = ModelRegistry()
    registry.add(Model(id="m", path=str(old / "Model" / "x.gguf"), size_bytes=1024))
    app = create_app()
    app.state.model_registry = registry

    async with _asgi_client(app) as client:
        r = await asyncio.wait_for(
            client.post(_STORE, json={"path": str(target), "migrate": True}), _BOUND_S
        )

    assert r.status_code == 200, r.text
    assert r.json()["status"] == "partial"
    assert [e["name"] for e in r.json()["migration"]["left_behind"]] == ["Model"]
    assert r.json()["repointed"] == ["m"]
    assert registry.get("m").path == str(target / "Model" / "x.gguf")
    assert (old / "Model" / "x.gguf").exists()
