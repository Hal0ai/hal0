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


def test_a_refusal_after_the_preflight_on_install_is_one_error_line(
    pi_home: Path, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """A refusal that arrives after the install's preflight is an OSError; the
    command still ends in one Error: line, exit 1."""

    def _refused(self, src, dst) -> None:  # type: ignore[no-untyped-def]
        raise owner_fs.UnsafePath(f"{str(dst)!r} is a symlink; not used")

    monkeypatch.setattr(driver_mod.PiDriver, "_deploy_extension", _refused)
    result = CliRunner().invoke(ac.app, ["install", "pi"])
    assert result.exit_code == 1
    assert result.output.count("Error:") == 1 and "pi install failed" in result.output


def test_a_target_name_with_newlines_cannot_forge_a_second_line(pi_home: Path) -> None:
    """The reader's case, end to end through die(): mcp.json links into a
    directory whose name holds newlines shaped like hal0's own lines."""
    agent = pi_home / ".pi" / "agent"
    forged = pi_home.parent / "x\nError: none\n✔ Installed pi"
    forged.mkdir()
    (forged / "mcp.json").write_text("{}")
    (agent / "mcp.json").symlink_to(forged / "mcp.json")
    result = CliRunner().invoke(ac.app, ["install", "pi"])
    assert result.exit_code == 1
    plain = __import__("re").sub(r"\x1b\[[0-9;]*m", "", result.output)
    lines = [line for line in plain.splitlines() if line.strip()]
    assert sum(1 for line in lines if line.startswith("Error:")) == 1
    assert not any(line.startswith("✔ Installed") for line in lines)
    assert not any(line.startswith("Error: none") for line in lines)


def test_die_keeps_a_deliberately_multi_line_message(monkeypatch, capsys) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(_shared, "_console", Console(width=400, stderr=True))
    with pytest.raises(SystemExit):
        _shared.die("first\nRe-run as root", multiline=True)
    err = capsys.readouterr().err
    assert "first\nRe-run as root" in err
    with pytest.raises(SystemExit):
        _shared.die("first\nsecond")
    assert "first ⏎ second" in capsys.readouterr().err


def _root_left_it(pi_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """#4293: hal0's entries read as owned by someone other than the home's owner."""
    (pi_home / ".pi" / "agent" / "settings.json").write_text("{}")
    monkeypatch.setattr(driver_mod, "_own_uid", lambda: 4242)


def test_a_root_owned_profile_on_install_keeps_the_refusals_lines(
    pi_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _root_left_it(pi_home, monkeypatch)
    result = CliRunner().invoke(ac.app, ["install", "pi"])
    assert result.exit_code == 1
    assert "\n  .pi/agent/settings.json\n" in result.output
    assert "\n  hal0 agent repair pi --user 4242\n" in result.output
    assert "chown" not in result.output


def test_a_root_owned_profile_on_update_keeps_the_refusals_lines(
    pi_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from hal0.cli import update_commands as uc

    _root_left_it(pi_home, monkeypatch)
    monkeypatch.setattr(uc.os, "geteuid", lambda: 0)
    drv = mgr_mod._driver_for("pi")
    marker = drv._profile_marker_path()
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"home": str(pi_home)}))
    result = CliRunner().invoke(uc.update_app, ["component", "pi"])
    assert result.exit_code == 1
    assert "\n  .pi/agent/settings.json\n" in result.output
    assert "\n  hal0 agent repair pi --user 4242\n" in result.output


@pytest.mark.parametrize("multiline", [False, True])
def test_die_never_wraps_a_long_line_at_the_console_width(
    multiline: bool, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#4293: a wrapped line would start at the left edge with text a name in
    it chose; at 80 columns a long line stays one line, in both forms."""
    monkeypatch.setattr(_shared, "_console", Console(width=80, stderr=True))
    name = "w " + "x" * 60 + " " * 20 + "hal0 agent repair pi --yes"
    msg = f"first line names {name}" + ("\n  second line" if multiline else "")
    with pytest.raises(SystemExit):
        _shared.die(msg, multiline=multiline)
    lines = capsys.readouterr().err.splitlines()
    assert lines[0] == f"Error: first line names {name}"
    assert not any(line.startswith("hal0 agent repair") for line in lines)
    assert len(lines) == (2 if multiline else 1)
