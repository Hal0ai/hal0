"""Tests for hal0.upstreams.sync: a curated provider's rows stay current."""

from __future__ import annotations

import asyncio
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hal0.config import paths
from hal0.config.loader import load_upstreams_config
from hal0.upstreams.discovery import DiscoveryCache
from hal0.upstreams.registry import UpstreamRegistry, upstream_from_entry


def _row(name: str, extra: str = "") -> str:
    return (
        "[[upstream]]\n"
        f'name = "{name}"\n'
        'kind = "remote"\n'
        'url = "https://api.example.invalid/v1"\n'
        'auth_value_env = "EXAMPLE_KEY"\n'
        f"{extra}\n"
    )


def _curated_row(name: str, *rows: tuple[str, bool]) -> str:
    models = "".join(
        f'[[upstream.models]]\nid = "{mid}"\nenabled = {str(on).lower()}\n' for mid, on in rows
    )
    return _row(name, "curated = true\n" + models)


def _boot(toml_body: str) -> tuple[UpstreamRegistry, Path]:
    etc = paths.etc()
    etc.mkdir(parents=True, exist_ok=True)
    path = etc / "upstreams.toml"
    path.write_text(toml_body)
    registry = UpstreamRegistry()
    for entry in load_upstreams_config().upstream:
        registry.upsert(upstream_from_entry(entry))
    return registry, path


def _serve(
    monkeypatch: pytest.MonkeyPatch, registry: UpstreamRegistry, payloads: dict[str, Any]
) -> list[str]:
    """Make ``fetch_model_payload`` answer from ``payloads``; return the call log."""
    calls: list[str] = []

    async def fake(name: str) -> Any:
        calls.append(name)
        return payloads.get(name)

    monkeypatch.setattr(registry, "fetch_model_payload", fake)
    return calls


def _ids(*ids: str) -> dict[str, Any]:
    return {"data": [{"id": i} for i in ids]}


def _disk(path: Path, name: str) -> dict[str, Any]:
    rows = tomllib.loads(path.read_text())["upstream"]
    return next(r for r in rows if r["name"] == name)


async def test_sync_adds_a_new_id_as_a_disabled_row(tmp_hal0_home: str, monkeypatch) -> None:
    from hal0.upstreams.sync import sync_new_models

    registry, path = _boot(_curated_row("mm", ("a", True), ("b", False)))
    _serve(
        monkeypatch,
        registry,
        {"mm": {"data": [{"id": "a"}, {"id": "b"}, {"id": "c", "context_length": 8192}]}},
    )
    model_cache: dict[str, list[str]] = {"mm": ["a"]}
    discovery = DiscoveryCache()

    added = await sync_new_models(registry, "mm", model_cache=model_cache, discovery=discovery)

    assert added == 1
    disk = _disk(path, "mm")
    assert [(m["id"], m["enabled"]) for m in disk["models"]] == [
        ("a", True),
        ("b", False),
        ("c", False),
    ]
    assert disk["models"][2]["context"] == 8192
    assert [m.id for m in registry.get("mm").models] == ["a", "b", "c"]
    assert model_cache["mm"] == ["a"]  # a new row is off: routing is unchanged
    assert discovery.get("mm") is not None


async def test_sync_writes_nothing_when_nothing_is_new(tmp_hal0_home: str, monkeypatch) -> None:
    from hal0.upstreams.sync import sync_new_models

    registry, path = _boot(_curated_row("mm", ("a", True), ("b", False)))
    before = path.read_bytes()
    _serve(monkeypatch, registry, {"mm": _ids("b", "a")})

    assert await sync_new_models(registry, "mm") == 0
    assert path.read_bytes() == before


