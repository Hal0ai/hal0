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
    "hal0_service_account",
    "hal0_pids",
    "wait_hal0_gone",
    "stop_hal0_unit_list",
    "stop_hal0_units",
    "stop_hal0_user_manager",
    "settle_hal0_processes",
    "remove_hal0_account",
    "is_hal0_container",
    "record_hal0_container_images",
    "is_recorded_hal0_image",
    "remove_hal0_containers",
    "remove_hal0_images",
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

    def __init__(
        self,
        root: Path,
        *,
        user: bool = True,
        uid: str = _HAL0_UID,
        shell: str = "/usr/sbin/nologin",
        uid_min: str | None = "1000",
        group: bool | None = None,
        gid: str | None = None,
        primary_gid: str | None = None,
        gid_min: str | None = None,
    ) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.uid = uid
        self.shell = shell
        # The group named hal0 exists when the user does unless said otherwise;
        # its gid defaults to the uid, and the user's primary gid to the group's.
        self.has_group = user if group is None else group
        self.gid = uid if gid is None else gid
        self.primary_gid = self.gid if primary_gid is None else primary_gid
        self.login_defs = root / "login.defs"
        if uid_min is not None:
            self.login_defs.write_text(
                f"# defaults\nUID_MIN\t\t\t{uid_min}\nUID_MAX 60000\n"
                + (f"GID_MIN\t\t\t{gid_min}\n" if gid_min is not None else "")
            )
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
        for name in (
            "containers",
            "images",
            "dangling",
            "inuse",
            "unit_states",
            "listing",
            "failed_listing",
        ):
            (self.state / name).write_text("", encoding="utf-8")
        self._stubs()

    def _stubs(self) -> None:
        log = f'echo "$(basename "$0") $*" >> "{self.calls}"'
        st = self.state
        uid = self.uid
        _exec(self.bin / "sudo", f'{log}\necho "sudo must not run" >&2\nexit 99')
        _exec(self.bin / "docker", f"{log}\nexit 0")
        _exec(self.bin / "loginctl", f"{log}\nexit 0")
        group = st / "group"
        self.groupfile = group
        if self.has_group:
            group.write_text("hal0\n", encoding="utf-8")
        _exec(self.bin / "groupdel", f'{log}\nrm -f "{group}"\nexit 0')
        _exec(
            self.bin / "getent",
            f"{log}\n"
            'case "$*" in\n'
            f'  "passwd hal0") [ -e "{self.userfile}" ] || exit 2\n'
            f'    echo "hal0:x:{uid}:{self.primary_gid}:hal0 service user:/var/lib/hal0:{self.shell}"; exit 0 ;;\n'
            f'  "group hal0") [ -e "{group}" ] || exit 2\n'
            f'    echo "hal0:x:{self.gid}:"; exit 0 ;;\n'
            "  *) exit 2 ;;\n"
            "esac",
        )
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
            # A slot that only starts once the bench worker is stopped (its restore
            # on stop): the listing gains the lines of `after_bench` at that moment.
            f'    if [ "$2" = hal0-bench-worker ] && [ -e "{st}/after_bench" ]; then\n'
            f'      cat "{st}/after_bench" >> "{st}/listing"\n'
            "    fi\n"
            f'    awk \'$4 != "stops"\' "{self.procs}" > "{st}/p.tmp"\n'
            f'    mv "{st}/p.tmp" "{self.procs}"; exit 0 ;;\n'
            # is-active prints the unit's state (default "active") and exits 0 only
            # for "active": a unit waiting to restart reports "activating".
            "  is-active)\n"
            f'    s=$(awk -v u="$2" \'$1 == u {{print $2}}\' "{st}/unit_states")\n'
            '    echo "${s:-active}"; [ "${s:-active}" = "active" ]; exit $? ;;\n'
            "  is-enabled) exit 1 ;;\n"
            # Like the real one: without --plain a failed or not-found unit's line
            # starts with a bullet, which would be the first awk field.
            "  list-units)\n"
            f'    cat "{st}/listing"\n'
            '    case "$*" in\n'
            f'      *--plain*) cat "{st}/failed_listing" ;;\n'
            f"      *) sed 's/^/● /' \"{st}/failed_listing\" ;;\n"
            "    esac\n"
            "    exit 0 ;;\n"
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
            # containers: one "<name> <image id>" per line.
            "  ps)\n"
            '    case "$*" in\n'
            f'      *ImageID*) cat "{st}/containers" ;;\n'
            f"      *) awk '{{print $1}}' \"{st}/containers\" ;;\n"
            "    esac ;;\n"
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
            "HAL0_LOGIN_DEFS": str(self.login_defs),
            "HAL0_QUADLET_DIR": str(self.root / "quadlet"),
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


