"""``uninstall.sh`` stops hal0's processes before it deletes anything (#3544).

``--purge --force`` on a 1.7.1 box left ``hal0-api`` running from the deleted
install tree, so removing the ``hal0`` user failed, and left the engine drop-in,
``/var/log/hal0``, ``/run/hal0`` and the untagged images behind.

The script's system mode needs root and works on absolute paths, so these lift
the teardown functions out of ``installer/uninstall.sh`` by text anchor (the
technique ``test_uninstall_host_changes.py`` uses) and run them in bash against
``tmp_path``: every path comes from an environment override and every program
is a stub on PATH that logs its arguments. The module skips itself under root,
and ``test_no_real_tool_is_reachable`` fails if a program the teardown calls
would resolve outside the stub directory.

Stub processes live in ``state/procs`` as ``pid uid comm mode``; the mode says
what ends them: ``stops`` (``systemctl stop``), ``term`` (TERM), ``kill``
(only KILL), ``immortal`` (nothing).
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

_IS_ROOT = os.geteuid() == 0  # read at import: the suite's fixtures fake geteuid later
pytestmark = pytest.mark.skipif(_IS_ROOT, reason="a wrong path could reach the real system as root")

_REPO = Path(__file__).resolve().parents[2]
_UNINSTALL = _REPO / "installer" / "uninstall.sh"

_FUNCTIONS = (
    "rm_path",
    "hal0_uid",
    "hal0_pids",
    "wait_hal0_gone",
    "stop_hal0_units",
    "stop_hal0_user_manager",
    "settle_hal0_processes",
    "remove_hal0_account",
    "remove_hal0_containers",
    "remove_dangling_hal0_images",
    "remove_hal0_leftovers",
)

_HAL0_UID = "990"
_STUBBED = (
    "systemctl",
    "pgrep",
    "pkill",
    "ps",
    "id",
    "getent",
    "userdel",
    "groupdel",
    "loginctl",
    "podman",
    "docker",
    "sudo",
)


def _function(name: str) -> str:
    text = _UNINSTALL.read_text(encoding="utf-8")
    start = text.index(f"\n{name}() {{") + 1
    return text[start : text.index("\n}\n", start) + 3]


def _exec(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return path


class Box:
    """A throwaway host: stub programs, a process table, containers and images."""

    def __init__(self, root: Path, *, user: bool = True) -> None:
        self.root = root
        self.bin = root / "bin"
        self.state = root / "state"
        self.calls = root / "calls.log"
        self.procs = self.state / "procs"
        self.state.mkdir(parents=True)
        self.bin.mkdir()
        self.procs.write_text("", encoding="utf-8")
        self.userfile = self.state / "user"
        if user:
            self.userfile.write_text("hal0\n", encoding="utf-8")
        for name in ("containers", "image_of", "images", "dangling", "inuse"):
            (self.state / name).write_text("", encoding="utf-8")
        self._stubs()

    def _stubs(self) -> None:
        log = f'echo "$(basename "$0") $*" >> "{self.calls}"'
        st = self.state
        uid = _HAL0_UID
        _exec(self.bin / "sudo", f'{log}\necho "sudo must not run" >&2\nexit 99')
        _exec(self.bin / "docker", f"{log}\nexit 0")
        _exec(self.bin / "loginctl", f"{log}\nexit 0")
        group = st / "group"
        if self.userfile.exists():
            group.write_text("hal0\n", encoding="utf-8")
        _exec(self.bin / "groupdel", f'{log}\nrm -f "{group}"\nexit 0')
        _exec(self.bin / "getent", f'{log}\n[ -e "{group}" ]')
        _exec(
            self.bin / "id",
            f'case "$*" in\n'
            f'  "-u hal0") [ -e "{self.userfile}" ] && echo {uid} && exit 0; exit 1 ;;\n'
            f'  "hal0") [ -e "{self.userfile}" ]; exit $? ;;\n'
            f'  *) exec /usr/bin/id "$@" ;;\nesac',
        )
        _exec(
            self.bin / "systemctl",
            f"{log}\n"
            'case "$1" in\n'
            "  stop)\n"
            f'    awk \'$4 != "stops"\' "{self.procs}" > "{st}/p.tmp"\n'
            f'    mv "{st}/p.tmp" "{self.procs}"; exit 0 ;;\n'
            "  is-active) exit 0 ;;\n"
            "  is-enabled) exit 1 ;;\n"
            "  list-units) exit 0 ;;\n"
            "esac\nexit 0",
        )
        _exec(
            self.bin / "pgrep",
            f"{log}\n"
            'uid=""; while [ $# -gt 0 ]; do [ "$1" = "-U" ] && uid="$2"; shift; done\n'
            '[ -n "$uid" ] || exit 2\n'
            f'out=$(awk -v u="$uid" \'$2 == u {{print $1}}\' "{self.procs}")\n'
            '[ -n "$out" ] && echo "$out" && exit 0; exit 1',
        )
        _exec(
            self.bin / "pkill",
            f"{log}\n"
            'sig=""; uid=""\n'
            'while [ $# -gt 0 ]; do case "$1" in\n'
            '  -U) uid="$2"; shift ;;\n'
            '  -*) sig="${1#-}" ;;\n'
            "esac; shift; done\n"
            '[ -n "$uid" ] || exit 2\n'
            f'awk -v u="$uid" -v s="$sig" \'{{ rm = 0; if ($2 == u) {{\n'
            '  if (s == "TERM" && ($4 == "term" || $4 == "stops")) rm = 1\n'
            '  if (s == "KILL" && $4 != "immortal") rm = 1 }\n'
            f'  if (!rm) print }}\' "{self.procs}" > "{st}/p.tmp"\n'
            f'mv "{st}/p.tmp" "{self.procs}"; exit 0',
        )
        _exec(
            self.bin / "ps",
            f"{log}\nawk -v u={uid} '$2 == u {{print $1, $3}}' \"{self.procs}\"",
        )
        # Like the real one: refuses while the account still owns a process.
        _exec(
            self.bin / "userdel",
            f"{log}\n"
            f"if awk -v u={uid} '$2 == u {{f = 1}} END {{exit !f}}' \"{self.procs}\"; then\n"
            '  echo "userdel: user hal0 is currently used by process" >&2; exit 8\nfi\n'
            f'rm -f "{self.userfile}"; exit 0',
        )
        _exec(
            self.bin / "podman",
            f"{log}\n"
            'case "$1" in\n'
            f'  ps) cat "{st}/containers" ;;\n'
            f'  inspect) awk -v n="${{@: -1}}" \'$1 == n {{print $2}}\' "{st}/image_of" ;;\n'
            "  rm) exit 0 ;;\n"
            "  images)\n"
            '    case "$*" in\n'
            f'      *dangling=true*) cat "{st}/dangling" ;;\n'
            f'      *) cat "{st}/images" ;;\n'
            "    esac ;;\n"
            "  rmi)\n"
            '    last="${@: -1}"\n'
            f'    if grep -qx "$last" "{st}/inuse"; then echo "image in use" >&2; exit 2; fi\n'
            "    exit 0 ;;\n"
            "esac\nexit 0",
        )

    # -- fixtures
    def proc(self, pid: int, uid: int | str, comm: str, mode: str) -> None:
        with self.procs.open("a", encoding="utf-8") as fh:
            fh.write(f"{pid} {uid} {comm} {mode}\n")

    def write(self, name: str, text: str) -> None:
        (self.state / name).write_text(text, encoding="utf-8")

    def procs_left(self) -> list[str]:
        return self.procs.read_text(encoding="utf-8").splitlines()

    def log(self) -> list[str]:
        return self.calls.read_text(encoding="utf-8").splitlines() if self.calls.exists() else []

    def first(self, prefix: str) -> int:
        for i, line in enumerate(self.log()):
            if line.startswith(prefix):
                return i
        raise AssertionError(f"{prefix!r} was never called: {self.log()}")

    def count(self, prefix: str) -> int:
        return sum(1 for line in self.log() if line.startswith(prefix))

    # -- driving
    def env(self) -> dict[str, str]:
        return {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "HOME": str(self.root),
            "HAL0_PROCESS_WAIT_SECS": "0",
            "HAL0_PROCESS_POLL_SECS": "0.05",
            "HAL0_LINGER_FILE": str(self.root / "linger-hal0"),
            "HAL0_HINDSIGHT_DROPIN_DIR": str(self.root / "units" / "hindsight-api.service.d"),
            "HAL0_LOG_DIR": str(self.root / "log-hal0"),
            "HAL0_RUN_DIR": str(self.root / "run-hal0"),
        }

    def run(self, body: str) -> subprocess.CompletedProcess[str]:
        script = self.root / "drive.sh"
        lifted = "\n".join(_function(n) for n in _FUNCTIONS)
        script.write_text(
            "#!/bin/bash\nset -uo pipefail\nIFS=$'\\n\\t'\n"
            "SOFT_FAILURES=0\n"
            "info() { printf '%s\\n' \"$*\"; }\n"
            "warn() { printf '%s\\n' \"$*\" >&2; }\n"
            "step() { printf '%s\\n' \"$*\"; }\n"
            'soft_fail() { warn "$*"; SOFT_FAILURES=$((SOFT_FAILURES + 1)); }\n'
            f"UNIT_DIR={self.root / 'units'}\n"
            "HAL0_CONTAINER_IMAGE_IDS=()\n"
            f"{lifted}\n"
            f"{body}\n",
            encoding="utf-8",
        )
        return subprocess.run(
            ["bash", str(script)],
            env=self.env(),
            cwd=self.root,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )


@pytest.fixture
def box(tmp_path: Path) -> Box:
    return Box(tmp_path)


_TEARDOWN = (
    "stop_hal0_units\n"
    "stop_hal0_user_manager\n"
    "settle_hal0_processes\n"
    "remove_hal0_account\n"
    'echo "soft=${SOFT_FAILURES}"'
)


# -- safety net ---------------------------------------------------------------


def test_no_real_tool_is_reachable(box: Box) -> None:
    """Every program the teardown calls resolves to a stub, never to the real one."""
    path = box.env()["PATH"]
    for name in _STUBBED:
        found = shutil.which(name, path=path)
        assert found == str(box.bin / name), (name, found)


# -- step 1: stop, wait, signal ------------------------------------------------


def test_survivor_is_termed_then_killed_by_uid_in_order(box: Box) -> None:
    box.proc(4001, _HAL0_UID, "hal0", "kill")  # ignores TERM
    box.proc(4002, _HAL0_UID, "worker", "term")
    box.proc(4003, _HAL0_UID, "unit-proc", "stops")
    box.proc(5000, 1000, "someone-elses-api", "kill")
    res = box.run(_TEARDOWN)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "soft=0" in res.stdout
    order = [
        box.first("systemctl stop hal0-api"),
        box.first("pgrep"),
        box.first(f"pkill -TERM -U {_HAL0_UID}"),
        box.first(f"pkill -KILL -U {_HAL0_UID}"),
        box.first("userdel hal0"),
        box.first("groupdel hal0"),
    ]
    assert order == sorted(order), box.log()
    assert box.count("pkill") == 2
    # Never a signal that is not scoped to the hal0 uid.
    assert all(f"-U {_HAL0_UID}" in line for line in box.log() if line.startswith("pkill"))
    # The other account's process is still there, untouched.
    assert box.procs_left() == ["5000 1000 someone-elses-api kill"]
    assert "TERM" in res.stdout + res.stderr and "KILL" in res.stdout + res.stderr


def test_nothing_is_signalled_when_the_stop_was_enough(box: Box) -> None:
    box.proc(4001, _HAL0_UID, "hal0", "stops")
    box.proc(5000, 1000, "other", "kill")
    res = box.run(_TEARDOWN)
    assert res.returncode == 0, res.stdout + res.stderr
    assert box.count("pkill") == 0
    assert box.first("systemctl stop") < box.first("userdel hal0")
    assert box.procs_left() == ["5000 1000 other kill"]


def test_the_stop_covers_the_bench_units_that_run_as_hal0(box: Box) -> None:
    box.run("stop_hal0_units")
    for unit in ("hal0-bench.timer", "hal0-bench-worker", "hal0-api", "hindsight-api"):
        assert box.count(f"systemctl stop {unit}") == 1, (unit, box.log())


def test_it_waits_before_it_signals(box: Box) -> None:
    """With a wait budget, a process that exits on its own is never signalled."""
    box.proc(4001, _HAL0_UID, "slow-exit", "term")
    env = box.env()
    env["HAL0_PROCESS_WAIT_SECS"] = "3"
    # A background helper stands in for a process that finishes within the wait.
    script = box.root / "drive-wait.sh"
    lifted = "\n".join(_function(n) for n in _FUNCTIONS)
    script.write_text(
        "#!/bin/bash\nset -uo pipefail\nIFS=$'\\n\\t'\nSOFT_FAILURES=0\n"
        "info() { printf '%s\\n' \"$*\"; }\nwarn() { printf '%s\\n' \"$*\" >&2; }\n"
        'soft_fail() { warn "$*"; SOFT_FAILURES=$((SOFT_FAILURES + 1)); }\n'
        f"{lifted}\n"
        f'( sleep 0.3; : > "{box.procs}" ) &\n'
        "settle_hal0_processes\nwait\n",
        encoding="utf-8",
    )
    res = subprocess.run(
        ["bash", str(script)],
        env=env,
        cwd=box.root,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert box.count("pkill") == 0
    assert box.count("pgrep") >= 2


def test_uid_zero_is_never_signalled(box: Box) -> None:
    """A hal0 account that somehow maps to root must not turn this into a kill of root's processes."""
    _exec(
        box.bin / "id",
        'case "$*" in "-u hal0") echo 0 ;; hal0) exit 0 ;; *) exec /usr/bin/id "$@" ;; esac',
    )
    box.proc(1, 0, "init", "immortal")
    res = box.run("settle_hal0_processes")
    assert box.count("pkill") == 0 and box.count("pgrep") == 0, box.log()
    assert "root" in res.stdout + res.stderr


