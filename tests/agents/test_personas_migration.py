"""The persona store moves to a path hal0 owns (#4179).

Files hal0 reads as configuration live in a path hal0 owns: the store is
``/var/lib/hal0/personas`` (``paths.var_lib() / "personas"``, under
``HAL0_HOME`` here), and :func:`personas.migrate_out_of_agent_home` copies a
box's files from ``HERMES_HOME/personas`` there, file by file, leaving the old
files in place.
"""

from __future__ import annotations

import dataclasses
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from hal0.agents import hermes_provision as hp
from hal0.agents import personas
from hal0.config import paths

EDITED_TOML = (
    b"# my own notes, kept as written\n"
    b'[persona]\nid = "hermes"\ndisplay_name = "Hermes (mine)"\n'
    b'[persona.prompt]\nsystem = "operator-edited prompt"\n'
)
CUSTOM_TOML = b'[persona]\nid = "custom"\ndisplay_name = "Custom"\n'


#: The account running the suite: the service account the move runs as here.
_SUITE_EUID = os.geteuid()


@pytest.fixture(autouse=True)
def _runs_as_the_service_account(monkeypatch: pytest.MonkeyPatch) -> None:
    """``tests/agents/conftest.py`` fakes ``geteuid() == 0``; the move runs as
    the service account, so these tests run as the suite's own account."""
    monkeypatch.setattr(personas, "_is_root", lambda: False)
    monkeypatch.setattr(personas, "_owned_by_service", lambda st: st.st_uid == _SUITE_EUID)


@pytest.fixture
def old() -> Path:
    root = personas.legacy_personas_root()
    root.mkdir(parents=True)
    (root / "hermes.toml").write_bytes(EDITED_TOML)
    (root / "custom.toml").write_bytes(CUSTOM_TOML)
    (root / "active.txt").write_bytes(b"custom\n")
    return root


@pytest.fixture
def new() -> Path:
    return personas.personas_root()


def _snapshot(root: Path) -> dict[str, tuple[bytes, int, int]]:
    out = {}
    for p in sorted(root.iterdir()):
        st = p.lstat()
        out[p.name] = (
            os.readlink(p).encode() if p.is_symlink() else p.read_bytes(),
            st.st_mtime_ns,
            st.st_mode,
        )
    return out


def test_the_store_is_hal0s_own_path_under_var_lib() -> None:
    assert personas.personas_root() == paths.var_lib() / "personas"
    assert personas.legacy_personas_root() == paths.var_lib() / ".hermes" / "personas"


def test_fresh_box_seeds_in_the_new_store(tmp_path: Path) -> None:
    hermes_home = tmp_path / "hh"
    ctx = hp._StepCtx(state=hp.BootstrapState(hermes_home=str(hermes_home)), io=hp.InstallIO())
    result = hp._phase_persona_seed(ctx)
    new = personas.personas_root()
    assert result.details["personas_root"] == str(new)
    assert result.details["migration"]["status"] == "no-old-store"
    assert {p.name for p in new.iterdir()} == {"hermes.toml", "hal0-brain.toml", "active.txt"}
    assert stat.S_IMODE(new.stat().st_mode) == personas.STORE_DIR_MODE
    assert stat.S_IMODE((new / "hermes.toml").stat().st_mode) == personas.STORE_FILE_MODE
    assert not (hermes_home / "personas").exists()


def test_old_files_are_copied_byte_for_byte_with_the_active_pointer(old: Path, new: Path) -> None:
    summary = personas.migrate_out_of_agent_home()
    assert summary.status == "done"
    assert summary.copied == ["custom.toml", "hermes.toml", "active.txt"]
    assert summary.refused == []
    for name in ("hermes.toml", "custom.toml", "active.txt"):
        assert (new / name).read_bytes() == (old / name).read_bytes()
        assert stat.S_IMODE((new / name).stat().st_mode) == personas.STORE_FILE_MODE
    assert personas.get_active() == "custom"
    assert personas.load_persona("hermes").system_prompt == "operator-edited prompt"
    # No temp file is left behind.
    assert sorted(p.name for p in new.iterdir()) == ["active.txt", "custom.toml", "hermes.toml"]


def test_the_seed_path_migrates_before_seeding_and_keeps_the_edit(old: Path, new: Path) -> None:
    ctx = hp._StepCtx(
        state=hp.BootstrapState(hermes_home=str(old.parent)), io=hp.InstallIO(), repair=False
    )
    result = hp._phase_persona_seed(ctx)
    assert "hermes.toml" in result.details["migration"]["copied"]
    assert result.details["seeded"] == ["hal0-brain"]
    assert (new / "hermes.toml").read_bytes() == EDITED_TOML
    assert result.details["active"] == "custom"


