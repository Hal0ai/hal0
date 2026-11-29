"""A model store move takes the models' registry paths with it (#4206).

Before, every registry row kept the absolute path of its file in the old store,
and the rescan after the switch skipped each moved file as an id collision, so
no slot could load a model that moved. The switch now re-points the rows of the
entries it moved, and a scan re-points a row an earlier move left behind when
it finds the same file at the same place in the current store.
"""

from __future__ import annotations

import asyncio
import os
import tomllib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hal0.api import create_app
from hal0.config import paths as cfg_paths
from hal0.db import repository
from hal0.db.connection import connect
from hal0.providers.container import _resolve_model_path
from hal0.registry import tombstones
from hal0.registry.model import Model
from hal0.registry.store import ModelRegistry
from hal0.slots.manager import SlotManager

_STORE = "/api/settings/models/store"
_MODEL_ID = "used-model-q4-k-m"


@pytest.fixture(autouse=True)
def _no_chat_template_seed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("hal0.templates.seed_chat_templates", lambda: None)


def _seed(store: Path, folder: str = "Used-GGUF", name: str = "used-model-Q4_K_M.gguf") -> Path:
    (store / folder).mkdir(parents=True, exist_ok=True)
    model = store / folder / name
    model.write_bytes(b"GGUF" + b"\0" * 2048)
    return model


def _bind_slot(tmp_hal0_home: str, model_id: str = _MODEL_ID) -> None:
    slots = Path(tmp_hal0_home) / "etc" / "hal0" / "slots"
    slots.mkdir(parents=True, exist_ok=True)
    (slots / "chat.toml").write_text(
        f'name = "chat"\nport = 8081\ntype = "llm"\n[model]\ndefault = "{model_id}"\n',
        encoding="utf-8",
    )


def _path_a_slot_load_uses(model_id: str) -> str:
    """Resolve the model the way a slot load does: its model info, then the provider's path."""
    info = asyncio.run(SlotManager()._resolve_model_info(model_id))
    return _resolve_model_path(info)


def _configured_store() -> str | None:
    toml = cfg_paths.hal0_toml()
    return tomllib.loads(toml.read_text(encoding="utf-8")).get("models", {}).get("store")