def test_user_manager_is_stopped_after_linger_is_disabled(box: Box) -> None:
    (box.root / "linger-hal0").write_text("", encoding="utf-8")
    res = box.run("stop_hal0_user_manager")
    assert res.returncode == 0, res.stdout + res.stderr
    assert box.first("loginctl disable-linger hal0") < box.first("loginctl terminate-user hal0")


def test_terminate_user_runs_without_a_linger_file_but_only_for_hal0(box: Box) -> None:
    box.run("stop_hal0_user_manager")
    assert box.count("loginctl disable-linger") == 0
    assert box.log() == ["loginctl terminate-user hal0"]


# -- step 2: userdel / groupdel -----------------------------------------------


def test_userdel_failure_names_the_blocking_processes(box: Box) -> None:
    box.proc(4242, _HAL0_UID, "hal0-api", "immortal")
    res = box.run(_TEARDOWN)
    out = res.stdout + res.stderr
    assert "4242" in out and "hal0-api" in out, out
    assert box.count("ps -u hal0 -o pid=,comm=") >= 1
    assert "Could not remove hal0 user" in out
    assert not res.stdout.endswith("soft=0\n")


def test_userdel_success_prints_no_process_list(box: Box) -> None:
    res = box.run(_TEARDOWN)
    assert "Removed system user hal0" in res.stdout
    assert box.count("ps ") == 0


