"""#4279: ``hal0 agent log`` prints log files as plain text, bounded in size."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from rich.console import Console
from typer.testing import CliRunner

from hal0.cli import agent_commands as ac

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


@pytest.fixture
def logs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = tmp_path / "provision-logs"
    d.mkdir()
    monkeypatch.setattr(ac, "_provision_log_dir", lambda name: d)
    monkeypatch.setattr(ac, "console", Console(width=400, force_terminal=True))
    return d


def _run(*args: str):  # type: ignore[no-untyped-def]
    return CliRunner().invoke(ac.app, ["log", "hermes", *args])


def test_a_bracketed_line_keeps_its_text(logs: Path) -> None:
    (logs / "install.log").write_text("could not read [memory] from hal0.toml\n[info] done\n")
    result = _run()
    assert result.exit_code == 0, result.output
    plain = _ANSI.sub("", result.output)
    assert "could not read [memory] from hal0.toml" in plain
    assert "[info] done" in plain


def test_a_stray_closing_tag_does_not_stop_the_command(logs: Path) -> None:
    (logs / "install.log").write_text("before\n[/red] stray\nafter\n")
    result = _run()
    assert result.exit_code == 0, result.output
    assert result.exception is None
    plain = _ANSI.sub("", result.output)
    assert "[/red] stray" in plain and "after" in plain


def test_escape_bytes_never_reach_the_terminal(logs: Path) -> None:
    (logs / "install.log").write_text("a\x1b]8;;https://x\x1b\\link\x07 b\n")
    result = _run()
    assert "\x1b]8;" not in result.output and "\x07" not in result.output
    assert "�" in result.output


def test_a_large_log_prints_only_its_end_and_says_so(logs: Path) -> None:
    (logs / "install.log").write_bytes(b"x" * (ac._LOG_PRINT_LIMIT + 5000) + b"\nLAST LINE\n")
    result = _run()
    assert result.exit_code == 0, result.output
    assert "LAST LINE" in result.output
    assert "earlier bytes not shown" in result.output
    assert len(result.output) < ac._LOG_PRINT_LIMIT + 2000


def test_a_log_that_is_a_link_is_not_read(logs: Path, tmp_path: Path) -> None:
    secret = tmp_path / "secret"
    secret.write_text("do not print\n")
    (logs / "install.log").symlink_to(secret)
    result = _run()
    assert "do not print" not in result.output
    assert "not read" in result.output


def test_the_real_log_dir_is_under_the_agents_state() -> None:
    assert ac._provision_log_dir("hermes") == Path(
        "/var/lib/hal0/state/agents/hermes/provision-logs"
    )


_EVIL = "a\x1b]8;;https:x\x1b\\b\nfake"


@pytest.mark.parametrize("case", ["printed", "too-large", "not-regular"])
def test_a_hostile_log_name_is_cleaned_on_every_line(logs: Path, case: str) -> None:
    import os

    path = logs / (_EVIL + ".log")
    if case == "printed":
        path.write_text("ok\n")
    elif case == "too-large":
        path.write_bytes(b"x" * (ac._LOG_PRINT_LIMIT + 10))
    else:
        os.mkfifo(path)
    result = _run()
    assert result.exception is None, result.output
    plain = _ANSI.sub("", result.output)
    assert "\x1b]" not in result.output and "\x1b\\" not in result.output
    assert sum(1 for line in plain.splitlines() if line.startswith("== ")) == 1
    assert not any(line.startswith("fake.log") for line in plain.splitlines())


_LONG = "w " + "x" * 60 + " " * 20 + "hal0 agent repair pi --yes"


@pytest.mark.parametrize("case", ["printed", "too-large", "not-regular"])
def test_a_long_log_name_never_wraps_at_80_columns(
    logs: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """A wrapped line would start at the left edge with the name's tail."""
    import os

    monkeypatch.setattr(ac, "console", Console(width=80, force_terminal=True))
    path = logs / (_LONG + ".log")
    if case == "printed":
        path.write_text("ok\n")
    elif case == "too-large":
        path.write_bytes(b"x" * (ac._LOG_PRINT_LIMIT + 10))
    else:
        os.mkfifo(path)
    result = _run()
    assert result.exception is None, result.output
    plain = _ANSI.sub("", result.output)
    assert not any(line.startswith("hal0 agent repair") for line in plain.splitlines())
    named = [line for line in plain.splitlines() if _LONG in line]
    assert len(named) == (1 if case == "printed" else 2), named
