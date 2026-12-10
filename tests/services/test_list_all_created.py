"""``list_all`` sends the registry's stored added time as ``created``."""

from __future__ import annotations

import sqlite3
import time
import types
from datetime import UTC, datetime
from pathlib import Path

import pytest

import hal0.providers.flm as flm_mod
from hal0.registry.model import Model
from hal0.registry.sqlite_store import SqliteModelRegistry
from hal0.services import models_service


async def _list(monkeypatch: pytest.MonkeyPatch, registry) -> dict[str, int]:
    monkeypatch.setattr(flm_mod, "flm_catalog", lambda: None)
    monkeypatch.setattr(flm_mod, "flm_served_models", lambda: [])
    upstreams = types.SimpleNamespace(list=lambda: [])
    out = await models_service.list_all(
        registry=registry, upstreams=upstreams, cache={}, update_state=None
    )
    return {m["id"]: m["created"] for m in out["models"]}


async def test_list_sends_the_stored_added_time(monkeypatch, tmp_path: Path) -> None:
    registry = SqliteModelRegistry(registry_dir=tmp_path)
    registry.add(Model(id="old", path="/models/old.gguf", backends=["llamacpp"]))
    registry.add(Model(id="new", path="/models/new.gguf", backends=["llamacpp"]))
    with sqlite3.connect(registry.db_path) as conn:
        conn.execute("UPDATE model SET created_at = '2025-01-02T03:04:05+00:00' WHERE id = 'old'")
    got = await _list(monkeypatch, registry)
    assert got["old"] == int(datetime(2025, 1, 2, 3, 4, 5, tzinfo=UTC).timestamp())
    assert got["new"] > got["old"]


async def test_row_without_a_stored_time_falls_back_to_now(monkeypatch, tmp_path: Path) -> None:
    registry = SqliteModelRegistry(registry_dir=tmp_path)
    registry.add(Model(id="blank", path="/models/b.gguf", backends=["llamacpp"]))
    with sqlite3.connect(registry.db_path) as conn:
        conn.execute("UPDATE model SET created_at = NULL WHERE id = 'blank'")
    before = int(time.time())
    got = await _list(monkeypatch, registry)
    assert got["blank"] >= before


async def test_registry_without_times_falls_back_to_now(monkeypatch) -> None:
    rows = [Model(id="x", path="/models/x.gguf", backends=["llamacpp"])]
    before = int(time.time())
    got = await _list(monkeypatch, types.SimpleNamespace(list=lambda: rows))
    assert got["x"] >= before


async def test_list_sends_params_from_the_stored_size_label(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(flm_mod, "flm_catalog", lambda: None)
    monkeypatch.setattr(flm_mod, "flm_served_models", lambda: [])
    registry = SqliteModelRegistry(registry_dir=tmp_path)
    registry.add(
        Model(
            id="sized",
            path="/models/s.gguf",
            backends=["llamacpp"],
            metadata={"size_label": "8B"},
        )
    )
    registry.add(Model(id="plain", path="/models/p.gguf", backends=["llamacpp"]))
    out = await models_service.list_all(
        registry=registry,
        upstreams=types.SimpleNamespace(list=lambda: []),
        cache={},
        update_state=None,
    )
    rows = {m["id"]: m for m in out["models"]}
    assert rows["sized"]["params"] == "8B"
    assert "params" not in rows["plain"]