def test_migration_is_idempotent_and_never_overwrites(old: Path, new: Path) -> None:
    new.mkdir(parents=True)
    (new / "hermes.toml").write_bytes(b"newer, edited in the new store\n")
    first = personas.migrate_out_of_agent_home()
    assert first.copied == ["custom.toml", "active.txt"]
    assert first.skipped_existing == ["hermes.toml"]
    assert (new / "hermes.toml").read_bytes() == b"newer, edited in the new store\n"
    (new / "custom.toml").write_bytes(b"edited after the move\n")
    second = personas.migrate_out_of_agent_home()
    assert second.copied == []
    assert second.skipped_existing == ["custom.toml", "hermes.toml", "active.txt"]
    assert (new / "custom.toml").read_bytes() == b"edited after the move\n"


def test_an_entry_that_appears_during_the_copy_is_not_replaced(
    old: Path, new: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_read = personas._read_old

    def racing_read(old_fd: int, name: str, *rest: object) -> bytes | None:
        data = real_read(old_fd, name, *rest)
        if name == "hermes.toml":
            (new / name).write_bytes(b"written meanwhile\n")
        return data

    monkeypatch.setattr(personas, "_read_old", racing_read)
    summary = personas.migrate_out_of_agent_home()
    assert "hermes.toml" in summary.skipped_existing
    assert (new / "hermes.toml").read_bytes() == b"written meanwhile\n"


def test_an_old_symlink_is_refused_and_not_followed(old: Path, new: Path, tmp_path: Path) -> None:
    target = tmp_path / "elsewhere.toml"
    target.write_bytes(b'[persona]\nid = "linked"\n')
    (old / "linked.toml").symlink_to(target)
    summary = personas.migrate_out_of_agent_home()
    assert {"name": "linked.toml", "reason": "a symlink"} in summary.refused
    assert not (new / "linked.toml").exists()
    assert "hermes.toml" in summary.copied
    assert target.read_bytes() == b'[persona]\nid = "linked"\n'


def test_an_old_file_another_account_owns_is_refused_not_reowned(
    old: Path, new: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Stand-in for another uid: the ownership check says custom.toml is not
    # the service account's. Nothing is chowned for real.
    foreign = (old / "custom.toml").stat().st_ino
    monkeypatch.setattr(personas, "_owned_by_service", lambda st: st.st_ino != foreign)
    before = (old / "custom.toml").stat()
    summary = personas.migrate_out_of_agent_home()
    assert {"name": "custom.toml", "reason": "not owned by the service account"} in summary.refused
    assert not (new / "custom.toml").exists()
    after = (old / "custom.toml").stat()
    assert (after.st_uid, after.st_gid, after.st_mode) == (
        before.st_uid,
        before.st_gid,
        before.st_mode,
    )
    assert summary.copied == ["hermes.toml", "active.txt"]


def test_an_old_directory_another_account_owns_is_refused(
    old: Path, new: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(personas, "_owned_by_service", lambda st: not stat.S_ISDIR(st.st_mode))
    summary = personas.migrate_out_of_agent_home()
    assert summary.status == "refused"
    assert summary.refused == [{"name": "personas", "reason": "not owned by the service account"}]
    assert summary.copied == []
    assert not new.exists()


def test_an_old_directory_that_is_a_symlink_is_refused(tmp_path: Path) -> None:
    real = tmp_path / "real-personas"
    real.mkdir()
    (real / "hermes.toml").write_bytes(EDITED_TOML)
    old = personas.legacy_personas_root()
    old.parent.mkdir(parents=True)
    old.symlink_to(real, target_is_directory=True)
    summary = personas.migrate_out_of_agent_home()
    assert summary.status == "refused"
    assert summary.refused == [{"name": "personas", "reason": "a symlink or not a directory"}]
    assert not personas.personas_root().exists()


def test_an_old_file_with_more_than_one_link_is_refused(
    old: Path, new: Path, tmp_path: Path
) -> None:
    os.link(old / "custom.toml", tmp_path / "second-name")
    summary = personas.migrate_out_of_agent_home()
    assert {"name": "custom.toml", "reason": "more than one link"} in summary.refused
    assert not (new / "custom.toml").exists()


def test_other_refusals_fifo_oversize_bad_id_and_bad_pointer(old: Path, new: Path) -> None:
    os.mkfifo(old / "pipe.toml")
    (old / "big.toml").write_bytes(b"#" * (personas.MIGRATE_CAP + 1))
    (old / "bad id.toml").write_bytes(CUSTOM_TOML)
    (old / "README").write_bytes(b"notes\n")
    (old / ".hidden.toml").write_bytes(CUSTOM_TOML)
    (old / "active.txt").write_bytes(b"../../etc/passwd\n")
    summary = personas.migrate_out_of_agent_home()
    reasons = {r["name"]: r["reason"] for r in summary.refused}
    assert reasons == {
        "pipe.toml": "not a regular file",
        "big.toml": f"larger than {personas.MIGRATE_CAP} bytes",
        "bad id.toml": "invalid id",
        "README": "invalid id",
        ".hidden.toml": "invalid id",
        "active.txt": "invalid id",
    }
    assert sorted(summary.copied) == ["custom.toml", "hermes.toml"]
    assert not (new / "active.txt").exists()


def test_root_does_nothing_and_logs_once(
    old: Path, new: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(personas, "_is_root", lambda: True)
    monkeypatch.setattr(personas, "_root_skip_logged", False)
    monkeypatch.setattr(personas.log, "info", lambda event, **_kw: calls.append(event))
    for _ in range(2):
        assert personas.migrate_out_of_agent_home().status == "skipped-as-root"
    assert calls == ["personas.migrate_skipped_as_root"]
    assert not new.exists()


def test_readers_never_open_the_old_place_after_the_move(
    old: Path, new: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    personas.migrate_out_of_agent_home()
    personas.seed_default_personas()
    old_s = str(old)

    def trap(name: str):
        real = getattr(Path, name)

        def wrapped(self: Path, *a, **kw):
            assert not str(self).startswith(old_s), f"{name} on the old store: {self}"
            return real(self, *a, **kw)

        return wrapped

    for name in ("read_text", "read_bytes", "exists", "glob", "iterdir", "open", "stat"):
        monkeypatch.setattr(Path, name, trap(name))
    real_os_open = os.open

    def os_open(path, *a, **kw):
        assert not str(path).startswith(old_s), f"os.open on the old store: {path}"
        return real_os_open(path, *a, **kw)

    monkeypatch.setattr(os, "open", os_open)
    # A different old file would show if anything still read it.
    assert personas.get_active() == "custom"
    assert {p.id for p in personas.list_personas()} == {"hermes", "custom", "hal0-brain"}
    assert personas.load_persona("hermes").system_prompt == "operator-edited prompt"
    _prompt, name = hp._active_persona_render(hp.BootstrapState(hermes_home=str(old.parent)))
    assert name == "Custom"
    assert "Custom" in hp._hal0_persona_display_names()
    personas.activate("hermes")
    personas.save_persona(personas.load_persona("custom"))


def test_rollback_finds_the_old_files_unchanged(old: Path, new: Path) -> None:
    before = _snapshot(old)
    personas.migrate_out_of_agent_home()
    personas.seed_default_personas()
    personas.activate("hermes")
    edited = dataclasses.replace(personas.load_persona("custom"), summary="edited after the move")
    personas.save_persona(edited)
    assert _snapshot(old) == before


def test_activate_and_the_brain_steward_use_the_new_store(old: Path, new: Path) -> None:
    from hal0.brain import chat as brain_chat

    personas.migrate_out_of_agent_home()
    personas.seed_default_personas()
    old_pointer = (old / "active.txt").read_bytes()
    result = personas.activate("hermes")
    assert result["active_path"] == str(new / "active.txt")
    assert (new / "active.txt").read_text(encoding="utf-8").strip() == "hermes"
    assert (old / "active.txt").read_bytes() == old_pointer

    steward = dataclasses.replace(
        personas.load_persona("hal0-brain"), system_prompt="steward from the new store"
    )
    personas.save_persona(steward)
    (old / "hal0-brain.toml").write_bytes(
        b'[persona]\nid = "hal0-brain"\n[persona.prompt]\nsystem = "from the old place"\n'
    )
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
    prompt, _model = brain_chat._resolve_profile_base(request)
    assert prompt.startswith("steward from the new store")


def test_the_persona_routes_resolve_the_new_store() -> None:
    from hal0.api.agents import personas as route

    assert route._resolve_agent("hermes") == personas.personas_root()


def test_a_root_write_keeps_the_store_owner(new: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Stand-in for root: the owner the write pins is the store directory's.
    owners: list[tuple[int, int] | None] = []
    real_write = personas.nofollow.write_file

    def capture(path, content, **kw):
        owners.append(kw.get("owner"))
        return real_write(path, content, **{**kw, "owner": None})

    monkeypatch.setattr(personas, "_is_root", lambda: True)
    monkeypatch.setattr(personas.nofollow, "write_file", capture)
    monkeypatch.setattr(personas.nofollow, "ensure_dir", lambda p, **kw: Path(p).mkdir(mode=0o750))
    personas.save_persona(personas._seed_hermes("hermes"))
    st = new.stat()
    assert owners == [(st.st_uid, st.st_gid)]


def test_hal0_update_order_keeps_the_prompt_until_the_move_then_renders_the_moved_persona(
    old: Path, new: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``hal0 update``: root runs the release invariants before hal0-api has
    moved the store, so the new store is empty and the old one holds an edited
    persona. Nothing clears or replaces the prompt in config.yaml, and nothing
    reads the old place; after the move, the next render as hal0 uses the
    moved persona."""
    import yaml

    from hal0.agents import persona_live

    home = tmp_path / "hermes-home"
    home.mkdir()
    config = home / "config.yaml"
    config.write_text("agent:\n  system_prompt: EXISTING PROMPT\n", encoding="utf-8")
    bare = tmp_path / "bare-home"
    bare.mkdir()
    (bare / "config.yaml").write_text("agent:\n  max_turns: 60\n", encoding="utf-8")
    monkeypatch.setattr(hp, "OVERRIDES_PATH", tmp_path / "absent-overrides.yaml")
    monkeypatch.setattr(hp, "_NO_PERSONA_LOGGED", set())

    def agent_section(path: Path) -> dict:
        return yaml.safe_load(path.read_text(encoding="utf-8"))["agent"]

    old_s = str(old)
    real_read_text, real_exists = Path.read_text, Path.exists

    def read_text(self: Path, *a, **kw):
        assert not str(self).startswith(old_s), f"read of the old store: {self}"
        return real_read_text(self, *a, **kw)

    def exists(self: Path, *a, **kw):
        assert not str(self).startswith(old_s), f"stat of the old store: {self}"
        return real_exists(self, *a, **kw)

    with monkeypatch.context() as m:
        m.setattr(Path, "read_text", read_text)
        m.setattr(Path, "exists", exists)
        # Root, before the move: the store is empty.
        m.setattr(personas, "_is_root", lambda: True)
        assert personas.migrate_out_of_agent_home().status == "skipped-as-root"
        assert not new.exists()
        hp.apply_release_config_invariants(home)
        assert agent_section(config)["system_prompt"] == "EXISTING PROMPT"
        # A config with no prompt at all is not given an empty one either.
        hp.apply_release_config_invariants(bare)
        assert "system_prompt" not in agent_section(bare / "config.yaml")
        # The provisioning render gives no prompt layer for an empty store.
        prompt, _ = hp._active_persona_render(hp.BootstrapState(hermes_home=str(home)))
        assert prompt == ""
        assert hp._persona_prompt_layer(prompt) == {}
        # persona_live with an empty store leaves the prompt as it is.
        out = persona_live.refresh_persona_prompt(new, hermes_home=home)
        assert out["status"] == persona_live.UNCHANGED
        assert agent_section(config)["system_prompt"] == "EXISTING PROMPT"
    assert "no active persona" in {reason for _root, reason in hp._NO_PERSONA_LOGGED}

    # hal0-api starts as hal0 and moves the store; the next render uses it.
    assert personas.migrate_out_of_agent_home().status == "done"
    personas.activate("hermes")
    out = persona_live.refresh_persona_prompt(new, hermes_home=home)
    assert out["status"] == persona_live.APPLIED
    assert agent_section(config)["system_prompt"].startswith("operator-edited prompt")


def test_no_persona_to_render_is_logged_once(new: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    monkeypatch.setattr(hp, "_NO_PERSONA_LOGGED", set())
    monkeypatch.setattr(hp.log, "info", lambda event, **_kw: events.append(event))
    for _ in range(3):
        assert hp._active_persona_render(hp.BootstrapState()) == ("", "")
    assert events == ["hermes_provision.persona_prompt_left_as_is"]


# ── the doctor row, a symlinked new store, the root-first order ────────────


def _row(**kw):
    from hal0.cli import doctor_all

    return doctor_all.check_persona_store(service_uid=_SUITE_EUID, **kw)


def test_the_doctor_row_fails_while_files_are_still_to_move(old: Path, new: Path) -> None:
    from hal0.cli import doctor_all

    row = _row()
    assert row.status == doctor_all._FAIL
    assert "custom.toml, hermes.toml, active.txt" in row.detail
    assert "sudo systemctl restart hal0-api" in row.detail
    personas.migrate_out_of_agent_home()
    assert _row().status == doctor_all._PASS


def test_the_doctor_row_warns_and_names_refused_entries(old: Path, new: Path) -> None:
    from hal0.cli import doctor_all

    (old / "bad id.toml").write_bytes(CUSTOM_TOML)
    (old / "linked.toml").symlink_to(old / "custom.toml")
    personas.migrate_out_of_agent_home()
    row = _row()
    assert row.status == doctor_all._WARN
    assert "bad id.toml: invalid id" in row.detail
    assert "linked.toml: a symlink" in row.detail


def test_the_doctor_row_passes_on_a_fresh_box(new: Path) -> None:
    from hal0.cli import doctor_all

    assert _row().status == doctor_all._PASS


def test_a_symlinked_new_store_is_refused_and_nothing_is_written_through(
    old: Path, tmp_path: Path
) -> None:
    from hal0.cli import doctor_all

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    new = personas.personas_root()
    new.parent.mkdir(parents=True, exist_ok=True)
    new.symlink_to(elsewhere, target_is_directory=True)
    summary = personas.migrate_out_of_agent_home()
    assert summary.status == "failed"
    assert list(elsewhere.iterdir()) == []
    row = _row()
    assert row.status == doctor_all._FAIL
    assert "a symlink" in row.detail


def test_root_first_reset_seeds_defaults_then_the_move_carries_only_custom_personas(
    old: Path, new: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A root-run `--reset-personas` before hal0-api's first start seeds the
    defaults; the move then skips the edited hermes.toml and active.txt, and
    carries the custom personas."""
    with monkeypatch.context() as m:
        m.setattr(personas, "_is_root", lambda: True)
        ctx = hp._StepCtx(
            state=hp.BootstrapState(hermes_home=str(old.parent)), io=hp.InstallIO(), repair=True
        )
        result = hp._phase_persona_seed(ctx)
        assert result.details["migration"]["status"] == "skipped-as-root"
    assert personas.load_persona("hermes").system_prompt != "operator-edited prompt"
    summary = personas.migrate_out_of_agent_home()
    assert summary.copied == ["custom.toml"]
    assert set(summary.skipped_existing) == {"hermes.toml", "active.txt"}
    assert personas.get_active() == "hermes"
    assert (old / "hermes.toml").read_bytes() == EDITED_TOML


def test_the_doctor_row_says_rerun_with_sudo_when_it_cannot_read_the_store(
    old: Path, new: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hal0.cli import doctor_all

    def deny(_root: Path) -> int:
        raise PermissionError(13, "Permission denied", str(new))

    monkeypatch.setattr(personas, "_open_dir_nofollow", deny)
    row = _row()
    assert row.status == doctor_all._WARN
    assert "re-run with `sudo hal0 doctor all`" in row.detail


def test_a_new_store_another_account_owns_is_refused(
    old: Path, new: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hal0.cli import doctor_all

    new.mkdir(parents=True)
    store_ino = new.stat().st_ino
    monkeypatch.setattr(personas, "_owned_by_service", lambda st: st.st_ino != store_ino)
    summary = personas.migrate_out_of_agent_home()
    assert summary.status == "failed"
    assert summary.refused == [
        {"name": "personas", "reason": "new store: not owned by the service account"}
    ]
    assert list(new.iterdir()) == []
    row = doctor_all.check_persona_store(service_uid=_SUITE_EUID + 1, old_root=old)
    assert row.status == doctor_all._FAIL
    assert "not owned by the service account" in row.detail
    assert "owned by hal0, then sudo systemctl restart hal0-api" in row.detail


def test_every_doctor_state_names_its_remedy(old: Path, new: Path) -> None:
    from hal0.cli import doctor_all

    pending = _row()
    assert "hal0-api copies them when it starts: sudo systemctl restart hal0-api" in pending.detail
    (old / "hermes.toml.bak").write_bytes(b"x")
    personas.migrate_out_of_agent_home()
    refused = _row()
    assert refused.status == doctor_all._WARN
    assert "hermes.toml.bak: invalid id" in refused.detail
    assert "remove or rename each stray file there (for example a .bak" in refused.detail
    assert "sudo systemctl restart hal0-api" in refused.detail