def _stop_calls(box: Box) -> list[str]:
    return [line.split()[2] for line in box.log() if line.startswith("systemctl stop ")]


def test_units_waiting_to_restart_get_a_stop_call_too(box: Box) -> None:
    """`is-active` fails for a unit in `activating` (Restart= pending), but the
    stop is what cancels the restart, so it is sent whatever the state says."""
    box.write("listing", "hal0-slot@chat.service loaded activating auto-restart x\n")
    box.write(
        "unit_states",
        "hal0-api activating\nhal0-openwebui activating\nhindsight-api activating\n"
        "hal0-agent@hermes activating\nhal0-bench-worker activating\n"
        "hal0-slot@chat activating\nhal0-podman-forward inactive\n",
    )
    res = box.run("stop_hal0_units")
    assert res.returncode == 0, res.stdout + res.stderr
    stops = _stop_calls(box)
    for unit in (
        "hal0-api",
        "hal0-openwebui",
        "hindsight-api",
        "hal0-agent@hermes",
        "hal0-bench-worker",
        "hal0-slot@chat",
        "hal0-podman-forward",
    ):
        assert stops.count(unit) == 1, (unit, stops)


def test_slots_stop_after_the_programs_that_start_them_again(box: Box) -> None:
    """Slots are loaded again by hal0's own programs: the API's dispatcher on a
    request, hindsight-api through the API, the bench worker when an exclusive
    run ends (also when it is stopped). Stopped early, a slot comes back
    (Restart=always, container as hal0's uid) and userdel then fails (#3544).
    hal0-openwebui has Wants=hal0-api.service with Restart=always, so it goes
    first; the API goes right after the bench, before everything it can start
    again through hal0's systemctl wrapper (the agents, the gateway, the memory
    engine, hal0-hs-decide, Open WebUI); the slots go last, once nothing is left
    that can start one."""
    box.write(
        "listing",
        "hal0-slot@chat.service loaded active running x\n"
        "hal0-slot@img.service loaded active running x\n"
        "hal0-agent@extra.service loaded active running x\n"
        "hal0-agent@hermes.service loaded active running x\n",
    )
    res = box.run("stop_hal0_units")
    assert res.returncode == 0, res.stdout + res.stderr
    stops = _stop_calls(box)
    pos = {unit: stops.index(unit) for unit in set(stops)}
    api = pos["hal0-api"]
    # Open WebUI first among the services (after the timers).
    assert pos["hal0-openwebui"] < min(
        pos[u] for u in stops if not u.endswith(".timer") and u != "hal0-openwebui"
    ), stops
    for unit in ("hal0-bench.timer", "hal0-honcho-sync.timer", "hal0-openwebui"):
        assert pos[unit] < api, (unit, stops)
    # The bench worker and the bench stop before the API.
    assert pos["hal0-openwebui"] < pos["hal0-bench-worker"] < pos["hal0-bench"] < api, stops
    # The API stops before the agents, the gateway, honcho, hal0-hs-decide and the memory engine.
    for unit in (
        "hal0-agent@extra",
        "hal0-agent@hermes",
        "hermes-gateway",
        "hal0-honcho-sync",
        "hal0-honcho",
        "hal0-hs-decide",
        "hindsight-api",
    ):
        assert pos[unit] > api, (unit, stops)
    assert pos["hal0-agent@hermes"] < pos["hermes-gateway"] < pos["hal0-honcho"]
    assert pos["hal0-honcho"] < pos["hal0-hs-decide"] < pos["hindsight-api"], stops
    # The slots stop after all of them.
    for slot in ("hal0-slot@chat", "hal0-slot@img"):
        assert pos[slot] > pos["hindsight-api"], (slot, stops)
        assert pos[slot] > pos["hal0-agent@extra"], (slot, stops)
    # The forward, the legacy proxies and the target come after the slots.
    last_slot = max(pos["hal0-slot@chat"], pos["hal0-slot@img"])
    for unit in ("hal0-podman-forward", "hal0-caddy", "hal0-lemonade", "hal0.target"):
        assert pos[unit] > last_slot, (unit, stops)


