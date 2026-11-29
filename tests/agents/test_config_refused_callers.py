"""What each caller does with a Hermes ``config.yaml`` hal0 refuses (#4179).

A refused file (a second link, over the size cap, over the YAML node budget,
too deep, not a regular file) is left as it is. A release activation does not
fail on a refused root config, the provisioning overlay carries on without
merging into it, and ``hal0 doctor all`` names it.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from hal0.agents import agent_files as af
from hal0.agents import hermes_provision as hp
from hal0.cli import doctor_all

from ._hermes_fakes import fake_hermes_run

BOMB = "a0: &a0 [x, x, x, x, x, x, x, x, x]\n" + "".join(
    f"a{i}: &a{i} [{', '.join([f'*a{i - 1}'] * 9)}]\n" for i in range(1, 10)
)


def _refuse(path: Path, how: str, tmp_path: Path) -> None:
    if how == "second link":
        os.link(path, tmp_path / "second-name")
    elif how == "over budget":
        path.write_text(BOMB, encoding="utf-8")
    elif how == "too deep":
        path.write_text("a: " + "[" * 200 + "]" * 200 + "\n", encoding="utf-8")
    elif how == "too large":
        path.write_text("a: " + "x" * (af.CONFIG_CAP + 1) + "\n", encoding="utf-8")


@pytest.mark.parametrize("how", ["second link", "over budget", "too deep", "too large"])
def test_release_invariants_leave_a_refused_root_config_and_do_not_raise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    monkeypatch.setattr(hp, "OVERRIDES_PATH", tmp_path / "absent.yaml")
    home = tmp_path / "home"
    home.mkdir()
    config = home / "config.yaml"
    config.write_text("agent:\n  max_turns: 60\n", encoding="utf-8")
    _refuse(config, how, tmp_path)
    before = config.read_bytes()
    monkeypatch.setattr(hp, "box_terminal_decision", lambda _h: True)  # terminal on
    assert hp.apply_release_config_invariants(home) is False
    assert config.read_bytes() == before


def test_release_invariants_still_gate_profiles_when_the_root_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hp, "OVERRIDES_PATH", tmp_path / "absent.yaml")
    home = tmp_path / "home"
    (home / "profiles" / "coder").mkdir(parents=True)
    config = home / "config.yaml"
    config.write_text(BOMB, encoding="utf-8")
    (home / "profiles" / "coder" / "config.yaml").write_text(
        "terminal:\n  backend: local\n", encoding="utf-8"
    )
    monkeypatch.setattr(hp, "box_terminal_decision", lambda _h: False)
    with pytest.raises(hp.TerminalGateError):
        hp.apply_release_config_invariants(home)
    # The profiles were gated before the root's refusal stopped the activation.
    profile = af.load_yaml((home / "profiles" / "coder" / "config.yaml").read_text())
    assert profile["terminal"]["backend"] == hp.TERMINAL_OFF_BACKEND


def test_a_refused_profile_on_a_terminal_off_box_still_raises_the_gate_error(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    (home / "profiles" / "coder").mkdir(parents=True)
    cfg = home / "profiles" / "coder" / "config.yaml"
    cfg.write_text(BOMB, encoding="utf-8")
    with pytest.raises(hp.TerminalGateError) as err:
        hp.apply_terminal_gate_to_profiles(home, terminal_enabled=False)
    msg = str(err.value)
    assert f"{cfg} (more than {af.YAML_NODE_BUDGET} nodes, aliases counted)" in msg
    assert "fix or move the file aside, then `sudo hal0 agent reprovision hermes --repair`" in msg


def test_a_profile_config_with_a_second_link_names_the_reason_in_the_gate_error(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    (home / "profiles" / "coder").mkdir(parents=True)
    cfg = home / "profiles" / "coder" / "config.yaml"
    cfg.write_text("terminal:\n  backend: local\n", encoding="utf-8")
    os.link(cfg, tmp_path / "second-name")
    with pytest.raises(hp.TerminalGateError) as err:
        hp.apply_terminal_gate_to_profiles(home, terminal_enabled=False)
    assert f"{cfg} (config.yaml has more than one link)" in str(err.value)
    assert "`sudo hal0 agent reprovision hermes --repair`" in str(err.value)


def test_the_merge_raises_the_refusal_for_its_caller(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(BOMB, encoding="utf-8")
    with pytest.raises(af.UntrustedYAMLError):
        hp._merge_config_yaml_layers(config, list_keys={}, overrides_path=tmp_path / "x.yaml")
    assert config.read_text(encoding="utf-8") == BOMB


def test_the_overlay_does_not_raise_on_a_refused_config_and_names_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hal0.agents import personas

    monkeypatch.setattr(personas, "PERSONAS_ROOT", tmp_path / "personas")
    monkeypatch.setattr(hp, "OVERRIDES_PATH", tmp_path / "overrides.yaml")
    state = hp.BootstrapState(hermes_home=str(tmp_path / "hh"))
    ctx = hp._StepCtx(
        state=state,
        io=hp.InstallIO(
            fetch_slots=lambda: [{"name": "chat", "type": "llm", "model": "m"}],
            fetch_model_contexts=lambda: {},
            run=fake_hermes_run(),
        ),
    )
    first = hp._phase_config_write(ctx)
    path = Path(first.details["config_path"])
    os.link(path, tmp_path / "second-name")
    second = hp._phase_config_write(ctx)
    assert any("more than one link" in e for e in second.details["config_set_errors"])
    assert second.details["list_merge_changed"] is False
    # Off box: the sentinel cannot be verified in a file hal0 does not read,
    # so the phase reports that rather than claim the gate holds.
    if second.details["terminal_tool_decision"] == "off":
        assert second.status == hp.PhaseStatus.FAIL


def test_the_doctor_row_names_each_refused_file_and_the_fix(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / "profiles" / "coder").mkdir(parents=True)
    (home / "config.yaml").write_text("agent:\n  max_turns: 60\n", encoding="utf-8")
    os.link(home / "config.yaml", tmp_path / "second-name")
    (home / "profiles" / "coder" / "config.yaml").write_text(BOMB, encoding="utf-8")
    check = doctor_all.check_hermes_config_files(hermes_home=home)
    assert check.status == doctor_all._WARN
    assert f"{home / 'config.yaml'}: more than one link" in check.detail
    assert f"{home / 'profiles' / 'coder' / 'config.yaml'}: more than 100000 nodes" in check.detail
    assert check.detail.endswith(
        "To fix: fix or move the file aside, then `sudo hal0 agent reprovision hermes --repair`"
    )


def test_the_doctor_row_passes_on_readable_files_and_an_unprovisioned_box(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    assert doctor_all.check_hermes_config_files(hermes_home=home).status == doctor_all._PASS
    home.mkdir()
    (home / "config.yaml").write_text("a: &x 1\nb: *x\n", encoding="utf-8")
    check = doctor_all.check_hermes_config_files(hermes_home=home)
    assert check.status == doctor_all._PASS


def test_the_backup_is_the_bytes_read_written_without_following_a_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import stat

    from hal0.agents import personas

    monkeypatch.setattr(personas, "PERSONAS_ROOT", tmp_path / "personas")
    monkeypatch.setattr(hp, "OVERRIDES_PATH", tmp_path / "overrides.yaml")
    state = hp.BootstrapState(hermes_home=str(tmp_path / "hh"))
    ctx = hp._StepCtx(
        state=state,
        io=hp.InstallIO(
            fetch_slots=lambda: [{"name": "chat", "type": "llm", "model": "m"}],
            fetch_model_contexts=lambda: {},
            run=fake_hermes_run(),
        ),
    )
    path = Path(hp._phase_config_write(ctx).details["config_path"])
    before = path.read_bytes()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.write_text("not hal0's\n", encoding="utf-8")
    backup = path.with_name("config.yaml.bak")
    backup.unlink(missing_ok=True)
    backup.symlink_to(elsewhere)
    hp._phase_config_write(ctx)
    assert not backup.is_symlink()
    assert backup.read_bytes() == before
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600
    assert elsewhere.read_text(encoding="utf-8") == "not hal0's\n"


def test_no_backup_is_written_from_a_refused_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hal0.agents import personas

    monkeypatch.setattr(personas, "PERSONAS_ROOT", tmp_path / "personas")
    monkeypatch.setattr(hp, "OVERRIDES_PATH", tmp_path / "overrides.yaml")
    state = hp.BootstrapState(hermes_home=str(tmp_path / "hh"))
    ctx = hp._StepCtx(
        state=state,
        io=hp.InstallIO(
            fetch_slots=lambda: [], fetch_model_contexts=lambda: {}, run=fake_hermes_run()
        ),
    )
    path = Path(hp._phase_config_write(ctx).details["config_path"])
    path.with_name("config.yaml.bak").unlink(missing_ok=True)
    os.link(path, tmp_path / "second-name")
    hp._phase_config_write(ctx)
    assert not path.with_name("config.yaml.bak").exists()


@pytest.mark.parametrize(
    "body",
    [
        "model: " + "[" * 5000 + "]" * 5000 + "\n",
        BOMB,
        "model:\n  default: x\n" + "a: \x00\n",
    ],
)
def test_anchor_window_and_model_choice_rows_warn_on_the_whole_error_family(
    tmp_path: Path, body: str
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(body, encoding="utf-8")
    for check in (
        doctor_all.check_hermes_anchor_window(config_path=path),
        doctor_all.check_hermes_model_choice(config_path=path),
    ):
        assert check.status in (doctor_all._WARN, doctor_all._PASS)
    assert doctor_all.check_hermes_anchor_window(config_path=path).status == doctor_all._WARN


def test_a_symlinked_profile_is_listed_and_fails_the_gate_on_a_terminal_off_box(
    tmp_path: Path,
) -> None:
    from hal0.agents import hermes_api as ha

    home = tmp_path / "home"
    (home / "profiles").mkdir(parents=True)
    real = tmp_path / "elsewhere"
    real.mkdir()
    (real / "config.yaml").write_text("terminal:\n  backend: local\n", encoding="utf-8")
    (home / "profiles" / "coder").symlink_to(real, target_is_directory=True)
    (home / "profiles" / "plain.txt").write_text("x", encoding="utf-8")
    assert ha.profile_dirs(home) == ["coder"]
    with pytest.raises(hp.TerminalGateError) as err:
        hp.apply_terminal_gate_to_profiles(home, terminal_enabled=False)
    assert str(home / "profiles" / "coder" / "config.yaml") in str(err.value)
    assert (real / "config.yaml").read_text(encoding="utf-8") == "terminal:\n  backend: local\n"


_FIX = "fix or move the file aside, then `sudo hal0 agent reprovision hermes --repair`"
_BYTES_BOMB = f"a: &big {'x' * 60_000}\nrefs: [{', '.join(['*big'] * 1_000)}]\n"
_BLOCK = "{" + ", ".join(f"key_{i:04d}: v" for i in range(400)) + "}"
_DUMPS_OVER_CAP = f"base: &b {_BLOCK}\n" + "".join(f"copy{i}: *b\n" for i in range(60))


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (BOMB, f"more than {af.YAML_NODE_BUDGET} nodes, aliases counted"),
        (_BYTES_BOMB, f"more than {af.CONFIG_CAP} bytes of values once aliases are expanded"),
        (_DUMPS_OVER_CAP, f"the YAML hal0 would write is larger than {af.CONFIG_CAP} bytes"),
    ],
    ids=["node budget", "byte budget", "dump over the cap"],
)
@pytest.mark.parametrize("terminal_on", [False, True], ids=["terminal off", "terminal on"])
def test_a_refused_root_config_stops_the_activation_only_on_a_terminal_off_box(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str, reason: str, terminal_on: bool
) -> None:
    monkeypatch.setattr(hp, "OVERRIDES_PATH", tmp_path / "absent.yaml")
    home = tmp_path / "home"
    (home / "profiles" / "coder").mkdir(parents=True)
    config = home / "config.yaml"
    config.write_text(body, encoding="utf-8")
    profile = home / "profiles" / "coder" / "config.yaml"
    profile.write_text("terminal:\n  backend: local\n", encoding="utf-8")
    monkeypatch.setattr(hp, "box_terminal_decision", lambda _h: terminal_on)
    events: list[dict] = []
    monkeypatch.setattr(
        hp.log, "warning", lambda event, **kw: events.append({"event": event, **kw})
    )
    if terminal_on:
        hp.apply_release_config_invariants(home)
    else:
        with pytest.raises(hp.TerminalGateError) as err:
            hp.apply_release_config_invariants(home)
        msg = str(err.value)
        assert f"{config} did not receive the terminal gate ({reason})" in msg
        assert msg.endswith(f"To fix: {_FIX}")
    assert config.read_text(encoding="utf-8") == body
    assert {"event": "hermes.config_refused", "config": str(config), "reason": reason} in events
    # The profile gate runs either way.
    backend = af.load_yaml(profile.read_text(encoding="utf-8"))["terminal"]["backend"]
    assert (backend == hp.TERMINAL_OFF_BACKEND) is (not terminal_on)


def test_a_profile_whose_merged_output_is_too_big_fails_the_gate_on_a_terminal_off_box(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    (home / "profiles" / "coder").mkdir(parents=True)
    cfg = home / "profiles" / "coder" / "config.yaml"
    cfg.write_text(_DUMPS_OVER_CAP, encoding="utf-8")
    af.load_yaml(_DUMPS_OVER_CAP)  # loads: only the write-back is over the cap
    with pytest.raises(hp.TerminalGateError) as err:
        hp.apply_terminal_gate_to_profiles(home, terminal_enabled=False)
    msg = str(err.value)
    assert f"{cfg} (the YAML hal0 would write is larger than {af.CONFIG_CAP} bytes)" in msg
    assert msg.endswith(f"To fix: {_FIX}")
    assert cfg.read_text(encoding="utf-8") == _DUMPS_OVER_CAP


def test_a_reprovision_whose_merge_is_refused_records_it_and_does_not_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hal0.agents import personas

    monkeypatch.setattr(personas, "PERSONAS_ROOT", tmp_path / "personas")
    monkeypatch.setattr(hp, "OVERRIDES_PATH", tmp_path / "overrides.yaml")
    state = hp.BootstrapState(hermes_home=str(tmp_path / "hh"))
    ctx = hp._StepCtx(
        state=state,
        io=hp.InstallIO(
            fetch_slots=lambda: [{"name": "chat", "type": "llm", "model": "m"}],
            fetch_model_contexts=lambda: {},
            run=fake_hermes_run(),
        ),
    )
    path = Path(hp._phase_config_write(ctx).details["config_path"])
    path.write_text(_DUMPS_OVER_CAP, encoding="utf-8")
    result = hp._phase_config_write(ctx)  # does not raise
    errors = result.details["config_set_errors"]
    assert any(e.startswith("config.yaml not merged: ") for e in errors), errors
    assert result.details["list_merge_changed"] is False


# ── a lone surrogate (not valid text) at every caller ───────────────────────

_SURROGATE = 'k: "\\ud800"\n'


@pytest.mark.parametrize("terminal_on", [False, True], ids=["terminal off", "terminal on"])
def test_release_invariants_refuse_a_root_config_that_is_not_valid_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, terminal_on: bool
) -> None:
    monkeypatch.setattr(hp, "OVERRIDES_PATH", tmp_path / "absent.yaml")
    home = tmp_path / "home"
    home.mkdir()
    config = home / "config.yaml"
    config.write_text(_SURROGATE, encoding="utf-8")
    monkeypatch.setattr(hp, "box_terminal_decision", lambda _h: terminal_on)
    events: list[dict] = []
    monkeypatch.setattr(
        hp.log, "warning", lambda event, **kw: events.append({"event": event, **kw})
    )
    if terminal_on:
        assert hp.apply_release_config_invariants(home) is False
    else:
        with pytest.raises(hp.TerminalGateError, match=r"\(not valid text\)"):
            hp.apply_release_config_invariants(home)
    assert {
        "event": "hermes.config_refused",
        "config": str(config),
        "reason": "not valid text",
    } in events
    assert config.read_text(encoding="utf-8") == _SURROGATE


def test_the_terminal_gate_refuses_a_profile_that_is_not_valid_text(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / "profiles" / "coder").mkdir(parents=True)
    cfg = home / "profiles" / "coder" / "config.yaml"
    cfg.write_text(_SURROGATE, encoding="utf-8")
    with pytest.raises(hp.TerminalGateError) as err:
        hp.apply_terminal_gate_to_profiles(home, terminal_enabled=False)
    assert f"{cfg} (not valid text)" in str(err.value)
    assert hp.apply_terminal_gate_to_profiles(home, terminal_enabled=True) is False


def test_the_profile_merge_returns_an_error_for_text_that_is_not_valid(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / "profiles" / "coder").mkdir(parents=True)
    cfg = home / "profiles" / "coder" / "config.yaml"
    cfg.write_text(_SURROGATE, encoding="utf-8")
    result = hp._merge_profile_config(cfg, {"hal0": {"x": 1}})
    assert result == {"wired": False, "changed": False, "error": "not valid text"}


def test_the_wiring_sweep_goes_on_to_later_profiles(tmp_path: Path) -> None:
    home = tmp_path / "home"
    for name in ("aaa", "zzz"):
        (home / "profiles" / name).mkdir(parents=True)
    (home / "profiles" / "aaa" / "config.yaml").write_text(_SURROGATE, encoding="utf-8")
    (home / "profiles" / "zzz" / "config.yaml").write_text("model: x\n", encoding="utf-8")
    report = hp.wire_named_profiles(home)
    assert report["errors"].get("aaa") == "not valid text"
    assert "zzz" in report["wired"]


def test_a_reprovision_over_a_root_config_that_is_not_valid_text_records_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hal0.agents import personas

    monkeypatch.setattr(personas, "PERSONAS_ROOT", tmp_path / "personas")
    monkeypatch.setattr(hp, "OVERRIDES_PATH", tmp_path / "overrides.yaml")
    state = hp.BootstrapState(hermes_home=str(tmp_path / "hh"))
    ctx = hp._StepCtx(
        state=state,
        io=hp.InstallIO(
            fetch_slots=lambda: [{"name": "chat", "type": "llm", "model": "m"}],
            fetch_model_contexts=lambda: {},
            run=fake_hermes_run(),
        ),
    )
    path = Path(hp._phase_config_write(ctx).details["config_path"])
    path.write_text(_SURROGATE, encoding="utf-8")
    result = hp._phase_config_write(ctx)
    assert "config.yaml not merged: not valid text" in result.details["config_set_errors"]


# ── a well-formed value the loader cannot build (a date typo) ───────────────

_DATE_TYPO = "created: 2024-13-45\n"
_DATE_REASON = "a value that cannot be read (ValueError)"


@pytest.mark.parametrize("terminal_on", [False, True], ids=["terminal off", "terminal on"])
def test_a_date_typo_in_the_root_config_at_every_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, terminal_on: bool
) -> None:
    monkeypatch.setattr(hp, "OVERRIDES_PATH", tmp_path / "absent.yaml")
    home = tmp_path / "home"
    for name in ("aaa", "zzz"):
        (home / "profiles" / name).mkdir(parents=True)
    config = home / "config.yaml"
    config.write_text(_DATE_TYPO, encoding="utf-8")
    (home / "profiles" / "aaa" / "config.yaml").write_text(_DATE_TYPO, encoding="utf-8")
    (home / "profiles" / "zzz" / "config.yaml").write_text("model: x\n", encoding="utf-8")
    monkeypatch.setattr(hp, "box_terminal_decision", lambda _h: terminal_on)
    events: list[dict] = []
    monkeypatch.setattr(
        hp.log, "warning", lambda event, **kw: events.append({"event": event, **kw})
    )
    # The activation: terminal on logs and goes on; terminal off stops.
    if terminal_on:
        hp.apply_release_config_invariants(home)
    else:
        with pytest.raises(hp.TerminalGateError, match=r"\(a value that cannot be read"):
            hp.apply_release_config_invariants(home)
    assert {"event": "hermes.config_refused", "config": str(config), "reason": _DATE_REASON} in (
        events
    )
    assert config.read_text(encoding="utf-8") == _DATE_TYPO
    # The wiring sweep goes on to later profiles.
    report = hp.wire_named_profiles(home)
    assert report["errors"].get("aaa") == _DATE_REASON
    assert "zzz" in report["wired"]


def test_a_reprovision_over_a_date_typo_records_the_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hal0.agents import personas

    monkeypatch.setattr(personas, "PERSONAS_ROOT", tmp_path / "personas")
    monkeypatch.setattr(hp, "OVERRIDES_PATH", tmp_path / "overrides.yaml")
    state = hp.BootstrapState(hermes_home=str(tmp_path / "hh"))
    ctx = hp._StepCtx(
        state=state,
        io=hp.InstallIO(
            fetch_slots=lambda: [{"name": "chat", "type": "llm", "model": "m"}],
            fetch_model_contexts=lambda: {},
            run=fake_hermes_run(),
        ),
    )
    path = Path(hp._phase_config_write(ctx).details["config_path"])
    path.write_text(_DATE_TYPO, encoding="utf-8")
    result = hp._phase_config_write(ctx)
    assert f"config.yaml not merged: {_DATE_REASON}" in result.details["config_set_errors"]


# ── valid YAML that is not a mapping ────────────────────────────────────────

_NOT_A_MAPPING = "- a\n- b\n"


@pytest.mark.parametrize("terminal_on", [False, True], ids=["terminal off", "terminal on"])
def test_a_root_config_that_is_not_a_mapping_follows_the_refused_file_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, terminal_on: bool
) -> None:
    monkeypatch.setattr(hp, "OVERRIDES_PATH", tmp_path / "absent.yaml")
    home = tmp_path / "home"
    home.mkdir()
    config = home / "config.yaml"
    config.write_text(_NOT_A_MAPPING, encoding="utf-8")
    monkeypatch.setattr(hp, "box_terminal_decision", lambda _h: terminal_on)
    events: list[dict] = []
    monkeypatch.setattr(
        hp.log, "warning", lambda event, **kw: events.append({"event": event, **kw})
    )
    if terminal_on:
        assert hp.apply_release_config_invariants(home) is False
        activation_text = next(e["reason"] for e in events if e["event"] == "hermes.config_refused")
    else:
        with pytest.raises(hp.TerminalGateError) as err:
            hp.apply_release_config_invariants(home)
        activation_text = str(err.value)
    assert config.read_text(encoding="utf-8") == _NOT_A_MAPPING
    # The doctor row and the activation give the same reason text.
    row = doctor_all.check_hermes_config_files(hermes_home=home)
    assert af.NOT_A_MAPPING == "not a mapping"
    assert "not a mapping" in activation_text and "not a mapping" in row.detail


def test_a_reprovision_over_a_root_config_that_is_not_a_mapping_records_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hal0.agents import personas

    monkeypatch.setattr(personas, "PERSONAS_ROOT", tmp_path / "personas")
    monkeypatch.setattr(hp, "OVERRIDES_PATH", tmp_path / "overrides.yaml")
    state = hp.BootstrapState(hermes_home=str(tmp_path / "hh"))
    ctx = hp._StepCtx(
        state=state,
        io=hp.InstallIO(
            fetch_slots=lambda: [{"name": "chat", "type": "llm", "model": "m"}],
            fetch_model_contexts=lambda: {},
            run=fake_hermes_run(),
        ),
    )
    path = Path(hp._phase_config_write(ctx).details["config_path"])
    path.write_text(_NOT_A_MAPPING, encoding="utf-8")
    result = hp._phase_config_write(ctx)
    assert "config.yaml not merged: not a mapping" in result.details["config_set_errors"]


def test_the_profile_merge_returns_not_a_mapping(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / "profiles" / "coder").mkdir(parents=True)
    cfg = home / "profiles" / "coder" / "config.yaml"
    cfg.write_text(_NOT_A_MAPPING, encoding="utf-8")
    assert hp._merge_profile_config(cfg, {"hal0": {"x": 1}}) == {
        "wired": False,
        "changed": False,
        "error": "not a mapping",
    }
    with pytest.raises(hp.TerminalGateError, match=r"\(not a mapping\)"):
        hp.apply_terminal_gate_to_profiles(home, terminal_enabled=False)
