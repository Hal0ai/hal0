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
from typing import Any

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

    assert [r["id"] for r in scan["relinked"]] == [_MODEL_ID]
    assert scan["relinked"][0]["to"] == str(moved)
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
    store_copy = _seed(cfg_paths.models_dir(), "A", "same.gguf")
    registry = ModelRegistry()
    stale = {}
    for model_id, top in (("first", "gone-1"), ("second", "gone-2")):
        folder = _verified_stale_path(tmp_path, "A", top).parent
        stale[model_id] = folder / "same.gguf"
        registry.add(
            Model(id=model_id, path=str(stale[model_id]), size_bytes=store_copy.stat().st_size)
        )

    scan = _scan()

    assert scan["relinked"] == []
    for model_id in ("first", "second"):
        assert registry.get(model_id).path == str(stale[model_id])
        assert [r["reason"] for r in scan["relink_refused"] if r["id"] == model_id] == [
            "another_row_would_share_it"
        ]


def test_a_row_whose_file_has_another_size_is_left_alone(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    _store_file()
    stale = _verified_stale_path(tmp_path)
    _stale_row("stale", stale, size_bytes=999)

    scan = _scan()

    assert ModelRegistry().get("stale").path == str(stale)
    assert [r["reason"] for r in scan["relink_refused"] if r["id"] == "stale"] == ["size_differs"]


def test_a_row_from_another_folder_is_not_offered_a_file(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    """Nothing in the same folder with the same name: no candidate, so nothing is offered."""
    store_copy = _store_file()
    stale = _verified_stale_path(tmp_path, "Other")
    _stale_row("stale", stale, size_bytes=store_copy.stat().st_size)

    scan = _scan()

    assert ModelRegistry().get("stale").path == str(stale)
    assert scan["relinked"] == []
    assert not [r for r in scan["relink_refused"] if r["id"] == "stale"]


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


# ── The scan-time repair touches only what it can prove (#4206 read) ────────


def _store_file(folder: str = "Used-GGUF", name: str = "used-model-Q4_K_M.gguf") -> Path:
    return _seed(cfg_paths.models_dir(), folder, name)


def _stale_row(model_id: str, path: Path, **kw: Any) -> None:
    ModelRegistry().add(Model(id=model_id, path=str(path), **kw))


def _scan() -> dict[str, Any]:
    """One scan, as ``hal0 model scan`` runs it (no prune), without an app start's own scan."""
    from hal0.config.loader import load_hal0_config
    from hal0.registry.discover import scan_and_register

    return scan_and_register(ModelRegistry(), load_hal0_config().models)


def test_a_row_on_a_disk_that_is_not_mounted_is_left_alone(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    """Registered from an external disk that is not mounted at start: its absence is not proven."""
    store_copy = _store_file()
    disk_file = tmp_path / "usb" / "Used-GGUF" / store_copy.name  # /tmp/.../usb is not there
    _stale_row("on-the-disk", disk_file, size_bytes=store_copy.stat().st_size)

    scan = _scan()

    assert ModelRegistry().get("on-the-disk").path == str(disk_file)
    assert scan["relinked"] == []
    assert {
        "id": "on-the-disk",
        "path": str(disk_file),
        "candidate": str(store_copy),
        "reason": "absence_not_verified",
    } in scan["relink_refused"]


def test_a_bare_file_name_is_not_taken_for_the_rows_file(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    """Only the same folder and name count: a file of that name loose in the store is not it."""
    store_copy = _seed(cfg_paths.models_dir(), ".", "loose.gguf")
    folder = tmp_path / "elsewhere"
    folder.mkdir()
    (folder / "README.txt").write_text("still here", encoding="utf-8")
    _stale_row("hand-placed", folder / "loose.gguf", size_bytes=store_copy.stat().st_size)

    scan = _scan()

    assert ModelRegistry().get("hand-placed").path == str(folder / "loose.gguf")
    assert scan["relinked"] == []
    assert [
        (r["reason"], r["candidate"]) for r in scan["relink_refused"] if r["id"] == "hand-placed"
    ] == [("only_the_file_name_matches", str(store_copy))]


def _verified_stale_path(tmp_path: Path, folder: str = "Used-GGUF", top: str = "old-store") -> Path:
    """A row path outside every scan root whose folder is there and holds something.

    That is a verified absence: an unmounted disk's mount point is an empty
    folder, so an empty folder does not prove the file is gone.
    """
    parent = tmp_path / top / folder
    parent.mkdir(parents=True)
    (parent / "README.txt").write_text("still here", encoding="utf-8")
    return parent / "used-model-Q4_K_M.gguf"


def test_a_row_with_a_projector_and_another_main_file_size_is_left_alone(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    """The model file's own size is compared even for a row with a projector."""
    store_copy = _store_file()
    stale = _verified_stale_path(tmp_path)
    _stale_row(
        "with-projector",
        stale,
        mmproj=str(stale.parent / "mmproj.gguf"),
        size_bytes=store_copy.stat().st_size + 1,
    )

    scan = _scan()

    assert ModelRegistry().get("with-projector").path == str(stale)
    assert [r["reason"] for r in scan["relink_refused"] if r["id"] == "with-projector"] == [
        "size_differs"
    ]


def test_a_pulled_row_is_checked_against_its_file_record(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    store_copy = _store_file()
    stale = _verified_stale_path(tmp_path)
    _stale_row("pulled", stale, size_bytes=999_999)  # the row's own size counts every file
    with connect() as conn:
        repository.insert_model_file(
            conn,
            model_id="pulled",
            rel=stale.name,
            dest=str(stale),
            size_bytes=store_copy.stat().st_size,
            role="model",
        )
        conn.commit()

    scan = _scan()

    assert [r["id"] for r in scan["relinked"]] == ["pulled"]
    assert ModelRegistry().get("pulled").path == str(store_copy)


def test_a_row_with_no_size_on_record_is_not_guessed_at(tmp_hal0_home: str, tmp_path: Path) -> None:
    _store_file()
    stale = _verified_stale_path(tmp_path)
    _stale_row("no-size", stale, size_bytes=0)

    scan = _scan()

    assert ModelRegistry().get("no-size").path == str(stale)
    assert [r["reason"] for r in scan["relink_refused"] if r["id"] == "no-size"] == ["size_unknown"]


def test_a_candidate_a_tombstone_hides_is_left_alone(tmp_hal0_home: str, tmp_path: Path) -> None:
    store_copy = _store_file()
    tombstones.add([store_copy])
    stale = _verified_stale_path(tmp_path)
    _stale_row("hidden", stale, size_bytes=store_copy.stat().st_size)

    scan = _scan()

    assert ModelRegistry().get("hidden").path == str(stale)
    assert [r["reason"] for r in scan["relink_refused"] if r["id"] == "hidden"] == [
        "hidden_by_a_tombstone"
    ]


def test_a_file_another_row_has_through_a_symlinked_store_is_left_alone(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    """Rows store resolved paths; the store may be named through a link."""
    real = tmp_path / "real-store"
    link = tmp_path / "link-store"
    model = _seed(real)
    link.symlink_to(real, target_is_directory=True)
    cfg_paths.hal0_toml().parent.mkdir(parents=True, exist_ok=True)
    cfg_paths.hal0_toml().write_text(f'[models]\nstore = "{link}"\n', encoding="utf-8")
    _stale_row("owner", model.resolve(), size_bytes=model.stat().st_size)
    stale = _verified_stale_path(tmp_path)
    _stale_row("stale", stale, size_bytes=model.stat().st_size)

    scan = _scan()

    assert ModelRegistry().get("stale").path == str(stale)
    assert [
        (r["reason"], r.get("held_by")) for r in scan["relink_refused"] if r["id"] == "stale"
    ] == [("another_row_points_at_it", "owner")]


def test_a_relink_records_the_old_path_and_leaves_unrelated_tombstones(
    tmp_hal0_home: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store_copy = _store_file()
    stale = _verified_stale_path(tmp_path)
    _stale_row("moved", stale, size_bytes=store_copy.stat().st_size)
    unrelated_old = stale.parent.parent / "Other-GGUF" / "other.gguf"
    unrelated_new = _store_file("Other-GGUF", "other.gguf")
    tombstones.add([unrelated_old])
    before = tombstones.load()

    with caplog.at_level("INFO", logger="hal0.registry.discover"):
        scan = _scan()

    assert scan["relinked"] == [
        {"id": "moved", "from": str(stale), "to": str(store_copy), "via": "same_place"}
    ]
    assert any(
        str(stale) in r.getMessage() and str(store_copy) in r.getMessage()
        for r in caplog.records
        if "relinked" in r.getMessage()
    )
    assert tombstones.load() == before
    assert unrelated_new.exists()


def test_a_folder_an_older_move_took_whole_is_re_pointed_while_its_old_store_holds_something(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    """The usual 1.8.x case: the default store kept its .tmp folder, so the absence is proven."""
    store_copy = _store_file()
    old_root = tmp_path / "old-default-store"
    (old_root / ".tmp").mkdir(parents=True)
    cfg = cfg_paths.hal0_toml()
    _stale_row(
        "moved-whole",
        old_root / "Used-GGUF" / store_copy.name,
        size_bytes=store_copy.stat().st_size,
    )
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(f'[models]\nroots = ["{old_root}"]\n', encoding="utf-8")

    scan = _scan()

    assert [r["id"] for r in scan["relinked"]] == ["moved-whole"]


def test_a_folder_an_older_move_took_whole_from_a_now_empty_store_is_only_reported(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    """With nothing left in the old store the absence is not proven: report, do not re-point."""
    store_copy = _store_file()
    old_root = tmp_path / "old-empty-store"
    old_root.mkdir()
    stale = old_root / "Used-GGUF" / store_copy.name
    _stale_row("moved-whole", stale, size_bytes=store_copy.stat().st_size)
    cfg = cfg_paths.hal0_toml()
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(f'[models]\nroots = ["{old_root}"]\n', encoding="utf-8")

    scan = _scan()

    assert ModelRegistry().get("moved-whole").path == str(stale)
    assert [r["reason"] for r in scan["relink_refused"] if r["id"] == "moved-whole"] == [
        "absence_not_verified"
    ]


def test_a_switch_after_a_stopped_run_finished_its_copy_re_points_the_rows(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    """hal0-api cannot cancel the copy's thread: a stopped run can move everything and never switch.

    The rerun finds the old store empty and only switches; the store it
    switches from is the one the setting named, so the rows below it are
    re-pointed there and then, whatever the scan would make of them.
    """
    old_file = _seed(cfg_paths.models_dir())
    target = tmp_path / "new-store"
    with TestClient(create_app()) as client:  # registers the file in the old store
        _bind_slot(tmp_hal0_home)
        target.mkdir()
        os.replace(old_file.parent, target / old_file.parent.name)  # what the thread finished
        r = client.post(_STORE, json={"path": str(target)})

    assert r.status_code == 200, r.text
    assert r.json()["migration"] is None  # nothing left to move
    assert r.json()["repointed"] == [_MODEL_ID]
    assert _path_a_slot_load_uses(_MODEL_ID) == str(target / "Used-GGUF" / old_file.name)


# ── Rows under a store the setting named before (#4206 Decision) ─────────────


def _set_store(store: Path) -> None:
    cfg_paths.hal0_toml().parent.mkdir(parents=True, exist_ok=True)
    cfg_paths.hal0_toml().write_text(f'[models]\nstore = "{store}"\n', encoding="utf-8")


def _record_settings_change(data: dict[str, Any]) -> None:
    """One settings-change event in the activity log, as hal0-api's event sink writes it."""
    from hal0.activity import AuditStore

    store = AuditStore(cfg_paths.activity_db())
    store.init_schema()
    asyncio.run(
        store.record_event(
            {"type": "system.config_save", "severity": "info", "message": "store", "data": data}
        )
    )


def _moved_model(
    old_store: Path, new_store: Path, rel: str = "Used-GGUF/used-model-Q4_K_M.gguf"
) -> Path:
    """A model registered under ``old_store`` whose file now sits at the same place in ``new_store``."""
    new_file = new_store / rel
    new_file.parent.mkdir(parents=True, exist_ok=True)
    new_file.write_bytes(b"GGUF" + b"\0" * 2048)
    _stale_row("moved", old_store / rel, size_bytes=new_file.stat().st_size)
    return new_file


def test_a_default_store_an_older_move_emptied_is_repaired(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    """The usual 1.8.x case: the default store, nothing left in it, the setting on another store."""
    default = cfg_paths.models_dir()
    default.mkdir(parents=True, exist_ok=True)
    assert list(default.iterdir()) == []
    new_store = tmp_path / "new-store"
    _set_store(new_store)
    new_file = _moved_model(default, new_store)

    scan = _scan()

    assert [(r["id"], r["to"], r["via"]) for r in scan["relinked"]] == [
        ("moved", str(new_file), "default_store")
    ]
    assert _path_a_slot_load_uses("moved") == str(new_file)


def test_a_former_store_the_change_record_names_is_repaired(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    from hal0.registry import model_store

    old_store, new_store = tmp_path / "custom-a", tmp_path / "custom-b"
    _set_store(new_store)
    model_store.record_store_change(
        {"state": "completed", "source": str(old_store), "target": str(new_store)}
    )
    new_file = _moved_model(old_store, new_store)

    scan = _scan()

    assert [(r["to"], r["via"]) for r in scan["relinked"]] == [
        (str(new_file), "store_change_record")
    ]


def test_a_custom_to_custom_move_is_repaired_through_the_activity_log(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    """The old store's parent folder is gone with it; only the event log still names it."""
    old_store, new_store = tmp_path / "custom-a", tmp_path / "custom-b"
    _record_settings_change({"store": str(old_store), "migrated_files": 0})
    _set_store(new_store)
    new_file = _moved_model(old_store, new_store)

    scan = _scan()

    assert [(r["to"], r["via"]) for r in scan["relinked"]] == [(str(new_file), "activity_log")]


def test_a_flat_layout_is_repaired_from_a_former_store(tmp_hal0_home: str, tmp_path: Path) -> None:
    old_store, new_store = tmp_path / "custom-a", tmp_path / "custom-b"
    _record_settings_change({"store": str(old_store)})
    _set_store(new_store)
    new_file = _moved_model(old_store, new_store, rel="flat-Q4_K_M.gguf")

    scan = _scan()

    assert [(r["to"], r["via"]) for r in scan["relinked"]] == [(str(new_file), "activity_log")]


def test_a_former_store_row_whose_new_file_has_another_size_is_reported(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    old_store, new_store = tmp_path / "custom-a", tmp_path / "custom-b"
    _record_settings_change({"store": str(old_store)})
    _set_store(new_store)
    _moved_model(old_store, new_store)
    ModelRegistry().update("moved", {"size_bytes": 1})

    scan = _scan()

    assert scan["relinked"] == []
    assert [r["reason"] for r in scan["relink_refused"] if r["id"] == "moved"] == ["size_differs"]


def test_a_value_that_is_the_current_store_or_above_it_is_not_a_former_store(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    from hal0.config.loader import load_hal0_config
    from hal0.registry.discover import former_stores

    new_store = tmp_path / "stores" / "custom-b"
    _set_store(new_store)
    for value in (
        str(new_store),
        str(new_store.parent),
        "/",
        "relative/store",
        str(tmp_path / "ok"),
    ):
        _record_settings_change({"store": value})

    named = dict(former_stores(load_hal0_config().models))

    assert Path(new_store) not in named
    assert Path(new_store.parent) not in named
    assert Path("/") not in named
    assert named[tmp_path / "ok"] == ["activity_log"]
    assert named[cfg_paths.models_dir()] == ["default_store"]


def test_an_unreadable_activity_log_leaves_the_scan_working_on_the_narrowed_rule(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    old_store, new_store = tmp_path / "custom-a", tmp_path / "custom-b"
    db = cfg_paths.activity_db()
    db.parent.mkdir(parents=True, exist_ok=True)
    db.write_bytes(b"this is not a sqlite file")
    _set_store(new_store)
    new_file = _moved_model(old_store, new_store)

    scan = _scan()

    assert scan["relinked"] == []
    assert [
        (r["reason"], r["candidate"]) for r in scan["relink_refused"] if r["id"] == "moved"
    ] == [("absence_not_verified", str(new_file))]


def test_the_repoint_command_shows_first_and_re_points_on_apply(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    """``hal0 model repoint --from <old store>``: the operator names the former store."""
    old_store, new_store = tmp_path / "custom-a", tmp_path / "custom-b"
    _set_store(new_store)
    with TestClient(create_app()) as client:
        # After the app's own start-up scan, which would register the moved
        # file as a second model and so hold it.
        new_file = _moved_model(old_store, new_store)
        dry = client.post("/api/models/repoint", json={"from": str(old_store)}).json()
        unchanged = ModelRegistry().get("moved").path
        applied = client.post(
            "/api/models/repoint", json={"from": str(old_store), "apply": True}
        ).json()
        bad = client.post("/api/models/repoint", json={"from": str(new_store)})

    assert dry["applied"] is False
    assert [(r["id"], r["to"], r["via"]) for r in dry["would_repoint"]] == [
        ("moved", str(new_file), "operator")
    ]
    assert unchanged == str(old_store / "Used-GGUF" / new_file.name)
    assert [(r["id"], r["to"]) for r in applied["repointed"]] == [("moved", str(new_file))]
    assert ModelRegistry().get("moved").path == str(new_file)
    assert bad.status_code == 400
    assert bad.json()["error"]["code"] == "models.repoint_invalid_from"


# ── More of the read's cases ──────────────────────────────────────────────


def test_a_split_row_with_a_part_missing_is_left_whole(tmp_hal0_home: str, tmp_path: Path) -> None:
    old_store, new_store = tmp_path / "custom-a", tmp_path / "custom-b"
    _record_settings_change({"store": str(old_store)})
    _set_store(new_store)
    part1 = new_store / "Split" / "m-00001-of-00002.gguf"
    part1.parent.mkdir(parents=True)
    part1.write_bytes(b"1" * 100)
    _stale_row(
        "split",
        old_store / "Split" / part1.name,
        size_bytes=200,
        metadata={
            "shards": [
                str(old_store / "Split" / "m-00001-of-00002.gguf"),
                str(old_store / "Split" / "m-00002-of-00002.gguf"),
            ]
        },
    )

    scan = _scan()

    assert scan["relinked"] == []
    assert [r["reason"] for r in scan["relink_refused"] if r["id"] == "split"] == ["parts_missing"]


def test_a_hard_link_of_a_registered_file_is_left_alone(tmp_hal0_home: str, tmp_path: Path) -> None:
    """Another path, the same file: the inode check, apart from the resolved-path check."""
    owned = _store_file("Owner-GGUF", "owner.gguf")
    _stale_row("owner", owned, size_bytes=owned.stat().st_size)
    linked = cfg_paths.models_dir() / "Used-GGUF" / "used-model-Q4_K_M.gguf"
    linked.parent.mkdir(parents=True, exist_ok=True)
    os.link(owned, linked)
    stale = _verified_stale_path(tmp_path)
    _stale_row("stale", stale, size_bytes=owned.stat().st_size)

    scan = _scan()

    assert [
        (r["reason"], r.get("held_by")) for r in scan["relink_refused"] if r["id"] == "stale"
    ] == [("another_row_points_at_it", "owner")]


def test_a_custom_store_whose_folder_went_with_the_move_is_only_reported(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    """Named by no record: the narrowed rule, and its folder is gone, so the absence is unproven."""
    old_store, new_store = tmp_path / "custom-a", tmp_path / "custom-b"
    _set_store(new_store)
    new_file = _moved_model(old_store, new_store)

    scan = _scan()

    assert [
        (r["reason"], r["candidate"]) for r in scan["relink_refused"] if r["id"] == "moved"
    ] == [("absence_not_verified", str(new_file))]


def test_a_row_directly_below_a_top_level_folder_is_re_pointed(tmp_hal0_home: str) -> None:
    """``/<top>/x.gguf``: the old root is ``/``, which already ends in a separator.

    The row names a file in ``/tmp`` that is not there; nothing is written
    there. Its folder exists and holds something, so the absence is proven,
    and the same folder and name sit in the store.
    """
    gone = Path("/tmp") / f"hal0-relink-4206-{os.getpid()}.gguf"
    assert not os.path.lexists(gone)
    new_file = _store_file("tmp", gone.name)
    _stale_row("top", gone, size_bytes=new_file.stat().st_size)

    scan = _scan()

    assert [(r["id"], r["to"]) for r in scan["relinked"]] == [("top", str(new_file))]
    assert ModelRegistry().get("top").path == str(new_file)


def test_a_side_file_at_neither_place_is_named(tmp_hal0_home: str, tmp_path: Path) -> None:
    old_store, new_store = tmp_path / "custom-a", tmp_path / "custom-b"
    _record_settings_change({"store": str(old_store)})
    _set_store(new_store)
    new_file = _moved_model(old_store, new_store)
    ModelRegistry().update("moved", {"mmproj": str(old_store / "Used-GGUF" / "mmproj-gone.gguf")})

    scan = _scan()

    assert scan["relinked"][0]["side_files_missing"] == ["mmproj"]
    assert ModelRegistry().get("moved").path == str(new_file)


def test_a_path_with_dot_dot_cannot_climb_out_of_the_store(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    old_store, new_store = tmp_path / "custom-a", tmp_path / "custom-b"
    _record_settings_change({"store": str(old_store)})
    _set_store(new_store)
    new_file = _moved_model(old_store, new_store)
    ModelRegistry().update("moved", {"path": f"{old_store}/Used-GGUF/../Used-GGUF/{new_file.name}"})

    scan = _scan()

    assert [r["to"] for r in scan["relinked"]] == [str(new_file)]


def test_rebase_paths_keeps_a_path_whose_old_place_is_still_there(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    old, new = tmp_path / "old", tmp_path / "new"
    _touch(old / "M" / "m.gguf")
    _touch(new / "M" / "m.gguf")
    registry = ModelRegistry()
    registry.add(Model(id="m", path=str(old / "M" / "m.gguf")))

    assert registry.rebase_paths([(str(old), str(new))]) == []
    assert registry.rebase_paths([(str(old), str(new))], require_old_gone=False) == ["m"]
    assert registry.get("m").path == str(new / "M" / "m.gguf")


def test_rebase_paths_limited_to_one_model_leaves_other_models_blobs(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    old, new = tmp_path / "old", tmp_path / "new"
    for name in ("a.gguf", "b.gguf"):
        _touch(new / name)
    registry = ModelRegistry()
    registry.add(Model(id="a", path=str(old / "a.gguf")))
    registry.add(Model(id="b", path=str(old / "b.gguf")))
    with connect() as conn:
        for model_id, sha in (("a", "a" * 64), ("b", "b" * 64)):
            repository.insert_model_file(
                conn,
                model_id=model_id,
                rel=f"{model_id}.gguf",
                dest=str(old / f"{model_id}.gguf"),
                sha256=sha,
            )
            repository.insert_blob(
                conn, sha256=sha, size_bytes=1, blob_path=str(old / f"{model_id}.gguf")
            )
        conn.commit()

    assert registry.rebase_paths([(str(old), str(new))], model_ids={"a"}) == ["a"]

    with connect() as conn:
        assert repository.get_blob(conn, "a" * 64)["blob_path"] == str(new / "a.gguf")
        assert repository.get_blob(conn, "b" * 64)["blob_path"] == str(old / "b.gguf")


# ── The fourth read's cases ───────────────────────────────────────────────

_FILE = "used-model-Q4_K_M.gguf"  # the file name _moved_model and _store_file use


@pytest.mark.parametrize("apply", ["false", "0", "true", 0, 1, None, []])
def test_the_repoint_command_applies_only_on_a_json_true(
    tmp_hal0_home: str, tmp_path: Path, apply: Any
) -> None:
    """``"false"`` must never read as a yes; a request with no body is no apply either."""
    old_store, new_store = tmp_path / "custom-a", tmp_path / "custom-b"
    _set_store(new_store)
    with TestClient(create_app()) as client:
        _moved_model(old_store, new_store)
        r = client.post("/api/models/repoint", json={"from": str(old_store), "apply": apply})
        no_body = client.post("/api/models/repoint")

    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "models.repoint_invalid_apply"
    assert no_body.status_code == 400, no_body.text
    assert ModelRegistry().get("moved").path == str(old_store / "Used-GGUF" / _FILE)


def test_a_former_store_row_with_nothing_at_the_same_place_is_reported(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    """Gone from the former store and not in this one: the scan and the command's dry run name it."""
    old_store, new_store = tmp_path / "custom-a", tmp_path / "custom-b"
    _record_settings_change({"store": str(old_store)})
    _set_store(new_store)
    new_store.mkdir(parents=True)
    old = old_store / "Used-GGUF" / _FILE
    _stale_row("gone", old, size_bytes=2052)
    expected = {
        "id": "gone",
        "path": str(old),
        "candidate": str(new_store / "Used-GGUF" / _FILE),
        "reason": "not_in_the_store",
    }

    scan = _scan()
    with TestClient(create_app()) as client:
        dry = client.post("/api/models/repoint", json={"from": str(old_store)}).json()

    assert expected in scan["relink_refused"]
    assert dry["would_repoint"] == []
    assert dry["refused"] == [expected]
    assert ModelRegistry().get("gone").path == str(old)


def _empty_folder_row(tmp_path: Path) -> tuple[Path, Path]:
    """A row outside every root whose folder is there but empty, and its file in the store.

    An unmounted disk's mount point is such an empty folder, so the re-point
    does not take the store's file for the row's.
    """
    store_copy = _store_file()
    parent = tmp_path / "old-store" / "Used-GGUF"
    parent.mkdir(parents=True)
    stale = parent / store_copy.name
    _stale_row("stale", stale, size_bytes=store_copy.stat().st_size)
    return stale, store_copy


def test_a_row_in_an_empty_folder_is_not_re_pointed(tmp_hal0_home: str, tmp_path: Path) -> None:
    stale, store_copy = _empty_folder_row(tmp_path)

    scan = _scan()

    assert scan["relinked"] == []
    assert {
        "id": "stale",
        "path": str(stale),
        "candidate": str(store_copy),
        "reason": "absence_not_verified",
    } in scan["relink_refused"]
    assert ModelRegistry().get("stale").path == str(stale)


@pytest.mark.parametrize("referenced", [False, True])
def test_a_row_the_same_scan_prunes_is_reported_as_pruned_only(
    tmp_hal0_home: str, tmp_path: Path, referenced: bool
) -> None:
    """The prune trusts an existing folder, the re-point does not: say which one happened."""
    from hal0.config.loader import load_hal0_config
    from hal0.registry.discover import scan_and_register

    stale, _store_copy = _empty_folder_row(tmp_path)

    scan = scan_and_register(
        ModelRegistry(),
        load_hal0_config().models,
        prune=True,
        protected_ids={"stale"} if referenced else set(),
    )

    reasons = [r["reason"] for r in scan["relink_refused"] if r["id"] == "stale"]
    if referenced:
        # Kept by the prune, so it is still there to repair.
        assert scan["missing_referenced"] == ["stale"]
        assert reasons == ["absence_not_verified"]
        assert ModelRegistry().get("stale").path == str(stale)
    else:
        assert scan["pruned"] == ["stale"]
        assert reasons == []
        assert not ModelRegistry().has("stale")


def test_the_longest_of_two_nested_former_stores_wins(tmp_hal0_home: str, tmp_path: Path) -> None:
    outer, inner, new_store = tmp_path / "a", tmp_path / "a" / "sub", tmp_path / "s"
    _record_settings_change({"store": str(outer)})
    _record_settings_change({"store": str(inner)})
    _set_store(new_store)
    right = _moved_model(inner, new_store, rel="x/y.gguf")
    wrong = new_store / "sub" / "x" / "y.gguf"  # where the outer store's rule would look
    wrong.parent.mkdir(parents=True)
    wrong.write_bytes(right.read_bytes())

    scan = _scan()

    assert [(r["id"], r["to"]) for r in scan["relinked"] if r["id"] == "moved"] == [
        ("moved", str(right))
    ]
    assert ModelRegistry().get("moved").path == str(right)


def test_a_former_store_inside_the_current_store(tmp_hal0_home: str, tmp_path: Path) -> None:
    """The setting moved up a level: rows below the old folder whose file is gone follow."""
    new_store = tmp_path / "s"
    old_store = new_store / "old"
    _record_settings_change({"store": str(old_store)})
    _set_store(new_store)
    moved_file = _moved_model(old_store, new_store, rel="q/x.gguf")
    still = old_store / "r" / "z.gguf"  # never moved, still there
    still.parent.mkdir(parents=True)
    still.write_bytes(b"GGUF" + b"\0" * 2048)
    _stale_row("still", still, size_bytes=still.stat().st_size)

    scan = _scan()

    assert [(r["id"], r["to"]) for r in scan["relinked"]] == [("moved", str(moved_file))]
    assert ModelRegistry().get("still").path == str(still)
    assert not [r for r in scan["relink_refused"] if r["id"] == "still"]


def test_the_guides_hand_step_for_a_file_another_row_holds(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    """A rescan registered the moved file again: PUT the old row's path, then remove the second.

    The second row's file is the first row's now, so removing the second with
    its files kept must not hide that file, and the first keeps working.
    """
    old_store, new_store = tmp_path / "custom-a", tmp_path / "custom-b"
    _record_settings_change({"store": str(old_store)})
    _set_store(new_store)
    with TestClient(create_app()) as client:
        new_file = _moved_model(old_store, new_store)
        _stale_row("rescanned", new_file, size_bytes=new_file.stat().st_size)
        held = _scan()
        put = client.put("/api/models/moved", json={"path": str(new_file)})
        removed = client.delete("/api/models/rescanned", params={"delete_files": "false"})
        after = _scan()

    assert [
        (r["reason"], r.get("held_by")) for r in held["relink_refused"] if r["id"] == "moved"
    ] == [("another_row_points_at_it", "rescanned")]
    assert put.status_code == 200, put.text
    assert removed.status_code == 200, removed.text
    assert removed.json()["files_kept"] == [{"path": str(new_file), "reason": "shared:moved"}]
    assert removed.json()["tombstoned"] == []
    assert not tombstones.is_tombstoned(str(new_file), tombstones.load())
    assert new_file.exists()
    assert _path_a_slot_load_uses("moved") == str(new_file)
    assert not ModelRegistry().has("rescanned")
    assert after["added"] == []
    assert not [r for r in after["relink_refused"] if r["id"] == "moved"]


def test_an_flm_row_left_under_a_former_store_is_neither_repaired_nor_reported(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    """FLM rows follow [models].flm_store (#4174); a 1.8.x move's folder is not a file to offer."""
    old_store, new_store = tmp_path / "custom-a", tmp_path / "custom-b"
    _record_settings_change({"store": str(old_store)})
    _set_store(new_store)
    moved = new_store / "flm" / "models" / "qwen3-0.6b"
    moved.mkdir(parents=True)
    (moved / "model.q4nx").write_bytes(b"FLM")
    old = old_store / "flm" / "models" / "qwen3-0.6b"
    _stale_row("qwen3:0.6b", old, provider="flm", metadata={"runtime": "flm"})

    scan = _scan()

    assert not [r for r in scan["relinked"] if r["id"] == "qwen3:0.6b"]
    assert not [r for r in scan["relink_refused"] if r["id"] == "qwen3:0.6b"]
    assert ModelRegistry().get("qwen3:0.6b").path == str(old)