def test_a_slot_only_a_quadlet_file_names_is_stopped(box: Box) -> None:
    """A slot with autoload=false has no [Install] section and an inactive unit
    is unloaded, so `list-units --all` does not show it: its Quadlet file does."""
    quadlet = box.root / "quadlet"
    quadlet.mkdir()
    (quadlet / "hal0-slot@quiet.container").write_text("[Container]\n", encoding="utf-8")
    (quadlet / "hal0-slot@chat.container").write_text("[Container]\n", encoding="utf-8")
    (quadlet / "someone-elses.container").write_text("[Container]\n", encoding="utf-8")
    box.write("listing", "hal0-slot@chat.service loaded active running x\n")
    res = box.run("stop_hal0_units")
    assert res.returncode == 0, res.stdout + res.stderr
    stops = _stop_calls(box)
    assert stops.count("hal0-slot@quiet") == 1, stops
    # Listed AND on disk: de-duplicated.
    assert stops.count("hal0-slot@chat") == 1, stops
    assert not [s for s in stops if "someone" in s], stops
    assert stops.index("hal0-slot@quiet") > stops.index("hindsight-api"), stops


def test_failed_units_are_listed_and_stopped_too(box: Box) -> None:
    """Without `--plain`, `systemctl list-units` starts the line of a failed or
    not-found unit with a bullet, so the first field is not the unit name."""
    box.write(
        "failed_listing",
        "hal0-agent@broken.service loaded failed failed x\n"
        "hal0-slot@broken.service loaded failed failed x\n",
    )
    res = box.run("stop_hal0_units")
    assert res.returncode == 0, res.stdout + res.stderr
    units = [line for line in box.log() if line.startswith("systemctl list-units ")]
    assert len(units) == 2, units
    assert all("--plain" in line for line in units), units
    stops = _stop_calls(box)
    assert stops.count("hal0-agent@broken") == 1, stops
    assert stops.count("hal0-slot@broken") == 1, stops


def test_a_quadlet_file_name_with_a_newline_is_skipped(box: Box) -> None:
    quadlet = box.root / "quadlet"
    quadlet.mkdir()
    (quadlet / "hal0-slot@quiet.container").write_text("[Container]\n", encoding="utf-8")
    (quadlet / "hal0-slot@evil\nhal0-api.container").write_text("[Container]\n", encoding="utf-8")
    res = box.run("stop_hal0_units")
    assert res.returncode == 0, res.stdout + res.stderr
    stops = _stop_calls(box)
    assert stops.count("hal0-slot@quiet") == 1, stops
    assert not [s for s in stops if "evil" in s], stops
    assert stops.count("hal0-api") == 1, stops


def test_a_slot_that_starts_after_the_bench_worker_stops_is_still_stopped(box: Box) -> None:
    """The bench worker restores slots when it stops. The list is made when the
    slots are to be stopped, not at the start of the teardown."""
    box.write("after_bench", "hal0-slot@late.service loaded active running x\n")
    res = box.run("stop_hal0_units")
    assert res.returncode == 0, res.stdout + res.stderr
    stops = _stop_calls(box)
    assert stops.count("hal0-slot@late") == 1, stops
    assert stops.index("hal0-slot@late") > stops.index("hal0-bench-worker"), stops
    assert stops.index("hal0-slot@late") > stops.index("hindsight-api"), stops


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


def test_a_hal0_entry_with_uid_zero_is_never_acted_on(tmp_path: Path) -> None:
    """uid 0 is below UID_MIN, but `loginctl terminate-user hal0` for a root alias
    would end root's sessions (perhaps the one running this), so the account
    check itself refuses it: no session end, no signal, no userdel."""
    bx = Box(tmp_path, uid="0", gid="0")
    (bx.root / "linger-hal0").write_text("", encoding="utf-8")
    bx.proc(1, 0, "init", "immortal")
    res = bx.run(_TEARDOWN)
    out = res.stdout + res.stderr
    assert res.returncode == 0, out
    for prog in ("loginctl", "pgrep", "pkill", "userdel", "groupdel"):
        assert bx.count(prog) == 0, (prog, bx.log())
    assert bx.procs_left() == ["1 0 init immortal"]
    assert out.count("uid 0") == 1, out
    assert bx.userfile.exists()


def test_user_manager_is_stopped_after_linger_is_disabled(box: Box) -> None:
    (box.root / "linger-hal0").write_text("", encoding="utf-8")
    res = box.run("stop_hal0_user_manager")
    assert res.returncode == 0, res.stdout + res.stderr
    assert box.first("loginctl disable-linger hal0") < box.first("loginctl terminate-user hal0")


def test_terminate_user_runs_without_a_linger_file_but_only_for_hal0(box: Box) -> None:
    box.run("stop_hal0_user_manager")
    # The whole sequence: the account check, then the one terminate-user for hal0;
    # no disable-linger, no signal, no other program.
    assert box.log() == ["getent passwd hal0", "loginctl terminate-user hal0"]


