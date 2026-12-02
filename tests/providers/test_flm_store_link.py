"""Tests for ensure_host_flm_store_link (host flm pull → configured store).

flm hardcodes ``$HOME/.config/flm/models`` and has no dir flag, so a host
``flm pull`` writes there — not the (possibly relocated) ``flm_store`` the
progress poller + serving container use. ``ensure_host_flm_store_link``
symlinks flm's default path onto the resolved store (migrating any legacy
content first) so the two agree.
"""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hal0.providers import flm


@pytest.fixture
def stores(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Patch flm's default path + resolved store to tmp dirs; return (default, store)."""
    default = tmp_path / "home" / ".config" / "flm" / "models"
    store = tmp_path / "mnt" / "flm-store"
    monkeypatch.setattr("hal0.config.paths.default_flm_models_dir", lambda: str(default))
    monkeypatch.setattr("hal0.config.paths.flm_models_dir", lambda: str(store))
    return default, store


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def test_noop_when_store_is_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    same = tmp_path / ".config" / "flm" / "models"
    monkeypatch.setattr("hal0.config.paths.default_flm_models_dir", lambda: str(same))
    monkeypatch.setattr("hal0.config.paths.flm_models_dir", lambda: str(same))
    out = flm.ensure_host_flm_store_link()
    assert out == str(same)
    # No symlink is fabricated when there is nothing to reconcile.
    assert not same.is_symlink()


@pytest.mark.parametrize("overlap", ["same", "store-inside-cache", "cache-inside-store"])
def test_overlapping_store_and_cache_refuse_without_moving_files(
    stores: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, overlap: str
) -> None:
    default, store = stores
    default.mkdir(parents=True)
    keep = default / "Model-NPU2" / "weights.bin"
    keep.parent.mkdir()
    keep.write_bytes(b"only-copy")

    if overlap == "same":
        store.parent.mkdir(parents=True)
        store.symlink_to(default, target_is_directory=True)
    elif overlap == "store-inside-cache":
        store = default / "nested-store"
    else:
        store = default.parent
    monkeypatch.setattr("hal0.config.paths.flm_models_dir", lambda: str(store))

    with pytest.raises(flm.FLMStoreLinkError) as exc_info:
        flm.ensure_host_flm_store_link()

    assert "overlapping directory" in exc_info.value.message
    assert "[models].flm_store" in exc_info.value.message
    assert keep.read_bytes() == b"only-copy"
    assert not default.is_symlink()
    if overlap == "store-inside-cache":
        assert not store.exists(), "the invalid nested store is not created"


def test_symlinks_default_to_store_when_absent(stores: tuple[Path, Path]) -> None:
    default, store = stores
    out = flm.ensure_host_flm_store_link()
    assert out == str(store)
    assert default.is_symlink()
    assert Path(default).resolve() == store.resolve()


def test_existing_default_symlink_to_store_is_a_noop(stores: tuple[Path, Path]) -> None:
    default, store = stores
    store.mkdir(parents=True)
    default.parent.mkdir(parents=True)
    default.symlink_to(store, target_is_directory=True)

    assert flm.ensure_host_flm_store_link() == str(store)
    assert default.is_symlink()
    assert default.resolve() == store.resolve()


def test_replaces_empty_default_dir_with_symlink(stores: tuple[Path, Path]) -> None:
    default, store = stores
    default.mkdir(parents=True)
    assert default.is_dir() and not default.is_symlink()
    flm.ensure_host_flm_store_link()
    assert default.is_symlink()
    assert Path(default).resolve() == store.resolve()


def test_migrates_legacy_content_then_symlinks(stores: tuple[Path, Path]) -> None:
    default, store = stores
    # A previously-mispulled model dir sitting in flm's default path.
    model = default / "Phi4-mini-Instruct-NPU2"
    model.mkdir(parents=True)
    (model / "model.q4nx").write_text("weights", encoding="utf-8")
    (model / "config.json").write_text("{}", encoding="utf-8")

    flm.ensure_host_flm_store_link()

    # Default path is now a symlink; the weights moved into the store.
    assert default.is_symlink()
    assert Path(default).resolve() == store.resolve()
    moved = store / "Phi4-mini-Instruct-NPU2" / "model.q4nx"
    assert moved.exists()
    assert _read(moved) == "weights"


def test_migration_skips_collisions_and_leaves_dir(stores: tuple[Path, Path]) -> None:
    default, store = stores
    # Same-named model already in the store — must not be clobbered.
    (store / "Model-NPU2").mkdir(parents=True)
    (store / "Model-NPU2" / "keep.bin").write_text("store-copy", encoding="utf-8")
    (default / "Model-NPU2").mkdir(parents=True)
    (default / "Model-NPU2" / "keep.bin").write_text("home-copy", encoding="utf-8")

    # #2446: a collision leaves flm's default a real dir, so a pull now would
    # land outside the store. That must stop the caller, not log and continue.
    with pytest.raises(flm.FLMStoreLinkError) as exc_info:
        flm.ensure_host_flm_store_link()
    assert "Model-NPU2" in exc_info.value.message

    # Store copy preserved; default dir left in place (not symlinked over a
    # collision), so nothing is orphaned or lost.
    assert _read(store / "Model-NPU2" / "keep.bin") == "store-copy"
    assert not default.is_symlink()
    assert (default / "Model-NPU2" / "keep.bin").exists()


def test_file_at_default_path_raises(stores: tuple[Path, Path]) -> None:
    default, _store = stores
    default.parent.mkdir(parents=True)
    default.write_text("not a dir", encoding="utf-8")

    with pytest.raises(flm.FLMStoreLinkError):
        flm.ensure_host_flm_store_link()
    assert default.read_text(encoding="utf-8") == "not a dir"


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory write bits")
def test_root_owned_parent_fails_loud_as_service_user(stores: tuple[Path, Path]) -> None:
    """#2446: hal0-api runs User=hal0; the installer made ``.config/flm`` root-owned.

    Simulated with a parent the test user cannot write. The rmdir of flm's
    default dir fails; before the fix that was a logged warning and the pull
    went on into the default dir, outside the store the slot mounts.
    """
    default, store = stores
    default.mkdir(parents=True)
    parent = default.parent
    parent.chmod(0o555)
    try:
        with pytest.raises(flm.FLMStoreLinkError) as exc_info:
            flm.ensure_host_flm_store_link()
    finally:
        parent.chmod(0o755)
    msg = exc_info.value.message
    assert "hal0 doctor perms --fix" in msg
    assert str(default) in msg and str(store) in msg
    assert default.is_dir() and not default.is_symlink()


def test_service_user_store_dir_is_group_writable_despite_umask(tmp_path: Path) -> None:
    """Non-root (User=hal0, UMask=0022) still births the store 2775, not 2755.

    The host pull writes through the hal0 group; a 2755 dir only works for the
    exact owner.
    """
    store = tmp_path / "models" / "flm" / "models"
    old = os.umask(0o022)
    try:
        if os.geteuid() == 0:
            pytest.skip("covers the unprivileged branch")
        flm._ensure_flm_models_dir(str(store))
    finally:
        os.umask(old)
    assert stat.S_IMODE(store.stat().st_mode) == 0o2775


def test_root_chowns_the_resolved_store_to_container_uid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As root, the RESOLVED store (not only the default dir) gets uid 1000 + hal0 group."""
    store = tmp_path / "models" / "flm" / "models"
    calls: list[tuple[str, int, int]] = []
    monkeypatch.setattr(flm.os, "geteuid", lambda: 0)
    monkeypatch.setattr(flm.os, "chown", lambda p, u, g: calls.append((p, u, g)))
    monkeypatch.setattr(
        "grp.getgrnam", lambda name: SimpleNamespace(gr_gid=4242) if name == "hal0" else None
    )
    flm._ensure_flm_models_dir(str(store))
    assert calls == [(str(store), 1000, 4242)]
    assert stat.S_IMODE(store.stat().st_mode) == 0o2775


def test_repoints_stale_symlink(stores: tuple[Path, Path]) -> None:
    """An empty old directory inside the service account's home is hal0's own."""
    default, store = stores
    stale = default.parent.parent.parent / "old-store"
    stale.mkdir(parents=True)
    default.parent.mkdir(parents=True)
    default.symlink_to(stale)

    flm.ensure_host_flm_store_link()

    assert default.is_symlink()
    assert Path(default).resolve() == store.resolve()


def test_idempotent_when_symlink_already_correct(stores: tuple[Path, Path]) -> None:
    default, store = stores
    store.mkdir(parents=True)
    default.parent.mkdir(parents=True)
    default.symlink_to(store)

    # Second run is a clean no-op — no exception, link unchanged.
    flm.ensure_host_flm_store_link()
    assert default.is_symlink()
    assert Path(default).resolve() == store.resolve()


# ── A link to another populated directory (#3480) ────────────────────────────


def _link_to_other_dir(default: Path, store: Path, *folders: str) -> Path:
    """flm's default path links to a second directory that holds ``folders``."""
    other = store.parent / "pull-root-flm-models"
    for name in folders:
        (other / name).mkdir(parents=True)
        (other / name / "model.q4nx").write_text(f"{name} weights", encoding="utf-8")
    other.mkdir(parents=True, exist_ok=True)
    default.parent.mkdir(parents=True)
    default.symlink_to(other)
    return other


def test_link_to_a_dir_with_models_the_store_lacks_is_left_alone(
    stores: tuple[Path, Path],
) -> None:
    default, store = stores
    store.mkdir(parents=True)
    other = _link_to_other_dir(default, store, "D3-Mini-NPU2", "Qwen3.5-4B-NPU2")

    with pytest.raises(flm.FLMStoreLinkError) as exc_info:
        flm.ensure_host_flm_store_link()

    message = exc_info.value.message
    assert "D3-Mini-NPU2" in message and "Qwen3.5-4B-NPU2" in message
    assert str(other) in message and "[models].flm_store" in message
    assert exc_info.value.details["stranded"] == ["D3-Mini-NPU2", "Qwen3.5-4B-NPU2"]
    # Nothing changed: the link, the old directory and the store are as they were.
    assert os.readlink(default) == str(other)
    assert _read(other / "D3-Mini-NPU2" / "model.q4nx") == "D3-Mini-NPU2 weights"
    assert list(store.iterdir()) == []


def test_refusal_is_the_same_on_every_run(stores: tuple[Path, Path]) -> None:
    default, store = stores
    store.mkdir(parents=True)
    other = _link_to_other_dir(default, store, "D3-Mini-NPU2")
    for _ in range(2):
        with pytest.raises(flm.FLMStoreLinkError):
            flm.ensure_host_flm_store_link()
    assert os.readlink(default) == str(other)


def test_link_to_a_dir_whose_models_the_store_has_is_repointed(
    stores: tuple[Path, Path],
) -> None:
    default, store = stores
    (store / "D3-Mini-NPU2").mkdir(parents=True)
    (store / "D3-Mini-NPU2" / "model.q4nx").write_text("D3-Mini-NPU2 weights", encoding="utf-8")
    other = _link_to_other_dir(default, store, "D3-Mini-NPU2")

    flm.ensure_host_flm_store_link()

    assert Path(default).resolve() == store.resolve()
    # The duplicate in the old directory is not moved or deleted.
    assert _read(other / "D3-Mini-NPU2" / "model.q4nx") == "D3-Mini-NPU2 weights"


def test_a_same_named_but_different_store_folder_does_not_hide_the_old_one(
    stores: tuple[Path, Path],
) -> None:
    """An empty or half-pulled folder in the store is not the old target's model."""
    default, store = stores
    (store / "D3-Mini-NPU2").mkdir(parents=True)  # empty: a pull that never finished
    other = _link_to_other_dir(default, store, "D3-Mini-NPU2")

    with pytest.raises(flm.FLMStoreLinkError) as exc_info:
        flm.ensure_host_flm_store_link()

    assert exc_info.value.details["stranded"] == ["D3-Mini-NPU2"]
    assert os.readlink(default) == str(other)


def test_the_message_says_what_the_first_remedy_would_hide(stores: tuple[Path, Path]) -> None:
    default, store = stores
    (store / "Gemma3-1B-NPU2").mkdir(parents=True)
    (store / "Gemma3-1B-NPU2" / "model.q4nx").write_text("w", encoding="utf-8")
    _link_to_other_dir(default, store, "D3-Mini-NPU2")

    with pytest.raises(flm.FLMStoreLinkError) as exc_info:
        flm.ensure_host_flm_store_link()

    message = exc_info.value.message
    assert "Gemma3-1B-NPU2" in message and "which that would hide" in message
    assert exc_info.value.details["store_only"] == ["Gemma3-1B-NPU2"]


def test_files_hidden_entries_and_partial_downloads_are_not_models(
    stores: tuple[Path, Path],
) -> None:
    default, store = stores
    store.mkdir(parents=True)
    other = _link_to_other_dir(default, store)
    (other / "notes.txt").write_text("x", encoding="utf-8")
    (other / ".cache").mkdir()
    (other / "D3-Mini-NPU2.part").mkdir()

    flm.ensure_host_flm_store_link()  # nothing plausible is left behind

    assert Path(default).resolve() == store.resolve()


def test_the_message_counts_what_it_did_not_count(stores: tuple[Path, Path]) -> None:
    default, store = stores
    store.mkdir(parents=True)
    other = _link_to_other_dir(default, store, "D3-Mini-NPU2")
    (other / "notes.txt").write_text("x", encoding="utf-8")
    (other / ".cache").mkdir()

    with pytest.raises(flm.FLMStoreLinkError) as exc_info:
        flm.ensure_host_flm_store_link()

    assert "1 model folder(s)" in exc_info.value.message
    assert "2 other entries there" in exc_info.value.message


def test_missing_target_inside_the_home_is_repointed(stores: tuple[Path, Path]) -> None:
    """A directory under the service account's home is hal0's own: if it is gone,
    nothing can come back to it."""
    default, store = stores
    default.parent.mkdir(parents=True)
    default.symlink_to(default.parent.parent.parent / "old-cache-gone")

    flm.ensure_host_flm_store_link()

    assert Path(default).resolve() == store.resolve()


def test_missing_target_outside_the_home_is_left_alone(stores: tuple[Path, Path]) -> None:
    """Outside the home it may be a share that is not mounted right now."""
    default, store = stores
    default.parent.mkdir(parents=True)
    gone = store.parent / "share-not-mounted" / "flm" / "models"
    default.symlink_to(gone)

    with pytest.raises(flm.FLMStoreLinkError) as exc_info:
        flm.ensure_host_flm_store_link()

    assert "does not exist now" in exc_info.value.message
    assert os.readlink(default) == str(gone)


@pytest.mark.parametrize(
    "error",
    [
        PermissionError(errno.EACCES, "Permission denied"),
        OSError(errno.EIO, "Input/output error"),
        OSError(errno.ELOOP, "Too many levels of symbolic links"),
        OSError(errno.ESTALE, "Stale file handle"),
    ],
    ids=["eacces", "eio", "eloop", "estale"],
)
def test_any_other_error_reaching_the_target_is_a_refusal(
    stores: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, error: OSError
) -> None:
    """Independent of the interpreter: Path.is_dir() swallows these on 3.14."""
    default, store = stores
    other = _link_to_other_dir(default, store, "D3-Mini-NPU2")

    def _raise(path: str) -> os.stat_result:
        if os.path.normpath(path) == os.path.normpath(str(other)):
            raise error
        return os.stat(path)

    monkeypatch.setattr(flm, "_stat_link_target", _raise)

    with pytest.raises(flm.FLMStoreLinkError):
        flm.ensure_host_flm_store_link()
    assert os.readlink(default) == str(other)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 directory")
def test_unreadable_link_target_is_refused(stores: tuple[Path, Path]) -> None:
    """A directory hal0 cannot list may still hold models: refuse, don't guess."""
    default, store = stores
    other = _link_to_other_dir(default, store, "D3-Mini-NPU2")
    other.chmod(0)
    try:
        with pytest.raises(flm.FLMStoreLinkError):
            flm.ensure_host_flm_store_link()
        assert os.readlink(default) == str(other)
    finally:
        other.chmod(0o755)


@pytest.mark.skipif(os.geteuid() == 0, reason="root traverses a mode-000 directory")
def test_target_under_a_directory_hal0_cannot_traverse_is_refused(
    stores: tuple[Path, Path],
) -> None:
    """The case Path.is_dir() reads as "absent" on Python 3.14: a populated target
    under a root-only mount point or a share with a mismatched uid."""
    default, store = stores
    store.mkdir(parents=True)
    mount = store.parent / "root-only-mount"
    target = mount / "flm" / "models"
    (target / "D3-Mini-NPU2").mkdir(parents=True)
    default.parent.mkdir(parents=True)
    default.symlink_to(target)
    mount.chmod(0)
    try:
        with pytest.raises(flm.FLMStoreLinkError):
            flm.ensure_host_flm_store_link()
        assert os.readlink(default) == str(target)
    finally:
        mount.chmod(0o755)


def test_empty_target_outside_the_home_is_left_alone(stores: tuple[Path, Path]) -> None:
    """An unmounted share's mount point is an empty directory, not a missing one."""
    default, store = stores
    mount_point = store.parent / "share"
    mount_point.mkdir(parents=True)
    default.parent.mkdir(parents=True)
    default.symlink_to(mount_point)

    with pytest.raises(flm.FLMStoreLinkError) as exc_info:
        flm.ensure_host_flm_store_link()

    assert "empty directory outside" in exc_info.value.message
    assert os.readlink(default) == str(mount_point)


@pytest.mark.skipif(os.geteuid() == 0, reason="root traverses a mode-000 directory")
def test_an_unreachable_target_names_both_remedies(stores: tuple[Path, Path]) -> None:
    default, store = stores
    store.mkdir(parents=True)
    mount = store.parent / "root-only"
    target = mount / "flm" / "models"
    target.mkdir(parents=True)
    default.parent.mkdir(parents=True)
    default.symlink_to(target)
    mount.chmod(0)
    try:
        with pytest.raises(flm.FLMStoreLinkError) as exc_info:
            flm.ensure_host_flm_store_link()
    finally:
        mount.chmod(0o755)
    message = exc_info.value.message
    assert "cannot read" in message and "[models].flm_store" in message
    assert f"move them into {store}" in message


def test_a_linked_model_in_the_old_target_blocks_the_repoint(stores: tuple[Path, Path]) -> None:
    default, store = stores
    store.mkdir(parents=True)
    elsewhere = store.parent / "big-disk" / "D3-Mini-NPU2"
    elsewhere.mkdir(parents=True)
    other = _link_to_other_dir(default, store)
    (other / "D3-Mini-NPU2").symlink_to(elsewhere)

    with pytest.raises(flm.FLMStoreLinkError) as exc_info:
        flm.ensure_host_flm_store_link()

    assert exc_info.value.details["stranded"] == ["D3-Mini-NPU2"]


def test_a_relative_link_target_inside_the_home_is_repointed(stores: tuple[Path, Path]) -> None:
    default, store = stores
    default.parent.mkdir(parents=True)
    default.symlink_to("../../old-cache-gone")  # relative, under the home, missing

    flm.ensure_host_flm_store_link()

    assert Path(default).resolve() == store.resolve()


def test_a_home_that_is_a_link_still_counts_as_the_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_home = tmp_path / "real-home"
    (real_home / ".config" / "flm").mkdir(parents=True)
    home_link = tmp_path / "home-link"
    home_link.symlink_to(real_home)
    default = home_link / ".config" / "flm" / "models"
    store = tmp_path / "mnt" / "flm-store"
    monkeypatch.setattr("hal0.config.paths.default_flm_models_dir", lambda: str(default))
    monkeypatch.setattr("hal0.config.paths.flm_models_dir", lambda: str(store))
    default.symlink_to(real_home / "old-cache-gone")

    flm.ensure_host_flm_store_link()

    assert Path(default).resolve() == store.resolve()


def test_a_sibling_with_the_home_as_prefix_is_not_inside_it() -> None:
    assert not flm._inside("/var/lib/hal0x/flm", "/var/lib/hal0")
    assert flm._inside("/var/lib/hal0/flm", "/var/lib/hal0")
    assert flm._inside("/var/lib/hal0", "/var/lib/hal0/")


def test_the_move_remedy_is_a_complete_way_out(stores: tuple[Path, Path]) -> None:
    """Follow the refusal's second remedy step by step: it must end linked."""
    import shutil

    default, store = stores
    store.mkdir(parents=True)
    other = _link_to_other_dir(default, store, "D3-Mini-NPU2", "Qwen3.5-4B-NPU2")

    with pytest.raises(flm.FLMStoreLinkError) as exc_info:
        flm.ensure_host_flm_store_link()
    message = exc_info.value.message
    assert f"move those folders into {store}, remove the link {default}" in message

    for name in ("D3-Mini-NPU2", "Qwen3.5-4B-NPU2"):
        shutil.move(str(other / name), str(store / name))
    # Before the link is removed the emptied directory still blocks (it looks like
    # an unmounted share); the message said to remove the link, so do that.
    with pytest.raises(flm.FLMStoreLinkError):
        flm.ensure_host_flm_store_link()
    default.unlink()
    flm.ensure_host_flm_store_link()

    assert Path(default).resolve() == store.resolve()
    assert _read(store / "D3-Mini-NPU2" / "model.q4nx") == "D3-Mini-NPU2 weights"


def test_names_with_markup_or_escapes_reach_the_message_harmlessly(
    stores: tuple[Path, Path],
) -> None:
    default, store = stores
    store.mkdir(parents=True)
    other = _link_to_other_dir(default, store)
    (other / "[bold red]X[red]").mkdir()
    (other / "evil\x1b[2J\x07").mkdir()

    with pytest.raises(flm.FLMStoreLinkError) as exc_info:
        flm.ensure_host_flm_store_link()

    message = exc_info.value.message
    assert "\x1b" not in message and "\x07" not in message
    assert "[bold red]X[red]" in message  # kept as text; doctor prints it without markup


def test_lost_and_found_is_not_a_model(stores: tuple[Path, Path]) -> None:
    """A mounted share whose root holds only lost+found has no models in it."""
    default, store = stores
    store.mkdir(parents=True)
    other = _link_to_other_dir(default, store)
    (other / "lost+found").mkdir()

    flm.ensure_host_flm_store_link()

    assert Path(default).resolve() == store.resolve()


# ── #4207: a move across filesystems never leaves a partial same-named copy ───


def _legacy_model(default: Path, name: str = "Phi4-mini-Instruct-NPU2") -> Path:
    model = default / name
    (model / "sub").mkdir(parents=True)
    (model / "model.q4nx").write_bytes(b"w" * 4096)
    (model / "config.json").write_text("{}", encoding="utf-8")
    (model / "sub" / "tok.bin").write_bytes(b"t" * 512)
    return model


def _across_filesystems(monkeypatch: pytest.MonkeyPatch, default: Path) -> None:
    """Make the direct rename out of flm's cache fail as it does across mounts."""
    real_rename = os.rename

    def _rename(src: Any, dst: Any, *a: Any, **k: Any) -> None:
        if Path(src).parent == default or k.get("src_dir_fd") is not None:
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        real_rename(src, dst, *a, **k)

    monkeypatch.setattr(flm.os, "rename", _rename)


def test_a_move_across_filesystems_copies_then_renames(
    stores: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    default, store = stores
    _legacy_model(default)
    _across_filesystems(monkeypatch, default)

    flm.ensure_host_flm_store_link()

    moved = store / "Phi4-mini-Instruct-NPU2"
    assert (moved / "model.q4nx").read_bytes() == b"w" * 4096
    assert (moved / "sub" / "tok.bin").read_bytes() == b"t" * 512
    assert Path(default).resolve() == store.resolve()
    assert not [p for p in store.iterdir() if p.name.startswith(flm._MOVING_PREFIX)]


def test_an_interrupted_copy_leaves_no_same_named_entry_and_the_next_run_finishes(
    stores: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:

    default, store = stores
    _legacy_model(default)
    _across_filesystems(monkeypatch, default)
    real_copy = flm._copy_source

    def _dies_halfway(tree: Any, dst: Any) -> None:
        Path(dst).mkdir(parents=True)
        (Path(dst) / "model.q4nx").write_bytes(b"w" * 100)  # a partial file
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(flm, "_copy_source", _dies_halfway)
    with pytest.raises(flm.FLMStoreLinkError):
        flm.ensure_host_flm_store_link()

    # The store holds only the temporary, never a partial copy under the real name,
    # and the cache still holds the complete source.
    assert not (store / "Phi4-mini-Instruct-NPU2").exists()
    assert (store / (flm._MOVING_PREFIX + "Phi4-mini-Instruct-NPU2")).exists()
    assert (default / "Phi4-mini-Instruct-NPU2" / "model.q4nx").read_bytes() == b"w" * 4096

    monkeypatch.setattr(flm, "_copy_source", real_copy)
    flm.ensure_host_flm_store_link()

    assert (store / "Phi4-mini-Instruct-NPU2" / "model.q4nx").read_bytes() == b"w" * 4096
    assert not [p for p in store.iterdir() if p.name.startswith(flm._MOVING_PREFIX)]
    assert Path(default).resolve() == store.resolve()


def test_a_move_on_one_filesystem_is_a_rename_not_a_copy(
    stores: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    default, store = stores
    _legacy_model(default)

    copies: list[Any] = []
    monkeypatch.setattr(flm, "_copy_source", lambda *a, **k: copies.append(a))
    flm.ensure_host_flm_store_link()
    assert copies == []
    assert (store / "Phi4-mini-Instruct-NPU2" / "model.q4nx").exists()


def test_a_conflict_says_which_copy_is_complete(stores: tuple[Path, Path]) -> None:
    """A partial copy left by an older hal0 must never be the one kept."""
    default, store = stores
    _legacy_model(default)
    partial = store / "Phi4-mini-Instruct-NPU2"
    partial.mkdir(parents=True)
    (partial / "model.q4nx").write_bytes(b"w" * 100)

    with pytest.raises(flm.FLMStoreLinkError) as exc_info:
        flm.ensure_host_flm_store_link()

    message = exc_info.value.message
    assert "keep the larger copy, in flm's cache" in message
    assert "3 files, 4610 bytes" in message and "1 files, 100 bytes" in message
    assert (default / "Phi4-mini-Instruct-NPU2" / "model.q4nx").read_bytes() == b"w" * 4096
    assert partial.exists()


def test_a_conflict_of_equal_copies_says_they_look_the_same(stores: tuple[Path, Path]) -> None:
    import shutil

    default, store = stores
    model = _legacy_model(default)
    store.mkdir(parents=True)
    shutil.copytree(model, store / model.name)

    with pytest.raises(flm.FLMStoreLinkError) as exc_info:
        flm.ensure_host_flm_store_link()

    assert "they look the same" in exc_info.value.message
    assert "keep the larger" not in exc_info.value.message


def test_a_leftover_whose_model_is_still_in_the_cache_is_removed_and_redone(
    stores: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    default, store = stores
    _legacy_model(default)
    leftover = store / (flm._MOVING_PREFIX + "Phi4-mini-Instruct-NPU2")
    leftover.mkdir(parents=True)
    (leftover / "model.q4nx").write_bytes(b"w" * 10)
    _across_filesystems(monkeypatch, default)

    flm.ensure_host_flm_store_link()

    assert not leftover.exists()
    assert (store / "Phi4-mini-Instruct-NPU2" / "model.q4nx").read_bytes() == b"w" * 4096


def test_a_leftover_whose_model_is_gone_from_the_cache_is_kept_and_reported(
    stores: tuple[Path, Path],
) -> None:
    """It may be the only copy of that data: never deleted, named in the doctor row."""
    default, store = stores
    default.mkdir(parents=True)  # a real cache directory with nothing to move
    orphan = store / (flm._MOVING_PREFIX + "D3-Mini-NPU2")
    orphan.mkdir(parents=True)
    (orphan / "model.q4nx").write_bytes(b"w" * 10)

    flm.ensure_host_flm_store_link()

    assert (orphan / "model.q4nx").read_bytes() == b"w" * 10
    rows = [
        r for r in flm.audit_host_flm_store_link() if r["label"] == "FLM store: unfinished moves"
    ]
    assert len(rows) == 1 and rows[0]["status"] == "drift"
    assert flm._MOVING_PREFIX + "D3-Mini-NPU2" in rows[0]["detail"]
    assert "rename it" in rows[0]["detail"] and "remove it if not" in rows[0]["detail"]


def test_a_source_left_half_removed_after_the_rename_points_at_the_store_copy(
    stores: tuple[Path, Path],
) -> None:
    """The rename landed, removing the cache copy failed half-way: the store copy is
    whole and is the one to keep."""
    import shutil

    default, store = stores
    model = _legacy_model(default)
    store.mkdir(parents=True)
    shutil.copytree(model, store / model.name)
    (model / "model.q4nx").unlink()  # the removal got this far

    with pytest.raises(flm.FLMStoreLinkError) as exc_info:
        flm.ensure_host_flm_store_link()

    assert "keep the larger copy, in the store" in exc_info.value.message


def test_a_cache_entry_that_is_not_a_file_directory_or_link_is_refused_by_name(
    stores: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A FIFO would make the copy wait for ever; it is named instead."""
    default, store = stores
    model = _legacy_model(default)
    fifo = model / "sub" / "pipe"
    os.mkfifo(fifo)
    _across_filesystems(monkeypatch, default)

    with pytest.raises(flm.FLMStoreLinkError) as exc_info:
        flm.ensure_host_flm_store_link()

    assert str(fifo) in exc_info.value.message
    assert not (store / model.name).exists()
    assert not (store / (flm._MOVING_PREFIX + model.name)).exists()
    assert (model / "model.q4nx").exists()
