"""#4003 (ADR-0067) — the memory engine's fixed offline-gate drop-in and how it reaches a box.

The drop-in's text is fixed in the release tree; nothing about it varies per
box. Only root-run steps write it and the gate it names (the installer's
gate block, and ``refresh_privileged_wrappers`` on update, tested in
``tests/updater/test_wrapper_refresh.py``), always gate first, drop-in
second, both atomically. Uninstall removes the drop-in first, the gate
second. Everything here reads the repo's files or runs one extracted shell
function over ``tmp_path``; nothing touches ``/etc``, ``/usr/lib`` or systemd.
"""

from __future__ import annotations

import os
import re
import shlex
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
DROPIN = REPO / "installer" / "systemd" / "hindsight-api.service.d" / "zzzz-hal0-offline-gate.conf"
UNIT = REPO / "installer" / "systemd" / "hindsight-api.service"
GATE = REPO / "installer" / "wrappers" / "hal0-hs-start-gate"
INSTALL_SH = REPO / "installer" / "install.sh"
UNINSTALL_SH = REPO / "installer" / "uninstall.sh"

EXPECTED_DROPIN = """\
# Managed by hal0 (ADR-0067, #4003). Fixed text from the release tree: the
# installer and `hal0 update` write it, nothing else changes it.
#
# Before every start of the memory engine, the start gate decides whether it
# runs offline (it writes HF_HUB_OFFLINE=1 and TRANSFORMERS_OFFLINE=1 to the
# runtime file below), online (an empty file), or not at all: a model file is
# missing and the model host does not answer. A refused start is retried with
# a stepped back-off and no start limit, so the engine starts by itself once
# the network or the file returns.
#
# The ExecStartPre= is a shell guard: if the gate file is gone (only root can
# remove it, for example an older uninstall.sh), the gate is skipped, the file
# the gate fills is emptied, and the engine starts online with no check, as
# before this drop-in. A gate that is there runs under exec, so its exit
# status is the guard's.
#
# The runtime directory /run/hal0-hindsight belongs to root: systemd-tmpfiles
# makes it, and the one file in it, from /etc/tmpfiles.d/hal0-hindsight.conf.
# The engine's account writes only the content of that file; it cannot create,
# replace or link anything in the directory. This drop-in runs no command as
# root. systemd, as root, reads the file for ExecStart=. After each stop the
# file is emptied, so the next start's gate sees none of the last one's.
[Unit]
StartLimitIntervalSec=0

[Service]
EnvironmentFile=-/run/hal0-hindsight/offline.env
ExecStartPre=/bin/sh -c 'if [ -f /usr/lib/hal0/bin/hal0-hs-start-gate ]; then exec /var/lib/hal0/memory/hindsight/.venv/bin/python -I /usr/lib/hal0/bin/hal0-hs-start-gate; else : > /run/hal0-hindsight/offline.env; fi'
ExecStopPost=-/bin/sh -c ': > /run/hal0-hindsight/offline.env'
Restart=on-failure
RestartSec=3
RestartSteps=10
RestartMaxDelaySec=300
"""