# -- no hal0 user -------------------------------------------------------------


def test_a_box_without_the_account_makes_no_process_or_account_calls(tmp_path: Path) -> None:
    bare = Box(tmp_path, user=False)
    bare.proc(5000, 1000, "other", "kill")
    res = bare.run(_TEARDOWN)
    assert res.returncode == 0, res.stdout + res.stderr
    for prog in ("pgrep", "pkill", "userdel", "loginctl", "ps ", "groupdel"):
        assert bare.count(prog) == 0, (prog, bare.log())
    assert bare.procs_left() == ["5000 1000 other kill"]


# -- step 3: leftover paths ---------------------------------------------------


def _leftovers(box: Box) -> tuple[Path, Path, Path]:
    dropin = box.root / "units" / "hindsight-api.service.d"
    dropin.mkdir(parents=True)
    log_dir = box.root / "log-hal0"
    log_dir.mkdir()
    (log_dir / "install-1.log").write_text("x", encoding="utf-8")
    run_dir = box.root / "run-hal0"
    run_dir.mkdir()
    (run_dir / "sock").write_text("x", encoding="utf-8")
    return dropin, log_dir, run_dir


def test_purge_removes_the_three_paths_and_reloads_once(box: Box) -> None:
    dropin, log_dir, run_dir = _leftovers(box)
    (dropin / "extraction-model.conf").write_text("[Service]\n", encoding="utf-8")
    (dropin / "showcase-lanes.conf").write_text("[Service]\n", encoding="utf-8")
    res = box.run("remove_hal0_leftovers")
    assert res.returncode == 0, res.stdout + res.stderr
    assert not dropin.exists() and not log_dir.exists() and not run_dir.exists()
    assert box.count("systemctl daemon-reload") == 1


