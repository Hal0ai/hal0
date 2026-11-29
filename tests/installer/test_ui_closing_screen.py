"""``ui_closing_screen`` in installer/lib/ui.sh: the first-account line and the admin key.

The admin key is a secret and the installer's stdout and stderr are copied into
a log other users can read, so its value must reach the terminal device only.
In these tests the "terminal" is a file given through ``UI_TTY_OUT``; a missing
terminal is a path whose directory does not exist.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
UI_SH = REPO_ROOT / "installer" / "lib" / "ui.sh"
INSTALL_SH = REPO_ROOT / "installer" / "install.sh"

# As root the closing screen ignores UI_TTY_OUT and writes to the real terminal, so the
# fake key would land on the screen of whoever runs the tests.
pytestmark = pytest.mark.skipif(
    os.geteuid() == 0, reason="as root the closing screen writes to the real terminal"
)

KEY = "hk_test_1234567890abcdef"
NOT_SHOWN = (
    "An admin key was created but could not be shown here. To get one, run: "
    "sudo hal0 auth reset-key (it replaces the key with a new one and prints it)."
)


@dataclass
class Run:
    returncode: int
    stdout: str
    stderr: str
    tty: str


def function_body(name: str) -> str:
    """Text of the shell function ``name`` in ui.sh (up to its closing brace at column 0)."""
    text = UI_SH.read_text(encoding="utf-8")
    start = text.index(f"\n{name}() {{") + 1
    end = text.index("\n}\n", start) + 3
    return text[start:end]


def strip_guarded_printf(body: str) -> str:
    """Drop the lines that write to the terminal descriptor (>&"${_fd}"): the only allowed printf."""
    return "\n".join(line for line in body.splitlines() if '>&"${_fd}"' not in line)


@pytest.fixture
def run_closing(tmp_path: Path) -> Callable[..., Run]:
    def _run(
        *,
        minted: int = 0,
        api_env_lines: list[str] | None = None,
        tty: str | None = None,
        dev: int = 0,
        no_start: int = 0,
        upgrade: int = 0,
        owui: str = "skipped",
        signin: str | None = "1",
        raw_env: str | None = None,
        xtrace: bool = False,
        fd5: bool = False,
    ) -> Run:
        api_env = tmp_path / "api.env"
        if raw_env is None:
            raw_env = "\n".join(api_env_lines or []) + "\n"
        api_env.write_bytes(raw_env.encode())
        fd5_file = tmp_path / "fd5"
        tty_path = tty if tty is not None else str(tmp_path / "tty")
        script = tmp_path / "run.sh"
        script.write_text(
            "\n".join(
                [
                    "set -euo pipefail",
                    "trap 'echo ERR-TRAP >&2' ERR",
                    f'source "{UI_SH}"',
                    f"DEV_MODE={dev}",
                    f"NO_START={no_start}",
                    f"IS_UPGRADE={upgrade}",
                    "HOST=192.0.2.7",
                    "declare -A COMPONENT_STATES=()",
                    f'COMPONENT_STATES[openwebui]="{owui}"',
                    f'API_ENV="{api_env}"',
                    f"_HAL0_ADMIN_KEY_MINTED={minted}",
                    *([] if signin is None else [f"_HAL0_OPENWEBUI_SIGNIN={signin}"]),
                    f'UI_TTY_OUT="{tty_path}"',
                    *([f'exec 5>"{fd5_file}"'] if fd5 else []),
                    *(["set -x"] if xtrace else []),
                    "ui_closing_screen",
                    "set +x",
                    *(["echo MARK >&5"] if fd5 else []),
                    "echo AFTER",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        proc = subprocess.run(
            ["bash", str(script)],
            capture_output=True,
            text=True,
            env={"PATH": "/usr/bin:/bin", "HAL0_PLAIN": "1"},
            check=False,
        )
        tty_file = Path(tty_path)
        tty_text = tty_file.read_text(encoding="utf-8") if tty_file.is_file() else ""
        assert "AFTER" in proc.stdout, proc.stderr
        return Run(proc.returncode, proc.stdout, proc.stderr, tty_text)

    return _run


@pytest.fixture
def install_sh_text() -> str:
    return INSTALL_SH.read_text(encoding="utf-8")


def test_fresh_install_shows_the_key_on_the_terminal_only(run_closing: Callable[..., Run]) -> None:
    r = run_closing(minted=1, api_env_lines=[f"HAL0_ADMIN_KEY={KEY}"])
    assert f"Admin key (shown once): {KEY}" in r.tty
    assert KEY not in r.stdout and KEY not in r.stderr
    assert "An admin key was created and shown on the terminal." in r.stdout
    assert r.returncode == 0


def test_key_is_not_traced_to_stderr_under_xtrace(run_closing: Callable[..., Run]) -> None:
    r = run_closing(minted=1, api_env_lines=[f"HAL0_ADMIN_KEY={KEY}"], xtrace=True)
    assert f"Admin key (shown once): {KEY}" in r.tty
    assert KEY not in r.stdout + r.stderr


def test_last_line_without_newline_still_shows_the_key(run_closing: Callable[..., Run]) -> None:
    r = run_closing(minted=1, raw_env=f"OTHER=1\nHAL0_ADMIN_KEY={KEY}")
    assert f"Admin key (shown once): {KEY}" in r.tty


def test_crlf_env_file_leaves_no_carriage_return(run_closing: Callable[..., Run]) -> None:
    r = run_closing(minted=1, raw_env=f"OTHER=1\r\nHAL0_ADMIN_KEY={KEY}\r\n")
    assert f"Admin key (shown once): {KEY}\n" in r.tty
    assert "\r" not in r.tty


def test_first_key_line_wins(run_closing: Callable[..., Run]) -> None:
    r = run_closing(minted=1, api_env_lines=[f"HAL0_ADMIN_KEY={KEY}", "HAL0_ADMIN_KEY=hk_second"])
    assert KEY in r.tty and "hk_second" not in r.tty


def test_a_callers_descriptor_5_is_left_alone(
    run_closing: Callable[..., Run], tmp_path: Path
) -> None:
    r = run_closing(minted=1, api_env_lines=[f"HAL0_ADMIN_KEY={KEY}"], fd5=True)
    assert (tmp_path / "fd5").read_text() == "MARK\n"
    assert KEY not in (tmp_path / "fd5").read_text()
    assert f"Admin key (shown once): {KEY}" in r.tty and r.returncode == 0


def test_no_terminal_prints_no_value_and_does_not_fail(run_closing: Callable[..., Run]) -> None:
    r = run_closing(
        minted=1,
        api_env_lines=[f"HAL0_ADMIN_KEY={KEY}"],
        tty="/nonexistent/dir/tty",
    )
    assert KEY not in r.stdout + r.stderr
    assert r.returncode == 0
    assert "ERR-TRAP" not in r.stderr
    assert NOT_SHOWN in r.stdout


def test_marker_unset_says_nothing_about_a_key(run_closing: Callable[..., Run]) -> None:
    r = run_closing(minted=0, api_env_lines=[f"HAL0_ADMIN_KEY={KEY}"])
    assert "dmin key" not in r.stdout + r.tty
    assert KEY not in r.tty


def test_key_line_missing_from_the_file_is_not_an_error(run_closing: Callable[..., Run]) -> None:
    r = run_closing(minted=1, api_env_lines=["OTHER=1"])
    assert r.returncode == 0
    assert NOT_SHOWN in r.stdout
    assert "Admin key (shown once)" not in r.tty


def test_the_value_is_never_a_program_argument() -> None:
    body = function_body("ui_closing_screen")
    assert not re.search(
        r"\b(grep|sed|awk|cut|cat|echo|printf\s+[^>]*\$\{?_?key)",
        strip_guarded_printf(body),
    )
    # The one allowed printf per terminal line really does target the terminal.
    assert '>&"${_fd}"' in body


@pytest.mark.parametrize(
    ("dev", "no_start", "upgrade", "owui", "signin", "shown"),
    [
        (0, 0, 0, "selected", "1", True),
        (1, 0, 0, "selected", "1", False),
        (0, 1, 0, "selected", "1", False),
        (0, 0, 1, "selected", "1", False),
        (0, 0, 0, "skipped", "1", False),
        (0, 0, 0, "unavailable:x", "1", False),
        (0, 0, 0, "selected", None, False),
        (0, 0, 0, "selected", "", False),
        (0, 0, 0, "selected", "0", False),
    ],
)
def test_first_account_line_only_when_it_is_true(
    run_closing: Callable[..., Run],
    dev: int,
    no_start: int,
    upgrade: int,
    owui: str,
    signin: str | None,
    shown: bool,
) -> None:
    r = run_closing(minted=0, dev=dev, no_start=no_start, upgrade=upgrade, owui=owui, signin=signin)
    assert ("Create the first chat account now: http://" in r.stdout) is shown


def test_install_sh_calls_it_after_the_totals_and_before_summary_json(install_sh_text: str) -> None:
    a = install_sh_text.index('info "Total install time')
    b = install_sh_text.index("ui_closing_screen", a)
    c = install_sh_text.index("# ── --summary-json", a)
    assert a < b < c
    assert (
        "ui_closing_screen" not in install_sh_text[install_sh_text.rindex("ui_step_finalize\n") : a]
    )


@pytest.mark.parametrize(
    "value", ["has space", "a=b", "it's", 'dq"x', "$HOME", "a\\b", "caf\u00e9", ""]
)
@pytest.mark.parametrize("xtrace", [False, True])
def test_a_value_of_the_wrong_shape_is_treated_as_missing(
    run_closing: Callable[..., Run], value: str, xtrace: bool
) -> None:
    r = run_closing(minted=1, api_env_lines=[f"HAL0_ADMIN_KEY={value}"], xtrace=xtrace)
    assert r.returncode == 0
    assert "Admin key (shown once)" not in r.tty
    assert r.tty == ""
    assert NOT_SHOWN in r.stdout
    if value:
        assert value not in r.stdout + r.stderr


@pytest.mark.parametrize("xtrace", [False, True])
def test_a_43_character_key_from_the_allowed_set_is_shown(
    run_closing: Callable[..., Run], xtrace: bool
) -> None:
    key = "Ab0_-" * 8 + "xyz"
    assert len(key) == 43
    r = run_closing(minted=1, api_env_lines=[f"HAL0_ADMIN_KEY={key}"], xtrace=xtrace)
    assert f"Admin key (shown once): {key}" in r.tty
    assert key not in r.stdout + r.stderr


def _run_script(tmp_path: Path, lines: list[str]) -> subprocess.CompletedProcess[str]:
    script = tmp_path / "xt.sh"
    script.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return subprocess.run(
        ["bash", "-x", str(script)],
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", "HAL0_PLAIN": "1"},
        check=False,
    )


def test_key_is_not_traced_into_a_trace_file_and_xtrace_comes_back(tmp_path: Path) -> None:
    api_env = tmp_path / "api.env"
    api_env.write_text(f"HAL0_ADMIN_KEY={KEY}\n", encoding="utf-8")
    trace = tmp_path / "trace.log"
    tty = tmp_path / "tty"
    proc = _run_script(
        tmp_path,
        [
            "set -euo pipefail",
            f"source {shlex.quote(str(UI_SH))}",
            "DEV_MODE=0; NO_START=0; IS_UPGRADE=0; HOST=192.0.2.7",
            "declare -A COMPONENT_STATES=()",
            f"API_ENV={shlex.quote(str(api_env))}",
            "_HAL0_ADMIN_KEY_MINTED=1",
            f"UI_TTY_OUT={shlex.quote(str(tty))}",
            f"exec 7>{shlex.quote(str(trace))}",
            "BASH_XTRACEFD=7",
            "ui_closing_screen",
            "echo LATER_COMMAND_IS_TRACED",
        ],
    )
    assert proc.returncode == 0, proc.stderr
    assert f"Admin key (shown once): {KEY}" in tty.read_text(encoding="utf-8")
    trace_text = trace.read_text(encoding="utf-8")
    assert KEY not in proc.stdout + proc.stderr + trace_text
    # xtrace is on again once the function returns.
    assert "echo LATER_COMMAND_IS_TRACED" in trace_text


@pytest.mark.parametrize("target", ["/dev/full", "nodir/tty"])
def test_shown_is_said_only_when_the_write_worked(
    run_closing: Callable[..., Run], tmp_path: Path, target: str
) -> None:
    tty = target if target.startswith("/") else str(tmp_path / target)
    r = run_closing(minted=1, api_env_lines=[f"HAL0_ADMIN_KEY={KEY}"], tty=tty)
    assert r.returncode == 0
    assert "ERR-TRAP" not in r.stderr
    assert "and shown on the terminal" not in r.stdout
    assert NOT_SHOWN in r.stdout
    assert KEY not in r.stdout + r.stderr


def _closing_as(tmp_path: Path, uid_stub: str, env: dict[str, str]) -> tuple[Run, Path]:
    """Run ui_closing_screen with a minted key, `id` replaced by ``uid_stub``, and no terminal."""
    api_env = tmp_path / "api.env"
    api_env.write_text(f"HAL0_ADMIN_KEY={KEY}\n", encoding="utf-8")
    out = tmp_path / "chosen-by-the-environment"
    script = tmp_path / "as.sh"
    script.write_text(
        "\n".join(
            [
                "set -euo pipefail",
                "trap 'echo ERR-TRAP >&2' ERR",
                f"source {shlex.quote(str(UI_SH))}",
                uid_stub,
                f"API_ENV={shlex.quote(str(api_env))}",
                "_HAL0_ADMIN_KEY_MINTED=1",
                "DEV_MODE=0; NO_START=0; IS_UPGRADE=0",
                "declare -A COMPONENT_STATES=([openwebui]=skipped)",
                f"export UI_TTY_OUT={shlex.quote(str(out))}",
                "ui_closing_screen",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    # A new session has no controlling terminal, so /dev/tty cannot be opened.
    proc = subprocess.run(
        ["bash", str(script)],
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
        env={"PATH": "/usr/bin:/bin", **env},
    )
    return Run(proc.returncode, proc.stdout, proc.stderr, str(out)), out


@pytest.mark.parametrize(
    ("uid_stub", "env"),
    [
        ("id() { echo 0; }", {}),
        ("id() { echo 0; }", {"EUID": "1000"}),
        ("id() { return 1; }", {}),
        ("id() { :; }", {}),
    ],
    ids=["root", "root-with-EUID-set-in-the-environment", "id-fails", "id-prints-nothing"],
)
def test_root_never_takes_the_terminal_path_from_the_environment(
    tmp_path: Path, uid_stub: str, env: dict[str, str]
) -> None:
    r, out = _closing_as(tmp_path, uid_stub, env)
    assert r.returncode == 0, r.stderr
    assert "ERR-TRAP" not in r.stderr
    assert not out.exists(), "root wrote the key to a path the environment chose"
    assert KEY not in r.stdout + r.stderr
    assert NOT_SHOWN in r.stdout


def test_another_user_may_point_the_terminal_at_a_file(tmp_path: Path) -> None:
    r, out = _closing_as(tmp_path, "id() { echo 1000; }", {})
    assert r.returncode == 0, r.stderr
    assert KEY in out.read_text(encoding="utf-8")
    assert KEY not in r.stdout + r.stderr


def test_the_root_check_does_not_read_a_variable() -> None:
    body = function_body("ui_closing_screen")
    assert "EUID" not in strip_comments(body)
    assert '"$(id -u 2>/dev/null)"' in body


def strip_comments(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