def _directives(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        if line and not line.startswith(("#", "[")) and "=" in line:
            key, _, value = line.partition("=")
            out[key] = value
    return out


def _guard_words(value: str) -> list[str]:
    """The words systemd splits an Exec line into: single quotes group, no expansion here."""
    return shlex.split(value)


def _guard_command(value: str) -> tuple[str, str, str]:
    """``(python, flag, gate)`` of the command the guard ``exec``s."""
    _sh, _c, script = _guard_words(value)
    match = re.fullmatch(
        r"if \[ -f (\S+) \]; then exec (\S+) (-I) (\S+); else : > (\S+); fi", script
    )
    assert match is not None, script
    tested, python, flag, gate, emptied = match.groups()
    assert tested == gate, "the guard tests the very file it runs"
    assert emptied == "/run/hal0-hindsight/offline.env", "it empties the file the gate fills"
    return python, flag, gate


def test_the_drop_in_text_is_pinned() -> None:
    assert DROPIN.read_text(encoding="utf-8") == EXPECTED_DROPIN


def test_the_exec_line_is_one_shell_script_in_three_words() -> None:
    value = _directives(EXPECTED_DROPIN)["ExecStartPre"]
    words = _guard_words(value)
    assert len(words) == 3 and words[:2] == ["/bin/sh", "-c"]
    assert "'" not in words[2] and '"' not in words[2], "no quote inside the script"
    assert not value.startswith(("-", "@", "+", "!", ":")), "no systemd exec prefix"


def test_the_exec_line_has_nothing_systemd_would_expand() -> None:
    """systemd expands ``$VAR``/``${VAR}`` and ``%`` specifiers in Exec lines
    (systemd.service, Command lines); the guard must contain neither, and no
    backslash."""
    value = _directives(DROPIN.read_text(encoding="utf-8"))["ExecStartPre"]
    for char in ("$", "%", "\\"):
        assert char not in value, char


def _run_guard(
    tmp_path: Path, gate: Path | None, env_file: Path | None = None
) -> subprocess.CompletedProcess[str]:
    """The shipped guard, run for real with its paths moved under ``tmp_path``.

    The text comes from the tracked drop-in (the pinned-text test holds it to
    the expected literal); only the paths are rewritten, here, for the test.
    """
    import sys

    value = _directives(DROPIN.read_text(encoding="utf-8"))["ExecStartPre"]
    _sh, _c, script = _guard_words(value)
    real_python, _flag, real_gate = _guard_command(value)
    script = (
        script.replace(real_python, sys.executable)
        .replace(real_gate, str(gate or tmp_path / "no-such-gate"))
        .replace("/run/hal0-hindsight/offline.env", str(env_file or tmp_path / "offline.env"))
    )
    return subprocess.run(
        ["/bin/sh", "-c", script], capture_output=True, text=True, check=False, cwd=tmp_path
    )


def test_a_missing_gate_is_skipped_and_the_start_goes_on(tmp_path: Path) -> None:
    (tmp_path / "offline.env").write_text("", encoding="utf-8")
    done = _run_guard(tmp_path, None)
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")


def test_a_missing_gate_empties_a_file_a_gated_start_filled(tmp_path: Path) -> None:
    """The engine then starts online: no offline variable may reach ExecStart."""
    env_file = tmp_path / "offline.env"
    env_file.write_text("HF_HUB_OFFLINE=1\nTRANSFORMERS_OFFLINE=1\n", encoding="utf-8")
    done = _run_guard(tmp_path, None, env_file)
    assert done.returncode == 0, done.stderr
    assert env_file.read_bytes() == b""


@pytest.mark.parametrize("kind", ["directory", "dangling"])
def test_a_gate_that_is_not_a_file_empties_the_file_too(tmp_path: Path, kind: str) -> None:
    env_file = tmp_path / "offline.env"
    env_file.write_text("HF_HUB_OFFLINE=1\n", encoding="utf-8")
    gate = tmp_path / "gate"
    if kind == "directory":
        gate.mkdir()
    else:
        gate.symlink_to(tmp_path / "nowhere")
    assert _run_guard(tmp_path, gate, env_file).returncode == 0
    assert env_file.read_bytes() == b""


def test_a_gate_that_is_there_leaves_the_file_to_the_gate(tmp_path: Path) -> None:
    env_file = tmp_path / "offline.env"
    env_file.write_text("kept\n", encoding="utf-8")
    gate = tmp_path / "gate.py"
    gate.write_text("pass\n", encoding="utf-8")
    assert _run_guard(tmp_path, gate, env_file).returncode == 0
    assert env_file.read_text(encoding="utf-8") == "kept\n"


def test_a_directory_or_a_dangling_name_is_not_a_gate(tmp_path: Path) -> None:
    directory = tmp_path / "gate-dir"
    directory.mkdir()
    assert _run_guard(tmp_path, directory).returncode == 0
    dangling = tmp_path / "gate-link"
    dangling.symlink_to(tmp_path / "nowhere")
    assert _run_guard(tmp_path, dangling).returncode == 0


def test_a_gate_that_is_there_runs_and_its_exit_status_passes_through(tmp_path: Path) -> None:
    gate = tmp_path / "gate.py"
    gate.write_text("import sys\nprint('ran', sys.argv[1:])\nsys.exit(7)\n", encoding="utf-8")
    done = _run_guard(tmp_path, gate)
    assert done.returncode == 7
    assert "ran" in done.stdout


def test_a_gate_that_succeeds_lets_the_start_go_on(tmp_path: Path) -> None:
    gate = tmp_path / "gate.py"
    gate.write_text("(__import__('pathlib').Path('proof')).write_text('ran')\n", encoding="utf-8")
    assert _run_guard(tmp_path, gate).returncode == 0
    assert (tmp_path / "proof").read_text(encoding="utf-8") == "ran"


def test_the_drop_in_names_the_base_units_own_paths() -> None:
    unit = _directives(UNIT.read_text(encoding="utf-8"))
    ours = _directives(EXPECTED_DROPIN)
    assert (unit["User"], unit["Group"]) == ("hal0", "hal0"), "fixed text, as tmpfiles names"
    venv = unit["ExecStart"].split()[0].rsplit("/", 2)[0]
    python, flag, gate = _guard_command(ours["ExecStartPre"])
    assert python == f"{venv}/bin/python" and flag == "-I"
    assert unit["WorkingDirectory"] == venv.rsplit("/", 1)[0]
    assert gate == "/usr/lib/hal0/bin/hal0-hs-start-gate"
    assert ours["EnvironmentFile"] == "-/run/hal0-hindsight/offline.env"
    assert ours["Restart"] == unit["Restart"]


def test_the_drop_in_matches_the_gates_constants() -> None:
    import importlib.machinery
    import importlib.util

    loader = importlib.machinery.SourceFileLoader("hal0_hs_start_gate_d", str(GATE))
    spec = importlib.util.spec_from_loader("hal0_hs_start_gate_d", loader)
    assert spec is not None
    gate = importlib.util.module_from_spec(spec)
    loader.exec_module(gate)
    ours = _directives(EXPECTED_DROPIN)
    assert ours["EnvironmentFile"] == f"-{gate.RUNTIME_DIR}/{gate.ENV_FILE_NAME}"
    timeout = int(_directives(UNIT.read_text(encoding="utf-8"))["TimeoutStartSec"])
    assert timeout >= gate.DEADLINE_S * 10


#: Files allowed to name the runtime directory: the drop-in, the gate, the
#: tmpfiles file that makes it, the root-run steps that set it up and take it
#: away, and hal0's read-only report of what the gate will do.
_RUNTIME_DIR_USERS = {
    "installer/systemd/hindsight-api.service.d/zzzz-hal0-offline-gate.conf",
    "installer/tmpfiles.d/hal0-hindsight.conf",
    "installer/wrappers/hal0-hs-start-gate",
    "installer/install.sh",
    "installer/uninstall.sh",
    "src/hal0/memory/offline_start.py",
    "src/hal0/updater/updater.py",
}


def test_the_runtime_directory_name_is_used_by_nothing_else() -> None:
    hits = set()
    for root in (REPO / "src", REPO / "installer", REPO / "packaging"):
        for path in root.rglob("*"):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            if "hal0-hindsight" in text:
                hits.add(str(path.relative_to(REPO)))
    assert hits <= _RUNTIME_DIR_USERS, sorted(hits - _RUNTIME_DIR_USERS)
    units = "\n".join(
        p.read_text(encoding="utf-8")
        for p in (REPO / "installer" / "systemd").rglob("*")
        if p.is_file()
    )
    names = re.findall(r"^RuntimeDirectory=(.+)$", units, re.M)
    assert "hal0-hindsight" not in names, "no unit makes it: root's tmpfiles file does"
    assert "hal0" in names, "the agent unit's /run/hal0 is a different directory"


def test_the_drop_in_does_not_make_the_runtime_directory_through_systemd() -> None:
    """A RuntimeDirectory= is owned by the unit's User=; this one is root's."""
    assert "RuntimeDirectory" not in DROPIN.read_text(encoding="utf-8")


def test_the_drop_in_runs_no_command_as_root() -> None:
    """``+``, ``!`` and ``!!`` prefixes run an Exec line with more privilege than User=."""
    for line in DROPIN.read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        if key.startswith("Exec"):
            assert not value.lstrip("-@:").startswith(("+", "!")), line


def test_the_stop_line_empties_the_file_and_has_nothing_systemd_would_expand() -> None:
    value = _directives(DROPIN.read_text(encoding="utf-8"))["ExecStopPost"]
    assert value == "-/bin/sh -c ': > /run/hal0-hindsight/offline.env'"
    for char in ("$", "%", "\\"):
        assert char not in value, char
    assert len(_guard_words(value.removeprefix("-"))) == 3


def test_the_stop_line_empties_the_file_and_fails_quietly_without_one(tmp_path: Path) -> None:
    value = _directives(EXPECTED_DROPIN)["ExecStopPost"].removeprefix("-")
    _sh, _c, script = _guard_words(value)
    target = tmp_path / "offline.env"
    target.write_text("HF_HUB_OFFLINE=1\n", encoding="utf-8")
    script = script.replace("/run/hal0-hindsight/offline.env", str(target))
    assert subprocess.run(["/bin/sh", "-c", script], check=False).returncode == 0
    assert target.read_bytes() == b""
    target.unlink()
    target.mkdir()  # not writable as a file: the line fails, the `-` prefix ignores it
    failed = subprocess.run(["/bin/sh", "-c", script], check=False, capture_output=True)
    assert failed.returncode != 0


TMPFILES = REPO / "installer" / "tmpfiles.d" / "hal0-hindsight.conf"

EXPECTED_TMPFILES = """\
# Managed by hal0 (ADR-0067, #4003). Fixed text from the release tree, written
# to /etc/tmpfiles.d by the installer, `hal0 update` and
# `sudo hal0 doctor wrappers --fix`, all run as root.
#
# The memory engine's runtime directory belongs to root, and in it is the one
# file the start gate fills: empty, mode 0600, owned by the engine's account.
# That account can write the file's content and cannot create, replace or link
# anything in the directory.
d /run/hal0-hindsight 0755 root root -
f /run/hal0-hindsight/offline.env 0600 hal0 hal0 -
"""


def test_the_tmpfiles_text_is_pinned() -> None:
    assert TMPFILES.read_text(encoding="utf-8") == EXPECTED_TMPFILES


def test_the_tmpfiles_file_makes_root_own_the_directory_and_the_account_one_file() -> None:
    lines = EXPECTED_TMPFILES.splitlines()
    rows = [line.split() for line in lines if line and not line.startswith("#")]
    assert rows == [
        ["d", "/run/hal0-hindsight", "0755", "root", "root", "-"],
        ["f", "/run/hal0-hindsight/offline.env", "0600", "hal0", "hal0", "-"],
    ]
    unit = _directives(UNIT.read_text(encoding="utf-8"))
    assert (unit["User"], unit["Group"]) == ("hal0", "hal0")
    env = _directives(EXPECTED_DROPIN)["EnvironmentFile"]
    assert env == "-" + rows[1][1]
    assert "%" not in EXPECTED_TMPFILES, "a tmpfiles specifier would vary per box"


def test_restart_steps_ceiling_and_no_start_limit() -> None:
    ours = _directives(EXPECTED_DROPIN)
    assert ours["StartLimitIntervalSec"] == "0"
    steps = (ours["RestartSec"], ours["RestartSteps"], ours["RestartMaxDelaySec"])
    assert steps == ("3", "10", "300")


def test_the_drop_in_sorts_after_every_other_hal0_drop_in() -> None:
    others = [
        "extraction-model.conf",
        "showcase-lanes.conf",
        "zzzz-hal0-embedder-switch.conf",
        "zzzz-hal0-memory-fold-in.conf",
    ]
    assert sorted([*others, DROPIN.name])[-1] == DROPIN.name


# ── install.sh ─────────────────────────────────────────────────────────────

_INSTALL = INSTALL_SH.read_text(encoding="utf-8")


def _extract_function(text: str, name: str) -> str:
    start = text.index(f"{name}() {{")
    end = text.index("\n}\n", start) + 3
    return text[start:end]


def _gate_block() -> str:
    start = _INSTALL.index('START_GATE_SRC="${REPO_ROOT}/installer/wrappers/hal0-hs-start-gate"')
    return _INSTALL[start : _INSTALL.index("\n    fi\n", start) + 7]


def test_the_installer_writes_the_gate_before_the_drop_in() -> None:
    block = _gate_block()
    assert '"${DEV_MODE}" -eq 0' in block, "real installs only: dev has no fixed /usr/lib/hal0"
    # skipped when the tree does not ship them
    assert '-f "${START_GATE_SRC}"' in block
    assert '-f "${OFFLINE_GATE_DROPIN_SRC}"' in block
    gate = block.index('install_root_file_atomic "${START_GATE_SRC}"')
    dropin = block.index('install_root_file_atomic "${OFFLINE_GATE_DROPIN_SRC}"')
    assert gate < dropin
    assert '"${LIB_DIR}/bin/hal0-hs-start-gate" 0755' in block
    assert '"${OFFLINE_GATE_DROPIN_DST}" 0644' in block
    assert (
        'OFFLINE_GATE_DROPIN_DST="${UNIT_DIR}/hindsight-api.service.d/zzzz-hal0-offline-gate.conf"'
        in block
    )
    # the drop-in is only written once the gate went in
    assert block.index("then", gate) < dropin


def test_the_installer_writes_the_drop_in_only_on_systemd_254_or_newer() -> None:
    block = _gate_block()
    check = block.index("offline_gate_systemd_ok && offline_gate_ok=1")
    gate_if = block.index('if [[ "${offline_gate_ok}" -eq 1 ]]; then')
    dropin = block.index('install_root_file_atomic "${OFFLINE_GATE_DROPIN_SRC}"')
    assert check < gate_if < dropin
    # below 254: say so, and take away a drop-in an earlier run left
    old = block.index('if [[ "${offline_gate_ok}" -eq 0 ]]; then')
    removal = block.index('rm -f -- "${OFFLINE_GATE_DROPIN_DST}"', old)
    assert check < old < removal < block.index("install_root_file_atomic")
    assert "offline start needs systemd 254 or newer" in block


def _drive_version(tmp_path: Path, version_output: str | None) -> int:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    if version_output is not None:
        fake = bin_dir / "systemctl"
        fake.write_text(
            "#!/bin/sh\n"
            '[ "$1" = "--version" ] || exit 9\n'
            f"printf '%s\\n' {shlex.quote(version_output)}\n",
            encoding="utf-8",
        )
        fake.chmod(0o755)
    script = tmp_path / "drive.sh"
    script.write_text(
        "set -euo pipefail\n"
        f"{_extract_function(_INSTALL, 'offline_gate_systemd_ok')}\n"
        "if offline_gate_systemd_ok; then echo OK; else echo OLD; fi\n",
        encoding="utf-8",
    )
    done = subprocess.run(
        ["/bin/bash", str(script)],
        env={"PATH": str(bin_dir)},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return {"OK\n": 1, "OLD\n": 0}[done.stdout]


@pytest.mark.parametrize(
    ("output", "ok"),
    [
        ("systemd 253 (253.5-1)\n+PAM +AUDIT", 0),
        ("systemd 254 (254)\n+PAM", 1),
        ("systemd 259 (259.5-0ubuntu3.4)\n+PAM +AUDIT", 1),
        ("systemd 1000", 1),
        ("systemd 25x (25x)", 0),
        ("systemd  259", 0),
        ("libsystemd 259", 0),
        ("", 0),
        (None, 0),
    ],
    ids=["253", "254", "259", "1000", "unparsable", "two-spaces", "other-name", "empty", "missing"],
)
def test_the_installer_reads_the_systemd_version_strictly(
    tmp_path: Path, output: str | None, ok: int
) -> None:
    assert _drive_version(tmp_path, output) == ok


def test_the_existing_daemon_reload_follows_the_gate_block() -> None:
    start = _INSTALL.index('START_GATE_SRC="${REPO_ROOT}/installer/wrappers/hal0-hs-start-gate"')
    reload_at = _INSTALL.index(
        'if [[ "${DEV_MODE}" -eq 0 ]]; then\n    systemctl daemon-reload\n    info "systemctl daemon-reload"'
    )
    assert start < reload_at
    # and the engine's own unit block, which starts the engine, comes after it
    assert reload_at < _INSTALL.index(
        'HINDSIGHT_UNIT_SRC="${REPO_ROOT}/installer/systemd/hindsight-api.service"'
    )


def test_the_gate_source_is_the_fixed_drop_in_path() -> None:
    assert (
        'OFFLINE_GATE_DROPIN_SRC="${REPO_ROOT}/installer/systemd/hindsight-api.service.d/'
        'zzzz-hal0-offline-gate.conf"' in _INSTALL
    )


def _drive_atomic(
    tmp_path: Path, src: Path, dst: Path, mode: str
) -> subprocess.CompletedProcess[str]:
    script = tmp_path / "drive.sh"
    script.write_text(
        "set -euo pipefail\n"
        f"{_extract_function(_INSTALL, 'install_root_file_atomic')}\n"
        f'install_root_file_atomic "{src}" "{dst}" {mode}\n',
        encoding="utf-8",
    )
    return subprocess.run(
        ["bash", str(script)], capture_output=True, text=True, timeout=30, check=False
    )


def test_install_root_file_atomic_replaces_by_rename(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.write_text("new\n", encoding="utf-8")
    dest_dir = tmp_path / "dest"
    dest_dir.mkdir()
    dst = dest_dir / "file"
    dst.write_text("old\n", encoding="utf-8")
    old_inode = dst.stat().st_ino
    done = _drive_atomic(tmp_path, src, dst, "0755")
    assert done.returncode == 0, done.stderr
    assert dst.read_text(encoding="utf-8") == "new\n"
    assert stat.S_IMODE(dst.stat().st_mode) == 0o755
    assert dst.stat().st_ino != old_inode, "renamed over the old file, not written in place"
    assert sorted(os.listdir(dest_dir)) == ["file"], "no temp file is left behind"


def test_install_root_file_atomic_keeps_the_old_file_on_failure(tmp_path: Path) -> None:
    dest_dir = tmp_path / "dest"
    dest_dir.mkdir()
    dst = dest_dir / "file"
    dst.write_text("old\n", encoding="utf-8")
    done = _drive_atomic(tmp_path, tmp_path / "absent", dst, "0644")
    assert done.returncode != 0
    assert dst.read_text(encoding="utf-8") == "old\n"
    assert sorted(os.listdir(dest_dir)) == ["file"]


def test_install_root_file_atomic_does_not_write_through_a_link(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.write_text("new\n", encoding="utf-8")
    victim = tmp_path / "victim"
    victim.write_text("keep\n", encoding="utf-8")
    dest_dir = tmp_path / "dest"
    dest_dir.mkdir()
    (dest_dir / "file").symlink_to(victim)
    assert _drive_atomic(tmp_path, src, dest_dir / "file", "0644").returncode == 0
    assert victim.read_text(encoding="utf-8") == "keep\n"
    assert not (dest_dir / "file").is_symlink()


def test_the_installer_sets_up_root_s_runtime_directory_between_the_gate_and_the_drop_in() -> None:
    block = _gate_block()
    assert (
        'OFFLINE_TMPFILES_SRC="${REPO_ROOT}/installer/tmpfiles.d/hal0-hindsight.conf"' in _INSTALL
    )
    assert '-f "${OFFLINE_TMPFILES_SRC}"' in block, "skipped when the tree does not ship it"
    assert 'OFFLINE_TMPFILES_DST="/etc/tmpfiles.d/hal0-hindsight.conf"' in block
    gate = block.index('install_root_file_atomic "${START_GATE_SRC}"')
    conf = block.index(
        'install_root_file_atomic "${OFFLINE_TMPFILES_SRC}" "${OFFLINE_TMPFILES_DST}" 0644'
    )
    setup = block.index('offline_gate_runtime_setup "${OFFLINE_TMPFILES_DST}"')
    dropin = block.index('install_root_file_atomic "${OFFLINE_GATE_DROPIN_SRC}"')
    assert gate < conf < setup < dropin
    # a failed setup leaves the drop-in unwritten
    assert block.index("then", setup) < dropin


def _drive_runtime_setup(
    tmp_path: Path,
    runtime: Path,
    owner: str,
    *,
    tmpfiles_rc: int = 0,
    candidates: list[Path] | None = None,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    log = tmp_path / "tmpfiles.log"
    fake = bin_dir / "systemd-tmpfiles"
    fake.write_text(f'#!/bin/sh\necho "$@" >> {shlex.quote(str(log))}\nexit {tmpfiles_rc}\n')
    fake.chmod(0o755)
    chosen = candidates if candidates is not None else [fake]
    paths = " ".join(shlex.quote(str(p)) for p in chosen)
    conf = tmp_path / "hal0-hindsight.conf"
    conf.write_text("d /run/x\n", encoding="utf-8")
    script = tmp_path / "drive.sh"
    script.write_text(
        "set -euo pipefail\n"
        f"{_extract_function(_INSTALL, 'offline_gate_runtime_setup')}\n"
        f'offline_gate_runtime_setup "{conf}" "{runtime}" "{owner}" {paths}\n',
        encoding="utf-8",
    )
    done = subprocess.run(
        ["/bin/bash", str(script)],
        env={"PATH": f"{bin_dir}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return done, log


def _plant(runtime: Path, outside: Path) -> None:
    """Whatever an account-owned directory could hold: a file, a link out, a FIFO, a subdirectory."""
    runtime.mkdir()
    (runtime / "offline.env").write_text("X=1\n", encoding="utf-8")
    (runtime / "link").symlink_to(outside)
    os.mkfifo(runtime / "fifo")
    (runtime / "sub" / "deeper").mkdir(parents=True)
    (runtime / "sub" / "deeper" / "f").write_text("y", encoding="utf-8")
    (runtime / "sub" / "dirlink").symlink_to(outside.parent)


def test_a_directory_the_service_account_owns_is_removed_whole_and_its_links_not_followed(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious").write_text("keep", encoding="utf-8")
    runtime = tmp_path / "run-hal0-hindsight"
    _plant(runtime, outside)
    # "root" here is a uid that is not this test's, so the directory is the account's
    done, log = _drive_runtime_setup(tmp_path, runtime, str(os.getuid() + 1))
    assert done.returncode == 0, done.stderr
    assert not runtime.exists()
    assert (outside / "precious").read_text(encoding="utf-8") == "keep"
    conf = str(tmp_path / "hal0-hindsight.conf")
    assert log.read_text(encoding="utf-8").split() == ["--create", conf]


def test_a_link_where_the_directory_belongs_is_removed_not_followed(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious").write_text("keep", encoding="utf-8")
    runtime = tmp_path / "run-hal0-hindsight"
    runtime.symlink_to(outside)
    done, _log = _drive_runtime_setup(tmp_path, runtime, str(os.getuid()))
    assert done.returncode == 0, done.stderr
    assert not runtime.exists() and not runtime.is_symlink()
    assert (outside / "precious").read_text(encoding="utf-8") == "keep"


def test_a_plain_file_where_the_directory_belongs_is_removed(tmp_path: Path) -> None:
    """Right owner, no write for others: only its not being a directory is wrong."""
    runtime = tmp_path / "run-hal0-hindsight"
    runtime.write_text("not a directory\n", encoding="utf-8")
    runtime.chmod(0o600)
    done, log = _drive_runtime_setup(tmp_path, runtime, str(os.getuid()))
    assert done.returncode == 0, done.stderr
    assert not runtime.exists()
    assert log.read_text(encoding="utf-8").startswith("--create ")


def test_a_directory_the_right_owner_has_is_kept(tmp_path: Path) -> None:
    runtime = tmp_path / "run-hal0-hindsight"
    runtime.mkdir(mode=0o755)
    (runtime / "offline.env").write_text("", encoding="utf-8")
    done, _log = _drive_runtime_setup(tmp_path, runtime, str(os.getuid()))
    assert done.returncode == 0, done.stderr
    assert (runtime / "offline.env").exists()


def test_a_directory_others_can_write_is_removed_even_with_the_right_owner(tmp_path: Path) -> None:
    runtime = tmp_path / "run-hal0-hindsight"
    runtime.mkdir()
    runtime.chmod(0o777)
    done, _log = _drive_runtime_setup(tmp_path, runtime, str(os.getuid()))
    assert done.returncode == 0, done.stderr
    assert not runtime.exists()


def test_no_directory_is_just_made_by_tmpfiles(tmp_path: Path) -> None:
    done, log = _drive_runtime_setup(tmp_path, tmp_path / "absent", "0")
    assert done.returncode == 0, done.stderr
    assert log.read_text(encoding="utf-8").startswith("--create ")


def test_the_installer_runs_systemd_tmpfiles_from_fixed_paths_only() -> None:
    body = _extract_function(_INSTALL, "offline_gate_runtime_setup")
    assert "/usr/bin/systemd-tmpfiles /bin/systemd-tmpfiles" in body
    assert "command -v" not in body
    assert "\n    systemd-tmpfiles " not in body


def test_the_second_fixed_path_is_used_when_the_first_is_absent(tmp_path: Path) -> None:
    done, log = _drive_runtime_setup(
        tmp_path,
        tmp_path / "absent",
        "0",
        candidates=[
            tmp_path / "nowhere" / "systemd-tmpfiles",
            tmp_path / "bin" / "systemd-tmpfiles",
        ],
    )
    assert done.returncode == 0, done.stderr
    assert log.read_text(encoding="utf-8").startswith("--create ")


@pytest.mark.parametrize("kind", ["missing", "symlink", "directory"])
def test_no_regular_file_at_the_fixed_paths_fails_the_setup_and_runs_nothing(
    tmp_path: Path, kind: str
) -> None:
    odd = tmp_path / "odd" / "systemd-tmpfiles"
    odd.parent.mkdir()
    if kind == "symlink":
        odd.symlink_to(tmp_path / "bin" / "systemd-tmpfiles")
    elif kind == "directory":
        odd.mkdir()
    (tmp_path / "bin").mkdir(exist_ok=True)
    done, log = _drive_runtime_setup(tmp_path, tmp_path / "absent", "0", candidates=[odd])
    assert done.returncode != 0
    assert not log.exists()


def test_a_failing_tmpfiles_fails_the_setup(tmp_path: Path) -> None:
    done, _log = _drive_runtime_setup(tmp_path, tmp_path / "absent", "0", tmpfiles_rc=1)
    assert done.returncode != 0


# ── uninstall.sh ───────────────────────────────────────────────────────────

_UNINSTALL = UNINSTALL_SH.read_text(encoding="utf-8")


def test_uninstall_removes_the_tmpfiles_file_and_the_runtime_directory_after_the_gate() -> None:
    gate = _UNINSTALL.index('rm_path "${LIB_DIR}/bin/hal0-hs-start-gate"')
    conf = _UNINSTALL.index('rm_path "/etc/tmpfiles.d/hal0-hindsight.conf"')
    runtime = _UNINSTALL.index('rm_path "/run/hal0-hindsight"')
    assert gate < conf < runtime


def test_uninstall_removes_the_drop_in_then_reloads_then_the_gate() -> None:
    dropin = _UNINSTALL.index(
        'rm_path "${UNIT_DIR}/hindsight-api.service.d/zzzz-hal0-offline-gate.conf"'
    )
    reload_at = _UNINSTALL.index("systemctl daemon-reload", dropin)
    gate = _UNINSTALL.index('rm_path "${LIB_DIR}/bin/hal0-hs-start-gate"')
    lib = _UNINSTALL.index('rm_path "${LIB_DIR}"\n')
    assert dropin < reload_at < gate < lib


def _uninstall_gate_script(tmp_path: Path) -> tuple[str, dict[str, Path]]:
    """The uninstaller's offline-gate lines, taken from the file, over a temp tree.

    The pieces run are the drop-in removal, the ``daemon-reload`` block and the
    gate / tmpfiles-entry / runtime-directory removals, in the file's order,
    with ``rm_path`` as the file defines it. The two absolute system paths are
    rewritten to ``tmp_path`` here, in the test only; ``systemctl`` is a fake on
    PATH that prints ``RELOAD`` and records the call.
    """
    tree = {
        "unit_dir": tmp_path / "units",
        "lib_dir": tmp_path / "lib-hal0",
        "tmpfiles": tmp_path / "etc-tmpfiles.d" / "hal0-hindsight.conf",
        "runtime": tmp_path / "run-hal0-hindsight",
    }
    dropin = tree["unit_dir"] / "hindsight-api.service.d" / "zzzz-hal0-offline-gate.conf"
    gate = tree["lib_dir"] / "bin" / "hal0-hs-start-gate"
    for path in (dropin, gate, tree["tmpfiles"], tree["runtime"] / "offline.env"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "systemctl"
    fake.write_text(
        f'#!/bin/sh\necho RELOAD\necho "$@" >> {shlex.quote(str(tmp_path / "systemctl.log"))}\n',
        encoding="utf-8",
    )
    fake.chmod(0o755)

    drop_line = 'rm_path "${UNIT_DIR}/hindsight-api.service.d/zzzz-hal0-offline-gate.conf"'
    reload_start = _UNINSTALL.index(
        'if [[ "${DEV_MODE}" -eq 0 ]]; then\n    if systemctl daemon-reload',
        _UNINSTALL.index(drop_line),
    )
    reload_block = _UNINSTALL[reload_start : _UNINSTALL.index("\nfi\n", reload_start) + 4]
    gate_start = _UNINSTALL.index('rm_path "${LIB_DIR}/bin/hal0-hs-start-gate"')
    gate_block = _UNINSTALL[gate_start : _UNINSTALL.index('if [[ -d "${LIB_DIR}"', gate_start)]
    gate_block = gate_block.replace(
        "/etc/tmpfiles.d/hal0-hindsight.conf", str(tree["tmpfiles"])
    ).replace('"/run/hal0-hindsight', f'"{tree["runtime"]}')
    script = "\n".join(
        [
            "set -u",
            "DEV_MODE=0",
            f'UNIT_DIR="{tree["unit_dir"]}"',
            f'LIB_DIR="{tree["lib_dir"]}"',
            "SOFT_FAILURES=0",
            'info() { printf "%s\\n" "$*"; }',
            'warn() { printf "%s\\n" "$*" >&2; }',
            'soft_fail() { warn "$*"; SOFT_FAILURES=$((SOFT_FAILURES + 1)); }',
            _extract_function(_UNINSTALL, "rm_path"),
            drop_line,
            reload_block,
            gate_block,
            'exit "${SOFT_FAILURES}"',
        ]
    )
    tree.update(dropin=dropin, gate=gate)
    return script, tree


def test_the_uninstaller_removes_the_gate_its_drop_in_the_tmpfiles_entry_and_the_directory(
    tmp_path: Path,
) -> None:
    script, tree = _uninstall_gate_script(tmp_path)
    done = subprocess.run(
        ["/bin/bash", "-c", script],
        env={"PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    for name in ("dropin", "gate", "tmpfiles", "runtime"):
        assert not tree[name].exists(), f"{name} is still there"
    removed = [
        line.removeprefix("Removed ") if line.startswith("Removed ") else line
        for line in done.stdout.splitlines()
        if line.startswith("Removed ") or line == "RELOAD"
    ]
    assert removed == [
        str(tree["dropin"]),
        "RELOAD",
        str(tree["gate"]),
        str(tree["tmpfiles"]),
        str(tree["runtime"]),
    ], "drop-in, reload, gate, then the tmpfiles entry and the directory"
    assert (tmp_path / "systemctl.log").read_text(encoding="utf-8").strip() == "daemon-reload"


def test_the_drop_in_is_on_the_purge_list_of_hal0_drop_ins() -> None:
    start = _UNINSTALL.index("remove_hal0_leftovers() {")
    body = _UNINSTALL[start : _UNINSTALL.index("\n}\n", start)]
    assert "zzzz-hal0-offline-gate.conf" in body
