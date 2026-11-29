"""#2446 repair path: ``hal0 doctor perms --fix`` relinks flm's cache onto the store.

On a box that already hit #2446, flm's ``$HOME/.config/flm/models`` is a real
directory under a root-owned ``.config/flm``, holding the models the user
pulled, while the NPU slot mounts the empty ``[models].flm_store``. The root-run
repair hands the HOME-side parents to the service user, runs the move and the
link as that user, and gives the store to the container uid. It never deletes
user data: a name present on both sides stops the repair and is reported.

The repair runs as root, but the store path (``hal0.toml``) and HOME are the
service user's to change, so it follows no symlink and chowns nothing that the
service user or the container did not already own.

``fchown`` and the service-user link step are injected and the service-user
ids are patched, so the tests run unprivileged.
"""

from __future__ import annotations

import errno
import os
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest

from hal0.providers import flm


@pytest.fixture
def layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Relocated store + flm default under a fake service HOME; return (default, store).

    The test user plays both the service user and the container uid.
    """
    home = tmp_path / "var-lib-hal0"
    default = home / ".config" / "flm" / "models"
    store = home / "models" / "flm" / "models"
    home.mkdir()
    monkeypatch.setattr("hal0.config.paths.default_flm_models_dir", lambda: str(default))
    monkeypatch.setattr("hal0.config.paths.flm_models_dir", lambda: str(store))
    monkeypatch.setattr(flm, "_service_ids", lambda: (os.getuid(), os.getgid()))
    monkeypatch.setattr(flm, "_FLM_CONTAINER_UID", os.getuid())
    return default, store


class _FChown:
    """Record ``fchown`` calls as ``(path, uid, gid)`` without changing anything."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, int, int]] = []

    def __call__(self, fd: int, uid: int, gid: int) -> None:
        self.calls.append((os.readlink(f"/proc/self/fd/{fd}"), uid, gid))


def _link_in_process(uid: int, gid: int) -> None:
    flm.ensure_host_flm_store_link()


def _drift(rows: list[dict[str, str]]) -> list[dict[str, str]]:
    return [r for r in rows if r["status"] == "drift"]


def _drift_paths(rows: list[dict[str, str]]) -> set[str]:
    return {r["path"] for r in _drift(rows)}