def test_a_moved_model_is_found_where_a_slot_load_looks_for_it(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    _seed(cfg_paths.models_dir())
    target = tmp_path / "new-store"
    target.mkdir()
    with TestClient(create_app()) as client:  # the start-up scan registers the file
        _bind_slot(tmp_hal0_home)
        before = _path_a_slot_load_uses(_MODEL_ID)
        r = client.post(_STORE, json={"path": str(target), "migrate": True})

    assert r.status_code == 200, r.text
    assert r.json()["repointed"] == [_MODEL_ID]
    assert not [s for s in r.json()["scan"]["skipped"] if s["reason"].startswith("id_collision")]
    after = _path_a_slot_load_uses(_MODEL_ID)
    assert after == str(target / "Used-GGUF" / "used-model-Q4_K_M.gguf")
    assert Path(after).is_file()
    assert not Path(before).exists()
    assert ModelRegistry().get(_MODEL_ID).path == after
    assert _configured_store() == str(target)


def _left_by_an_earlier_move(tmp_hal0_home: str, target: Path) -> Path:
    """The state a move before this fix left: the setting switched, the file moved, the row not.

    Returns the file's new path.
    """
    old_file = cfg_paths.models_dir() / "Used-GGUF" / "used-model-Q4_K_M.gguf"
    (target / "Used-GGUF").mkdir(parents=True)
    moved = target / "Used-GGUF" / old_file.name
    os.replace(old_file, moved)
    cfg_paths.hal0_toml().parent.mkdir(parents=True, exist_ok=True)
    cfg_paths.hal0_toml().write_text(f'[models]\nstore = "{target}"\n', encoding="utf-8")
    assert ModelRegistry().get(_MODEL_ID).path == str(old_file)
    return moved


def test_a_row_an_earlier_move_left_behind_is_repaired_by_a_scan(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    """``hal0 model scan`` (``POST /api/models/scan``) re-points it, keeping its id and slot binding."""
    _seed(cfg_paths.models_dir())
    with TestClient(create_app()) as client:  # registers the file in the old store
        _bind_slot(tmp_hal0_home)
        moved = _left_by_an_earlier_move(tmp_hal0_home, tmp_path / "new-store")
        scan = client.post("/api/models/scan", json={}).json()
        again = client.post("/api/models/scan", json={}).json()

    assert scan["relinked"] == [_MODEL_ID]
    assert again["relinked"] == []
    assert _path_a_slot_load_uses(_MODEL_ID) == str(moved)
    slot = (Path(tmp_hal0_home) / "etc" / "hal0" / "slots" / "chat.toml").read_text()
    assert f'default = "{_MODEL_ID}"' in slot


def test_a_row_an_earlier_move_left_behind_is_repaired_at_the_next_start(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    """The start-up scan repairs it too, also for a model a slot uses, which its prune keeps."""
    _seed(cfg_paths.models_dir())
    with TestClient(create_app()):
        pass
    _bind_slot(tmp_hal0_home)
    moved = _left_by_an_earlier_move(tmp_hal0_home, tmp_path / "new-store")

    with TestClient(create_app()):
        pass

    assert _path_a_slot_load_uses(_MODEL_ID) == str(moved)


def test_a_scan_does_not_guess_between_two_rows_that_would_share_a_file(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    store = cfg_paths.models_dir()
    registry = ModelRegistry()
    for model_id, gone in (("first", "gone-1"), ("second", "gone-2")):
        registry.add(Model(id=model_id, path=str(tmp_path / gone / "A" / "same.gguf")))
    _seed(store, "A", "same.gguf")
    with TestClient(create_app()) as client:
        scan = client.post("/api/models/scan", json={}).json()

    assert scan["relinked"] == []
    assert registry.get("first").path == str(tmp_path / "gone-1" / "A" / "same.gguf")
    assert registry.get("second").path == str(tmp_path / "gone-2" / "A" / "same.gguf")


@pytest.mark.parametrize(
    ("old_path", "size_bytes", "why"),
    [
        ("{gone}/Other/used-model-Q4_K_M.gguf", 0, "another place in the store"),
        ("{gone}/Used-GGUF/used-model-Q4_K_M.gguf", 999, "another size"),
    ],
    ids=["other-relative-path", "other-size"],
)
def test_a_scan_relinks_only_the_same_file_at_the_same_place(
    tmp_hal0_home: str, tmp_path: Path, old_path: str, size_bytes: int, why: str
) -> None:
    registry = ModelRegistry()
    stale = old_path.format(gone=tmp_path / "gone")
    registry.add(Model(id="stale", path=stale, size_bytes=size_bytes))
    _seed(cfg_paths.models_dir())
    with TestClient(create_app()) as client:
        scan = client.post("/api/models/scan", json={}).json()

    assert scan["relinked"] == [], why
    assert registry.get("stale").path == stale


# ── The registry's re-point ───────────────────────────────────────────────


def _touch(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    return path


def test_rebase_paths_moves_every_path_of_a_moved_model_and_nothing_else(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    old, new = tmp_path / "old", tmp_path / "new"
    for name in ("model.gguf", "mmproj.gguf", "draft.gguf", "part-2.gguf", "template.jinja"):
        _touch(new / "M" / name)
    _touch(old / "Stays" / "stays.gguf")
    registry = ModelRegistry()
    registry.add(
        Model(
            id="moved",
            path=str(old / "M" / "model.gguf"),
            mmproj=str(old / "M" / "mmproj.gguf"),
            draft=str(old / "M" / "draft.gguf"),
            chat_template=str(old / "M" / "template.jinja"),
            metadata={"shards": [str(old / "M" / "model.gguf"), str(old / "M" / "part-2.gguf")]},
        )
    )
    registry.add(Model(id="stays", path=str(old / "Stays" / "stays.gguf")))
    with connect() as conn:
        repository.insert_model_file(
            conn, model_id="moved", rel="model.gguf", dest=str(old / "M" / "model.gguf")
        )
        repository.insert_blob(
            conn, sha256="a" * 64, size_bytes=1, blob_path=str(old / "M" / "model.gguf")
        )
        repository.insert_blob(
            conn, sha256="b" * 64, size_bytes=1, blob_path=str(old / "Stays" / "stays.gguf")
        )
        conn.commit()

    changed = registry.rebase_paths(
        [(str(old / "M"), str(new / "M")), (str(old / "Stays"), str(new / "Stays"))]
    )

    assert changed == ["moved"]
    moved = registry.get("moved")
    assert moved.path == str(new / "M" / "model.gguf")
    assert moved.mmproj == str(new / "M" / "mmproj.gguf")
    assert moved.draft == str(new / "M" / "draft.gguf")
    assert moved.chat_template == str(new / "M" / "template.jinja")
    assert moved.metadata["shards"] == [
        str(new / "M" / "model.gguf"),
        str(new / "M" / "part-2.gguf"),
    ]
    # Nothing is at the new place of what did not move, so it keeps its path.
    assert registry.get("stays").path == str(old / "Stays" / "stays.gguf")
    with connect() as conn:
        assert repository.list_model_files(conn, "moved")[0]["dest"] == str(
            new / "M" / "model.gguf"
        )
        assert repository.get_blob(conn, "a" * 64)["blob_path"] == str(new / "M" / "model.gguf")
        assert repository.get_blob(conn, "b" * 64)["blob_path"] == str(old / "Stays" / "stays.gguf")


def test_rebase_paths_can_be_limited_to_some_models(tmp_hal0_home: str, tmp_path: Path) -> None:
    old, new = tmp_path / "old", tmp_path / "new"
    _touch(new / "a.gguf")
    _touch(new / "b.gguf")
    registry = ModelRegistry()
    registry.add(Model(id="a", path=str(old / "a.gguf")))
    registry.add(Model(id="b", path=str(old / "b.gguf")))

    assert registry.rebase_paths([(str(old), str(new))], model_ids={"a"}) == ["a"]
    assert registry.get("b").path == str(old / "b.gguf")


# ── Tombstones move with the files they hide ──────────────────────────────


def test_a_deleted_models_kept_file_stays_hidden_after_a_move(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    kept = _seed(cfg_paths.models_dir(), "Deleted-GGUF", "deleted-Q4_K_M.gguf")
    target = tmp_path / "new-store"
    target.mkdir()
    with TestClient(create_app()) as client:
        r = client.delete("/api/models/deleted-q4-k-m", params={"delete_files": "false"})
        assert r.status_code == 200, r.text
        assert any(Path(t) == kept.resolve() for t in tombstones.load())
        moved = client.post(_STORE, json={"path": str(target), "migrate": True})
        scan = client.post("/api/models/scan", json={}).json()

    assert moved.status_code == 200, moved.text
    assert "deleted-q4-k-m" not in moved.json()["scan"]["added"]
    assert "deleted-q4-k-m" not in scan["added"]
    entries = tombstones.load()
    assert str((target / "Deleted-GGUF" / kept.name).resolve()) in entries


def test_a_tombstone_whose_file_stayed_is_not_moved(tmp_path: Path, tmp_hal0_home: str) -> None:
    old, new = tmp_path / "old", tmp_path / "new"
    stayed = _touch(old / "Stayed" / "x.gguf")
    _touch(new / "Stayed" / "x.gguf")  # a copy, but the original is still there
    tombstones.add([stayed])

    assert tombstones.rebase([(old / "Stayed", new / "Stayed")]) == []
    assert str(stayed.resolve()) in tombstones.load()
