"""Tests for /api/settings/models/store (single-source-of-truth field).

Exercises:
  * GET returns suggestions + current state + effective fallback.
  * POST happy path with no prior data → persists hal0.toml; response is
    the ``{status, config, state, migration}`` envelope (slot containers
    observe the new path on their next restart — no extra propagation
    block rides along).
  * POST dry-run when prior path has data → returns ``needs_migration``.
  * POST migrate=true → moves files, persists, surfaces result.
  * Validation: relative path, missing, file-not-dir, non-writable.
  * Round-trip: getter reflects effective fallback when only legacy
    pull_root is set (PR-#313 compat).
"""

from __future__ import annotations

import os
import tomllib
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hal0.api import create_app
from hal0.config import paths as cfg_paths


@pytest.fixture(autouse=True)
def _no_chat_template_seed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Silence the lifespan's chat-template seed for this module.

    ML-3 unified the model-store resolver: chat templates now correctly
    land under the SAME store root the pull/mount paths use (previously
    ``model_store_root()``'s un-isolated ``/mnt/ai-models`` default meant
    the seed silently escaped test isolation entirely). That coupling is
    real and intentional, but it's orthogonal to what this module tests
    (the store-move plan/migration contract) — seeding a few bundled
    ``.jinja`` files would otherwise make every "no prior data" fixture
    here spuriously report ``needs_migration``.
    """
    monkeypatch.setattr("hal0.templates.seed_chat_templates", lambda: None)


@pytest.fixture
def isolated_client(tmp_hal0_home: str) -> Iterator[TestClient]:
    app: FastAPI = create_app()
    with TestClient(app) as c:
        yield c


def test_get_store_returns_suggestions_and_effective_fallback(
    isolated_client: TestClient, tmp_hal0_home: str
) -> None:
    r = isolated_client.get("/api/settings/models/store")
    assert r.status_code == 200, r.text
    body = r.json()
    # No store set on a fresh install — fallback to pull_root (the
    # HAL0_HOME-rooted models_dir for tests).
    assert body["store"] is None
    assert body["fallback_active"] is True
    assert body["effective"] == str(cfg_paths.models_dir())
    assert isinstance(body["suggestions"], list)
    assert any(s["path"] == "/mnt/ai-models" for s in body["suggestions"])


def test_set_store_happy_path_no_prior_data(
    isolated_client: TestClient, tmp_hal0_home: str, tmp_path: Path
) -> None:
    target = tmp_path / "new-store"
    target.mkdir()

    r = isolated_client.post(
        "/api/settings/models/store",
        json={"path": str(target)},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "ok"
    assert body["config"]["models"]["store"] == str(target)
    assert body["state"]["effective"] == str(target)
    # No migration needed → migration block is None.
    assert body["migration"] is None
    # The response envelope is exactly the documented keys — the old
    # external-propagation block is gone (slot containers pick up the new
    # mount on their next restart); ``scan`` reports the immediate
    # post-change discovery pass; ``flm_store`` says what became of the FLM
    # store (#4174).
    assert set(body.keys()) == {
        "status",
        "config",
        "state",
        "migration",
        "repointed",
        "flm_store",
        "scan",
    }
    assert body["flm_store"]["state"] == "not_in_store"

    # hal0.toml persisted.
    toml_path = cfg_paths.hal0_toml()
    parsed = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    assert parsed["models"]["store"] == str(target)


def test_set_store_emits_config_save_event_with_store_data(
    isolated_client: TestClient, tmp_hal0_home: str, tmp_path: Path
) -> None:
    """The store change surfaces a ``system.config_save`` footer chip
    whose data carries the new path, the store it replaced (#4206) and the
    migrated-file count — and nothing else (no external-service
    propagation keys)."""
    target = tmp_path / "evt-store"
    target.mkdir()

    r = isolated_client.post(
        "/api/settings/models/store",
        json={"path": str(target)},
    )
    assert r.status_code == 200, r.text

    events = isolated_client.get("/api/events?limit=1000").json().get("events", [])
    saves = [
        ev
        for ev in events
        if ev["type"] == "system.config_save" and ev["data"].get("store") == str(target)
    ]
    assert saves, f"expected a system.config_save event for the store change, got {events}"
    data = saves[-1]["data"]
    assert data == {
        "store": str(target),
        "previous_store": str(cfg_paths.models_dir()),
        "migrated_files": 0,
        "scan_added": 0,
    }


def test_set_store_registers_models_already_at_new_path(
    isolated_client: TestClient, tmp_hal0_home: str, tmp_path: Path
) -> None:
    """Changing the store must rescan immediately, not wait for a restart.

    Regression: model files hand-placed at the new store (the usual reason
    an operator changes the setting) stayed unregistered until the next
    api restart — auto_scan_on_start was the only trigger — so slots kept
    resolving stale paths and llama-server died with 'No such file or
    directory' (live repro on CT105: weights on /mnt/ai-models, registry
    entry pointing into /var/lib/hal0/models).
    """
    target = tmp_path / "relocated-store"
    target.mkdir()
    (target / "qwen3-4b-instruct-q4_k_m.gguf").write_bytes(b"x" * 128)

    r = isolated_client.post("/api/settings/models/store", json={"path": str(target)})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["scan"] is not None, "store change must run a discovery scan"
    assert body["scan"]["added"], f"expected the on-disk GGUF to register: {body['scan']}"

    listed = isolated_client.get("/api/models").json()
    rows = listed.get("models", listed if isinstance(listed, list) else [])
    all_ids = {m.get("id", "") for m in rows}
    assert any("qwen3-4b" in mid for mid in all_ids), all_ids


def test_set_store_dry_run_when_prior_path_has_data(
    isolated_client: TestClient, tmp_hal0_home: str, tmp_path: Path
) -> None:
    # Seed the default location with a fake model.
    default_store = cfg_paths.models_dir()
    default_store.mkdir(parents=True, exist_ok=True)
    (default_store / "Model").mkdir()
    (default_store / "Model" / "x.gguf").write_bytes(b"x" * 1024)

    target = tmp_path / "new-store"
    target.mkdir()

    r = isolated_client.post(
        "/api/settings/models/store",
        json={"path": str(target)},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "needs_migration"
    assert body["plan"]["files_count"] == 1
    assert body["plan"]["size_bytes"] == 1024
    assert body["plan"]["source"] == str(default_store)
    assert body["plan"]["target"] == str(target)

    # Nothing should have moved or been persisted.
    assert (default_store / "Model" / "x.gguf").exists()
    assert not (target / "Model").exists()
    toml_path = cfg_paths.hal0_toml()
    if toml_path.exists():
        parsed = tomllib.loads(toml_path.read_text(encoding="utf-8"))
        assert parsed.get("models", {}).get("store", "") == ""


def test_set_store_migrate_true_moves_files(
    isolated_client: TestClient, tmp_hal0_home: str, tmp_path: Path
) -> None:
    default_store = cfg_paths.models_dir()
    default_store.mkdir(parents=True, exist_ok=True)
    (default_store / "Model").mkdir()
    (default_store / "Model" / "x.gguf").write_bytes(b"x" * 1024)

    target = tmp_path / "new-store"
    target.mkdir()

    r = isolated_client.post(
        "/api/settings/models/store",
        json={"path": str(target), "migrate": True},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "ok"
    assert body["migration"]["moved"] == ["Model"]
    assert body["migration"]["failed"] == []
    # File now lives in the new store, gone from the old.
    assert (target / "Model" / "x.gguf").read_bytes() == b"x" * 1024
    assert not (default_store / "Model").exists()


def test_migrate_endpoint_runs_move(
    isolated_client: TestClient, tmp_hal0_home: str, tmp_path: Path
) -> None:
    default_store = cfg_paths.models_dir()
    default_store.mkdir(parents=True, exist_ok=True)
    (default_store / "M").mkdir()
    (default_store / "M" / "x.gguf").write_bytes(b"x" * 10)

    target = tmp_path / "new"
    target.mkdir()

    r = isolated_client.post(
        "/api/settings/models/store/migrate",
        json={"path": str(target)},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "ok"
    assert body["migration"]["moved"] == ["M"]


def test_set_store_rejects_relative_path(isolated_client: TestClient) -> None:
    r = isolated_client.post(
        "/api/settings/models/store",
        json={"path": "relative/path"},
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "config.invalid"


def test_set_store_rejects_missing_path(isolated_client: TestClient) -> None:
    r = isolated_client.post(
        "/api/settings/models/store",
        json={"path": "/definitely/missing/zzz-12345"},
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "models.store_missing"


def test_set_store_rejects_file_not_directory(isolated_client: TestClient, tmp_path: Path) -> None:
    blob = tmp_path / "blob"
    blob.write_text("hi")
    r = isolated_client.post(
        "/api/settings/models/store",
        json={"path": str(blob)},
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "models.store_not_directory"


def test_set_store_rejects_non_writable_path(
    isolated_client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ro = tmp_path / "readonly"
    ro.mkdir()
    ro.chmod(0o555)
    # The route probes writability via os.access(candidate, os.W_OK). That
    # probe reflects the *real* filesystem permission bits only for a
    # non-root process — running as root (as CI/this host sometimes does),
    # the kernel grants root write access regardless of the 0o555 mode, so
    # the 400 never fires. Force the probe's outcome directly so the test
    # asserts the route's handling of "not writable" rather than the
    # euid-dependent behavior of chmod.
    real_access = os.access

    def _fake_access(path: object, mode: int) -> bool:
        if Path(path) == ro and mode == os.W_OK:
            return False
        return real_access(path, mode)

    monkeypatch.setattr("hal0.api.routes.settings.os.access", _fake_access)
    try:
        r = isolated_client.post(
            "/api/settings/models/store",
            json={"path": str(ro)},
        )
        assert r.status_code == 400
        assert r.json()["error"]["code"] in (
            "models.store_unwritable",
            "models.store_unreadable",
        )
    finally:
        ro.chmod(0o755)


def test_set_store_rejects_empty_path(isolated_client: TestClient) -> None:
    r = isolated_client.post(
        "/api/settings/models/store",
        json={"path": ""},
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "config.invalid"


def test_set_store_idempotent_when_path_unchanged(
    isolated_client: TestClient, tmp_hal0_home: str, tmp_path: Path
) -> None:
    target = tmp_path / "store"
    target.mkdir()
    r1 = isolated_client.post(
        "/api/settings/models/store",
        json={"path": str(target)},
    )
    assert r1.status_code == 200
    r2 = isolated_client.post(
        "/api/settings/models/store",
        json={"path": str(target)},
    )
    assert r2.status_code == 200
    body = r2.json()
    assert body["status"] == "ok"
    # Same path → no move needed on the second hit.
    assert body["migration"] is None