def test_stranded_models_are_migrated_and_relinked(
    layout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    default, store = layout
    # The container uid is someone else, so the hal0-made store gets chowned.
    monkeypatch.setattr(flm, "_FLM_CONTAINER_UID", os.getuid() + 7)
    model = default / "Gemma3-1B-NPU2"
    model.mkdir(parents=True)
    (model / "model.q4nx").write_text("weights", encoding="utf-8")

    assert str(default) in _drift_paths(flm.audit_host_flm_store_link())

    fchown = _FChown()
    actions = flm.repair_host_flm_store_link(fchown=fchown, link=_link_in_process)

    assert default.is_symlink()
    assert default.resolve() == store.resolve()
    assert (store / "Gemma3-1B-NPU2" / "model.q4nx").read_text(encoding="utf-8") == "weights"
    uid, gid = os.getuid(), os.getgid()
    # HOME-side parents go to the service user so the runtime can relink later.
    assert (str(default.parent.parent), uid, gid) in fchown.calls
    assert (str(default.parent), uid, gid) in fchown.calls
    # The RESOLVED store gets the container uid + service group, mode 2775.
    assert (str(store), flm._FLM_CONTAINER_UID, gid) in fchown.calls
    assert stat.S_IMODE(store.stat().st_mode) == 0o2775
    assert actions
    # fchown is recorded, not applied, so only the store's container row remains.
    assert _drift_paths(flm.audit_host_flm_store_link()) <= {str(store)}


def test_conflict_is_reported_and_nothing_is_deleted(layout: tuple[Path, Path]) -> None:
    default, store = layout
    (default / "Model-NPU2").mkdir(parents=True)
    (default / "Model-NPU2" / "w.bin").write_text("home-copy", encoding="utf-8")
    (store / "Model-NPU2").mkdir(parents=True)
    (store / "Model-NPU2" / "w.bin").write_text("store-copy", encoding="utf-8")

    with pytest.raises(flm.FLMStoreLinkError) as exc_info:
        flm.repair_host_flm_store_link(fchown=_FChown(), link=_link_in_process)

    assert "Model-NPU2" in exc_info.value.message
    assert (default / "Model-NPU2" / "w.bin").read_text(encoding="utf-8") == "home-copy"
    assert (store / "Model-NPU2" / "w.bin").read_text(encoding="utf-8") == "store-copy"
    assert not default.is_symlink()


def test_nothing_to_repair_on_a_box_without_flm(layout: tuple[Path, Path]) -> None:
    default, store = layout
    assert _drift(flm.audit_host_flm_store_link()) == []
    fchown = _FChown()
    assert flm.repair_host_flm_store_link(fchown=fchown, link=_link_in_process) == []
    assert fchown.calls == []
    assert not os.path.lexists(default)
    assert not store.exists()


def test_symlinked_home_parent_is_refused_not_followed(
    layout: tuple[Path, Path], tmp_path: Path
) -> None:
    """The service user owns HOME and can plant ``.config`` → ``/etc``.

    The root repair must not create ``flm`` inside the link's target or chown it.
    """
    default, _store = layout
    target = tmp_path / "victim"
    (target / "flm").mkdir(parents=True)
    (default.parent.parent).symlink_to(target)

    assert str(default.parent.parent) in _drift_paths(flm.audit_host_flm_store_link())

    fchown = _FChown()
    with pytest.raises(flm.FLMStoreLinkError):
        flm.repair_host_flm_store_link(fchown=fchown, link=_link_in_process)
    assert list((target / "flm").iterdir()) == []
    assert all(not p.startswith(str(target)) for p, _u, _g in fchown.calls)


def test_store_owned_by_someone_else_is_left_alone(
    layout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A store path pointed at a dir neither hal0 nor uid 1000 owns is never chowned."""
    default, store = layout
    store.mkdir(parents=True)
    store.chmod(0o755)
    default.parent.mkdir(parents=True)
    default.symlink_to(store)
    monkeypatch.setattr(flm, "_service_ids", lambda: (os.getuid() + 1, os.getgid()))
    monkeypatch.setattr(flm, "_FLM_CONTAINER_UID", os.getuid() + 2)

    fchown = _FChown()
    actions = flm.repair_host_flm_store_link(fchown=fchown, link=lambda u, g: None)

    assert all(p != str(store) for p, _u, _g in fchown.calls)
    assert stat.S_IMODE(store.stat().st_mode) == 0o755
    assert any("left alone" in a for a in actions)


def test_empty_default_dir_is_drift(layout: tuple[Path, Path]) -> None:
    """``flm list`` reads the default dir too: empty, it hides the store's models."""
    default, store = layout
    default.mkdir(parents=True)
    store.mkdir(parents=True)
    assert str(default) in _drift_paths(flm.audit_host_flm_store_link())


def test_parent_not_owned_by_service_user_is_drift(
    layout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fresh-install shape: ``.config/flm`` exists, root-owned."""
    default, _store = layout
    default.parent.mkdir(parents=True)
    monkeypatch.setattr(flm, "_service_ids", lambda: (os.getuid() + 1, os.getgid() + 1))
    assert str(default.parent) in _drift_paths(flm.audit_host_flm_store_link())


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory write bits")
def test_store_the_service_user_cannot_create_is_drift(layout: tuple[Path, Path]) -> None:
    """Otherwise every pull says "run doctor perms --fix" and doctor says clean."""
    default, store = layout
    default.parent.mkdir(parents=True)
    store.parent.parent.mkdir(parents=True)
    store.parent.parent.chmod(0o555)
    try:
        rows = flm.audit_host_flm_store_link()
    finally:
        store.parent.parent.chmod(0o755)
    assert str(store) in _drift_paths(rows)


def test_group_writable_store_not_owned_by_container_is_drift(
    layout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The container uid is not in the hal0 group: g+w does not let it write."""
    _default, store = layout
    store.mkdir(parents=True)
    store.chmod(0o2775)
    monkeypatch.setattr(flm, "_FLM_CONTAINER_UID", os.getuid() + 5)
    assert str(store) in _drift_paths(flm.audit_host_flm_store_link())


def test_correct_link_audits_clean(layout: tuple[Path, Path]) -> None:
    default, store = layout
    store.mkdir(parents=True)
    store.chmod(0o2775)
    default.parent.mkdir(parents=True)
    default.symlink_to(store)
    rows = flm.audit_host_flm_store_link()
    assert _drift(rows) == [], rows


def test_link_step_runs_as_the_service_user() -> None:
    seen: dict[str, Any] = {}

    def _run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        seen.update(kw, argv=argv)
        return subprocess.CompletedProcess(argv, 3, "", "both hold Model-NPU2")

    with pytest.raises(flm.FLMStoreLinkError) as exc_info:
        flm._link_as_service_user(990, 991, run=_run)

    assert (seen["user"], seen["group"], seen["extra_groups"]) == (990, 991, [])
    assert "ensure_host_flm_store_link" in seen["argv"][-1]
    assert exc_info.value.message == "both hold Model-NPU2"


def test_store_owned_by_uid_1000_but_not_hal0_is_never_chowned(
    layout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """hal0 can write hal0.toml, so ``flm_store = /home/<uid-1000 user>`` is hal0's
    choice. Owner uid 1000 is not evidence that hal0 made the dir."""
    default, store = layout
    store.mkdir(parents=True)
    store.chmod(0o700)
    default.parent.mkdir(parents=True)
    default.symlink_to(store)
    monkeypatch.setattr(flm, "_service_ids", lambda: (os.getuid() + 1, os.getgid() + 1))
    # _FLM_CONTAINER_UID is the test uid (fixture): the store "belongs to uid 1000".

    fchown = _FChown()
    flm.repair_host_flm_store_link(fchown=fchown, link=lambda u, g: None)

    assert all(p != str(store) for p, _u, _g in fchown.calls)
    assert stat.S_IMODE(store.stat().st_mode) == 0o700


def test_store_the_service_user_cannot_write_is_drift(
    layout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Host ``flm pull`` writes as hal0: container-writable alone is not enough."""
    default, store = layout
    store.mkdir(parents=True)
    store.chmod(0o700)
    default.parent.mkdir(parents=True)
    default.symlink_to(store)
    monkeypatch.setattr(flm, "_service_ids", lambda: (os.getuid() + 1, os.getgid() + 1))
    assert str(store) in _drift_paths(flm.audit_host_flm_store_link())


def test_parent_that_is_a_file_is_drift(layout: tuple[Path, Path]) -> None:
    default, store = layout
    store.mkdir(parents=True)
    default.parent.parent.mkdir(parents=True)
    default.parent.write_text("", encoding="utf-8")
    assert str(default.parent) in _drift_paths(flm.audit_host_flm_store_link())


def test_link_made_concurrently_by_another_writer_is_success(
    layout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two pulls (or a pull and ``doctor perms --fix``) race to create the link."""
    default, store = layout
    real_symlink_to = Path.symlink_to

    def _lose_the_race(self: Path, target: Any, *a: Any, **kw: Any) -> None:
        real_symlink_to(self, target, *a, **kw)  # the other writer wins
        raise FileExistsError(17, "File exists", str(self))

    monkeypatch.setattr(Path, "symlink_to", _lose_the_race)
    assert flm.ensure_host_flm_store_link() == str(store)
    assert default.is_symlink()


def test_service_owned_store_outside_the_flm_layout_is_never_chowned(
    layout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """hal0 could set ``flm_store = /etc/hal0`` (hal0-owned): never hand it to uid 1000."""
    default, _store = layout
    odd = default.parents[2] / "etc-hal0"
    odd.mkdir()
    monkeypatch.setattr("hal0.config.paths.flm_models_dir", lambda: str(odd))
    monkeypatch.setattr(flm, "_FLM_CONTAINER_UID", os.getuid() + 7)
    default.parent.mkdir(parents=True)
    default.symlink_to(odd)

    fchown = _FChown()
    actions = flm.repair_host_flm_store_link(fchown=fchown, link=lambda u, g: None)

    assert all(p != str(odd) for p, _u, _g in fchown.calls)
    assert any("left alone" in a for a in actions)


def test_write_without_search_permission_is_not_writable() -> None:
    """A dir needs ``wx``: write alone can't create entries (0600 parents/stores)."""
    uid, gid = 990, 991
    st = os.stat_result((stat.S_IFDIR | 0o600, 0, 0, 0, uid, gid, 0, 0, 0, 0))
    assert not flm._writable_by(st, uid, gid)
    st = os.stat_result((stat.S_IFDIR | 0o700, 0, 0, 0, uid, gid, 0, 0, 0, 0))
    assert flm._writable_by(st, uid, gid)
    st = os.stat_result((stat.S_IFDIR | 0o2775, 0, 0, 0, 1000, gid, 0, 0, 0, 0))
    assert flm._writable_by(st, uid, gid)
    container_owned = os.stat_result((stat.S_IFDIR | 0o600, 0, 0, 0, 1000, 0, 0, 0, 0, 0))
    assert not flm._container_can_write(container_owned)


def _link_to_populated_dir(default: Path, store: Path) -> Path:
    other = store.parent.parent / "pull-root-flm-models"
    (other / "D3-Mini-NPU2").mkdir(parents=True)
    (other / "D3-Mini-NPU2" / "model.q4nx").write_text("weights", encoding="utf-8")
    store.mkdir(parents=True)
    default.parent.mkdir(parents=True)
    default.symlink_to(other)
    return other


def test_link_to_a_populated_dir_is_audited_with_its_models(layout: tuple[Path, Path]) -> None:
    """The CT143 shape (#3480): flm's cache links to another directory full of models."""
    default, store = layout
    _link_to_populated_dir(default, store)
    rows = [r for r in _drift(flm.audit_host_flm_store_link()) if r["path"] == str(default)]
    assert len(rows) == 1
    assert "1 model folder(s) there are not in the FLM store" in rows[0]["detail"]
    assert "[models].flm_store" in rows[0]["detail"]


def test_repair_leaves_a_populated_link_but_still_owns_the_store(
    layout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    default, store = layout
    monkeypatch.setattr(flm, "_FLM_CONTAINER_UID", os.getuid() + 7)
    other = _link_to_populated_dir(default, store)

    for _ in range(2):  # safe to re-run: same refusal, same state
        fchown = _FChown()
        with pytest.raises(flm.FLMStoreLinkError) as exc_info:
            flm.repair_host_flm_store_link(fchown=fchown, link=_link_in_process)
        assert "D3-Mini-NPU2" in exc_info.value.message
        # What the run did anyway travels with the refusal (doctor prints only it).
        assert "Done in this run:" in exc_info.value.message
        assert "mode 2775" in exc_info.value.message
        assert (str(store), flm._FLM_CONTAINER_UID, os.getgid()) in fchown.calls
        assert os.readlink(default) == str(other)
        assert (other / "D3-Mini-NPU2" / "model.q4nx").read_text(encoding="utf-8") == "weights"
        assert list(store.iterdir()) == []


def test_repointing_an_empty_link_does_not_claim_a_move(layout: tuple[Path, Path]) -> None:
    default, store = layout
    other = store.parent.parent / "empty-old-store"
    other.mkdir(parents=True)
    default.parent.mkdir(parents=True)
    default.symlink_to(other)

    actions = flm.repair_host_flm_store_link(fchown=_FChown(), link=_link_in_process)

    assert default.resolve() == store.resolve()
    assert f"{default} → {store}" in actions
    assert not any("moved" in a for a in actions)


def test_upgrade_from_a_silent_repoint_with_models_on_both_sides(
    layout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A box an older hal0 already re-pointed (#3480): flm's cache links to the
    store, which holds some models, and the old target under the pull root still
    holds others that nothing points at any more."""
    from types import SimpleNamespace

    default, store = layout
    pull_root = tmp_path / "pull-root"
    old = pull_root / "flm" / "models"
    for name in ("Gemma3-1B-NPU2", "D3-Mini-NPU2"):
        (old / name).mkdir(parents=True)
        (old / name / "model.q4nx").write_text(f"old {name}", encoding="utf-8")
    (store / "Gemma3-1B-NPU2").mkdir(parents=True)
    (store / "Gemma3-1B-NPU2" / "model.q4nx").write_text("store copy", encoding="utf-8")
    default.parent.mkdir(parents=True)
    default.symlink_to(store)
    config = SimpleNamespace(
        models=SimpleNamespace(pull_root=str(pull_root), store=str(store.parent.parent))
    )
    monkeypatch.setattr("hal0.config.loader.load_hal0_config", lambda *a, **k: config)

    rows = flm.audit_host_flm_store_link()
    link_rows = [r for r in rows if r["path"] == str(default)]
    assert link_rows and link_rows[0]["status"] == "ok"
    outside = [r for r in _drift(rows) if r["path"] == str(old)]
    assert len(outside) == 1
    # D3-Mini is missing from the store; Gemma3 is there with different files.
    assert "2 model folder(s) there are not in the FLM store" in outside[0]["detail"]
    assert "which the first remedy would hide" in outside[0]["detail"]

    for _ in range(2):  # the repair moves nothing, on every run
        flm.repair_host_flm_store_link(fchown=_FChown(), link=_link_in_process)
        assert default.resolve() == store.resolve()
        assert (old / "D3-Mini-NPU2" / "model.q4nx").read_text(encoding="utf-8") == (
            "old D3-Mini-NPU2"
        )
        assert (store / "Gemma3-1B-NPU2" / "model.q4nx").read_text(encoding="utf-8") == (
            "store copy"
        )
        assert not (store / "D3-Mini-NPU2").exists()


@pytest.mark.parametrize(
    "toml",
    [
        "[models]\nflm_store = 7349126583\n",
        '[network]\ncomfyui_lisen = "SECRET-VALUE-7349126583"\n',
        '[models\nflm_store = "SECRET-VALUE-7349126583"\n',
    ],
    ids=["wrong-type", "unknown-key", "not-toml"],
)
def test_an_unreadable_config_is_one_row_without_its_values(
    layout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, toml: str
) -> None:
    config = tmp_path / "hal0.toml"
    config.write_text(toml, encoding="utf-8")
    monkeypatch.setattr("hal0.config.paths.hal0_toml", lambda: config)

    rows = flm.audit_host_flm_store_link()

    assert len(rows) == 1
    assert rows[0]["status"] == "unknown"  # reported, and a forced fix repairs nothing
    assert "the FLM stores were not checked" in rows[0]["detail"]
    assert "7349126583" not in rows[0]["detail"]
    from hal0.agents.hermes_doctor import has_ownership_drift

    assert not has_ownership_drift(rows)


def test_root_counts_a_link_target_as_the_service_account(
    layout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The service account can re-point the link root reads, so root never lists
    the target itself: it asks that account for numbers."""
    default, store = layout
    _link_to_populated_dir(default, store)
    monkeypatch.setattr(flm.os, "geteuid", lambda: 0)
    calls: list[dict[str, Any]] = []

    def _run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append({"argv": argv, **kwargs})
        out = '{"state": "dir", "stranded": 3, "store_only": 0, "ignored": 0'
        if len(argv) == 7:  # the link variant: python -I -c code link store home
            out += ', "same_as_store": false, "outside_home": true'
        return subprocess.CompletedProcess(argv, 0, stdout=out + "}", stderr="")

    rows = flm.audit_host_flm_store_link(run=_run)

    assert calls and all(c["user"] == os.getuid() and c["extra_groups"] == [] for c in calls)
    link = [r for r in rows if r["path"] == str(default)]
    assert "3 model folder(s)" in link[0]["detail"]
    assert "D3-Mini-NPU2" not in link[0]["detail"]  # counts only, no names


# ── Children run as the service account (#3480 review) ───────────────────────


def _drop_kwargs(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Run the link step with a fake runner and return what it was given."""
    for name in flm._DROP_PASSTHROUGH:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HAL0_FLM_MODELS_DIR", "/srv/flm/models")
    monkeypatch.setenv("HAL0_ADMIN_KEY", "must-not-cross")
    monkeypatch.setenv("PYTHONPATH", "/tmp/planted")
    seen: dict[str, Any] = {}

    def _run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        seen.update(kw, argv=argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    flm._link_as_service_user(990, 991, run=_run)
    return seen


def test_the_link_step_gets_a_built_environment_and_no_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _drop_kwargs(monkeypatch)
    env = seen["env"]
    assert set(env) == {"PATH", "LANG", "HOME", "HAL0_FLM_MODELS_DIR"}
    assert env["HAL0_FLM_MODELS_DIR"] == "/srv/flm/models"
    assert seen["stdin"] == subprocess.DEVNULL
    assert seen["argv"][1] == "-I"
    assert seen["cwd"] == "/"


def test_root_count_uses_the_same_drop(
    layout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    default, store = layout
    _link_to_populated_dir(default, store)
    monkeypatch.setattr(flm.os, "geteuid", lambda: 0)
    monkeypatch.setenv("HAL0_ADMIN_KEY", "must-not-cross")
    seen: list[dict[str, Any]] = []

    def _run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        seen.append({"argv": argv, **kw})
        out = '{"state": "dir", "stranded": 1, "store_only": 0, "ignored": 0}'
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    flm.audit_host_flm_store_link(run=_run)

    assert seen
    for call in seen:
        assert "HAL0_ADMIN_KEY" not in call["env"]
        assert call["stdin"] == subprocess.DEVNULL and call["argv"][1] == "-I"


@pytest.mark.parametrize(
    "answer",
    [
        "not json",
        "[]",
        '{"state": "dir", "stranded": 1, "store_only": 0}',
        '{"state": "dir", "stranded": -1, "store_only": 0, "ignored": 0}',
        '{"state": "dir", "stranded": true, "store_only": 0, "ignored": 0}',
        '{"state": "dir", "stranded": "3", "store_only": 0, "ignored": 0}',
        '{"state": "elsewhere", "stranded": 0, "store_only": 0, "ignored": 0}',
        '{"state": "dir", "stranded": 0, "store_only": 0, "ignored": 0, "names": ["x"]}',
    ],
)
def test_an_unexpected_answer_from_the_count_is_a_cannot_read_row(
    layout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    default, store = layout
    _link_to_populated_dir(default, store)
    monkeypatch.setattr(flm.os, "geteuid", lambda: 0)

    def _run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 0, stdout=answer, stderr="")

    rows = flm.audit_host_flm_store_link(run=_run)

    link = [r for r in rows if r["path"] == str(default)]
    assert link and "cannot read the link's target" in link[0]["detail"]


def test_a_failed_count_never_falls_back_to_root(
    layout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    default, store = layout
    _link_to_populated_dir(default, store)
    monkeypatch.setattr(flm.os, "geteuid", lambda: 0)

    in_process: list[tuple[Any, ...]] = []
    monkeypatch.setattr(flm, "_target_report", lambda *a, **k: in_process.append(a))
    monkeypatch.setattr(flm, "_link_report", lambda *a, **k: in_process.append(a))

    def _run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="PermissionError: denied")

    rows = flm.audit_host_flm_store_link(run=_run)

    link = [r for r in rows if r["path"] == str(default)]
    assert link and "PermissionError: denied" in link[0]["detail"]
    assert in_process == []


@pytest.mark.parametrize(
    "failure",
    [
        subprocess.TimeoutExpired(["python"], 60),
        OSError(errno.ENOMEM, "Cannot allocate memory"),
        flm._DropOutputTooLarge("too much"),
        subprocess.SubprocessError("odd"),
    ],
    ids=["timeout", "oserror", "too-much-output", "subprocess-error"],
)
def test_a_failed_drop_of_any_kind_is_a_row_not_a_crash(
    layout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, failure: BaseException
) -> None:
    default, store = layout
    _link_to_populated_dir(default, store)
    monkeypatch.setattr(flm.os, "geteuid", lambda: 0)

    in_process: list[tuple[Any, ...]] = []
    monkeypatch.setattr(flm, "_target_report", lambda *a, **k: in_process.append(a))
    monkeypatch.setattr(flm, "_link_report", lambda *a, **k: in_process.append(a))

    def _run(argv: list[str], **kw: Any) -> Any:
        raise failure

    rows = flm.audit_host_flm_store_link(run=_run)

    link = [r for r in rows if r["path"] == str(default)]
    assert link and "cannot read the link's target" in link[0]["detail"]
    assert in_process == []


@pytest.mark.parametrize("answer", ["5", "null", "{}", "[[[[[[[[[[" * 20000])
def test_odd_output_shapes_are_rows_not_crashes(
    layout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    default, store = layout
    _link_to_populated_dir(default, store)
    monkeypatch.setattr(flm.os, "geteuid", lambda: 0)

    def _run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 0, stdout=answer, stderr="")

    rows = flm.audit_host_flm_store_link(run=_run)

    link = [r for r in rows if r["path"] == str(default)]
    assert link and "unexpected answer from the count" in link[0]["detail"]


def test_without_a_service_account_root_counts_in_process(
    layout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    default, store = layout
    _link_to_populated_dir(default, store)
    monkeypatch.setattr(flm.os, "geteuid", lambda: 0)

    def _no_account() -> tuple[int, int]:
        raise KeyError("hal0")

    drops: list[list[str]] = []

    def _run(argv: list[str], **_k: Any) -> Any:
        drops.append(argv)
        raise OSError("no account")

    monkeypatch.setattr(flm, "_service_ids", _no_account)
    rows = flm.audit_host_flm_store_link(run=_run)

    link = [r for r in rows if r["path"] == str(default)]
    assert link and "1 model folder(s)" in link[0]["detail"]
    assert drops == []


def test_the_bounded_runner_stops_a_child_that_talks_too_much() -> None:
    import sys

    with pytest.raises(flm._DropOutputTooLarge):
        flm._bounded_run([sys.executable, "-c", "print('x' * 1_000_000)"], timeout=30)


def test_the_bounded_runner_stops_a_child_that_takes_too_long() -> None:
    import sys

    with pytest.raises(subprocess.TimeoutExpired):
        flm._bounded_run([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.5)


def test_the_bounded_runner_returns_what_a_normal_child_printed() -> None:
    import sys

    proc = flm._bounded_run(
        [sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr)"],
        text=True,
        timeout=30,
    )
    assert (proc.returncode, proc.stdout.strip(), proc.stderr.strip()) == (0, "out", "err")


def test_root_never_resolves_the_link_itself(
    layout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The link text is read; resolving it (which can hang on a share) is the child's."""
    default, store = layout
    _link_to_populated_dir(default, store)
    monkeypatch.setattr(flm.os, "geteuid", lambda: 0)
    resolved: list[str] = []
    real_realpath = flm.os.path.realpath

    def _watch(path: Any, *a: Any, **k: Any) -> str:
        if str(path) == str(default):
            resolved.append(str(path))
        return real_realpath(path, *a, **k)

    monkeypatch.setattr(flm.os.path, "realpath", _watch)

    def _run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        out = (
            '{"state": "dir", "stranded": 0, "store_only": 0, "ignored": 0,'
            ' "same_as_store": false, "outside_home": true}'
        )
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    flm.audit_host_flm_store_link(run=_run)
    assert resolved == []


def test_the_drop_starts_a_new_session(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _drop_kwargs(monkeypatch)
    assert seen["start_new_session"] is True
    assert seen["timeout"] == flm._LINK_STEP_TIMEOUT_S


def test_the_bounded_runner_takes_exactly_the_limit() -> None:
    import sys

    n = flm._DROP_OUTPUT_LIMIT
    proc = flm._bounded_run(
        [sys.executable, "-c", f"import sys; sys.stdout.write('x' * {n})"], text=True, timeout=30
    )
    assert len(proc.stdout) == n


def test_the_bounded_runner_handles_a_stream_closed_early() -> None:
    import sys

    code = "import os, sys, time; os.close(1); time.sleep(0.2); sys.stderr.write('late')"
    proc = flm._bounded_run([sys.executable, "-c", code], text=True, timeout=30)
    assert (proc.stdout, proc.stderr) == ("", "late")


def test_the_bounded_runner_ends_the_whole_group(tmp_path: Path) -> None:
    import sys
    import time

    pid_file = tmp_path / "grandchild.pid"
    code = (
        "import subprocess, sys, time\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(p.pid))\n"
        "time.sleep(60)\n"
    )
    with pytest.raises(subprocess.TimeoutExpired):
        flm._bounded_run([sys.executable, "-c", code], timeout=2, start_new_session=True)
    grandchild = int(pid_file.read_text())
    for _ in range(50):
        try:
            os.kill(grandchild, 0)
        except ProcessLookupError:
            break
        # A killed but unreaped grandchild is a zombie: gone for our purpose.
        try:
            if Path(f"/proc/{grandchild}/stat").read_text().split()[2] == "Z":
                break
        except OSError:
            break
        time.sleep(0.1)
    else:
        os.kill(grandchild, 9)
        raise AssertionError("the grandchild outlived its group")


# ── Folders inside the store written by the service user (#3479) ─────────────


def _host_written_model(store: Path) -> Path:
    """A model folder host flm (the service user) wrote, as on CT143."""
    model = store / "D3-Lite-NPU2"
    (model / "sub").mkdir(parents=True)
    (model / "model.q4nx").write_text("weights", encoding="utf-8")
    (model / "sub" / "config.json").write_text("{}", encoding="utf-8")
    model.chmod(0o2755)
    return model


def test_folders_the_service_user_wrote_are_flagged_and_handed_to_the_container(
    layout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _default, store = layout
    monkeypatch.setattr(flm, "_FLM_CONTAINER_UID", os.getuid() + 7)
    store.mkdir(parents=True)
    model = _host_written_model(store)

    rows = [r for r in _drift(flm.audit_host_flm_store_link()) if r["path"] == str(store)]
    assert len(rows) == 1 and "folder(s) inside" in rows[0]["detail"]

    fchown = _FChown()
    actions = flm.repair_host_flm_store_link(fchown=fchown, link=_link_in_process)

    target = (flm._FLM_CONTAINER_UID, os.getgid())
    chowned = {p for p, u, g in fchown.calls if (u, g) == target}
    assert {str(store), str(model), str(model / "sub")} <= chowned
    assert {str(model / "model.q4nx"), str(model / "sub" / "config.json")} <= chowned
    assert stat.S_IMODE(model.stat().st_mode) == 0o2775
    assert any("inside written by" in a for a in actions)
    # Contents are untouched.
    assert (model / "model.q4nx").read_text(encoding="utf-8") == "weights"


def test_links_inside_the_store_are_not_followed(
    layout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _default, store = layout
    monkeypatch.setattr(flm, "_FLM_CONTAINER_UID", os.getuid() + 7)
    store.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_text("x", encoding="utf-8")
    (store / "escape").symlink_to(outside)

    fchown = _FChown()
    flm.repair_host_flm_store_link(fchown=fchown, link=_link_in_process)

    touched = {p for p, _u, _g in fchown.calls}
    assert str(outside) not in touched and str(outside / "secret") not in touched


def test_folders_owned_by_someone_else_are_left_alone(
    layout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Here the test user plays the container uid, and the service user is
    someone else: entries the container already owns are not touched, and a
    second run changes nothing either."""
    _default, store = layout
    monkeypatch.setattr(flm, "_service_ids", lambda: (os.getuid() + 5, os.getgid()))
    store.mkdir(parents=True)
    store.chmod(0o2775)
    (store / "Gemma3-1B-NPU2").mkdir()

    for _ in range(2):
        fchown = _FChown()
        actions = flm.repair_host_flm_store_link(fchown=fchown, link=_link_in_process)
        # HOME-side dirs still go to the service user; nothing in the store moves.
        assert not [p for p, _u, _g in fchown.calls if p.startswith(str(store))]
        assert not any("inside written by" in a for a in actions)


def test_a_store_the_container_can_write_throughout_audits_clean(
    layout: tuple[Path, Path],
) -> None:
    _default, store = layout
    store.mkdir(parents=True)
    store.chmod(0o2775)
    (store / "Gemma3-1B-NPU2").mkdir(mode=0o2775)
    rows = [r for r in flm.audit_host_flm_store_link() if r["path"] == str(store)]
    assert rows and all(r["status"] == "ok" for r in rows)


def test_a_box_whose_hal0_account_is_uid_1000_changes_nothing(
    layout: tuple[Path, Path],
) -> None:
    """The fixture's test user is both the service user and the container uid."""
    _default, store = layout
    store.mkdir(parents=True)
    store.chmod(0o2775)
    (store / "Gemma3-1B-NPU2").mkdir(mode=0o755)
    before = (store / "Gemma3-1B-NPU2").stat().st_mode

    fchown = _FChown()
    actions = flm.repair_host_flm_store_link(fchown=fchown, link=_link_in_process)

    assert not [p for p, _u, _g in fchown.calls if p.startswith(str(store) + os.sep)]
    assert (store / "Gemma3-1B-NPU2").stat().st_mode == before
    assert not any("inside written by" in a for a in actions)


def test_a_hard_link_into_the_store_is_never_handed_over(
    layout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A file the service account owns elsewhere, hard-linked into the store, keeps
    its owner: re-owning the link would re-own that file too."""
    _default, store = layout
    monkeypatch.setattr(flm, "_FLM_CONTAINER_UID", os.getuid() + 7)
    store.mkdir(parents=True)
    model = _host_written_model(store)
    outside = tmp_path / "etc-hal0-hal0.toml"
    outside.write_text("secret = 1", encoding="utf-8")
    os.link(outside, model / "planted.toml")

    fchown = _FChown()
    flm.repair_host_flm_store_link(fchown=fchown, link=_link_in_process)

    touched = {p for p, _u, _g in fchown.calls}
    assert str(model / "planted.toml") not in touched and str(outside) not in touched
    assert str(model / "model.q4nx") in touched  # an ordinary file is still handed over


@pytest.mark.skipif(os.geteuid() == 0, reason="root lists a mode-000 directory")
def test_a_folder_the_audit_cannot_list_is_reported(layout: tuple[Path, Path]) -> None:
    _default, store = layout
    store.mkdir(parents=True)
    store.chmod(0o2775)
    hidden = store / "Locked-NPU2"
    hidden.mkdir(mode=0o2775)
    (hidden / "inner").mkdir()
    hidden.chmod(0)
    try:
        rows = [r for r in flm.audit_host_flm_store_link() if r["path"] == str(store)]
    finally:
        hidden.chmod(0o2775)
    assert rows and "could not be listed and were not checked" in rows[0]["detail"]


def test_every_audit_row_reaches_the_terminal_without_control_characters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A store path from hal0.toml and a child's error line, both carrying an
    escape byte and a newline, come out of the audit cleaned."""
    home = tmp_path / "var-lib-hal0"
    default = home / ".config" / "flm" / "models"
    store = tmp_path / "evil\x1b[2J\nstore" / "flm" / "models"
    store.mkdir(parents=True)
    default.parent.mkdir(parents=True)
    other = tmp_path / "old"
    (other / "D3-Mini-NPU2").mkdir(parents=True)
    default.symlink_to(other)
    monkeypatch.setattr("hal0.config.paths.default_flm_models_dir", lambda: str(default))
    monkeypatch.setattr("hal0.config.paths.flm_models_dir", lambda: str(store))
    monkeypatch.setattr(flm, "_service_ids", lambda: (os.getuid(), os.getgid()))
    monkeypatch.setattr(flm.os, "geteuid", lambda: 0)

    def _run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="boom\x1b]0;owned\x07\n")

    rows = flm.audit_host_flm_store_link(run=_run)

    assert rows
    for row in rows:
        for field in ("path", "label", "detail"):
            assert "\x1b" not in row[field] and "\n" not in row[field] and "\x07" not in row[field]
    assert any("boom" in r["detail"] for r in rows)


def test_a_handed_over_file_gets_group_read_and_write(
    layout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Host flm (in the group) can still rewrite a file the container now owns."""
    _default, store = layout
    monkeypatch.setattr(flm, "_FLM_CONTAINER_UID", os.getuid() + 7)
    store.mkdir(parents=True)
    model = _host_written_model(store)
    (model / "model.q4nx").chmod(0o644)

    flm.repair_host_flm_store_link(fchown=_FChown(), link=_link_in_process)

    assert stat.S_IMODE((model / "model.q4nx").stat().st_mode) == 0o664


def test_a_set_uid_file_is_handed_over_without_the_bit(
    layout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _default, store = layout
    monkeypatch.setattr(flm, "_FLM_CONTAINER_UID", os.getuid() + 7)
    store.mkdir(parents=True)
    model = _host_written_model(store)
    tool = model / "tool"
    tool.write_text("#!/bin/sh\n", encoding="utf-8")
    tool.chmod(0o4755)

    fchown = _FChown()
    flm.repair_host_flm_store_link(fchown=fchown, link=_link_in_process)

    assert str(tool) in {p for p, _u, _g in fchown.calls}
    mode = stat.S_IMODE(tool.stat().st_mode)
    assert not mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX)
    assert mode == 0o775


def test_an_entry_swapped_between_the_lstat_and_the_open_is_left_alone(
    layout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _default, store = layout
    monkeypatch.setattr(flm, "_FLM_CONTAINER_UID", os.getuid() + 7)
    store.mkdir(parents=True)
    model = _host_written_model(store)
    real_open = os.open
    swapped: list[str] = []

    def _open(path: Any, flags: int, *a: Any, **k: Any) -> int:
        if path == "model.q4nx" and flags & os.O_NOFOLLOW and not swapped:
            os.rename(model / "model.q4nx", model / "moved.bin")
            (model / "model.q4nx").write_text("other", encoding="utf-8")
            swapped.append(path)
        return real_open(path, flags, *a, **k)

    monkeypatch.setattr(flm.os, "open", _open)
    fchown = _FChown()
    flm.repair_host_flm_store_link(fchown=fchown, link=_link_in_process)

    assert swapped == ["model.q4nx"]
    assert str(model / "model.q4nx") not in {p for p, _u, _g in fchown.calls}


def test_the_walk_does_not_start_when_the_top_directory_is_refused(
    layout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The store is owned by neither the service account nor the container uid."""
    _default, store = layout
    monkeypatch.setattr(flm, "_service_ids", lambda: (os.getuid() + 5, os.getgid()))
    monkeypatch.setattr(flm, "_FLM_CONTAINER_UID", os.getuid() + 7)
    store.mkdir(parents=True)
    _host_written_model(store)

    fchown = _FChown()
    actions = flm.repair_host_flm_store_link(fchown=fchown, link=_link_in_process)

    assert not [p for p, _u, _g in fchown.calls if p.startswith(str(store))]
    assert any("left alone" in a for a in actions)


def test_the_audit_count_never_enters_a_folder_swapped_for_a_link(
    layout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Swap a folder for a link to an outside tree right after the store is listed:
    the count must not list or count anything out there."""
    _default, store = layout
    store.mkdir(parents=True)
    store.chmod(0o2775)
    (store / "A-NPU2").mkdir(mode=0o2775)
    outside = tmp_path / "outside"
    (outside / "locked").mkdir(parents=True)
    (outside / "locked").chmod(0o555)  # would count as blocked if entered
    outside_ino = outside.stat().st_ino
    listed: list[int] = []
    real_scandir = os.scandir
    swapped: list[bool] = []

    class _Listing(list):  # type: ignore[type-arg]
        def __enter__(self) -> _Listing:
            return self

        def __exit__(self, *exc: Any) -> None:
            return None

        def close(self) -> None:
            return None

    def _scandir(path: Any = ".") -> Any:
        listed.append(os.stat(path).st_ino)
        entries = _Listing(real_scandir(path))
        if not swapped and any(e.name == "A-NPU2" for e in entries):
            os.rmdir(store / "A-NPU2")
            (store / "A-NPU2").symlink_to(outside)
            swapped.append(True)
        return entries

    monkeypatch.setattr(os, "scandir", _scandir)
    try:
        blocked, _unreadable = flm._folders_the_container_cannot_write(str(store))
    finally:
        monkeypatch.undo()
        (outside / "locked").chmod(0o755)
    assert swapped
    assert outside_ino not in listed
    assert blocked == 0
