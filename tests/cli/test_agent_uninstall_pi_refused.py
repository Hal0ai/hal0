"""#4293: ``hal0 agent uninstall pi`` when the driver refuses before changing
anything prints the refusal as plain text and exits nonzero."""

from __future__ import annotations

from typer.testing import CliRunner

from hal0.agents import manager as mgr_mod
from hal0.cli import agent_commands as ac


def test_a_refused_pi_uninstall_prints_the_message_as_plain_text(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    text = "pi's profile in /home/[bold]x[/bold]/.pi/agent holds files the owner does not own"

    class _Manager:
        def uninstall(self, name: str) -> bool:
            raise mgr_mod.AgentRefusedError(text)

    monkeypatch.setattr(ac.os, "geteuid", lambda: 0)
    monkeypatch.setattr(mgr_mod, "AgentManager", _Manager)
    result = CliRunner().invoke(ac.app, ["uninstall", "pi", "--force"])
    assert result.exit_code == 1
    out = " ".join(result.output.split())
    assert "pi uninstall stopped" in out
    assert "/home/[bold]x[/bold]/.pi/agent" in out
    assert "Uninstalled" not in out


def test_a_refused_pi_uninstall_keeps_the_refusals_own_lines(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    text = "pi's profile holds entries\n\nTo give them back, run as root:\n  hal0 agent repair pi"

    class _Manager:
        def uninstall(self, name: str) -> bool:
            raise mgr_mod.AgentRefusedError(text)

    monkeypatch.setattr(ac.os, "geteuid", lambda: 0)
    monkeypatch.setattr(mgr_mod, "AgentManager", _Manager)
    result = CliRunner().invoke(ac.app, ["uninstall", "pi", "--force"])
    assert result.exit_code == 1
    assert "\nTo give them back, run as root:\n  hal0 agent repair pi\n" in result.output
