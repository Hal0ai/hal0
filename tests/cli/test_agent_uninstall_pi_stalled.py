"""#4312: ``hal0 agent uninstall pi`` whose work in the home stopped past its
time limit ends with one ``Error:`` line and exit 1, not a traceback."""

from __future__ import annotations

from typer.testing import CliRunner

from hal0.agents import manager as mgr_mod
from hal0.cli import agent_commands as ac


def test_a_stalled_pi_uninstall_is_one_error_line_not_a_traceback(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from hal0.system.owner_fs import OwnerWorkTimeout

    class _Manager:
        def uninstall(self, name: str) -> bool:
            raise OwnerWorkTimeout(
                "work on /home/x/.pi/agent/mcp.json in /home/x as its owner stopped"
            )

    monkeypatch.setattr(ac.os, "geteuid", lambda: 0)
    monkeypatch.setattr(mgr_mod, "AgentManager", _Manager)
    result = CliRunner().invoke(ac.app, ["uninstall", "pi", "--force"])
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert result.output.count("Error:") == 1
    assert "as its owner stopped" in " ".join(result.output.split())
    assert "Uninstalled" not in result.output