async def test_sync_never_writes_for_an_unreachable_provider(
    tmp_hal0_home: str, monkeypatch
) -> None:
    from hal0.upstreams.sync import sync_new_models

    registry, path = _boot(_curated_row("mm", ("a", True)))
    before = path.read_bytes()

    async def boom(name: str) -> Any:
        raise OSError("unreachable")

    monkeypatch.setattr(registry, "fetch_model_payload", boom)
    assert await sync_new_models(registry, "mm") == 0
    _serve(monkeypatch, registry, {})  # answers None
    assert await sync_new_models(registry, "mm") == 0
    assert path.read_bytes() == before


async def test_sync_skips_invalid_ids(tmp_hal0_home: str, monkeypatch) -> None:
    from hal0.upstreams.sync import sync_new_models

    registry, path = _boot(_curated_row("mm", ("a", True)))
    _serve(monkeypatch, registry, {"mm": _ids("a", " ", "new", "new")})

    assert await sync_new_models(registry, "mm") == 1
    assert [m["id"] for m in _disk(path, "mm")["models"]] == ["a", "new"]


async def test_sync_ignores_an_uncurated_row(tmp_hal0_home: str, monkeypatch) -> None:
    from hal0.upstreams.sync import sync_new_models

    registry, path = _boot(_row("plain"))
    before = path.read_bytes()
    calls = _serve(monkeypatch, registry, {"plain": _ids("x")})

    assert await sync_new_models(registry, "plain") == 0
    assert calls == []
    assert path.read_bytes() == before


# ── boot phase ────────────────────────────────────────────────────────────────


def _boot_ctx(registry: UpstreamRegistry, model_cache: dict[str, list[str]]):
    from hal0.api import BootState

    ctx = BootState()
    ctx.upstreams = registry
    ctx.model_cache = model_cache
    app = SimpleNamespace(state=SimpleNamespace(upstream_discovery=DiscoveryCache()))
    return app, ctx


async def test_boot_phase_syncs_already_curated_providers(tmp_hal0_home: str, monkeypatch) -> None:
    from hal0.api import _boot_upstream_sync

    registry, path = _boot(_curated_row("mm", ("a", True)) + _row("plain"))
    calls = _serve(monkeypatch, registry, {"mm": _ids("a", "z"), "plain": _ids("p")})
    model_cache: dict[str, list[str]] = {}
    app, ctx = _boot_ctx(registry, model_cache)

    await _boot_upstream_sync(app, ctx)
    await ctx.upstream_sync_task

    assert [(m["id"], m["enabled"]) for m in _disk(path, "mm")["models"]] == [
        ("a", True),
        ("z", False),
    ]
    # Only a curated row takes part in catalog routing, so only it is fetched.
    assert calls == ["mm"]
    assert app.state.upstream_discovery.get("mm") is not None
    await ctx.stop_upstream_sync_task()


async def test_boot_phase_cancels_cleanly_on_shutdown(tmp_hal0_home: str, monkeypatch) -> None:
    from hal0.api import _boot_upstream_sync

    registry, path = _boot(_curated_row("mm", ("a", True)))
    before = path.read_bytes()
    app, ctx = _boot_ctx(registry, {})

    async def hang(name: str) -> Any:
        await asyncio.sleep(3600)

    monkeypatch.setattr(registry, "fetch_model_payload", hang)
    await _boot_upstream_sync(app, ctx)
    await asyncio.sleep(0)

    await asyncio.wait_for(ctx.stop_upstream_sync_task(), timeout=2)

    assert ctx.upstream_sync_task.done()
    assert path.read_bytes() == before


async def test_boot_phase_never_raises(tmp_hal0_home: str, monkeypatch) -> None:
    from hal0.api import _boot_upstream_sync

    registry, _ = _boot(_curated_row("mm", ("a", True)))
    app, ctx = _boot_ctx(registry, {})

    async def explode(*a: Any, **kw: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr("hal0.upstreams.sync.sync_new_models", explode)

    await _boot_upstream_sync(app, ctx)
    await ctx.upstream_sync_task  # the task swallows and logs; it does not raise
    await ctx.stop_upstream_sync_task()