# -- an account named hal0 that is a person's ---------------------------------

_ACT = ("loginctl terminate-user", "loginctl disable-linger", "pgrep", "pkill")


def _person_run(tmp_path: Path, **kw: str | None) -> tuple[Box, subprocess.CompletedProcess[str]]:
    bx = Box(tmp_path, **kw)  # type: ignore[arg-type]
    (bx.root / "linger-hal0").write_text("", encoding="utf-8")
    bx.proc(7001, bx.uid, "their-editor", "immortal")
    return bx, bx.run("stop_hal0_user_manager\nsettle_hal0_processes\necho soft=${SOFT_FAILURES}")


@pytest.mark.parametrize(
    ("uid", "shell"),
    [
        ("1000", "/bin/bash"),  # an ordinary login account
        ("1000", "/usr/sbin/nologin"),  # a regular uid, even without a shell
        ("990", "/bin/bash"),  # a system uid but with a login shell
        ("990", ""),  # an empty shell field means /bin/sh
    ],
)
def test_a_persons_hal0_account_is_left_alone_with_one_warning(
    tmp_path: Path, uid: str, shell: str
) -> None:
    bx, res = _person_run(tmp_path, uid=uid, shell=shell)
    assert res.returncode == 0, res.stdout + res.stderr
    for prog in _ACT:
        assert bx.count(prog) == 0, (prog, bx.log())
    assert bx.procs_left() == [f"7001 {uid} their-editor immortal"]
    out = res.stdout + res.stderr
    assert out.count("looks like a person's account") == 1, out
    assert "soft=0" in out


@pytest.mark.parametrize(
    "shell", ["/usr/sbin/nologin", "/sbin/nologin", "/bin/false", "/usr/bin/false"]
)
def test_the_service_account_the_installer_creates_is_acted_on(tmp_path: Path, shell: str) -> None:
    """install.sh: useradd --system --shell /usr/sbin/nologin hal0 (a system uid)."""
    bx, res = _person_run(tmp_path, uid="999", shell=shell)
    assert bx.count("loginctl terminate-user hal0") == 1, bx.log()
    assert bx.count(f"pkill -TERM -U {bx.uid}") == 1
    assert "person" not in res.stdout + res.stderr


def test_uid_min_comes_from_login_defs_and_defaults_to_1000(tmp_path: Path) -> None:
    low, _ = _person_run(tmp_path / "a", uid="999", uid_min="500")
    assert low.count("pkill") == 0  # 999 is above this host's UID_MIN of 500
    unreadable, _ = _person_run(tmp_path / "b", uid="999", uid_min=None)
    assert unreadable.count("loginctl terminate-user hal0") == 1  # default 1000
    edge, _ = _person_run(tmp_path / "c", uid="1000", uid_min=None)
    assert edge.count("pkill") == 0


def test_a_uid_min_with_a_leading_zero_is_decimal_not_octal(tmp_path: Path) -> None:
    """`(( 999 < 0500 ))` reads 0500 as octal 320; the value is decimal."""
    bx, res = _person_run(tmp_path, uid="400", uid_min="0500")  # octal 0500 is 320
    assert bx.count("loginctl terminate-user hal0") == 1, res.stdout + res.stderr
    bx2, res = _person_run(tmp_path / "b", uid="500", uid_min="0800")  # not valid octal at all
    assert bx2.count("loginctl terminate-user hal0") == 1, res.stdout + res.stderr


def test_a_missing_getent_says_the_account_could_not_be_checked(tmp_path: Path) -> None:
    bx = Box(tmp_path)
    _exec(bx.bin / "getent", "exit 127")  # as if the program were not installed
    bx.proc(7001, bx.uid, "hal0-api", "immortal")
    res = bx.run("stop_hal0_user_manager\nsettle_hal0_processes")
    out = res.stdout + res.stderr
    assert "could not be checked" in out, out
    assert "person" not in out, out
    for prog in _ACT:
        assert bx.count(prog) == 0, (prog, bx.log())


def test_purge_does_not_call_an_unchecked_account_a_persons(tmp_path: Path) -> None:
    """With no getent the run says "could not be checked"; the account message
    that follows must not then claim it "does not look like" hal0's account."""
    bx = Box(tmp_path)
    _exec(bx.bin / "getent", "exit 127")
    res = bx.run("stop_hal0_user_manager\nremove_hal0_account")
    out = res.stdout + res.stderr
    assert out.count("could not be checked") == 1, out
    assert "does not look like" not in out, out
    assert "not confirmed as hal0's service account" in out, out
    assert "it and its group were kept" in out, out
    assert bx.count("userdel") == 0 and bx.count("groupdel") == 0, bx.log()


