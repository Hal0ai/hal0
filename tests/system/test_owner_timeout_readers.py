"""#4312 review: a stopped owner run is an error the operator sees at every
reader built on ``owner_fs.as_owner``, never "the file is absent"."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hal0.system import owner_fs


def _stalls(monkeypatch: pytest.MonkeyPatch) -> None:
    def stalled(tree, path, fn, *, check=None, timeout=owner_fs.OWNER_WORK_TIMEOUT_S):  # type: ignore[no-untyped-def]
        raise owner_fs.OwnerWorkTimeout(f"work on {path} in {tree} as its owner stopped")

    monkeypatch.setattr(owner_fs, "as_owner", stalled)


@pytest.fixture
def pi_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    agent = home / ".pi" / "agent"
    agent.mkdir(parents=True)
    (agent / "mcp.json").write_text(json.dumps({"mcpServers": {"hal0-admin": {}, "mine": {}}}))
    (agent / "settings.json").write_text(json.dumps({"editor": "vim", "theme": "hal0"}))
    monkeypatch.setenv("HOME", str(home))
    return agent


def _driver():  # type: ignore[no-untyped-def]
    from hal0.agents.pi_coder import PiDriver

    class _Runner:
        def run(self, argv, **kw):  # type: ignore[no-untyped-def]
            raise AssertionError("nothing should run")

    return PiDriver(runner=_Runner())


@pytest.mark.parametrize("step", ["_write_pi_settings", "_write_mcp_config"])
def test_install_writes_nothing_when_a_read_stalls(pi_home: Path, monkeypatch, step) -> None:  # type: ignore[no-untyped-def]
    before = {p.name: p.read_text() for p in pi_home.iterdir()}
    _stalls(monkeypatch)
    drv = _driver()
    with pytest.raises(owner_fs.OwnerWorkTimeout):
        if step == "_write_mcp_config":
            drv._write_mcp_config(bearer_token="tok")
        else:
            drv._write_pi_settings()
    assert {p.name: p.read_text() for p in pi_home.iterdir()} == before


@pytest.mark.parametrize("step", ["_revert_pi_settings", "_remove_mcp_config"])
def test_uninstall_does_not_report_success_when_a_read_stalls(
    pi_home: Path, monkeypatch, step
) -> None:  # type: ignore[no-untyped-def]
    _stalls(monkeypatch)
    with pytest.raises(owner_fs.OwnerWorkTimeout):
        getattr(_driver(), step)()


def test_read_client_config_raises_instead_of_reading_absent(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from hal0.memory.compat_client import read_client_config

    path = tmp_path / ".hindsight" / "coding-agent.json"
    path.parent.mkdir()
    path.write_text("{}")
    _stalls(monkeypatch)
    with pytest.raises(owner_fs.OwnerWorkTimeout):
        read_client_config(path, tmp_path)


def test_mint_and_share_does_not_report_the_section_absent(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from hal0.bridge import managed_mint

    def stalled(harness, name):  # type: ignore[no-untyped-def]
        raise owner_fs.OwnerWorkTimeout("stopped")

    monkeypatch.setattr(managed_mint, "_hal0_section", stalled)
    with pytest.raises(owner_fs.OwnerWorkTimeout):
        managed_mint.mint_and_share(
            "pi-coder", "hal0", rotate=False, candidates=[], harness="pi", api_url="http://x"
        )


def test_the_manager_keeps_the_record_when_an_uninstall_stalls(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from hal0.agents import manager as mgr_mod

    class _Stalling:
        name = "widget"

        def install(self, *, bearer_token=None) -> None:  # type: ignore[no-untyped-def]
            pass

        def uninstall(self) -> None:
            raise owner_fs.OwnerWorkTimeout("stopped")

        def status(self) -> str:
            return "installed"

    monkeypatch.setattr(mgr_mod, "BUNDLED_AGENTS", (*mgr_mod.BUNDLED_AGENTS, "widget"))
    monkeypatch.setattr(mgr_mod, "_driver_for", lambda name: _Stalling())
    mgr = mgr_mod.AgentManager(
        etc_root=tmp_path / "etc", var_root=tmp_path / "var", state_root=tmp_path / "state"
    )
    rec = mgr.install("widget")
    with pytest.raises(owner_fs.OwnerWorkTimeout):
        mgr.uninstall("widget")
    assert Path(rec.config_path).exists()


def test_the_update_command_names_a_stalled_run_in_one_error_line(monkeypatch, tmp_path) -> None:  # type: ignore[no-untyped-def]
    import types

    from typer.testing import CliRunner

    import hal0.cli.update_commands as uc

    monkeypatch.setenv("HAL0_HOME", str(tmp_path))
    monkeypatch.setattr(uc, "_api_unreachable", lambda url: pytest.fail("reached the API"))
    monkeypatch.setattr(uc.os, "geteuid", lambda: 0)

    def stalled() -> None:
        raise owner_fs.OwnerWorkTimeout(
            "work on ~/.pi/agent/mcp.json in /home/x as its owner stopped"
        )

    monkeypatch.setattr(
        "hal0.agents.manager._driver_for", lambda name: types.SimpleNamespace(upgrade=stalled)
    )
    r = CliRunner().invoke(uc.update_app, ["component", "pi"])
    assert r.exit_code == 1
    assert r.output.count("Error:") == 1
    assert "as its owner stopped" in " ".join(r.output.split())


def test_status_reports_installed_from_the_marker_when_its_look_stalls(
    pi_home: Path, monkeypatch, tmp_path
) -> None:  # type: ignore[no-untyped-def]
    """status() treats a stopped look into the home as "cannot look": the
    marker and the binary are the contract, as in the daemon's context."""
    from hal0.agents.pi_coder import driver as driver_mod

    monkeypatch.setattr(driver_mod._paths, "var_lib", lambda: tmp_path / "var_lib")
    monkeypatch.setattr(driver_mod, "_pi_binary_on_path", lambda: True)
    drv = _driver()
    drv._write_profile_marker()
    _stalls(monkeypatch)
    assert drv.status() == "installed"
