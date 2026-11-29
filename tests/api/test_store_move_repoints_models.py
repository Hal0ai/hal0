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
    folder.mkdir()  # the folder is there, so the absence is verified
    _stale_row("hand-placed", folder / "loose.gguf", size_bytes=store_copy.stat().st_size)
    _bind_slot(tmp_hal0_home, "hand-placed")  # so the prune keeps the row

    scan = _scan()

    assert ModelRegistry().get("hand-placed").path == str(folder / "loose.gguf")
    assert scan["relinked"] == []
    assert not [r for r in scan["relink_refused"] if r["id"] == "hand-placed"]


def _verified_stale_path(tmp_path: Path, folder: str = "Used-GGUF") -> Path:
    """A row path outside every scan root whose folder is still there: a verified absence."""
    parent = tmp_path / "old-store" / folder
    parent.mkdir(parents=True)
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
    assert [r["reason"] for r in scan["relink_refused"] if r["id"] == "stale"] == [
        "another_row_points_at_it"
    ]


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

    assert scan["relinked"] == [{"id": "moved", "from": str(stale), "to": str(store_copy)}]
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
