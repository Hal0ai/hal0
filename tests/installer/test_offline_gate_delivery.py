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
# remove it, for example an older uninstall.sh), the gate is skipped and the
# engine starts online with no check, as before this drop-in. A gate that is
# there runs under exec, so its exit status is the guard's.
[Unit]
StartLimitIntervalSec=0

[Service]
RuntimeDirectory=hal0-hindsight
EnvironmentFile=-/run/hal0-hindsight/offline.env
ExecStartPre=/bin/sh -c 'if [ -f /usr/lib/hal0/bin/hal0-hs-start-gate ]; then exec /var/lib/hal0/memory/hindsight/.venv/bin/python -I /usr/lib/hal0/bin/hal0-hs-start-gate; fi'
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
    match = re.fullmatch(r"if \[ -f (\S+) \]; then exec (\S+) (-I) (\S+); fi", script)
    assert match is not None, script
    tested, python, flag, gate = match.groups()
    assert tested == gate, "the guard tests the very file it runs"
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


def _run_guard(tmp_path: Path, gate: Path | None) -> subprocess.CompletedProcess[str]:
    """The pinned guard, run for real with the two paths moved under ``tmp_path``."""
    import sys

    _sh, _c, script = _guard_words(_directives(EXPECTED_DROPIN)["ExecStartPre"])
    real_python, _flag, real_gate = _guard_command(_directives(EXPECTED_DROPIN)["ExecStartPre"])
    script = script.replace(real_python, sys.executable).replace(
        real_gate, str(gate or tmp_path / "no-such-gate")
    )
    return subprocess.run(
        ["/bin/sh", "-c", script], capture_output=True, text=True, check=False, cwd=tmp_path
    )


def test_a_missing_gate_is_skipped_and_the_start_goes_on(tmp_path: Path) -> None:
    done = _run_guard(tmp_path, None)
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")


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
    assert unit["User"] == "hal0", "RuntimeDirectory= is owned by User=, so the gate can write it"
    venv = unit["ExecStart"].split()[0].rsplit("/", 2)[0]
    python, flag, gate = _guard_command(ours["ExecStartPre"])
    assert python == f"{venv}/bin/python" and flag == "-I"
    assert unit["WorkingDirectory"] == venv.rsplit("/", 1)[0]
    assert gate == "/usr/lib/hal0/bin/hal0-hs-start-gate"
    assert ours["EnvironmentFile"] == "-/run/" + ours["RuntimeDirectory"] + "/offline.env"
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


#: Files allowed to name the runtime directory: the drop-in, the gate, and
#: hal0's read-only report of what the gate will do.
_RUNTIME_DIR_USERS = {
    "installer/systemd/hindsight-api.service.d/zzzz-hal0-offline-gate.conf",
    "installer/wrappers/hal0-hs-start-gate",
    "src/hal0/memory/offline_start.py",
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
    assert names.count("hal0-hindsight") == 1
    assert "hal0" in names, "the agent unit's /run/hal0 is a different directory"


def test_the_runtime_directory_is_not_preserved_across_restarts() -> None:
    """systemd then removes it whenever the service stops, an automatic restart
    included (v254 service.c service_enter_dead -> unit_destroy_runtime_data),
    so the gate's environment never holds the previous start's offline file."""
    assert "RuntimeDirectoryPreserve" not in DROPIN.read_text(encoding="utf-8")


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


# ── uninstall.sh ───────────────────────────────────────────────────────────

_UNINSTALL = UNINSTALL_SH.read_text(encoding="utf-8")


def test_uninstall_removes_the_drop_in_then_reloads_then_the_gate() -> None:
    dropin = _UNINSTALL.index(
        'rm_path "${UNIT_DIR}/hindsight-api.service.d/zzzz-hal0-offline-gate.conf"'
    )
    reload_at = _UNINSTALL.index("systemctl daemon-reload", dropin)
    gate = _UNINSTALL.index('rm_path "${LIB_DIR}/bin/hal0-hs-start-gate"')
    lib = _UNINSTALL.index('rm_path "${LIB_DIR}"\n')
    assert dropin < reload_at < gate < lib


def test_the_drop_in_is_on_the_purge_list_of_hal0_drop_ins() -> None:
    start = _UNINSTALL.index("remove_hal0_leftovers() {")
    body = _UNINSTALL[start : _UNINSTALL.index("\n}\n", start)]
    assert "zzzz-hal0-offline-gate.conf" in body
