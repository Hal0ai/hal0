"""#4292 review: a refused Pi config on install ends in one plain ``Error:``
line and exit 1, with nothing deployed; ``die()`` never reads its text as
console markup."""

from __future__ import annotations

from pathlib import Path

import pytest
from rich.console import Console
from typer.testing import CliRunner

from hal0.agents import manager as mgr_mod
from hal0.agents.pi_coder import driver as driver_mod
from hal0.cli import _shared
from hal0.cli import agent_commands as ac
from hal0.system import owner_fs


class _FakeRunner:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def run(self, argv, **kwargs):  # type: ignore[no-untyped-def]
        self.calls.append(list(argv))

        class _Done:
            returncode = 0

        return _Done()


@pytest.fixture
def pi_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    (home / ".pi" / "agent").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(owner_fs, "is_root", lambda: False)
    monkeypatch.setattr(ac.os, "geteuid", lambda: 0)
    runner = _FakeRunner()
    monkeypatch.setattr(mgr_mod, "_driver_for", lambda name: driver_mod.PiDriver(runner=runner))
    real = mgr_mod.AgentManager
    monkeypatch.setattr(
        mgr_mod,
        "AgentManager",
        lambda: real(
            etc_root=tmp_path / "etc", var_root=tmp_path / "var", state_root=tmp_path / "state"
        ),
    )
    monkeypatch.setattr(_shared, "_console", Console(width=400, force_terminal=True, stderr=True))
    return home


def test_a_refused_config_on_install_is_one_plain_error_line(pi_home: Path) -> None:
    agent = pi_home / ".pi" / "agent"
    outside = pi_home.parent / "outside"
    outside.mkdir()
    (outside / "x").write_text("{}")
    evil = agent / "dots"
    evil.mkdir()
    (agent / "mcp.json").symlink_to(outside / "x")
    result = CliRunner().invoke(ac.app, ["install", "pi"])
    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert result.output.count("Error:") == 1
    assert "hal0 changed nothing" in result.output
    assert not (agent / "extensions").exists()
    assert not (agent / "settings.json").exists()


@pytest.mark.parametrize(
    "text",
    [
        "a [link=https://example.invalid]tag[/link] and [/red] stray",
        "an escape \x1b]8;;https://x\x1b\\ byte",
        "cannot read [memory] from hal0.toml",
    ],
)
def test_die_prints_its_text_as_plain_text(text: str, monkeypatch, capsys) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(_shared, "_console", Console(width=400, force_terminal=True, stderr=True))
    with pytest.raises(SystemExit):
        _shared.die(text)
    err = capsys.readouterr().err
    assert "\x1b]8;" not in err.replace("\x1b]8;;\x1b\\", "")  # no hyperlink opened by the text
    plain = __import__("re").sub(r"\x1b\[[0-9;]*m", "", err)
    if "\x1b" not in text:
        assert text in plain
    else:
        assert "\x1b]8;;https://x" not in err and "�" in plain
