"""A model store move does not freeze the API, and finishes once begun (#3987).

A move to another filesystem copies every model, which can take minutes. It
used to run on the event loop, so every other request waited for it. These
tests check that each filesystem pass of the store route runs on a worker
thread, that a second store change is refused while a move runs, and that a
request dropped mid-move still ends with the files moved and the setting
switched. Every wait is bounded: if the code regresses, a test fails in
seconds instead of hanging.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
import tomllib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import hal0.api.routes.settings as settings_routes
import hal0.registry.discover as discover
from hal0.api import create_app
from hal0.config import paths as cfg_paths

# The longest any test waits on the code under test.
_BOUND_S = 5.0

_STORE = "/api/settings/models/store"


@pytest.fixture(autouse=True)
def _no_chat_template_seed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the lifespan's chat-template seed out of the default store (as the sibling module)."""
    monkeypatch.setattr("hal0.templates.seed_chat_templates", lambda: None)


@pytest.fixture
def isolated_client(tmp_hal0_home: str) -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        yield c


def _seed_default_store() -> Path:
    """Put one fake model in the default store, so a change of store must move it."""
    store = cfg_paths.models_dir()
    (store / "Model").mkdir(parents=True, exist_ok=True)
    (store / "Model" / "x.gguf").write_bytes(b"x" * 1024)
    return store


def _on_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _recording(calls: list[tuple[str, bool]], name: str, real: Callable[..., Any]) -> Any:
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        calls.append((name, _on_loop()))
        return real(*args, **kwargs)

    return wrapper


def test_every_filesystem_pass_of_a_store_move_runs_off_the_event_loop(
    isolated_client: TestClient,
    tmp_hal0_home: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The plan's walk, the move, the rescan and the state probe all run on a thread."""
    _seed_default_store()
    target = tmp_path / "new-store"
    target.mkdir()
    calls: list[tuple[str, bool]] = []
    for name in ("plan_migration", "execute_migration", "describe_store_state"):
        monkeypatch.setattr(
            settings_routes, name, _recording(calls, name, getattr(settings_routes, name))
        )
    monkeypatch.setattr(
        discover,
        "scan_and_register",
        _recording(calls, "scan_and_register", discover.scan_and_register),
    )

    r = isolated_client.post(_STORE, json={"path": str(target), "migrate": True})

    assert r.status_code == 200, r.text
    assert r.json()["migration"]["moved"] == ["Model"]
    names = {name for name, _ in calls}
    assert names == {
        "plan_migration",
        "execute_migration",
        "describe_store_state",
        "scan_and_register",
    }
    assert [name for name, on_loop in calls if on_loop] == []


@contextlib.contextmanager
def _held_move(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[threading.Event, threading.Event]]:
    """Make the move wait (bounded) until the test releases it."""
    started = threading.Event()
    release = threading.Event()
    real = settings_routes.execute_migration

    def held(plan: Any) -> Any:
        started.set()
        release.wait(_BOUND_S)
        return real(plan)

    monkeypatch.setattr(settings_routes, "execute_migration", held)
    try:
        yield started, release
    finally:
        release.set()


def _asgi_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()), base_url="http://testserver"
    )


@pytest.mark.asyncio
async def test_a_second_store_change_is_refused_while_a_move_runs(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While one move runs, the API answers, and another store change gets a 409."""
    _seed_default_store()
    first_target = tmp_path / "first"
    first_target.mkdir()
    second_target = tmp_path / "second"
    second_target.mkdir()

    with _held_move(monkeypatch) as (started, release):
        async with _asgi_client() as client:
            first = asyncio.create_task(
                client.post(_STORE, json={"path": str(first_target), "migrate": True})
            )
            assert await asyncio.to_thread(started.wait, _BOUND_S)
            second = await asyncio.wait_for(
                client.post(_STORE, json={"path": str(second_target), "migrate": True}),
                _BOUND_S,
            )
            dry_run = await asyncio.wait_for(
                client.post(_STORE, json={"path": str(second_target)}), _BOUND_S
            )
            release.set()
            first_response = await asyncio.wait_for(first, _BOUND_S)

    assert second.status_code == 409, second.text
    assert second.json()["error"]["code"] == "models.store_migration_running"
    assert dry_run.status_code == 409, dry_run.text
    assert first_response.status_code == 200, first_response.text
    assert (first_target / "Model" / "x.gguf").exists()
    assert not (second_target / "Model").exists()


@pytest.mark.asyncio
async def test_a_dropped_request_still_ends_with_the_files_moved_and_the_store_switched(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once the move starts, the switch of ``[models].store`` follows even if the caller leaves."""
    old_store = _seed_default_store()
    target = tmp_path / "new-store"
    target.mkdir()

    with _held_move(monkeypatch) as (started, release):
        async with _asgi_client() as client:
            request = asyncio.create_task(
                client.post(_STORE, json={"path": str(target), "migrate": True})
            )
            assert await asyncio.to_thread(started.wait, _BOUND_S)
            request.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await request
            release.set()

            async def _switched() -> None:
                toml = cfg_paths.hal0_toml()
                while True:
                    if toml.exists():
                        parsed = tomllib.loads(toml.read_text(encoding="utf-8"))
                        if parsed.get("models", {}).get("store") == str(target):
                            return
                    await asyncio.sleep(0.05)

            await asyncio.wait_for(_switched(), _BOUND_S)
            # Once the move is over, the store accepts changes again.
            again = await asyncio.wait_for(
                client.post(_STORE, json={"path": str(target)}), _BOUND_S
            )

    assert (target / "Model" / "x.gguf").exists()
    assert not (old_store / "Model").exists()
    assert again.status_code == 200, again.text