def test_a_file_hal0_did_not_write_keeps_the_drop_in_directory(box: Box) -> None:
    dropin, log_dir, run_dir = _leftovers(box)
    (dropin / "extraction-model.conf").write_text("[Service]\n", encoding="utf-8")
    mine = dropin / "10-my-tuning.conf"
    mine.write_text("[Service]\nEnvironment=X=1\n", encoding="utf-8")
    res = box.run("remove_hal0_leftovers")
    assert res.returncode == 0, res.stdout + res.stderr
    assert mine.read_text(encoding="utf-8").startswith("[Service]")
    assert not (dropin / "extraction-model.conf").exists()
    assert dropin.is_dir()
    assert not log_dir.exists() and not run_dir.exists()
    assert "10-my-tuning.conf" in res.stdout + res.stderr


def test_nothing_to_remove_means_no_reload(box: Box) -> None:
    res = box.run("remove_hal0_leftovers")
    assert res.returncode == 0, res.stdout + res.stderr
    assert box.count("systemctl daemon-reload") == 0


def test_leftover_paths_follow_the_overrides_not_the_real_system(box: Box) -> None:
    """With the seams unset the defaults are the real paths; the function text names them."""
    text = _function("remove_hal0_leftovers")
    assert "/var/log/hal0" in text and "/run/hal0" in text
    assert "extraction-model.conf" in text and "showcase-lanes.conf" in text