def test_the_account_check_does_not_gate_the_unit_stops(tmp_path: Path) -> None:
    bx = Box(tmp_path, uid="1000", shell="/bin/bash")
    bx.run("stop_hal0_units")
    assert bx.count("systemctl stop hal0-api") == 1


# -- step 2: userdel / groupdel -----------------------------------------------


def test_userdel_failure_names_the_blocking_processes(box: Box) -> None:
    box.proc(4242, _HAL0_UID, "hal0-api", "immortal")
    res = box.run(_TEARDOWN)
    out = res.stdout + res.stderr
    assert "4242" in out and "hal0-api" in out, out
    assert box.count("ps -U hal0 -o pid=,comm=") >= 1
    assert "Could not remove hal0 user" in out
    assert not res.stdout.endswith("soft=0\n")


@pytest.mark.parametrize(("uid", "shell"), [("1000", "/bin/bash"), ("990", "/bin/bash")])
def test_a_persons_hal0_account_is_not_deleted_by_purge(
    tmp_path: Path, uid: str, shell: str
) -> None:
    bx = Box(tmp_path, uid=uid, shell=shell)
    res = bx.run("remove_hal0_account\necho soft=${SOFT_FAILURES}")
    out = res.stdout + res.stderr
    assert res.returncode == 0, out
    assert bx.count("userdel") == 0 and bx.count("groupdel") == 0, bx.log()
    assert bx.userfile.exists()
    assert "looks like a person's account" in out and "kept" in out, out
    assert "soft=0" in out


def test_the_service_account_is_deleted_by_purge(box: Box) -> None:
    res = box.run("remove_hal0_account")
    assert res.returncode == 0, res.stdout + res.stderr
    assert box.count("userdel hal0") == 1 and box.count("groupdel hal0") == 1
    assert not box.userfile.exists()


def test_without_the_account_a_persons_group_named_hal0_is_kept(tmp_path: Path) -> None:
    """install.sh creates the group with `groupadd --system`: a gid at or above
    GID_MIN is a person's group that merely carries the name."""
    bx = Box(tmp_path, user=False, group=True, gid="1001")
    res = bx.run("remove_hal0_account\necho soft=${SOFT_FAILURES}")
    out = res.stdout + res.stderr
    assert res.returncode == 0, out
    assert bx.count("groupdel") == 0, bx.log()
    assert bx.groupfile.exists()
    assert "gid 1001" in out and "kept" in out, out
    assert "soft=0" in out


def test_without_the_account_a_system_group_named_hal0_is_removed(tmp_path: Path) -> None:
    bx = Box(tmp_path, user=False, group=True, gid="985")
    res = bx.run("remove_hal0_account")
    assert res.returncode == 0, res.stdout + res.stderr
    assert bx.count("groupdel hal0") == 1, bx.log()
    assert "Removed system group hal0" in res.stdout


@pytest.mark.parametrize("gid", ["0", "00"])
def test_a_group_named_hal0_with_gid_zero_is_kept(tmp_path: Path, gid: str) -> None:
    bx = Box(tmp_path, user=False, group=True, gid=gid)
    res = bx.run("remove_hal0_account")
    assert bx.count("groupdel") == 0, bx.log()
    assert "kept" in res.stdout + res.stderr


def test_gid_min_comes_from_login_defs_and_is_decimal(tmp_path: Path) -> None:
    low = Box(tmp_path / "a", user=False, group=True, gid="600", gid_min="0500")
    low.run("remove_hal0_account")
    assert low.count("groupdel") == 0, low.log()  # 600 is above this host's GID_MIN of 500
    ok = Box(tmp_path / "b", user=False, group=True, gid="400", gid_min="0500")
    ok.run("remove_hal0_account")
    assert ok.count("groupdel hal0") == 1, ok.log()  # octal 0500 would be 320


def test_a_group_that_is_not_the_accounts_primary_group_is_kept(tmp_path: Path) -> None:
    bx = Box(tmp_path, gid="985", primary_gid="990")
    res = bx.run("remove_hal0_account")
    out = res.stdout + res.stderr
    assert bx.count("userdel hal0") == 1, bx.log()
    assert bx.count("groupdel") == 0, bx.log()
    assert "primary group" in out and "kept" in out, out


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
    # Left behind by an interrupted `hal0 memory embedder switch` / `migrate fold-in`.
    (dropin / "zzzz-hal0-embedder-switch.conf").write_text("[Service]\n", encoding="utf-8")
    (dropin / "zzzz-hal0-memory-fold-in.conf").write_text("[Service]\n", encoding="utf-8")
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


