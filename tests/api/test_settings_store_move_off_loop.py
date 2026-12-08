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
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import hal0.api.routes.settings as settings_routes
import hal0.registry.discover as discover
import hal0.registry.pull_jobs as pull_jobs
from hal0.api import create_app
from hal0.config import paths as cfg_paths
from hal0.errors import Conflict
from hal0.registry.store import ModelRegistry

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


def _asgi_client(app: Any = None) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app if app is not None else create_app()),
        base_url="http://testserver",
    )


@contextlib.contextmanager
def _held_first_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[threading.Event, threading.Event]]:
    """Hold the first store request's plan (bounded) once it has walked the store.

    Later plans run straight through, so another change can run to its end,
    or start, while the first request is still planning.
    """
    planned = threading.Event()
    release = threading.Event()
    real = settings_routes.plan_migration
    calls = {"n": 0}

    def held(*args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        first = calls["n"] == 1
        result = real(*args, **kwargs)
        if first:
            planned.set()
            release.wait(_BOUND_S)
        return result

    monkeypatch.setattr(settings_routes, "plan_migration", held)
    try:
        yield planned, release
    finally:
        release.set()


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

            # Once the move is over, the store accepts changes again. The
            # route writes the config before it clears its running marker, so
            # a request in between is told to retry; do that (#4543).
            async def _accepted() -> httpx.Response:
                while True:
                    response = await client.post(_STORE, json={"path": str(target)})
                    if response.status_code != 409:
                        return response
                    await asyncio.sleep(0.05)

            again = await asyncio.wait_for(_accepted(), _BOUND_S)

    assert (target / "Model" / "x.gguf").exists()
    assert not (old_store / "Model").exists()
    assert again.status_code == 200, again.text


@pytest.mark.asyncio
async def test_a_change_that_ran_while_another_was_planning_is_not_undone(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plan made before another change ran is refused, not run against the old store.

    Change A starts and ends while change B is still planning. B's plan names
    the old store as its source; running it would switch the store away from
    where A put the models. B gets a 409 instead.
    """
    _seed_default_store()
    a_target = tmp_path / "a"
    a_target.mkdir()
    b_target = tmp_path / "b"
    b_target.mkdir()

    with _held_first_plan(monkeypatch) as (planned, release):
        async with _asgi_client() as client:
            b = asyncio.create_task(
                client.post(_STORE, json={"path": str(b_target), "migrate": True})
            )
            assert await asyncio.to_thread(planned.wait, _BOUND_S)
            a = await asyncio.wait_for(
                client.post(_STORE, json={"path": str(a_target), "migrate": True}), _BOUND_S
            )
            release.set()
            b_response = await asyncio.wait_for(b, _BOUND_S)

    assert a.status_code == 200, a.text
    assert b_response.status_code == 409, b_response.text
    assert b_response.json()["error"]["code"] == "models.store_changed"
    assert (a_target / "Model" / "x.gguf").exists()
    assert not (b_target / "Model").exists()
    parsed = tomllib.loads(cfg_paths.hal0_toml().read_text(encoding="utf-8"))
    assert parsed["models"]["store"] == str(a_target)


@pytest.mark.asyncio
async def test_a_change_that_starts_while_another_is_planning_holds_the_store(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check made again after the plan refuses a request whose plan overlapped a running move."""
    _seed_default_store()
    a_target = tmp_path / "a"
    a_target.mkdir()
    b_target = tmp_path / "b"
    b_target.mkdir()

    with (
        _held_first_plan(monkeypatch) as (planned, release_plan),
        _held_move(monkeypatch) as (moving, release_move),
    ):
        async with _asgi_client() as client:
            b = asyncio.create_task(
                client.post(_STORE, json={"path": str(b_target), "migrate": True})
            )
            assert await asyncio.to_thread(planned.wait, _BOUND_S)
            a = asyncio.create_task(
                client.post(_STORE, json={"path": str(a_target), "migrate": True})
            )
            assert await asyncio.to_thread(moving.wait, _BOUND_S)
            release_plan.set()
            b_response = await asyncio.wait_for(b, _BOUND_S)
            release_move.set()
            a_response = await asyncio.wait_for(a, _BOUND_S)

    assert b_response.status_code == 409, b_response.text
    assert b_response.json()["error"]["code"] == "models.store_migration_running"
    assert a_response.status_code == 200, a_response.text
    assert (a_target / "Model" / "x.gguf").exists()


@pytest.mark.asyncio
async def test_a_move_does_not_start_while_a_download_runs(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    """A download still running would land in the old store after the move had passed it."""
    old_store = _seed_default_store()
    target = tmp_path / "new-store"
    target.mkdir()
    app = create_app()
    app.state.model_pull_jobs = {"some-model": SimpleNamespace(state="running")}

    async with _asgi_client(app) as client:
        r = await asyncio.wait_for(
            client.post(_STORE, json={"path": str(target), "migrate": True}), _BOUND_S
        )

    assert r.status_code == 409, r.text
    assert r.json()["error"]["code"] == "models.store_busy"
    assert r.json()["error"]["details"]["downloads"] == ["some-model"]
    assert (old_store / "Model" / "x.gguf").exists()
    assert not (target / "Model").exists()


@pytest.mark.asyncio
async def test_writers_of_the_store_wait_for_a_store_change(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While a move runs: no scan, no model delete, no [models] write, no new download."""
    _seed_default_store()
    target = tmp_path / "new-store"
    target.mkdir()

    app = create_app()
    # The delete looks the registry up before its refusal, inside its audit
    # record; without the lifespan the app has none.
    app.state.model_registry = ModelRegistry()
    with _held_move(monkeypatch) as (moving, release):
        async with _asgi_client(app) as client:
            move = asyncio.create_task(
                client.post(_STORE, json={"path": str(target), "migrate": True})
            )
            assert await asyncio.to_thread(moving.wait, _BOUND_S)
            answers = [
                await asyncio.wait_for(client.post("/api/models/scan", json={}), _BOUND_S),
                await asyncio.wait_for(client.delete("/api/models/some-model"), _BOUND_S),
                await asyncio.wait_for(client.put("/api/config/models", json={}), _BOUND_S),
            ]
            with pytest.raises(Conflict) as refused:
                await pull_jobs.start_flm_pull("qwen3:0.6b", None, jobs := {})  # type: ignore[arg-type]
            release.set()
            moved = await asyncio.wait_for(move, _BOUND_S)

    for answer in answers:
        assert answer.status_code == 409, answer.text
        assert answer.json()["error"]["code"] == "models.store_migration_running"
    assert refused.value.code == "models.store_migration_running"
    assert jobs == {}
    assert moved.status_code == 200, moved.text


@pytest.mark.asyncio
async def test_the_outcome_of_the_last_change_is_reported(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GET /models/store says how the last change ended, so a caller that left can learn it."""
    _seed_default_store()
    target = tmp_path / "new-store"
    target.mkdir()
    broken = tmp_path / "broken-store"
    broken.mkdir()

    async with _asgi_client() as client:
        before = (await client.get(_STORE)).json()
        ok = await client.post(_STORE, json={"path": str(target), "migrate": True})
        after_ok = (await client.get(_STORE)).json()

        def fails(plan: Any) -> Any:
            raise OSError("disk went away")

        monkeypatch.setattr(settings_routes, "execute_migration", fails)
        failed = await client.post(_STORE, json={"path": str(broken), "migrate": True})
        after_failed = (await client.get(_STORE)).json()

    assert before["last_change"] is None
    assert ok.status_code == 200, ok.text
    assert after_ok["last_change"]["state"] == "completed"
    assert after_ok["last_change"]["target"] == str(target)
    assert after_ok["last_change"]["migration"]["moved"] == ["Model"]
    assert failed.status_code == 500, failed.text
    assert after_failed["last_change"]["state"] == "failed"
    assert after_failed["last_change"]["code"] == "models.store_migration_failed"
    assert after_failed["last_change"]["target"] == str(broken)