# -- step 4: images -----------------------------------------------------------

_HAL0_IMAGE = "a" * 64
_OTHER_IMAGE = "b" * 64


def test_dangling_image_of_a_hal0_container_goes_and_another_programs_stays(box: Box) -> None:
    box.write("containers", "hal0-slot-chat\nhal0-openwebui\nsomeone-elses-db\n")
    box.write(
        "image_of",
        f"hal0-slot-chat {_HAL0_IMAGE}\nhal0-openwebui sha256:{'c' * 64}\nsomeone-elses-db {_OTHER_IMAGE}\n",
    )
    box.write("dangling", f"{_HAL0_IMAGE[:12]}\n{_OTHER_IMAGE[:12]}\n{'d' * 12}\n")
    res = box.run("remove_hal0_containers\nremove_dangling_hal0_images podman")
    assert res.returncode == 0, res.stdout + res.stderr
    assert box.count("podman rm -f hal0-slot-chat") == 1
    assert box.count("podman rm -f someone-elses-db") == 0
    assert box.count(f"podman rmi {_HAL0_IMAGE[:12]}") == 1
    assert box.count(f"podman rmi {_OTHER_IMAGE[:12]}") == 0
    assert box.count(f"podman rmi {'d' * 12}") == 0
    assert not [line for line in box.log() if line.startswith("podman rmi -f")], box.log()


def test_a_hal0_image_a_foreign_container_still_uses_is_left(box: Box) -> None:
    box.write("containers", "hal0-slot-chat\n")
    box.write("image_of", f"hal0-slot-chat {_HAL0_IMAGE}\n")
    box.write("dangling", f"{_HAL0_IMAGE[:12]}\n")
    box.write("inuse", f"{_HAL0_IMAGE[:12]}\n")
    res = box.run(
        "remove_hal0_containers\nremove_dangling_hal0_images podman\necho soft=${SOFT_FAILURES}"
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "soft=0" in res.stdout
    assert _HAL0_IMAGE[:12] in res.stdout + res.stderr


def test_without_a_removed_container_no_dangling_image_is_touched(box: Box) -> None:
    box.write("dangling", f"{_OTHER_IMAGE[:12]}\n")
    res = box.run("remove_hal0_containers\nremove_dangling_hal0_images podman")
    assert res.returncode == 0, res.stdout + res.stderr
    assert box.count("podman rmi") == 0


# -- the order in the script itself -------------------------------------------


def test_script_order_stop_then_settle_then_delete_then_account() -> None:
    text = _UNINSTALL.read_text(encoding="utf-8")
    body = text[text.index("# ── Stop + disable units") :]
    calls = [
        body.index("\n    stop_hal0_units\n"),
        body.index("\n    stop_hal0_user_manager\n"),
        body.index("\n    settle_hal0_processes\n"),
        body.index('step "Removing systemd units"'),
        body.index('rm_path "${LIB_DIR}"'),
        body.index("\n    remove_hal0_account\n"),
    ]
    assert calls == sorted(calls)


def test_default_run_does_not_remove_the_account_or_the_leftovers() -> None:
    """Each is called once, from the --purge section it belongs to, never from the default flow."""
    text = _UNINSTALL.read_text(encoding="utf-8")
    main = text[text.index("# ── Parse flags") :]
    anchors = {
        'remove_dangling_hal0_images "${_rt}"': 'step "Container images (--purge)"',
        "remove_hal0_account\n": 'step "System user + group"',
        "remove_hal0_leftovers\n": "# Confirmed. The companions run now",
    }
    for call, anchor in anchors.items():
        assert main.count(call) == 1, call
        assert main.index(call) > main.index(anchor), call
    # The three purge-only calls sit in blocks guarded by PURGE, and the default
    # run's stop block calls none of them.
    stop_block = main[main.index('step "Stopping services"') : main.index("Skipping systemd")]
    for call in ("remove_dangling_hal0_images", "remove_hal0_account", "remove_hal0_leftovers"):
        assert call not in stop_block