def test_the_names_in_the_script_are_the_ones_hal0_writes() -> None:
    """The drop-in names are pinned to the modules that write them, and the
    hand-maintained cap drop-in is deliberately not in the list."""
    from hal0.memory import embedder_switch, extraction_env, fold_in

    text = _function("remove_hal0_leftovers")
    for name in (
        extraction_env.DROP_IN_PATH.name,
        extraction_env.SHOWCASE_DROP_IN_PATH.name,
        embedder_switch.ISOLATION_DROP_IN_NAME,
        fold_in.ISOLATION_DROP_IN_NAME,
    ):
        assert name in text, name
    assert "zz-h0-98-llm-global-cap.conf" not in text


# -- step 4: images -----------------------------------------------------------

_HAL0_IMAGE = "a" * 64
_OTHER_IMAGE = "b" * 64


def test_dangling_image_of_a_hal0_container_goes_and_another_programs_stays(box: Box) -> None:
    box.write(
        "containers",
        f"hal0-slot-chat {_HAL0_IMAGE[:12]}\nhal0-openwebui {'c' * 12}\nsomeone-elses-db {_OTHER_IMAGE[:12]}\n",
    )
    box.write("dangling", f"{_HAL0_IMAGE[:12]}\n{_OTHER_IMAGE[:12]}\n{'d' * 12}\n")
    res = box.run(
        "record_hal0_container_images\nremove_hal0_containers\nremove_dangling_hal0_images podman"
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert box.count("podman rm -f hal0-slot-chat") == 1
    assert box.count("podman rm -f someone-elses-db") == 0
    assert box.count(f"podman rmi {_HAL0_IMAGE[:12]}") == 1
    assert box.count(f"podman rmi {_OTHER_IMAGE[:12]}") == 0
    assert box.count(f"podman rmi {'d' * 12}") == 0
    assert not [line for line in box.log() if line.startswith("podman rmi -f")], box.log()


def test_full_sha256_ids_are_stripped_and_matched_against_short_ids(box: Box) -> None:
    """podman may print the full `sha256:<64>` id in `ps` and the short id in
    `images`, or the reverse: the prefix is stripped and either length matches."""
    full_hal0 = "1234abcd" * 8
    full_other = "fedc0987" * 8
    box.write(
        "containers",
        f"hal0-slot-chat sha256:{full_hal0}\nsomeone-elses-db sha256:{full_other}\n",
    )
    box.write("dangling", f"{full_hal0[:12]}\nsha256:{full_other}\n")
    res = box.run("record_hal0_container_images\nremove_dangling_hal0_images podman")
    assert res.returncode == 0, res.stdout + res.stderr
    assert box.count(f"podman rmi {full_hal0[:12]}") == 1  # short id, recorded full
    assert box.count("podman rmi") == 1, box.log()  # the other program's stays
    # And the reverse: recorded short, listed with the full sha256: form.
    box.write("containers", f"hal0-openwebui {full_hal0[:12]}\n")
    box.write("dangling", f"sha256:{full_hal0}\n")
    res = box.run("record_hal0_container_images\nremove_dangling_hal0_images podman")
    assert box.count(f"podman rmi {full_hal0}") == 1, box.log()


def test_docker_images_are_recorded_through_docker_inspect(box: Box) -> None:
    """docker's `ps` has no image-id field, so each container is inspected."""
    full = "5678abcd" * 8
    other = "0f0f0f0f" * 8
    _exec(
        box.bin / "docker",
        f'echo "docker $*" >> "{box.calls}"\n'
        'case "$1" in\n'
        "  ps) printf 'hal0-slot-chat\\nsomeone-elses-db\\n' ;;\n"
        '  inspect) case "$*" in\n'
        f"    *hal0-slot-chat) echo sha256:{full} ;;\n"
        f"    *) echo sha256:{other} ;;\n"
        "  esac ;;\n"
        f'  images) printf "{full[:12]}\\n{other[:12]}\\n" ;;\n'
        "esac\nexit 0",
    )
    # docker is logged as "docker ..." by the line above; the stub's basename is docker too.
    res = box.run(
        "record_hal0_container_images\nremove_hal0_containers\nremove_dangling_hal0_images docker"
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert box.count("docker inspect --format {{.Image}} hal0-slot-chat") == 1, box.log()
    assert box.count("docker inspect --format {{.Image}} someone-elses-db") == 0
    assert box.count("docker rm -f hal0-slot-chat") == 1
    assert box.count(f"docker rmi {full[:12]}") == 1
    assert box.count(f"docker rmi {other[:12]}") == 0
    assert box.count("docker rmi -f") == 0


def test_only_hal0s_own_container_names_count_as_hal0s(box: Box) -> None:
    """A person's container that merely has "comfyui" in its name is not hal0's:
    hal0's ComfyUI runs as hal0-slot-<token> (slots/naming.py slot_container_name)."""
    box.write(
        "containers",
        f"my-comfyui-test {_OTHER_IMAGE[:12]}\nhal0-slot-img {_HAL0_IMAGE[:12]}\n",
    )
    box.write("dangling", f"{_OTHER_IMAGE[:12]}\n{_HAL0_IMAGE[:12]}\n")
    res = box.run(
        "record_hal0_container_images\nremove_hal0_containers\nremove_dangling_hal0_images podman"
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert box.count("podman rm -f my-comfyui-test") == 0
    assert box.count("podman rm -f hal0-slot-img") == 1
    assert box.count(f"podman rmi {_OTHER_IMAGE[:12]}") == 0
    assert box.count(f"podman rmi {_HAL0_IMAGE[:12]}") == 1


def test_a_hal0_image_still_in_use_only_warns_whatever_its_tag(box: Box) -> None:
    box.write(
        "images",
        f"ghcr.io/hal0ai/hal0-toolbox-vulkan:<none> {'e' * 12}\n",
    )
    box.write("inuse", f"{'e' * 12}\n")
    res = box.run("remove_hal0_images podman\necho soft=${SOFT_FAILURES}")
    assert res.returncode == 0, res.stdout + res.stderr
    assert "soft=0" in res.stdout, res.stdout + res.stderr
    assert "still in use" in res.stdout + res.stderr


def test_a_hal0_image_a_foreign_container_still_uses_is_left(box: Box) -> None:
    box.write("containers", f"hal0-slot-chat {_HAL0_IMAGE[:12]}\n")
    box.write("dangling", f"{_HAL0_IMAGE[:12]}\n")
    box.write("inuse", f"{_HAL0_IMAGE[:12]}\n")
    res = box.run(
        "record_hal0_container_images\nremove_hal0_containers\n"
        "remove_dangling_hal0_images podman\necho soft=${SOFT_FAILURES}"
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "soft=0" in res.stdout
    assert _HAL0_IMAGE[:12] in res.stdout + res.stderr


def test_without_a_removed_container_no_dangling_image_is_touched(box: Box) -> None:
    box.write("dangling", f"{_OTHER_IMAGE[:12]}\n")
    res = box.run(
        "record_hal0_container_images\nremove_hal0_containers\nremove_dangling_hal0_images podman"
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert box.count("podman rmi") == 0


def test_the_image_is_recorded_before_the_units_stop_took_the_container_away(box: Box) -> None:
    """Slot containers go when their unit stops and Open WebUI runs with --rm, so
    by the time remove_hal0_containers runs there is nothing left to inspect."""
    box.write(
        "containers",
        f"hal0-slot-chat {_HAL0_IMAGE[:12]}\nhal0-openwebui {'c' * 12}\nsomeone-elses-db {_OTHER_IMAGE[:12]}\n",
    )
    box.write("dangling", f"{_HAL0_IMAGE[:12]}\n{_OTHER_IMAGE[:12]}\n{'c' * 12}\n")
    res = box.run(
        "record_hal0_container_images\n"
        f': > "{box.state / "containers"}"\n'  # the unit stop removed them
        "remove_hal0_containers\nremove_dangling_hal0_images podman"
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert box.count("podman rm -f") == 0
    assert box.count(f"podman rmi {_HAL0_IMAGE[:12]}") == 1
    assert box.count(f"podman rmi {'c' * 12}") == 1
    assert box.count(f"podman rmi {_OTHER_IMAGE[:12]}") == 0


def test_a_repo_none_line_of_a_hal0_image_is_removed_by_id_and_unforced(box: Box) -> None:
    """A digest-pinned pull lists as repo:<none>; `rmi repo:<none>` cannot work."""
    box.write(
        "images",
        f"ghcr.io/hal0ai/hal0-toolbox-vulkan:<none> {'e' * 12}\n"
        f"ghcr.io/hal0ai/hal0-toolbox-rocm:1.2 {'f' * 12}\n"
        f"docker.io/library/alpine:<none> {'9' * 12}\n"
        f"docker.io/library/alpine:latest {'8' * 12}\n",
    )
    res = box.run("remove_hal0_images podman\necho soft=${SOFT_FAILURES}")
    assert res.returncode == 0, res.stdout + res.stderr
    assert "soft=0" in res.stdout
    assert box.count(f"podman rmi {'e' * 12}") == 1
    assert box.count("podman rmi ghcr.io/hal0ai/hal0-toolbox-vulkan:<none>") == 0
    assert box.count("podman rmi ghcr.io/hal0ai/hal0-toolbox-rocm:1.2") == 1
    assert box.count(f"podman rmi {'9' * 12}") == 0  # another program's, not hal0's
    assert box.count("podman rmi docker.io") == 0
    assert box.count("podman rmi -f") == 0, box.log()


_OWUI_HAL0 = "1a" * 6
_OWUI_MINE = "2b" * 6
_LLAMA_HAL0 = "3c" * 6
_LLAMA_MINE = "4d" * 6


def test_other_projects_images_go_only_when_a_hal0_container_ran_them(box: Box) -> None:
    """Open WebUI, upstream llama.cpp and the halogen server are other projects'
    images: a person can have their own copy. Only the one a hal0 container ran
    (recorded in this run) goes; the person's stays, whatever its name."""
    box.write(
        "containers",
        f"hal0-openwebui {_OWUI_HAL0}\nhal0-slot-cuda {_LLAMA_HAL0}\nmy-webui {_OWUI_MINE}\n",
    )
    box.write(
        "images",
        f"ghcr.io/open-webui/open-webui:<none> {_OWUI_HAL0}\n"
        f"ghcr.io/open-webui/open-webui:main {_OWUI_MINE}\n"
        f"ghcr.io/ggml-org/llama.cpp:server-cuda {_LLAMA_HAL0}\n"
        f"ghcr.io/ggml-org/llama.cpp:server-cuda-b1 {_LLAMA_MINE}\n"
        f"ghcr.io/peonist-ai/halogen-flash-server:0.18.22 {'5e' * 6}\n"
        f"localhost/my-openwebui-build:dev {'6f' * 6}\n",
    )
    res = box.run("record_hal0_container_images\nremove_hal0_images podman")
    assert res.returncode == 0, res.stdout + res.stderr
    assert box.count(f"podman rmi {_OWUI_HAL0}") == 1, box.log()  # digest pull: by id
    assert box.count("podman rmi ghcr.io/ggml-org/llama.cpp:server-cuda") == 1
    removed = [line for line in box.log() if line.startswith("podman rmi")]
    assert len(removed) == 2, removed
    assert box.count("podman rmi -f") == 0


def test_without_a_record_only_hal0s_own_repository_is_removed(box: Box) -> None:
    box.write(
        "images",
        f"ghcr.io/hal0ai/hal0-runner-standard:1.2.3 {'7a' * 6}\n"
        f"ghcr.io/open-webui/open-webui:main {_OWUI_MINE}\n"
        f"ghcr.io/ggml-org/llama.cpp:server-cuda {_LLAMA_MINE}\n"
        f"ghcr.io/hal0ai-fork/hal0-runner-standard:1 {'8b' * 6}\n"
        f"docker.io/someone/hal0-toolbox-vulkan:1 {'9c' * 6}\n",
    )
    res = box.run("remove_hal0_images podman")
    assert res.returncode == 0, res.stdout + res.stderr
    removed = [line for line in box.log() if line.startswith("podman rmi")]
    assert removed == ["podman rmi ghcr.io/hal0ai/hal0-runner-standard:1.2.3"], removed


def test_a_tagged_hal0_image_in_use_is_reported_and_kept(box: Box) -> None:
    box.write("images", f"ghcr.io/hal0ai/hal0-runner-cpu:1.0 {'7a' * 6}\n")
    box.write("inuse", "ghcr.io/hal0ai/hal0-runner-cpu:1.0\n")
    res = box.run("remove_hal0_images podman\necho soft=${SOFT_FAILURES}")
    out = res.stdout + res.stderr
    assert "soft=0" in out and "still in use" in out, out
    assert box.count("podman rmi -f") == 0


# -- the order in the script itself -------------------------------------------


def test_script_order_stop_then_settle_then_delete_then_account() -> None:
    text = _UNINSTALL.read_text(encoding="utf-8")
    body = text[text.index("# ── Stop + disable units") :]
    calls = [
        body.index("\n    record_hal0_container_images\n"),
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
