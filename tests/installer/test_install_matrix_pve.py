"""Proxmox host library for the install matrix (scripts/install-matrix/lib).

Real bash under subprocess. Every call the library makes to the Proxmox host
goes through ``ssh``; these tests put a fake ``ssh`` first on PATH that records
its arguments and answers from canned output. No real host is ever contacted.
The pct/pveam/pvesm/pvesh names are stubbed to fail loudly, in case a code path
ever tried to run them locally.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import threading
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
PVE_SH = REPO / "scripts" / "install-matrix" / "lib" / "pve.sh"
HOST_DEVICES_SH = REPO / "scripts" / "install-matrix" / "lib" / "host-devices.sh"
PROXMOX_DIR = REPO / "scripts" / "proxmox-ve"
HELPER_CT_SH = PROXMOX_DIR / "ct" / "hal0.sh"
HELPER_INSTALL_SH = PROXMOX_DIR / "install" / "hal0-install.sh"
HELPER_NPU_SH = PROXMOX_DIR / "hal0-npu-passthrough"
HELPER_README = PROXMOX_DIR / "README.md"

FEATURES = "nesting=1,keyctl=1,fuse=1,mknod=1"

# What `pct config` really prints for a description (Proxmox VE 9.2): the
# spaces stay literal and the text ends in an encoded newline, `%0A`. That is
# the fake host's DEFAULT form; the other forms are tested on purpose.
NONCE = "0123456789abcdef"
DESC_REAL = "description: hal0-matrix run " + NONCE + "%0A\n"
# A guest of this harness, as the host shows it: tag, hostname, this run's description.
TAGGED_CONF = "hostname: hal0-mx-{vmid}\ntags: hal0-matrix\ncores: 2\n" + DESC_REAL
# The same guest with no description at all.
BARE_CONF = "hostname: hal0-mx-{vmid}\ntags: hal0-matrix\ncores: 2\n"
UNTAGGED_CONF = "hostname: hal0-mx-{vmid}\ncores: 2\n"
WRONG_HOST_CONF = "hostname: hal0\ntags: hal0-matrix\ncores: 2\n"
NONCE_CONF = TAGGED_CONF


# An action now arrives as `{ pct config V | grep ... ; } && <action>`. The fake
# runs the guard for real (real grep, a `pct` that prints the config the rules
# give for `pct config V`) and answers the action only when the guard passes.
GUARD_PREAMBLE = r"""
if [[ "$cmd" == "{ pct config "* ]]; then
  guard="${cmd%%; \} && *}; }"
  action="${cmd#*; \} && }"
  vm="${cmd#\{ pct config }"; vm="${vm%% *}"
  conf="$(bash "$0" "pct config $vm")" || exit 1
  GUARD="$guard" CONF="$conf" bash -c 'pct() { printf "%s\n" "$CONF"; }; export -f pct; exec bash -c "$GUARD"' || exit 1
  cmd="$action"
fi
"""

HANG = "__HANG__"  # a rule answering this never returns (until killed)


# Rule for every fake ssh in these tests: a test must stay harmless when the
# code under test is wrong, so the fake cuts its own output and never reads an endless source.
class Fake:
    """A fake ssh on PATH. ``rules`` is a list of (needle, stdout, rc); the first
    rule whose needle occurs in the command string answers. Unmatched commands
    exit 97 so a stray call is loud."""

    def __init__(self, tmp_path: Path):
        self.dir = tmp_path / "fake"
        self.dir.mkdir()
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        self.log = self.dir / "ssh.log"
        self.log.write_text("")
        self.rules: list[tuple[str, str, int]] = []
        self.stdin_dump = self.dir / "stdin.dump"
        ssh = self.bin / "ssh"
        ssh.write_text(
            "#!/usr/bin/env bash\n"
            f'printf "%s\\n" "$*" >> {shlex.quote(str(self.log))}\n'
            # the locale the call was made with, one line per call
            f'printf "%s\\n" "${{LC_ALL-unset}}" >> {shlex.quote(str(self.dir / "locale.log"))}\n'
            'has_n=0; for a in "$@"; do [[ "$a" == -n ]] && has_n=1; [[ "$a" == -- ]] && break; done\n'
            f'[[ "$has_n" == 1 ]] || cat > {shlex.quote(str(self.stdin_dump))}\n'
            'cmd="${*: -1}"\n'
            # Whatever the handler emits is cut at 1 MiB here, whatever the code
            # under test does: a wrong implementation must stay harmless.
            # (the cut sits inside the process, not in a pipe, so that killing
            # the fake on a deadline kills what is hanging, too)
            "exec > >(head -c 1048576) 2> >(head -c 1048576 >&2)\n"
            f'exec bash {shlex.quote(str(self.dir / "handler.sh"))} "$cmd"\n'
        )
        ssh.chmod(0o755)
        for name in ("pct", "pveam", "pvesm", "pvesh"):
            p = self.bin / name
            p.write_text(f"#!/bin/sh\necho 'real {name} called locally' >&2\nexit 98\n")
            p.chmod(0o755)
        self.write_handler()

    def rule(self, needle: str, stdout: str | bytes = "", rc: int = 0):
        self.rules.append((needle, stdout, rc))
        self.write_handler()

    def write_handler(self):
        lines = ["#!/usr/bin/env bash", 'cmd="$1"', GUARD_PREAMBLE]
        for i, (needle, out, rc) in enumerate(self.rules):
            f = self.dir / f"out{i}"
            f.write_bytes(out if isinstance(out, bytes) else out.encode())
            if out == HANG:
                lines.append(f'if [[ "$cmd" == *{shlex.quote(needle)}* ]]; then exec sleep 10; fi')
                continue
            lines.append(
                f'if [[ "$cmd" == *{shlex.quote(needle)}* ]]; then '
                f"cat {shlex.quote(str(f))}; exit {rc}; fi"
            )
        lines.append('echo "fake ssh: unexpected command: $cmd" >&2; exit 97')
        (self.dir / "handler.sh").write_text("\n".join(lines) + "\n")

    def calls(self) -> list[str]:
        return [x for x in self.log.read_text().splitlines() if x]

    def run(self, body: str, env: dict | None = None, strict: bool = False):
        pre = "set -euo pipefail\n" if strict else ""
        # The library needs the run's nonce for every guarded call; a test that
        # is about a missing or bad one sets CT_NONCE itself, after this line.
        script = f"{pre}source {shlex.quote(str(PVE_SH))}\nCT_NONCE={NONCE}\n{body}\n"
        full = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "HOME": str(self.dir),
            "HAL0_PVE": "testpve",
            "HAL0_MATRIX_DESTROY_SLEEP": "0",
            **(env or {}),
        }
        return subprocess.run(
            ["bash", "-c", script],
            env=full,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,  # a red test must fail, never hang
        )


@pytest.fixture
def fake(tmp_path):
    return Fake(tmp_path)


def _free(avail: int) -> str:
    return (
        "               total        used        free      shared  buff/cache   available\n"
        f"Mem:             125          20          60           1          45         {avail}\n"
        "Swap:              8           0           8\n"
    )


def _guests(*rows: tuple[int, str]) -> str:
    import json

    return json.dumps([{"vmid": v, "type": "lxc", "tags": t, "name": f"g{v}"} for v, t in rows])


def _owned_rules(fake: Fake, vmid: int, conf: str = TAGGED_CONF):
    fake.rule(f"pct config {vmid}", conf.format(vmid=vmid))


# --- the safety harness itself ---------------------------------------------


def test_fake_ssh_is_first_on_path(fake):
    r = fake.run("command -v ssh")
    assert r.stdout.strip() == str(fake.bin / "ssh")


def test_sourcing_sets_no_options_or_traps(fake):
    r = fake.run('echo "opts=$-"; trap -p; type ct_destroy >/dev/null && echo ok')
    assert "ok" in r.stdout
    opts = re.search(r"opts=(\S*)", r.stdout).group(1)
    assert "e" not in opts and "u" not in opts
    assert "trap --" not in r.stdout


# --- headroom ---------------------------------------------------------------


def test_headroom_refuses_below_floor(fake):
    fake.rule("free -g", _free(9))
    r = fake.run("pve_require_headroom 2>&1; echo rc=$?")
    assert "host has 9 GB available now, the floor is 12 GB" in r.stdout
    assert "rc=1" in r.stdout


def test_headroom_passes_at_floor(fake):
    fake.rule("free -g", _free(12))
    r = fake.run("pve_require_headroom; echo rc=$?")
    assert "rc=0" in r.stdout


def test_headroom_adds_the_containers_whole_memory_limit_to_the_floor(fake):
    fake.rule("free -g", _free(19))
    r = fake.run("pve_require_headroom none 8192 2>&1; echo rc=$?")
    assert "rc=1" in r.stdout
    assert (
        "host has 19 GB available now, the floor is 12 GB, "
        "the container's limit is 8 GB, so 20 GB are needed"
    ) in r.stdout
    assert not any("pct create" in c for c in fake.calls())


def test_headroom_passes_at_floor_plus_limit(fake):
    fake.rule("free -g", _free(20))
    r = fake.run("pve_require_headroom none 8192; echo rc=$?")
    assert "rc=0" in r.stdout


def test_headroom_rounds_the_limit_up_to_a_whole_gb(fake):
    fake.rule("free -g", _free(13))
    r = fake.run("pve_require_headroom none 1100 2>&1; echo rc=$?")  # 1.07 GB -> 2
    assert "need" in r.stdout and "14 GB are needed" in r.stdout and "rc=1" in r.stdout
    r = fake.run("pve_require_headroom none 1024 2>&1; echo rc=$?")  # exactly 1 GB
    assert "rc=0" in r.stdout


def test_headroom_gpu_floor_plus_the_gpu_shapes_memory(fake):
    _gpu_rules(fake, 37, (str(GIB), str(96 * GIB)))
    r = fake.run("pve_require_headroom gpu 32768 2>&1; echo rc=$?")
    assert "the floor is 22 GB" in r.stdout and "32 GB" in r.stdout
    assert "54 GB are needed" in r.stdout and "rc=1" in r.stdout


def test_headroom_need_prints_the_sum(fake):
    r = fake.run("pve_headroom_need none 8192; pve_headroom_need gpu 32768")
    assert r.stdout.split("\n")[:2] == ["20 12 8", "54 22 32"]
    bad = fake.run("pve_headroom_need none '1; id' 2>&1; echo rc=$?")
    assert "rc=1" in bad.stdout and "bad container memory" in bad.stdout


def test_headroom_rejects_a_bad_memory_figure(fake):
    fake.rule("free -g", _free(100))
    r = fake.run("pve_require_headroom none '1; id' 2>&1; echo rc=$?")
    assert "rc=1" in r.stdout and "bad container memory" in r.stdout


def test_headroom_refuses_when_host_unreadable(fake):
    fake.rule("free -g", "", 255)
    r = fake.run("pve_require_headroom 2>&1; echo rc=$?")
    assert "rc=1" in r.stdout


GIB = 1024**3


def _gpu_rules(fake, avail: int, *cards: tuple[str, str]):
    """One answer for the single read: free's table, then a `gpu USED TOTAL`
    line per card the host reports."""
    out = _free(avail) + "".join(f"gpu {u} {t}\n" for u, t in cards)
    fake.rule("free -g", out)


def test_headroom_prints_gpu_memory_when_reported(fake):
    _gpu_rules(fake, 30, (str(3 * GIB), str(96 * GIB)))
    r = fake.run("pve_require_headroom gpu 2>&1; echo rc=$?")
    assert "rc=0" in r.stdout
    assert "30 GB available" in r.stdout
    assert "gpu memory: 3 GB used of 96 GB" in r.stdout
    assert len(fake.calls()) == 1


def test_headroom_without_gpu_files_is_not_an_error(fake):
    fake.rule("free -g", _free(30))
    r = fake.run("pve_require_headroom gpu 2>&1; echo rc=$?")
    assert "rc=0" in r.stdout
    assert "gpu memory: not reported" in r.stdout


def test_gpu_shape_uses_the_higher_floor(fake):
    _gpu_rules(fake, 16, (str(GIB), str(96 * GIB)))
    ok = fake.run("pve_require_headroom none 2>&1; echo rc=$?")
    assert "rc=0" in ok.stdout
    for dev in ("gpu", "gpu+npu"):
        bad = fake.run(f"pve_require_headroom {dev} 2>&1; echo rc=$?")
        assert "rc=1" in bad.stdout
        assert "the floor is 22 GB" in bad.stdout and "16 GB available now" in bad.stdout
    assert not any("pct create" in c for c in fake.calls())


def test_floors_come_from_the_environment(fake):
    _gpu_rules(fake, 16)
    r = fake.run(
        "pve_require_headroom 2>&1; echo rc=$?",
        env={"HAL0_MATRIX_MIN_AVAILABLE_GB": "20"},
    )
    assert "the floor is 20 GB" in r.stdout and "rc=1" in r.stdout
    r = fake.run(
        "pve_require_headroom gpu 2>&1; echo rc=$?",
        env={"HAL0_MATRIX_MIN_AVAILABLE_GB_GPU": "15"},
    )
    assert "rc=0" in r.stdout
    r = fake.run(
        "pve_require_headroom gpu 2>&1; echo rc=$?",
        env={"HAL0_MATRIX_MIN_AVAILABLE_GB_GPU": "1; id"},
    )
    assert "rc=1" in r.stdout and "bad headroom floor" in r.stdout


def test_garbage_gpu_value_is_not_reported(fake):
    marker = fake.dir / "pwned"
    fake.rule(
        "free -g",
        _free(30)
        + f"gpu $(touch {marker}) 5\n"
        + "gpu 1;2 99999999999999999999999999\n"
        + "gpu -5 7\n",
    )
    r = fake.run("pve_require_headroom gpu 2>&1; echo rc=$?")
    assert "rc=0" in r.stdout
    assert "gpu memory: not reported" in r.stdout
    assert not marker.exists()


def test_headroom_sends_one_fixed_command(fake):
    _gpu_rules(fake, 30)
    fake.run("pve_require_headroom gpu", env={"HAL0_MATRIX_MIN_AVAILABLE_GB": "1"})
    fake.run("pve_require_headroom")
    first, second = fake.calls()[-2:]
    assert first == second
    assert "mem_info_gtt_used" in first and "mem_info_gtt_total" in first
    assert "$(" not in first.replace("$(cat", "")  # no value from the caller inside


def test_pve_run_passes_one_argument_with_batch_options(fake):
    fake.rule("echo hi", "hi\n")
    fake.run("pve_run 'echo hi; echo there'")
    fake.run("pve_run 'echo hi'")
    call = fake.calls()[-1]
    assert call == (
        "-n -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=15 "
        "-o ServerAliveCountMax=4 -- testpve echo hi"
    )


def test_pve_run_rejects_option_like_alias(fake):
    r = fake.run("pve_run 'echo hi'", env={"HAL0_PVE": "-oProxyCommand=id"})
    assert r.returncode == 1 and fake.calls() == []


def test_pve_run_leaves_callers_stdin_alone(fake):
    fake.rule("echo hi", "hi\n")
    r = fake.run(
        "printf 'a\\nb\\n' | while read -r x; do pve_run 'echo hi' >/dev/null; echo \"got $x\"; done"
    )
    assert r.stdout.split() == ["got", "a", "got", "b"]
    assert not fake.stdin_dump.exists() or fake.stdin_dump.read_bytes() == b""


# --- a create that may still be running ------------------------------------

PGREP_CMD = (
    "if pgrep -f '[p]ct create 172( |$)' >/dev/null 2>&1; then echo busy; else echo idle; fi"
)


def test_wait_create_done_asks_one_fixed_question(fake):
    fake.rule("pgrep -f", "idle\n")
    r = fake.run("ct_wait_create_done 172; echo rc=$?")
    assert "rc=0" in r.stdout
    assert fake.calls()[-1].endswith(f"-- testpve {PGREP_CMD}")


def test_wait_create_done_gives_up_after_its_bound(fake):
    fake.rule("pgrep -f", "busy\n")
    r = fake.run("ct_wait_create_done 172 1; echo rc=$?", env={"HAL0_MATRIX_POLL_SLEEP": "0"})
    assert "rc=1" in r.stdout and "still running" in r.stderr


def test_wait_create_done_does_not_take_a_dead_ssh_for_idle(fake):
    fake.rule("pgrep -f", "", 255)
    r = fake.run("ct_wait_create_done 172 1; echo rc=$?", env={"HAL0_MATRIX_POLL_SLEEP": "0"})
    assert "rc=1" in r.stdout


@pytest.mark.parametrize("bad", ["105", "17; id", "", "$(id)"])
def test_wait_create_done_refuses_a_bad_vmid_before_any_ssh(fake, bad):
    r = fake.run(f"ct_wait_create_done {shlex.quote(bad)} 1")
    assert r.returncode == 1 and fake.calls() == []


def test_lock_held_reads_the_lock_line(fake):
    fake.rule("pct config 172", "hostname: x\nlock: create\n")
    assert fake.run("ct_lock_held 172").returncode == 0


def test_lock_held_is_false_without_a_lock_line(fake):
    fake.rule("pct config 172", "hostname: x\ndescription: lock: not a real line\n")
    assert fake.run("ct_lock_held 172").returncode == 1


# --- deadlines --------------------------------------------------------------

TIMED_OUT = ("124", "137")  # timeout's status, or the KILL it sent


def _hangs_then_gives_up(fake, call, env_name, rules=()):
    for needle, out in rules:
        fake.rule(needle, out)
    started = __import__("time").monotonic()
    r = fake.run(f"{call}; echo rc=$?", env={env_name: "1"})
    took = __import__("time").monotonic() - started
    assert took < 20, f"the call was not cut off ({took:.0f}s)"
    return r


@pytest.mark.parametrize(
    "call,env_name,hang",
    [
        ("ct_exec 172 id", "HAL0_MATRIX_TIMEOUT_EXEC", "pct exec 172"),
        ("ct_start 172", "HAL0_MATRIX_TIMEOUT_START", "pct start 172"),
        ("ct_push 172 /etc/hostname /root/x", "HAL0_MATRIX_TIMEOUT_PULL", "pct exec 172"),
        ("ct_pull 172 /root/x /dev/null", "HAL0_MATRIX_TIMEOUT_PULL", "pct exec 172"),
    ],
)
def test_guest_calls_run_under_a_deadline(fake, tmp_path, call, env_name, hang):
    call = call.replace("/dev/null", str(tmp_path / "pulled"))
    _owned_rules(fake, 172)
    r = _hangs_then_gives_up(fake, call, env_name, [(hang, HANG)])
    assert re.search(r"rc=(124|137|1)\b", r.stdout), r.stdout
    assert "deadline" in r.stderr


def test_create_runs_under_a_deadline(fake):
    fake.rule("pvesm status --content rootdir", STORAGE)
    fake.rule("test -e /etc/pve/lxc/172.conf", "absent\n")
    r = _hangs_then_gives_up(
        fake,
        "ct_create 172 local:vztmpl/x.tar.zst 0 4 8192 40",
        "HAL0_MATRIX_TIMEOUT_CREATE",
        [("pct create", HANG)],
    )
    assert re.search(r"rc=(124|137)", r.stdout), r.stdout


def test_destroy_runs_under_a_deadline_and_reports_the_guest_still_there(fake):
    _owned_rules(fake, 172)
    fake.rule("test -e /etc/pve/lxc/172.conf", "present\n")
    r = _hangs_then_gives_up(
        fake, "ct_destroy 172 $CT_NONCE", "HAL0_MATRIX_TIMEOUT_DESTROY", [("pct destroy 172", HANG)]
    )
    assert "rc=1" in r.stdout and "still present" in r.stderr


def test_a_bad_deadline_variable_falls_back_to_the_default(fake):
    fake.rule("echo hi", "hi\n")
    r = fake.run("pve_run 'echo hi'", env={"HAL0_MATRIX_TIMEOUT_READ": "1; id"})
    assert r.stdout.strip() == "hi"


# --- template and storage ---------------------------------------------------

TEMPLATES = (
    "NAME                                                         SIZE\n"
    "local:vztmpl/ubuntu-24.04-standard_24.04-2_amd64.tar.zst     130.00MB\n"
    "local:vztmpl/debian-12-standard_12.7-1_amd64.tar.zst         120.00MB\n"
    "local:vztmpl/ubuntu-26.04-standard_26.04-1_amd64.tar.zst     140.00MB\n"
)


def test_template_single_match(fake):
    fake.rule("pveam list local", TEMPLATES)
    r = fake.run("pve_template_volid debian-12")
    assert r.returncode == 0
    assert r.stdout.strip() == "local:vztmpl/debian-12-standard_12.7-1_amd64.tar.zst"


def test_template_no_match_lists_available(fake):
    fake.rule("pveam list local", TEMPLATES)
    r = fake.run("pve_template_volid fedora")
    assert r.returncode == 1
    assert r.stdout == ""
    assert "debian-12-standard" in r.stderr and "ubuntu-24.04" in r.stderr


def test_template_several_matches_refused(fake):
    fake.rule("pveam list local", TEMPLATES)
    r = fake.run("pve_template_volid ubuntu")
    assert r.returncode == 1
    assert "ubuntu-24.04" in r.stderr and "ubuntu-26.04" in r.stderr


def test_template_rejects_hostile_pattern(fake):
    r = fake.run("pve_template_volid 'x; rm -rf /'")
    assert r.returncode == 1
    assert fake.calls() == []


STORAGE = (
    "Name         Type     Status           Total       Used  Available        %\n"
    "local         dir     active       100000000   10000000   90000000   10.00%\n"
    "tank      zfspool     active       500000000   10000000  490000000    2.00%\n"
)


def test_storage_env_wins(fake):
    r = fake.run("pve_storage", env={"HAL0_MATRIX_STORAGE": "mystore"})
    assert r.stdout.strip() == "mystore" and fake.calls() == []  # no size to check


def test_storage_first_active_rootdir(fake):
    fake.rule("pvesm status --content rootdir", STORAGE)
    r = fake.run("pve_storage")
    assert r.stdout.strip() == "local"


def test_storage_skips_inactive(fake):
    fake.rule(
        "pvesm status --content rootdir",
        STORAGE.replace("local         dir     active", "local         dir   disabled"),
    )
    assert fake.run("pve_storage").stdout.strip() == "tank"


def test_storage_checked_prints_name_and_free_space(fake):
    fake.rule("pvesm status --content rootdir", STORAGE)
    r = fake.run("pve_storage 60")
    assert r.returncode == 0 and r.stdout.strip() == "local"
    assert "storage local: 85 GB free, need 70" in r.stderr


def test_storage_refuses_below_disk_plus_ten(fake):
    fake.rule("pvesm status --content rootdir", STORAGE)
    r = fake.run("pve_storage 76 2>&1; echo rc=$?")  # 85 free, 86 needed
    assert "rc=1" in r.stdout and "need 86" in r.stdout
    ok = fake.run("pve_storage 75; echo rc=$?")
    assert ok.returncode == 0 and "rc=0" in ok.stdout


def test_storage_from_env_is_checked_too(fake):
    fake.rule("pvesm status --content rootdir", STORAGE)
    ok = fake.run("pve_storage 60", env={"HAL0_MATRIX_STORAGE": "tank"})
    assert ok.stdout.strip() == "tank" and "storage tank: 467 GB free" in ok.stderr
    low = fake.run("pve_storage 500; echo rc=$?", env={"HAL0_MATRIX_STORAGE": "tank"})
    assert "rc=1" in low.stdout and low.stdout.strip().splitlines()[0] != "tank"


def test_storage_from_env_must_be_listed_and_active(fake):
    fake.rule(
        "pvesm status --content rootdir",
        STORAGE.replace("tank      zfspool     active", "tank      zfspool   disabled"),
    )
    for name in ("nowhere", "tank"):
        r = fake.run("pve_storage 10; echo rc=$?", env={"HAL0_MATRIX_STORAGE": name})
        assert "rc=1" in r.stdout


@pytest.mark.parametrize("avail", ["-", "1;2", "x", ""])
def test_storage_with_unreadable_free_space_is_refused(fake, avail):
    fake.rule(
        "pvesm status --content rootdir",
        f"Name Type Status Total Used Available %\nlocal dir active 100000000 1 {avail} 1.00%\n",
    )
    r = fake.run("pve_storage 10; echo rc=$?")
    assert "rc=1" in r.stdout


def test_create_checks_the_storage_space_too(fake):
    fake.rule("pvesm status --content rootdir", STORAGE)
    fake.rule("test -e /etc/pve/lxc/172.conf", "absent\n")
    r = fake.run("ct_create 172 local:vztmpl/x.tar.zst 0 4 8192 80")  # 85 free, 90 needed
    assert r.returncode == 90
    assert [c for c in fake.calls() if "pct create" in c] == []


def test_storage_rejects_hostile_env(fake):
    r = fake.run("pve_storage", env={"HAL0_MATRIX_STORAGE": "a;b"})
    assert r.returncode == 1


# --- vmid choice ------------------------------------------------------------


def test_pick_vmid_ignores_guests_outside_the_range(fake):
    fake.rule("pvesh get /cluster/resources", _guests((105, ""), (190, "other"), (169, "")))
    r = fake.run("pve_pick_vmid")
    assert r.returncode == 0 and r.stdout.strip() == "170"


@pytest.mark.parametrize("tags", ["", "other", "a;b"])
def test_pick_vmid_refuses_any_guest_inside_the_range(fake, tags):
    """Tagged or not: a guest in the range may be a run's container that has
    no tag yet, or somebody else's. The message names it."""
    fake.rule("pvesh get /cluster/resources", _guests((105, ""), (171, tags)))
    r = fake.run("pve_pick_vmid")
    assert r.returncode == 1
    assert r.stdout == ""
    assert "a guest already exists inside the harness range 170-177: 171" in r.stderr


def test_pick_vmid_refuses_when_matrix_guest_present(fake):
    fake.rule("pvesh get /cluster/resources", _guests((105, ""), (175, "x;hal0-matrix")))
    r = fake.run("pve_pick_vmid")
    assert r.returncode == 1
    assert r.stdout == ""
    assert "another matrix container is present: 175" in r.stderr


def test_pick_vmid_range_full(fake):
    fake.rule("pvesh get /cluster/resources", _guests((170, ""), (171, "")))
    r = fake.run(
        "pve_pick_vmid", env={"HAL0_MATRIX_VMID_MIN": "170", "HAL0_MATRIX_VMID_MAX": "171"}
    )
    assert r.returncode == 1 and r.stdout == ""


# --- the ownership test travels with the action (one remote command) -------

ACTIONS = [
    ("ct_start 172", "pct start 172"),
    (
        "ct_exec 172 'id'",
        "pct exec 172 -- env LC_ALL=C.UTF-8 LANG=C.UTF-8 PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin bash -c",
    ),
    (
        "ct_push 172 /etc/hostname /root/x",
        "pct exec 172 -- env LC_ALL=C.UTF-8 LANG=C.UTF-8 PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin bash -c",
    ),
    (
        "ct_pull 172 /root/x {tmp}",
        "pct exec 172 -- env LC_ALL=C.UTF-8 LANG=C.UTF-8 PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin bash -c",
    ),
    ("ct_forward_devices 172 1 gpu '/dev/dri/renderD128 render'", "pct set 172"),
    ("ct_destroy 172 $CT_NONCE", "pct destroy 172 --force --purge"),
]
GUARD_HOST = "pct config 172 | grep -q '^hostname: hal0-mx-172$'"
GUARD_TAG = "pct config 172 | grep -Eq '^tags: ([^;,]*[;,])*hal0-matrix([;,].*)?$'"


@pytest.mark.parametrize("call,marker", ACTIONS)
def test_every_state_changing_call_carries_the_ownership_test(fake, tmp_path, call, marker):
    _owned_rules(fake, 172)
    fake.rule(r"getent\ group\ render", "render:x:101:\n")
    fake.rule("pct exec 172", "")
    fake.rule("pct start 172", "")
    fake.rule("pct set 172", "")
    fake.rule("pct reboot 172", "")
    fake.rule("/etc/pve/lxc/172.conf", "")
    fake.rule("pct destroy 172", "")
    fake.run(call.format(tmp=tmp_path / "out"))
    acting = [c for c in fake.calls() if marker in c]
    assert acting, fake.calls()
    one = acting[0]
    assert GUARD_HOST in one and GUARD_TAG in one
    assert one.index(GUARD_HOST) < one.index(marker)
    assert "; } && " in one[: one.index(marker)]


def test_the_guard_comes_before_the_pkill_of_a_destroy(fake):
    _owned_rules(fake, 172)
    fake.rule("pct destroy 172", "")
    fake.rule("test -e /etc/pve/lxc/172.conf", "absent\n")
    fake.run("ct_destroy 172 $CT_NONCE")
    call = next(c for c in fake.calls() if "pkill" in c)
    assert call.index(GUARD_TAG) < call.index("pkill")
    assert "{ pkill" in call  # the whole sequence sits behind the guard


def test_the_guard_decides_in_the_same_command_when_the_config_changes_under_us(fake):
    """The separate check passes, then the guest's config changes: the action
    must not run, because the guard that travels with it sees the new config."""
    log = fake.dir / "executed.log"
    conf_ok = shlex.quote(TAGGED_CONF.format(vmid=172))
    conf_bad = shlex.quote(WRONG_HOST_CONF)
    (fake.dir / "handler.sh").write_text(
        "#!/usr/bin/env bash\n"
        'cmd="$1"\n'
        f'if [[ "$cmd" == "pct config 172" ]]; then printf "%s" {conf_ok}; exit 0; fi\n'
        + GUARD_PREAMBLE.replace(
            'conf="$(bash "$0" "pct config $vm")" || exit 1', f"conf={conf_bad}"
        )
        + f'echo "ran: $cmd" >> {shlex.quote(str(log))}; exit 0\n'
    )
    for call in ("ct_start 172", "ct_exec 172 id", "ct_destroy 172 $CT_NONCE"):
        r = fake.run(call)
        assert r.returncode != 0, call
    ran = log.read_text() if log.exists() else ""
    # only the harmless presence read may have run; no action did
    assert not re.search(r"pct (start|exec|destroy)|pkill", ran), ran


def _with_desc(text: str, vmid: int = 172) -> str:
    """A harness guest whose description line carries exactly ``text``."""
    return BARE_CONF.format(vmid=vmid) + "description: " + text + "\n"


def _guard_verdict(fake, vmid, conf, nonce=NONCE):
    """Run the guard text itself, with a `pct` that prints `conf`."""
    script = (
        f'g="$(ct_guard {vmid} {nonce})"\n'
        f"export CONF={shlex.quote(conf)}\n"
        "pct() { printf '%s\\n' \"$CONF\"; }\n"
        "export -f pct\n"
        'bash -c "${g}true"; echo rc=$?\n'
    )
    return "rc=0" in fake.run(script).stdout


@pytest.mark.parametrize(
    "conf,vmid,nonce,expected",
    [
        (TAGGED_CONF.format(vmid=172), 172, NONCE, True),
        (UNTAGGED_CONF.format(vmid=172), 172, NONCE, False),
        (WRONG_HOST_CONF, 172, NONCE, False),
        ("hostname: hal0-mx-173\ntags: hal0-matrix\n", 172, NONCE, False),
        ("hostname: hal0-mx-172x\ntags: hal0-matrix\n", 172, NONCE, False),
        ("hostname: hal0-mx-172\ntags: a;hal0-matrix\n" + DESC_REAL, 172, NONCE, True),
        ("hostname: hal0-mx-172\ntags: hal0-matrix,b\n" + DESC_REAL, 172, NONCE, True),
        ("hostname: hal0-mx-172\ntags: hal0-matrix-old;x\n", 172, NONCE, False),
        ("hostname: hal0-mx-172\ntags: xhal0-matrix\n", 172, NONCE, False),
        (NONCE_CONF.format(vmid=172), 172, NONCE, True),
        (BARE_CONF.format(vmid=172), 172, NONCE, False),
        (_with_desc("hal0-matrix run ffffffffffffffff%0A"), 172, NONCE, False),
        (_with_desc("hal0-matrix run " + NONCE), 172, NONCE, True),  # no suffix
        (_with_desc("hal0-matrix%20run%20" + NONCE), 172, NONCE, True),  # %20, no suffix
        (_with_desc("hal0-matrix%20run%20" + NONCE + "%0A"), 172, NONCE, True),  # %20 and suffix
        (_with_desc("hal0-matrix run " + NONCE + "0%0A"), 172, NONCE, False),
        (_with_desc("hal0-matrix run " + NONCE + "0"), 172, NONCE, False),
        (_with_desc("hal0-matrix run " + NONCE + "%0A%0A"), 172, NONCE, False),
        (_with_desc("hal0-matrix run " + NONCE + "%0Ax"), 172, NONCE, False),
        (_with_desc("hal0-matrix run " + NONCE + " %0A"), 172, NONCE, False),
        (_with_desc("hal0-matrix run " + NONCE + " "), 172, NONCE, False),
        (_with_desc("note hal0-matrix run " + NONCE + "%0A"), 172, NONCE, False),
        (_with_desc("hal0-matrix run " + NONCE + "%0Anote"), 172, NONCE, False),
        (_with_desc("hal0-matrix run " + NONCE.upper() + "%0A"), 172, NONCE, False),
        (_with_desc("hal0-matrix run 0123456789abcde%0A"), 172, NONCE, False),
    ],
)
def test_the_guard_text_accepts_only_what_ct_owned_accepts(fake, conf, vmid, nonce, expected):
    assert _guard_verdict(fake, vmid, conf, nonce) is expected


# One parser: the local read (ct_owned, ct_mark_state) and the remote guard give
# the same answer for every form of the description line.
DESC_FORMS = [
    ("hal0-matrix run " + NONCE + "%0A", True),
    ("hal0-matrix run " + NONCE, True),
    ("hal0-matrix%20run%20" + NONCE + "%0A", True),
    ("hal0-matrix%20run%20" + NONCE, True),
    ("hal0-matrix run " + NONCE + "%0A%0A", False),
    ("hal0-matrix run " + NONCE + "%0Ax", False),
    ("hal0-matrix run " + NONCE + " ", False),
    ("x hal0-matrix run " + NONCE + "%0A", False),
    ("hal0-matrix run " + NONCE + "0%0A", False),
]


@pytest.mark.parametrize("text,expected", DESC_FORMS)
def test_ct_owned_reads_the_description_the_way_the_guard_does(fake, text, expected):
    _owned_rules(fake, 172, _with_desc(text))
    assert (fake.run(f"ct_owned 172 {NONCE}").returncode == 0) is expected
    assert _guard_verdict(fake, 172, _with_desc(text), NONCE) is expected


@pytest.mark.parametrize("text,expected", DESC_FORMS)
def test_mark_state_reads_the_real_form(fake, text, expected):
    _owned_rules(fake, 172, _with_desc(text))
    got = fake.run(f"ct_mark_state 172 {NONCE}").stdout.strip()
    assert got == ("mine" if expected else "unknown")


@pytest.mark.parametrize(
    "text",
    ["hal0-matrix run ffffffffffffffff%0A", "hal0-matrix%20run%20ffffffffffffffff"],
)
def test_mark_state_names_another_runs_nonce_in_the_real_form(fake, text):
    _owned_rules(fake, 172, _with_desc(text))
    assert fake.run(f"ct_mark_state 172 {NONCE}").stdout.strip() == "other"


# --- the range is sanity-checked ---------------------------------------------

BAD_RANGES = [
    ("1", "999999999"),
    ("99", "120"),
    ("170", "234"),  # 65 VMIDs
    ("189", "170"),
    ("a", "b"),
    ("0170", "180"),
    ("170", "18 9"),
]


@pytest.mark.parametrize("lo,hi", BAD_RANGES)
def test_a_silly_range_refuses_everything_before_any_ssh(fake, lo, hi):
    env = {"HAL0_MATRIX_VMID_MIN": lo, "HAL0_MATRIX_VMID_MAX": hi}
    for call in (
        "ct_destroy 175 $CT_NONCE",
        "ct_start 175",
        "ct_exec 175 id",
        "ct_owned 175 $CT_NONCE",
        "pve_pick_vmid",
        "ct_create 175 local:vztmpl/x.tar.zst 1 4 8192 40",
    ):
        r = fake.run(call, env=env)
        assert r.returncode in (1, 90), (call, r.stderr)
    assert fake.calls() == []


def test_pick_vmid_names_the_bad_range(fake):
    r = fake.run(
        "pve_pick_vmid",
        env={"HAL0_MATRIX_VMID_MIN": "1", "HAL0_MATRIX_VMID_MAX": "999999999"},
    )
    assert "bad VMID range 1-999999999" in r.stderr


@pytest.mark.parametrize("lo,hi", [("100", "163"), ("170", "233"), ("170", "170"), ("200", "250")])
def test_a_sane_range_is_accepted(fake, lo, hi):
    env = {"HAL0_MATRIX_VMID_MIN": lo, "HAL0_MATRIX_VMID_MAX": hi}
    assert fake.run(f"_pve_in_range {lo}", env=env).returncode == 0
    assert fake.run(f"_pve_in_range {hi}", env=env).returncode == 0
    assert fake.run("pve_check_range", env=env).returncode == 0


# --- ownership guard --------------------------------------------------------


def _destroy_calls(fake):
    return [c for c in fake.calls() if "destroy" in c]


def test_destroy_refuses_out_of_range(fake):
    _owned_rules(fake, 105)
    r = fake.run("ct_destroy 105 $CT_NONCE")
    assert r.returncode == 1
    assert _destroy_calls(fake) == []


def test_destroy_refuses_untagged_in_range(fake):
    _owned_rules(fake, 171, UNTAGGED_CONF)
    r = fake.run("ct_destroy 171 $CT_NONCE")
    assert r.returncode == 1
    assert _destroy_calls(fake) == []


def test_destroy_refuses_wrong_hostname(fake):
    _owned_rules(fake, 171, WRONG_HOST_CONF)
    r = fake.run("ct_destroy 171 $CT_NONCE")
    assert r.returncode == 1
    assert _destroy_calls(fake) == []


def test_destroy_refuses_when_config_unreadable(fake):
    fake.rule("pct config 171", "", 255)
    r = fake.run("ct_destroy 171 $CT_NONCE")
    assert r.returncode == 1
    assert _destroy_calls(fake) == []


def test_tag_must_match_exactly(fake):
    _owned_rules(fake, 171, "hostname: hal0-mx-171\ntags: hal0-matrix-old;x\n")
    assert fake.run("ct_owned 171 $CT_NONCE").returncode == 1


def test_tag_among_several_is_owned(fake):
    _owned_rules(fake, 171, "hostname: hal0-mx-171\ntags: a;hal0-matrix\n" + DESC_REAL)
    assert fake.run("ct_owned 171 $CT_NONCE").returncode == 0


@pytest.mark.parametrize(
    "bad", ["170; rm -rf /", "170 171", "$(id)", "", "-1", "17a", "0170", "1" * 12]
)
def test_destroy_refuses_hostile_vmid_before_any_ssh(fake, bad):
    r = fake.run(f"ct_destroy {shlex.quote(bad)}")
    assert r.returncode == 1
    assert fake.calls() == []


def test_destroy_owned_calls_destroy_and_verifies(fake):
    _owned_rules(fake, 172)
    fake.rule("pct destroy 172 --force --purge", "")
    fake.rule("test -e /etc/pve/lxc/172.conf", "absent\n")
    r = fake.run("ct_destroy 172 $CT_NONCE; echo rc=$?")
    assert "rc=0" in r.stdout
    calls = fake.calls()
    kill = [c for c in calls if "pkill" in c]
    assert kill and "[l]xc-start -F -n 172" in kill[0]
    assert "rm -f /run/lock/lxc/pve-config-172.lock" in kill[0]
    assert "pct destroy 172 --force --purge" in kill[0]
    assert "test -e /etc/pve/lxc/172.conf" in calls[-1]


def test_destroy_returns_1_when_guest_still_there(fake):
    _owned_rules(fake, 172)
    fake.rule("pct destroy 172", "")
    fake.rule("test -e /etc/pve/lxc/172.conf", "present\n")
    r = fake.run("ct_destroy 172 $CT_NONCE; echo rc=$?")
    assert "rc=1" in r.stdout
    assert len([c for c in fake.calls() if "pct destroy" in c]) == 2


def test_destroy_does_not_trust_a_dead_ssh_as_gone(fake):
    _owned_rules(fake, 172)
    fake.rule("pct destroy 172", "")
    fake.rule("test -e /etc/pve/lxc/172.conf", "", 255)
    r = fake.run("ct_destroy 172 $CT_NONCE; echo rc=$?")
    assert "rc=1" in r.stdout


@pytest.mark.parametrize(
    "call",
    [
        "ct_exec {v} 'id'",
        "ct_start {v}",
        "ct_push {v} /etc/hostname /tmp/x",
        "ct_pull {v} /tmp/x /dev/null",
        "ct_forward_devices {v} 1 gpu '/dev/dri/renderD128 render'",
    ],
)
@pytest.mark.parametrize("conf", [UNTAGGED_CONF, WRONG_HOST_CONF])
def test_guest_actions_refuse_unowned(fake, call, conf):
    _owned_rules(fake, 171, conf)
    r = fake.run(call.format(v=171))
    assert r.returncode == 1
    assert [c for c in fake.calls() if "pct config" not in c] == []


@pytest.mark.parametrize(
    "call",
    [
        "ct_exec 105 id",
        "ct_start 105",
        "ct_forward_devices 105 1 gpu '/dev/dri/renderD128 render'",
        "ct_destroy 105 $CT_NONCE",
    ],
)
def test_guest_actions_refuse_out_of_range_without_ssh(fake, call):
    r = fake.run(call)
    assert r.returncode == 1
    assert fake.calls() == []


# --- create -----------------------------------------------------------------


def _create(fake, tail="", env=None):
    fake.rule("pvesm status --content rootdir", STORAGE)
    fake.rule("pct create", "")
    fake.rule("test -e /etc/pve/lxc/172.conf", "absent\n")
    return fake.run(
        "ct_create 172 local:vztmpl/ubuntu-26.04-standard_26.04-1_amd64.tar.zst 0 4 8192 40 "
        + tail,
        env=env,
    )


def test_create_mirrors_proxmox_script_features(fake):
    r = _create(fake)
    assert r.returncode == 0, r.stderr
    call = next(c for c in fake.calls() if "pct create" in c)
    assert FEATURES in call
    assert "--tags hal0-matrix" in call
    assert "--hostname hal0-mx-172" in call
    assert "--swap 0" in call and "--cores 4 --memory 8192" in call and "--onboot 0" in call
    assert "--net0 name=eth0,bridge=vmbr0,ip=dhcp" in call
    assert "--rootfs local:40" in call
    assert "--unprivileged 0" in call
    # The devices are not in the create: the gid a node must carry is the
    # container's own, and it cannot be known before the container exists.
    assert "--dev" not in call, call


def test_create_uses_bridge_env(fake):
    _create(fake, env={"HAL0_MATRIX_BRIDGE": "vmbr9"})
    call = next(c for c in fake.calls() if "pct create" in c)
    assert "bridge=vmbr9" in call


# Documentation addresses only (RFC 5737 and RFC 3849): no real address is in the repository.
NS = "192.0.2.53 2001:db8::53"


def test_create_passes_the_nameserver_quoted_when_one_is_set(fake):
    r = _create(fake, env={"HAL0_MATRIX_NAMESERVER": NS})
    assert r.returncode == 0, r.stderr
    call = next(c for c in fake.calls() if "pct create" in c)
    tokens = shlex.split(call)
    # pct(1) takes --nameserver as a comma-separated list: one argument, no spaces
    assert tokens[tokens.index("--nameserver") + 1] == "192.0.2.53,2001:db8::53"
    assert "--nameserver 192.0.2.53,2001:db8::53 " in call, "one plain word, like the others"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("192.0.2.53", "192.0.2.53"),
        ("192.0.2.53 2001:db8::53", "192.0.2.53,2001:db8::53"),
        ("192.0.2.53 2001:db8::53 192.0.2.54", "192.0.2.53,2001:db8::53,192.0.2.54"),
    ],
)
def test_create_sends_the_nameservers_to_pct_as_one_comma_joined_argument(fake, value, expected):
    r = _create(fake, env={"HAL0_MATRIX_NAMESERVER": value})
    assert r.returncode == 0, r.stderr
    tokens = shlex.split(next(c for c in fake.calls() if "pct create" in c))
    assert tokens.count("--nameserver") == 1
    assert tokens[tokens.index("--nameserver") + 1] == expected


@pytest.mark.parametrize("value", [None, ""])
def test_create_passes_no_nameserver_when_unset_or_empty(fake, value):
    env = {} if value is None else {"HAL0_MATRIX_NAMESERVER": value}
    r = _create(fake, env=env)
    assert r.returncode == 0, r.stderr
    assert "--nameserver" not in next(c for c in fake.calls() if "pct create" in c)


def test_create_takes_up_to_three_addresses_written_with_extra_spaces(fake):
    r = _create(fake, env={"HAL0_MATRIX_NAMESERVER": "192.0.2.53   2001:db8::53 192.0.2.54"})
    assert r.returncode == 0, r.stderr
    tokens = shlex.split(next(c for c in fake.calls() if "pct create" in c))
    assert tokens[tokens.index("--nameserver") + 1] == "192.0.2.53,2001:db8::53,192.0.2.54"


@pytest.mark.parametrize(
    "value",
    [
        "192.0.2.53; id",
        "192.0.2.53 $(id)",
        "`id`",
        "192.0.2.256",
        "192.0.2",
        "192.0.2.53/24",
        "dns.example",
        "2001:db8::53::1",
        "2001:db8::53%eth0",
        "abcd",
        "192.0.2.1 192.0.2.2 192.0.2.3 192.0.2.4",
        "192.0.2.53\n192.0.2.54",
        "192.0.2.53\t192.0.2.54",
        " ",
        "--help",
    ],
)
def test_create_refuses_a_bad_nameserver_before_sending_anything(fake, value):
    r = fake.run(
        "ct_create 172 local:vztmpl/x.tar.zst 0 4 8192 40",
        env={"HAL0_MATRIX_NAMESERVER": value},
    )
    assert r.returncode == 90
    assert "HAL0_MATRIX_NAMESERVER" in r.stderr
    assert fake.calls() == []


def test_the_nameserver_check_prints_the_checked_list(fake):
    r = fake.run("pve_nameserver", env={"HAL0_MATRIX_NAMESERVER": NS})
    assert r.stdout == NS + "\n" and r.returncode == 0
    r = fake.run("pve_nameserver; echo rc=$?")
    assert r.stdout == "rc=0\n"


@pytest.mark.parametrize(
    "args",
    [
        "190 local:vztmpl/x.tar.zst 0 4 8192 40",
        "105 local:vztmpl/x.tar.zst 0 4 8192 40",
        "172 'local:vztmpl/x;id' 0 4 8192 40",
        "172 local:vztmpl/x.tar.zst 2 4 8192 40",
        "172 local:vztmpl/x.tar.zst 0 4x 8192 40",
        "172 local:vztmpl/x.tar.zst 0 4 8192 40 '/dev/kfd; id'",
        "172 local:vztmpl/x.tar.zst 0 4 8192 40 /etc/passwd",
        "172 local:vztmpl/x.tar.zst 0 4 8192 40 '/dev/dri/../../etc/x'",
    ],
)
def test_create_refuses_bad_arguments(fake, args):
    fake.rule("pvesm status --content rootdir", STORAGE)
    r = fake.run(f"ct_create {args}")
    assert r.returncode == 90  # refused: nothing was created
    assert [c for c in fake.calls() if "pct create" in c] == []


def test_create_refuses_an_existing_vmid(fake):
    fake.rule("pvesm status --content rootdir", STORAGE)
    fake.rule("test -e /etc/pve/lxc/172.conf", "present\n")
    r = fake.run("ct_create 172 local:vztmpl/x.tar.zst 0 4 8192 40")
    assert r.returncode == 90  # refused: nothing was created
    assert [c for c in fake.calls() if "pct create" in c] == []


def test_create_refuses_when_presence_is_unknown(fake):
    fake.rule("pvesm status --content rootdir", STORAGE)
    fake.rule("test -e /etc/pve/lxc/172.conf", "", 255)
    r = fake.run("ct_create 172 local:vztmpl/x.tar.zst 0 4 8192 40")
    assert r.returncode == 90
    assert [c for c in fake.calls() if "pct create" in c] == []


def test_create_writes_the_run_nonce_into_the_description(fake):
    fake.rule("pvesm status --content rootdir", STORAGE)
    fake.rule("test -e /etc/pve/lxc/172.conf", "absent\n")
    fake.rule("pct create", "")
    r = fake.run("CT_NONCE=0123456789abcdef; ct_create 172 local:vztmpl/x.tar.zst 0 4 8192 40")
    assert r.returncode == 0, r.stderr
    call = [c for c in fake.calls() if "pct create" in c][-1]
    tokens = shlex.split(call)
    assert tokens[tokens.index("--description") + 1] == "hal0-matrix run 0123456789abcdef"


def test_create_refuses_a_malformed_nonce(fake):
    r = fake.run("CT_NONCE='x; id'; ct_create 172 local:vztmpl/x.tar.zst 0 4 8192 40")
    assert r.returncode == 90
    assert fake.calls() == []


def test_destroy_with_nonce_refuses_a_guest_with_another_description(fake):
    _owned_rules(fake, 172, BARE_CONF)  # tag and hostname fit, no nonce
    r = fake.run(f"ct_destroy 172 {NONCE}")
    assert r.returncode == 1
    assert _destroy_calls(fake) == []


def test_destroy_with_nonce_refuses_another_runs_nonce(fake):
    _owned_rules(fake, 172, _with_desc("hal0-matrix run ffffffffffffffff%0A"))
    r = fake.run(f"ct_destroy 172 {NONCE}")
    assert r.returncode == 1
    assert _destroy_calls(fake) == []


def test_destroy_with_nonce_destroys_the_guest_that_carries_it(fake):
    _owned_rules(fake, 172, NONCE_CONF)
    fake.rule("pct destroy 172 --force --purge", "")
    fake.rule("test -e /etc/pve/lxc/172.conf", "absent\n")
    r = fake.run(f"ct_destroy 172 {NONCE}; echo rc=$?")
    assert "rc=0" in r.stdout
    assert any("pct destroy 172" in c for c in fake.calls())


# --- no nonce, no action: the older tag-and-hostname test is gone ------------
# The library is only ever used with a run's nonce. Sourced by hand with none (or
# a malformed one) every guard and ct_create refuse: no remote command is sent,
# create returns the "refused" status, and one line says what is wrong.

BAD_NONCES = ["", "12345", "0123456789ABCDEF", "x; id", "0123456789abcdef0"]
NONCE_REFUSAL = "the run nonce is missing or malformed"
NONCE_GUARDED = [
    "ct_owned 172 {n}",
    "ct_guard 172 {n}",
    "ct_destroy 172 {n}",
    "ct_start 172",
    "ct_exec 172 id",
    "ct_push 172 {src} /root/x",
    "ct_pull 172 /root/x {dst}",
    "ct_forward_devices 172 1 gpu '/dev/dri/renderD128 render'",
    "ct_wait_network 172 1",
]


@pytest.mark.parametrize("bad", BAD_NONCES, ids=lambda b: b or "empty")
@pytest.mark.parametrize("call", NONCE_GUARDED)
def test_a_guarded_call_without_a_good_nonce_sends_nothing(fake, tmp_path, call, bad):
    src = tmp_path / "src.txt"
    src.write_text("x")
    _owned_rules(fake, 172)  # a guest that would pass the old tag-and-hostname test
    q = shlex.quote(bad)
    body = f"CT_NONCE={q}\n" + call.format(n=q, src=src, dst=tmp_path / "out")
    r = fake.run(body)
    assert r.returncode != 0
    assert fake.calls() == [], fake.calls()
    assert NONCE_REFUSAL in r.stderr


@pytest.mark.parametrize("bad", BAD_NONCES, ids=lambda b: b or "empty")
def test_create_without_a_good_nonce_refuses_and_sends_nothing(fake, bad):
    r = fake.run(f"CT_NONCE={shlex.quote(bad)}; ct_create 172 local:vztmpl/x.tar.zst 0 4 8192 40")
    assert r.returncode == 90
    assert fake.calls() == []
    assert NONCE_REFUSAL in r.stderr


@pytest.mark.parametrize("bad", ["12345", "0123456789ABCDEF", "x; id", "0123456789abcde"])
def test_destroy_refuses_a_malformed_nonce_before_any_ssh(fake, bad):
    r = fake.run(f"ct_destroy 172 {shlex.quote(bad)}")
    assert r.returncode == 1
    assert fake.calls() == []


# Every `var_*` default ct/hal0.sh declares, sorted into the ones that become a
# `pct create --features` flag (with the value map to the harness's flag) and
# the ones that do not. A variable in neither set fails the test, so a new one
# (say var_tun) or a removed one is noticed and decided on here.
HELPER_FEATURE_VARS = {
    "fuse": ("fuse", {"yes": "1"}),
    "keyctl": ("keyctl", {"1": "1"}),
    "mknod": ("mknod", {"1": "1"}),
}
HELPER_NON_FEATURE_VARS = {
    "tags",
    "cpu",
    "ram",
    "disk",
    "os",
    "version",
    "arm64",
    "unprivileged",
    "gpu",
}
# The helper never sets nesting: the engine does. Sources: README.md (the
# ct/hal0.sh row of the file table) and docs/getting-started/proxmox.mdx (the
# features line of the manual recipe, and the sentence saying nesting is on).
HELPER_ENGINE_FEATURES = {"nesting": "1"}
PROXMOX_MDX = REPO / "docs" / "getting-started" / "proxmox.mdx"


def _helper_var_defaults(path: Path) -> dict[str, str]:
    # Both `var_x="${var_x:-v}"` and a plain `var_x="v"` count as a declaration.
    found = {}
    pattern = r'^var_(\w+)="(?:\$\{var_\w+:-([^}]*)\}|([^"$]*))"'
    for m in re.finditer(pattern, path.read_text(), re.M):
        found[m.group(1)] = m.group(2) if m.group(2) is not None else m.group(3)
    return found


def _helper_features(path: Path) -> str:
    """The features string the helper script declares, or an AssertionError."""
    found = _helper_var_defaults(path)
    unknown = set(found) - set(HELPER_FEATURE_VARS) - HELPER_NON_FEATURE_VARS
    assert not unknown, f"ct/hal0.sh declares var_* the test has no mapping for: {sorted(unknown)}"
    missing = (set(HELPER_FEATURE_VARS) | HELPER_NON_FEATURE_VARS) - set(found)
    assert not missing, f"ct/hal0.sh no longer declares: {sorted(missing)}"
    flags = dict(HELPER_ENGINE_FEATURES)
    for var, (flag, values) in HELPER_FEATURE_VARS.items():
        assert found[var] in values, f"var_{var}={found[var]!r} has no mapping to a flag"
        flags[flag] = values[found[var]]
    order = ("nesting", "keyctl", "fuse", "mknod")
    assert set(flags) == set(order)
    return ",".join(f"{k}={flags[k]}" for k in order)


def test_feature_list_matches_proxmox_script():
    theirs = _helper_features(HELPER_CT_SH)
    # Nesting is set by the engine, not by the script; pin the sources.
    readme_row = next(
        (ln for ln in HELPER_README.read_text().splitlines() if ln.startswith("| `ct/hal0.sh`")),
        "",
    )
    assert "nesting" in readme_row, "README no longer lists nesting for ct/hal0.sh"
    mdx = PROXMOX_MDX.read_text()
    assert re.search(r"--features\s+nesting=1,keyctl=1,fuse=1,mknod=1", mdx), (
        "docs/getting-started/proxmox.mdx must contain the recipe line "
        "`--features nesting=1,keyctl=1,fuse=1,mknod=1`"
    )
    assert re.search(r"nesting\s+is\s+already\s+on", mdx), (
        "docs/getting-started/proxmox.mdx must contain a sentence saying 'nesting is already on'"
    )
    mine = re.search(r'^_PVE_FEATURES="([^"]*)"', PVE_SH.read_text(), re.M)
    assert mine, "_PVE_FEATURES not found in pve.sh"
    assert mine.group(1) == theirs == FEATURES


def test_feature_parser_fails_on_a_new_helper_variable(tmp_path):
    changed = tmp_path / "hal0.sh"
    changed.write_text(
        HELPER_CT_SH.read_text().replace("var_mknod=", 'var_tun="yes"\nvar_mknod=', 1)
    )
    assert _helper_features(HELPER_CT_SH) == FEATURES
    with pytest.raises(AssertionError, match="tun"):
        _helper_features(changed)


def test_feature_parser_fails_on_an_unmapped_value(tmp_path):
    changed = tmp_path / "hal0.sh"
    changed.write_text(
        HELPER_CT_SH.read_text().replace(
            'var_fuse="${var_fuse:-yes}"', 'var_fuse="${var_fuse:-no}"'
        )
    )
    with pytest.raises(AssertionError, match="no mapping"):
        _helper_features(changed)


# --- the devices, exec, push/pull -------------------------------------------


# The fake host's answers for a container this run owns: the guest's group
# ids, the `pct set` that adds a device, the container's own config file and
# the restart that follows.
def _device_rules(fake: Fake, vmid: int = 172):
    _owned_rules(fake, vmid)
    fake.rule(r"getent\ group\ render", "render:x:101:\n")
    fake.rule(r"getent\ group\ video", "video:x:44:\n")
    fake.rule(f"pct set {vmid}", "")
    fake.rule(f"/etc/pve/lxc/{vmid}.conf", "")
    fake.rule(f"pct reboot {vmid}", "")


def _forward(
    fake: Fake, unpriv: int = 1, hardware: str = "gpu", specs=("/dev/dri/renderD128 render",)
):
    """Forward the devices the way run-shape.sh does, and return the run."""
    _device_rules(fake)
    body = f"ct_forward_devices 172 {unpriv} {hardware} " + " ".join(shlex.quote(s) for s in specs)
    r = fake.run(body)
    assert r.returncode == 0, r.stderr
    return r


def _set_calls(fake: Fake) -> list[str]:
    return [c for c in fake.calls() if "pct set 172" in c]


def _config_call(fake: Fake) -> str:
    return next(c for c in fake.calls() if "/etc/pve/lxc/172.conf" in c)


def test_the_forwarded_nodes_take_the_containers_own_group_ids(fake):
    _forward(fake, specs=("/dev/dri/renderD128 render", "/dev/dri/card0 video"))
    sets = _set_calls(fake)
    # The ids come from the guest (render:x:101:, video:x:44:), not from the
    # host: the two gid spaces disagree.
    assert any("--dev0 /dev/dri/renderD128,gid=101" in c for c in sets), sets
    assert any("--dev1 /dev/dri/card0,gid=44" in c for c in sets), sets


def test_the_device_nodes_are_added_one_by_one(fake):
    _forward(fake, specs=("/dev/dri/renderD128 render", "/dev/dri/card0 video", "/dev/kfd render"))
    sets = _set_calls(fake)
    assert len(sets) == 3, sets
    assert "--dev0" in sets[0] and "--dev1" in sets[1] and "--dev2" in sets[2]


def test_a_node_without_a_group_is_refused(fake):
    _device_rules(fake)
    r = fake.run("ct_forward_devices 172 1 gpu /dev/dri/renderD128")
    assert r.returncode == 1
    assert "bad device spec" in r.stderr
    assert _set_calls(fake) == []


def test_an_unknown_group_is_refused(fake):
    _device_rules(fake)
    r = fake.run("ct_forward_devices 172 1 gpu '/dev/dri/renderD128 wheel'")
    assert r.returncode == 1
    assert "bad device group" in r.stderr
    assert _set_calls(fake) == []


def test_a_bad_privilege_flag_is_refused(fake):
    _device_rules(fake)
    r = fake.run("ct_forward_devices 172 2 gpu '/dev/dri/renderD128 render'")
    assert r.returncode == 1
    assert "unprivileged must be 0 or 1" in r.stderr
    assert _set_calls(fake) == []


def test_a_container_without_a_render_group_is_refused(fake):
    _owned_rules(fake, 172)
    fake.rule(r"getent\ group\ render", "")
    fake.rule(r"getent\ group\ video", "video:x:44:\n")
    r = fake.run("ct_forward_devices 172 1 gpu '/dev/dri/renderD128 render'")
    assert r.returncode == 1
    assert "no render group" in r.stderr
    assert _set_calls(fake) == []


def test_a_container_without_a_video_group_uses_the_render_id_for_the_card_nodes(fake):
    _owned_rules(fake, 172)
    fake.rule(r"getent\ group\ render", "render:x:101:\n")
    fake.rule(r"getent\ group\ video", "")
    fake.rule("pct set 172", "")
    fake.rule("/etc/pve/lxc/172.conf", "")
    fake.rule("pct reboot 172", "")
    r = fake.run("ct_forward_devices 172 1 gpu '/dev/dri/card0 video'")
    assert r.returncode == 0, r.stderr
    assert any("--dev0 /dev/dri/card0,gid=101" in c for c in _set_calls(fake))
    assert "no video group" in r.stderr


def test_a_guest_answer_that_is_not_a_group_is_not_read_as_one(fake):
    _owned_rules(fake, 172)
    fake.rule(r"getent\ group\ render", "render:x:$(id):\n")
    fake.rule(r"getent\ group\ video", "video:x:44:\n")
    fake.rule("pct set 172", "")
    fake.rule("/etc/pve/lxc/172.conf", "")
    fake.rule("pct reboot 172", "")
    r = fake.run("ct_forward_devices 172 1 gpu '/dev/dri/renderD128 render'")
    assert r.returncode == 1
    assert _set_calls(fake) == []


def test_exec_quotes_command_as_one_argument(fake):
    _owned_rules(fake, 172)
    fake.rule("pct exec 172", "")
    cmd = "echo hi; id && rm -rf '/tmp/x y'"
    fake.run(f"ct_exec 172 {shlex.quote(cmd)}")
    call = next(c for c in fake.calls() if "pct exec" in c)
    tokens = shlex.split(call)
    assert tokens[-9:-2] == [
        "172",
        "--",
        "env",
        "LC_ALL=C.UTF-8",
        "LANG=C.UTF-8",
        "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "bash",
    ]
    assert tokens[-2:] == ["-c", cmd]
    assert " -t" not in call.replace("testpve", "")


def test_start_runs_pct_start(fake):
    _owned_rules(fake, 172)
    fake.rule("pct start 172", "")
    assert fake.run("ct_start 172").returncode == 0
    assert any(c.endswith("pct start 172") for c in fake.calls())


def test_push_and_pull_quote_paths(fake, tmp_path):
    _owned_rules(fake, 172)
    fake.rule("pct exec 172", "")
    fake.run("ct_push 172 /etc/hostname '/root/a b; id'")
    fake.run(f"ct_pull 172 '/root/a b; id' {shlex.quote(str(tmp_path / 'out'))}")
    execs = [c for c in fake.calls() if "pct exec" in c]
    assert len(execs) == 2
    push_inner = shlex.split(execs[0])[-1]
    pull_inner = shlex.split(execs[1])[-1]
    assert shlex.split(push_inner) == ["cat", ">", "/root/a b; id"]
    # A regular file only, tested in the same remote command as the read.
    assert shlex.split(pull_inner) == [
        "test", "-f", "/root/a b; id", "&&", "cat", "/root/a b; id",
    ]  # fmt: skip


# The wait asks the guest two fixed questions: has it a global address (the
# `ip` calls; a fake answers them as a real guest would) and does it resolve
# hal0.dev. The remote text carries the spaces escaped, so the needles do too.
IP4 = r"-4\ addr\ show\ scope\ global"
IP6 = r"-6\ addr\ show\ scope\ global"
ADDR4 = "2: eth0    inet 192.0.2.7/24 brd 192.0.2.255 scope global dynamic eth0\\       valid_lft 3600\n"
ADDR6 = "2: eth0    inet6 2001:db8::7/64 scope global dynamic mngtmpaddr eth0\n"
NET_ENV = {"HAL0_MATRIX_POLL_SLEEP": "0"}


def _net_rules(fake, *, v4: str = ADDR4, v6: str = "", getent_rc: int = 0, vmid: int = 172):
    _owned_rules(fake, vmid)
    fake.rule(IP4, v4)
    fake.rule(IP6, v6)
    fake.rule("getent", "", getent_rc)
    fake.rule(f"pct exec {vmid}", "")


def test_wait_network_succeeds_when_resolves(fake):
    _net_rules(fake)
    r = fake.run("ct_wait_network 172 5; echo rc=$? state=$CT_NET_STATE")
    assert "rc=0 state=reachable" in r.stdout
    assert "hal0.dev" in next(c for c in fake.calls() if "getent" in c)


def test_wait_network_times_out(fake):
    _owned_rules(fake, 172)
    fake.rule("pct exec 172", "", 1)
    r = fake.run("ct_wait_network 172 1; echo rc=$?", env=NET_ENV)
    assert "rc=1" in r.stdout


def test_wait_network_takes_an_ipv6_only_guest_as_having_an_address(fake):
    _net_rules(fake, v4="", v6=ADDR6)
    r = fake.run("ct_wait_network 172 5; echo rc=$? state=$CT_NET_STATE")
    assert "rc=0 state=reachable" in r.stdout


def _no_ip_program_rules(fake, *, getent_rc: int):
    # a guest without the `ip` program: the shell answers 127 for both address commands
    _owned_rules(fake, 172)
    fake.rule(IP4, "bash: ip: command not found\n", 127)
    fake.rule(IP6, "bash: ip: command not found\n", 127)
    fake.rule("getent", "", getent_rc)
    fake.rule("pct exec 172", "")


def test_wait_network_goes_on_to_the_name_lookup_when_the_guest_has_no_ip_program(fake):
    _no_ip_program_rules(fake, getent_rc=0)
    r = fake.run("ct_wait_network 172 5; echo rc=$? state=$CT_NET_STATE", env=NET_ENV)
    assert "rc=0 state=reachable" in r.stdout
    assert any("getent" in c for c in fake.calls())


def test_wait_network_with_no_ip_program_and_no_resolver_is_no_resolver(fake):
    _no_ip_program_rules(fake, getent_rc=2)
    r = fake.run("ct_wait_network 172 1; echo rc=$? state=$CT_NET_STATE", env=NET_ENV)
    assert "rc=1 state=no_resolver" in r.stdout
    assert "no global address" not in r.stderr


def test_wait_network_still_calls_a_failing_address_command_no_address(fake):
    # exit 1 (not 127) is a real answer of "no address", not an unknown
    _owned_rules(fake, 172)
    fake.rule(IP4, "", 1)
    fake.rule(IP6, "", 1)
    fake.rule("getent", "", 0)
    fake.rule("pct exec 172", "")
    r = fake.run("ct_wait_network 172 1; echo rc=$? state=$CT_NET_STATE", env=NET_ENV)
    assert "rc=1 state=no_address" in r.stdout
    assert not any("getent" in c for c in fake.calls())


def test_wait_network_tells_no_address_from_no_resolver(fake):
    _net_rules(fake, v4="", v6="")
    r = fake.run("ct_wait_network 172 1; echo rc=$? state=$CT_NET_STATE", env=NET_ENV)
    assert "rc=1 state=no_address" in r.stdout
    assert "guest 172 has no global address" in r.stderr
    assert "HAL0_MATRIX_BRIDGE" in r.stderr and "DHCP" in r.stderr
    assert "HAL0_MATRIX_NAMESERVER" not in r.stderr
    assert not any("getent" in c for c in fake.calls()), "no name is looked up without an address"


def test_wait_network_with_an_address_but_no_resolver_names_the_variable(fake):
    _net_rules(fake, getent_rc=2)
    r = fake.run("ct_wait_network 172 1; echo rc=$? state=$CT_NET_STATE", env=NET_ENV)
    assert "rc=1 state=no_resolver" in r.stdout
    assert (
        "guest 172 did not resolve hal0.dev within 1s; if the host's resolver does not "
        "answer from a new container, set HAL0_MATRIX_NAMESERVER"
    ) in r.stderr
    assert "no global address" not in r.stderr


@pytest.mark.parametrize(
    "answer",
    [
        "garbage\n",
        "2: eth0 inet 192.0.2.7 scope global\n",  # no prefix length
        "2: eth0 inet6 fe80::1/64 scope link\n$(id)\n",
        "x" * 65536 + "\n",  # a guest that talks for 64 KB
    ],
)
def test_wait_network_does_not_take_an_untrusted_answer_for_an_address(fake, answer):
    _net_rules(fake, v4=answer, v6=answer)
    r = fake.run("ct_wait_network 172 1; echo rc=$? state=$CT_NET_STATE", env=NET_ENV)
    assert "rc=1 state=no_address" in r.stdout


def test_wait_network_records_the_state_in_the_note_file_before_it_speaks(fake, tmp_path):
    _net_rules(fake, getent_rc=2)
    note = tmp_path / "run.txt"
    r = fake.run(
        f"PVE_NOTE_FILE={shlex.quote(str(note))}\nct_wait_network 172 1; echo rc=$?", env=NET_ENV
    )
    assert "rc=1" in r.stdout
    assert note.read_text().splitlines() == ["net_state=no_resolver"]


def test_wait_network_saves_what_the_guest_reports_without_evaluating_it(fake, tmp_path):
    hostile = (
        "2: eth0 inet6 fe80::1/64 scope link\n"
        "nameserver 192.0.2.53\n"
        f"$(touch {tmp_path}/pwned) `touch {tmp_path}/pwned2`\n"
        "\x1b[31mred\x00\x07\n" + "y" * 20000 + "\n"
    )
    _net_rules(fake, getent_rc=2)
    fake.rules.insert(0, ("resolv.conf", hostile, 0))  # the report's own read, before the rest
    fake.write_handler()
    out = tmp_path / "network.txt"
    r = fake.run(
        f"CT_NET_REPORT_FILE={shlex.quote(str(out))}\nct_wait_network 172 1; echo rc=$?",
        env=NET_ENV,
    )
    assert "rc=1" in r.stdout
    data = out.read_bytes()
    assert b"nameserver 192.0.2.53" in data
    assert 0 < len(data) <= 8192
    assert b"\x1b" not in data and b"\x00" not in data and b"\x07" not in data
    assert not (tmp_path / "pwned").exists() and not (tmp_path / "pwned2").exists()
    reads = [c for c in fake.calls() if "resolv.conf" in c]
    assert len(reads) == 1, "one guarded exec reads the addresses and the resolver file"
    assert "ip" in reads[0] and "pct config 172" in reads[0], "carries the ownership test"


def test_wait_network_saves_nothing_when_no_file_is_asked_for(fake):
    _net_rules(fake, getent_rc=2)
    fake.run("ct_wait_network 172 1", env=NET_ENV)
    assert not any("resolv.conf" in c for c in fake.calls())


def test_wait_network_does_not_save_anything_when_the_guest_is_reachable(fake, tmp_path):
    _net_rules(fake)
    out = tmp_path / "network.txt"
    fake.run(f"CT_NET_REPORT_FILE={shlex.quote(str(out))}\nct_wait_network 172 5")
    assert not out.exists()


def test_a_failing_report_read_still_ends_the_wait_with_its_state(fake, tmp_path):
    _net_rules(fake, getent_rc=2)
    fake.rules.insert(0, ("resolv.conf", "", 255))
    fake.write_handler()
    out = tmp_path / "network.txt"
    r = fake.run(
        f"CT_NET_REPORT_FILE={shlex.quote(str(out))}\nct_wait_network 172 1; echo rc=$? $CT_NET_STATE",
        env=NET_ENV,
    )
    assert "rc=1 no_resolver" in r.stdout


def test_a_hanging_report_read_is_cut_at_its_own_short_deadline(fake, tmp_path):
    import time

    _net_rules(fake, getent_rc=2)
    fake.rules.insert(0, ("resolv.conf", HANG, 0))
    fake.write_handler()
    out = tmp_path / "network.txt"
    t0 = time.monotonic()
    r = fake.run(
        f"CT_NET_REPORT_FILE={shlex.quote(str(out))}\nct_wait_network 172 1; echo rc=$?",
        env={**NET_ENV, "HAL0_MATRIX_TIMEOUT_NETREPORT": "1"},
    )
    assert "rc=1" in r.stdout
    assert time.monotonic() - t0 < 8


def test_the_wait_deadline_has_its_own_override(fake):
    _net_rules(fake, v4="")
    r = fake.run(
        "ct_wait_network 172; echo rc=$?",
        env={**NET_ENV, "HAL0_MATRIX_TIMEOUT_NETWORK": "1"},
    )
    assert "rc=1" in r.stdout and "after 1s" in r.stderr


# --- the guest's locale: commands run with LC_ALL=C, set in the command text --


def test_guest_commands_carry_lc_all_c_utf8_in_the_remote_command_text(fake, tmp_path):
    _owned_rules(fake, 172)
    fake.rule("pct exec 172", "")
    fake.run(
        "ct_exec 172 'echo hi'\n"
        "ct_push 172 /etc/hostname /root/x\n"
        f"ct_pull 172 /root/x {shlex.quote(str(tmp_path / 'out'))}",
    )
    execs = [c for c in fake.calls() if "pct exec" in c]
    assert len(execs) == 3
    for call in execs:
        assert (
            "pct exec 172 -- env LC_ALL=C.UTF-8 LANG=C.UTF-8 PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin bash -c"
            in call
        ), call


def test_the_local_locale_is_not_forwarded_to_the_host(fake):
    _owned_rules(fake, 172)
    fake.rule("pct exec 172", "")
    fake.run("ct_exec 172 'echo hi'", env={"LC_ALL": "en_US.UTF-8"})
    seen = (fake.dir / "locale.log").read_text().split()
    assert seen and set(seen) == {"C"}, seen


# --- host-devices.sh --------------------------------------------------------


def _devtree(tmp_path: Path) -> Path:
    root = tmp_path / "devroot"
    (root / "dev" / "dri").mkdir(parents=True)
    (root / "dev" / "accel").mkdir(parents=True)
    (root / "dev" / "dri" / "renderD128").write_text("")
    (root / "dev" / "dri" / "renderD129").write_text("")
    (root / "dev" / "dri" / "card0").write_text("")
    (root / "dev" / "dri" / "by-link").symlink_to("renderD128")
    (root / "dev" / "dri" / "renderD130").symlink_to("renderD129")
    (root / "dev" / "kfd").write_text("")
    (root / "dev" / "accel" / "accel0").write_text("")
    return root


def _host_devices(tmp_path: Path, arg: str):
    root = _devtree(tmp_path)
    return subprocess.run(
        ["bash", str(HOST_DEVICES_SH), arg],
        env={
            "PATH": "/usr/bin:/bin",
            "HAL0_MATRIX_DEV_ROOT": str(root),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def test_host_devices_lists_the_nodes_the_helper_forwards(tmp_path):
    r = _host_devices(tmp_path, "gpu")
    assert r.returncode == 0, r.stderr
    lines = r.stdout.splitlines()
    # The render nodes and the kfd node take the container's render group, the
    # card nodes its video group: the group, not the host's id.
    assert "dev /dev/dri/renderD128 render" in lines
    assert "dev /dev/dri/renderD129 render" in lines
    assert "dev /dev/dri/card0 video" in lines
    assert "dev /dev/kfd render" in lines
    # A symlink is not a node, and the NPU is not in a GPU shape.
    assert not any("by-link" in x or "renderD130" in x for x in lines)
    assert not any("accel" in x for x in lines)
    assert not any(str(tmp_path) in x for x in lines)


def test_host_devices_gpu_plus_npu_adds_accel(tmp_path):
    r = _host_devices(tmp_path, "gpu+npu")
    lines = r.stdout.splitlines()
    assert "dev /dev/accel/accel0 render" in lines


def test_host_devices_rejects_unknown_mode(tmp_path):
    r = _host_devices(tmp_path, "everything")
    assert r.returncode != 0 and r.stdout == ""


# --- the container's own rules -----------------------------------------------


def test_an_unprivileged_container_gets_no_device_rule_of_its_own(fake):
    _forward(fake, unpriv=1)
    # The devN entries grant the access themselves: the helper writes no
    # cgroup rule, no capability line and no AppArmor line for these, so the
    # harness writes no line into the container's config at all.
    assert not [c for c in fake.calls() if "/etc/pve/lxc/172.conf" in c]
    assert not any("cgroup2" in c or "cap.drop" in c or "apparmor" in c for c in fake.calls())


def test_a_privileged_container_gets_the_engines_own_rules(fake):
    _forward(fake, unpriv=0)
    call = _config_call(fake)
    # What the community-scripts engine writes for var_unprivileged=0: every
    # device, and no dropped capabilities.
    assert "lxc.cgroup2.devices.allow:\\ a" in call
    assert "lxc.cap.drop:" in call


def test_a_gpu_container_gets_no_memlock_line(fake):
    _forward(fake, hardware="gpu", specs=("/dev/dri/renderD128 render",))
    assert not any("memlock" in c for c in fake.calls())


def test_the_npu_brings_the_memlock_limit(fake):
    # hal0-npu-passthrough is the only thing in the helper that sets it, and
    # it sets it where the NPU is forwarded.
    _forward(fake, hardware="gpu+npu", specs=("/dev/accel/accel0 render",))
    assert "lxc.prlimit.memlock:\\ unlimited" in _config_call(fake)


def test_the_npu_is_added_after_the_container_exists(fake):
    fake.rule("pvesm status --content rootdir", STORAGE)
    fake.rule("test -e /etc/pve/lxc/172.conf", "absent\n")
    fake.rule("pct create", "")
    _device_rules(fake)
    r = fake.run(
        "ct_create 172 local:vztmpl/ubuntu-26.04-standard_26.04-1_amd64.tar.zst 1 4 8192 40\n"
        "ct_forward_devices 172 1 gpu+npu '/dev/accel/accel0 render'"
    )
    assert r.returncode == 0, r.stderr
    calls = fake.calls()
    created = next(i for i, c in enumerate(calls) if "pct create" in c)
    added = next(i for i, c in enumerate(calls) if "pct set 172 --dev0 /dev/accel/accel0" in c)
    assert added > created, calls
    # And never with the create itself.
    assert not any("pct create" in c and "--dev" in c for c in calls)


def test_the_create_carries_no_devices(fake):
    fake.rule("pvesm status --content rootdir", STORAGE)
    fake.rule("test -e /etc/pve/lxc/172.conf", "absent\n")
    fake.rule("pct create", "")
    r = fake.run(
        "ct_create 172 local:vztmpl/ubuntu-26.04-standard_26.04-1_amd64.tar.zst 1 4 8192 40"
    )
    assert r.returncode == 0, r.stderr
    create = next(c for c in fake.calls() if "pct create" in c)
    assert "--dev" not in create, create


def test_the_container_is_restarted_after_the_devices_are_added(fake):
    _forward(fake, specs=("/dev/dri/renderD128 render", "/dev/kfd render"))
    calls = fake.calls()
    last = max(i for i, c in enumerate(calls) if "pct set 172" in c)
    reboot = next(i for i, c in enumerate(calls) if "pct reboot 172" in c)
    assert reboot > last, calls


# The harness must build the container the rebuilt Proxmox helper builds
# (scripts/proxmox-ve/), so that a GPU or NPU run of the harness measures the
# container a user actually gets. Each row of the table below is checked on
# both sides, so this test fails when either side changes and the decision
# has to be revisited.
#
#   fact                       helper script                       harness
#   nodes forwarded            renderD*, card*, kfd, accel*       the same four
#   gid on a forwarded node    the container's own group id       the same
#   cgroup2 allow, unpriv.     none (the devN entries grant it)   none
#   cgroup2 allow, privileged  `a` (every device)                 `a`
#   cap.drop, privileged       cleared (`lxc.cap.drop:`)          cleared
#   memlock                    only hal0-npu-passthrough sets it  only with the NPU
#   when the NPU is added      after the container exists          after the container exists
#   apparmor, privileged       no line; the operator adds it      unconfined (the one
#                                                                intentional difference)
#
# The harness's side of each row is proved from the fake host's transcripts
# by the tests above; the helper's side is proved here, from the README and
# the helper's own sources.
#
# Not in the table: mount entries, idmaps and the AppArmor profile of an
# unprivileged guest are owned by the external engine and cannot be read from
# this repo (unverified). The harness's own create settings (swap, onboot,
# tags, rootfs, net) differ from the helper's defaults (8192 MB, 40 GB) on
# purpose.
def test_the_harness_builds_the_container_the_helper_builds():
    ct = HELPER_CT_SH.read_text()
    npu = HELPER_NPU_SH.read_text()
    install = HELPER_INSTALL_SH.read_text()
    readme = HELPER_README.read_text()
    mine = PVE_SH.read_text()
    devices = HOST_DEVICES_SH.read_text()
    helper_sources = ct + npu + install
    # Helper default is unprivileged; the harness picks per shape.
    assert 'var_unprivileged="${var_unprivileged:-1}"' in ct
    # The nodes both sides forward: the render nodes, the card nodes and the
    # kfd node, plus the NPU node with the NPU shape.
    for node in ("/dev/dri/renderD*", "/dev/dri/card*", "/dev/kfd"):
        assert node in readme, f"the helper no longer forwards {node}"
        assert node in devices, f"the harness no longer forwards {node}"
    assert "/dev/accel/accel*" in npu and "/dev/accel/accel*" in devices
    # The gid on a forwarded node is the container's own: the helper's NPU tool
    # reads the guest's render group, and so does the harness. The host's id
    # is never used.
    assert "getent group render" in npu
    assert "getent group" in mine
    assert "stat -c '%g'" not in devices
    # The device rules: the engine writes `a` and an empty cap.drop for a
    # privileged container, and nothing for an unprivileged one, because the
    # devN entries grant the access themselves.
    assert "lxc.cgroup2.devices.allow: a" in readme
    assert "lxc.cgroup2.devices.allow: a" in mine
    assert "lxc.cap.drop:" in readme
    assert "lxc.cap.drop:" in mine
    # Neither side writes a per-major rule.
    assert not re.search(r"lxc\.cgroup2\.devices\.allow:\s*c", helper_sources)
    assert not re.search(r"lxc\.cgroup2\.devices\.allow:\s*c", mine)
    assert not re.search(r"lxc\.cgroup2\.devices\.allow:\s*c", devices)
    # The memlock line: the helper's NPU tool is the only thing that sets it,
    # and it sets it where the NPU is forwarded.
    assert 'MEMLOCK_LINE="lxc.prlimit.memlock: unlimited"' in npu
    assert "lxc.prlimit.memlock: unlimited" in mine
    assert "memlock" not in ct
    # The NPU goes in after the container exists, on both sides.
    assert "after the container exists" in readme
    assert "pct set" in mine
    # The one intentional difference: the helper writes no AppArmor line and
    # the operator adds it by hand (the product's own guide says GPU/NPU
    # passthrough on a privileged container needs an unconfined profile); the
    # harness's privileged shape writes it, so the row can be started.
    assert not re.search(r"lxc\.apparmor\.profile\s*:", helper_sources)
    assert "It writes no AppArmor line" in readme
    assert "lxc.apparmor.profile: unconfined" in mine


# --- stay alive under the caller's set -euo pipefail ------------------------

MARK = "MARKER-REACHED"


def test_strict_destroy_of_gone_guest_continues(fake):
    _owned_rules(fake, 172)
    fake.rule("pct destroy 172", "")
    fake.rule("test -e /etc/pve/lxc/172.conf", "absent\n")
    r = fake.run(f"ct_destroy 172 $CT_NONCE\necho {MARK}", strict=True)
    assert r.returncode == 0 and MARK in r.stdout, r.stderr


def test_strict_destroy_failure_reports_before_returning(fake):
    _owned_rules(fake, 172)
    fake.rule("pct destroy 172", "boom: storage busy\n", 5)
    fake.rule("test -e /etc/pve/lxc/172.conf", "present\n")
    r = fake.run("ct_destroy 172 $CT_NONCE", strict=True)
    assert r.returncode == 1
    assert "still present" in r.stderr and "boom: storage busy" in r.stderr


def test_strict_create_failure_reaches_its_own_diagnostic(fake):
    fake.rule("pvesm status --content rootdir", STORAGE)
    fake.rule("test -e /etc/pve/lxc/172.conf", "absent\n")
    fake.rule("pct create", "", 7)
    r = fake.run("ct_create 172 local:vztmpl/x.tar.zst 0 4 8192 40", strict=True)
    assert r.returncode == 7  # pct's status, passed on after the message
    assert "pct create failed for 172 (exit 7)" in r.stderr


def test_strict_create_success_continues(fake):
    fake.rule("pvesm status --content rootdir", STORAGE)
    fake.rule("test -e /etc/pve/lxc/172.conf", "absent\n")
    fake.rule("pct create", "")
    r = fake.run(f"ct_create 172 local:vztmpl/x.tar.zst 0 4 8192 40\necho {MARK}", strict=True)
    assert MARK in r.stdout, r.stderr


@pytest.mark.parametrize(
    "body,rules",
    [
        ("pve_mem_available_gb", [("free -g", _free(20))]),
        ("pve_require_headroom", [("free -g", _free(20))]),
        ("pve_template_volid debian-12", [("pveam list local", TEMPLATES)]),
        ("pve_storage", [("pvesm status --content rootdir", STORAGE)]),
        ("pve_pick_vmid", [("pvesh get /cluster/resources", _guests((105, "")))]),
        ("ct_owned 172 $CT_NONCE", [("pct config 172", TAGGED_CONF.format(vmid=172))]),
        (
            "ct_start 172",
            [("pct config 172", TAGGED_CONF.format(vmid=172)), ("pct start", "")],
        ),
        (
            "ct_exec 172 id",
            [("pct config 172", TAGGED_CONF.format(vmid=172)), ("pct exec", "")],
        ),
        (
            "ct_wait_network 172 5",
            [
                ("pct config 172", TAGGED_CONF.format(vmid=172)),
                (IP4, ADDR4),
                ("pct exec", ""),
            ],
        ),
        (
            "ct_forward_devices 172 1 gpu '/dev/dri/renderD128 render'",
            [
                ("pct config 172", TAGGED_CONF.format(vmid=172)),
                ("172.conf", ""),
                (r"getent\ group\ render", "render:x:101:\n"),
                ("pct set 172", ""),
                ("pct reboot 172", ""),
            ],
        ),
    ],
)
def test_strict_success_paths_continue(fake, body, rules):
    for needle, out in rules:
        fake.rule(needle, out)
    r = fake.run(f"{body} >/dev/null\necho {MARK}", strict=True)
    assert MARK in r.stdout and r.returncode == 0, r.stderr


@pytest.mark.parametrize(
    "body,rules",
    [
        ("pve_require_headroom", [("free -g", _free(3))]),
        ("pve_template_volid nothing", [("pveam list local", TEMPLATES)]),
        ("pve_pick_vmid", [("pvesh get /cluster/resources", _guests((175, "hal0-matrix")))]),
        ("ct_owned 172 $CT_NONCE", [("pct config 172", UNTAGGED_CONF.format(vmid=172))]),
        ("ct_owned 105 $CT_NONCE", []),
    ],
)
def test_strict_failures_return_one_not_abort_elsewhere(fake, body, rules):
    for needle, out in rules:
        fake.rule(needle, out)
    r = fake.run(f"{body} >/dev/null 2>&1", strict=True)
    assert r.returncode == 1


# --- push and pull move the bytes intact -----------------------------------

BLOBS = {
    "nul": b"a\x00b\x00\xffc\n",
    "no-newline": b"tail without newline",
    "empty": b"",
}


@pytest.mark.parametrize("name", list(BLOBS))
def test_push_delivers_bytes_intact(fake, tmp_path, name):
    _owned_rules(fake, 172)
    fake.rule("pct exec 172", "")
    src = tmp_path / "src.bin"
    src.write_bytes(BLOBS[name])
    r = fake.run(f"ct_push 172 {shlex.quote(str(src))} /root/dest.bin")
    assert r.returncode == 0, r.stderr
    assert fake.stdin_dump.read_bytes() == BLOBS[name]


@pytest.mark.parametrize("name", list(BLOBS))
def test_pull_writes_bytes_intact(fake, tmp_path, name):
    _owned_rules(fake, 172)
    fake.rule("pct exec 172", BLOBS[name])
    dst = tmp_path / "dst.bin"
    r = fake.run(f"ct_pull 172 /root/src.bin {shlex.quote(str(dst))}")
    assert r.returncode == 0, r.stderr
    assert dst.read_bytes() == BLOBS[name]
    assert [p.name for p in tmp_path.iterdir() if p.name != "fake"] == ["dst.bin"]


def test_pull_failure_leaves_no_file(fake, tmp_path):
    _owned_rules(fake, 172)
    fake.rule("pct exec 172", b"partial", 1)
    dst = tmp_path / "dst.bin"
    r = fake.run(f"ct_pull 172 /root/src.bin {shlex.quote(str(dst))}")
    assert r.returncode == 1
    assert [p.name for p in tmp_path.iterdir() if p.name != "fake"] == []


def test_pull_failure_keeps_an_existing_destination(fake, tmp_path):
    _owned_rules(fake, 172)
    fake.rule("pct exec 172", b"partial", 1)
    dst = tmp_path / "dst.bin"
    dst.write_bytes(b"old")
    fake.run(f"ct_pull 172 /root/src.bin {shlex.quote(str(dst))}")
    assert dst.read_bytes() == b"old"


# --- smaller behaviours -----------------------------------------------------


def test_destroy_shows_refusal_reason_and_destroy_output(fake):
    _owned_rules(fake, 171, UNTAGGED_CONF)
    r = fake.run("ct_destroy 171 $CT_NONCE")
    assert r.returncode == 1 and "not a harness-owned container" in r.stderr


def test_destroy_rechecks_ownership_on_second_attempt(fake, tmp_path):
    """First ownership read is ours, the second shows a foreign guest: the
    second destroy attempt must not happen."""
    counter = fake.dir / "n"
    counter.write_text("0")
    conf_ok = shlex.quote(TAGGED_CONF.format(vmid=172))
    conf_bad = shlex.quote(WRONG_HOST_CONF)
    c = shlex.quote(str(counter))
    (fake.dir / "handler.sh").write_text(
        "#!/usr/bin/env bash\n"
        'cmd="$1"\n'
        'if [[ "$cmd" == "pct config 172" ]]; then\n'
        f"  n=$(cat {c}); echo $((n+1)) > {c}\n"
        f'  if [[ "$n" -ge 1 ]]; then printf "%s" {conf_bad}; else printf "%s" {conf_ok}; fi\n'
        "  exit 0\n"
        "fi\n"
        + GUARD_PREAMBLE.replace(
            'conf="$(bash "$0" "pct config $vm")" || exit 1', f"conf={conf_ok}"
        )
        + 'if [[ "$cmd" == *"test -e /etc/pve/lxc/172.conf"* ]]; then echo present; exit 0; fi\n'
        'if [[ "$cmd" == *"pct destroy 172"* ]]; then exit 0; fi\n'
        'echo "unexpected: $cmd" >&2; exit 97\n'
    )
    r = fake.run("ct_destroy 172 $CT_NONCE")
    assert r.returncode == 1
    assert len([x for x in fake.calls() if "pct destroy" in x]) == 1
    assert "not a harness-owned container" in r.stderr


def test_wait_network_shows_refusal_reason(fake):
    _owned_rules(fake, 171, UNTAGGED_CONF)
    r = fake.run("ct_wait_network 171 1")
    assert r.returncode == 1 and "not a harness-owned container" in r.stderr


def test_wait_network_timeout_includes_last_error(fake):
    _net_rules(fake, getent_rc=1)
    r = fake.run("ct_wait_network 172 0")
    assert r.returncode == 1 and "did not resolve hal0.dev" in r.stderr


def test_pick_vmid_malformed_json_is_one_clear_line(fake):
    fake.rule("pvesh get /cluster/resources", "<html>not json")
    r = fake.run("pve_pick_vmid")
    assert r.returncode == 1
    assert r.stderr.strip() == "cannot parse the guest list from the host"


# --- F4: what a guest sends is cut on this side -----------------------------

CAP = "4096"


def _noisy_ssh(fake: Fake, out: int = 0, err: int = 0, rc: int = 0) -> None:
    """Replace the fake ssh with one that prints ``out`` bytes to stdout and
    ``err`` bytes to stderr, whatever it is asked."""
    assert out <= 1048576 and err <= 1048576, "a test source is at most 1 MiB"
    ssh = fake.bin / "ssh"
    ssh.write_text(
        "#!/usr/bin/env bash\n"
        f"head -c {out} /dev/zero | tr '\\0' o\n"
        f"head -c {err} /dev/zero | tr '\\0' e >&2\n"
        f"exit {rc}\n"
    )


def _cap_env(**extra: str) -> dict:
    return {"HAL0_MATRIX_MAX_STREAM_BYTES": CAP, **extra}


def test_a_stream_from_the_guest_is_cut_at_the_cap_and_noted(fake, tmp_path):
    _noisy_ssh(fake, out=20000)
    got, note = tmp_path / "got", tmp_path / "note.txt"
    r = fake.run(
        f"PVE_NOTE_FILE={shlex.quote(str(note))}\n"
        f"_PVE_STREAM=pre pve_run x >{shlex.quote(str(got))}; echo rc=$?",
        env=_cap_env(),
    )
    assert "rc=0" in r.stdout, r.stderr
    assert got.stat().st_size == int(CAP)
    assert "truncated=pre" in note.read_text().splitlines()


def test_a_stream_of_exactly_the_cap_is_not_cut(fake, tmp_path):
    _noisy_ssh(fake, out=int(CAP))
    got, note = tmp_path / "got", tmp_path / "note.txt"
    fake.run(
        f"PVE_NOTE_FILE={shlex.quote(str(note))}\npve_run x >{shlex.quote(str(got))}",
        env=_cap_env(),
    )
    assert got.stat().st_size == int(CAP)
    assert not note.exists()


def test_the_guests_stderr_is_cut_too(fake, tmp_path):
    _noisy_ssh(fake, err=20000)
    err, note = tmp_path / "err", tmp_path / "note.txt"
    r = fake.run(
        f"PVE_NOTE_FILE={shlex.quote(str(note))}\n"
        f"_PVE_STREAM=post pve_run x 2>{shlex.quote(str(err))}; echo rc=$?",
        env=_cap_env(),
    )
    assert "rc=0" in r.stdout
    assert err.stat().st_size == int(CAP)
    assert "truncated=post-stderr" in note.read_text().splitlines()


def test_the_exit_status_survives_a_cut(fake, tmp_path):
    _noisy_ssh(fake, out=20000, rc=3)
    got = tmp_path / "got"
    r = fake.run(f"pve_run x >{shlex.quote(str(got))}; echo rc=$?", env=_cap_env())
    assert "rc=3" in r.stdout
    assert got.stat().st_size == int(CAP)


def test_the_cap_inside_a_command_substitution(fake):
    _noisy_ssh(fake, out=20000)
    r = fake.run('v="$(pve_run x)"; echo "len=${#v}"', env=_cap_env())
    assert "len=4096" in r.stdout


@pytest.mark.parametrize("bad", ["", "0", "-5", "10; id", "4k", "99999999999999999999"])
def test_a_bad_cap_variable_means_the_default(fake, bad):
    r = fake.run("_pve_cap", env={"HAL0_MATRIX_MAX_STREAM_BYTES": bad})
    assert r.stdout == str(64 * 1024 * 1024)


def test_a_good_cap_variable_is_used(fake):
    r = fake.run("_pve_cap", env={"HAL0_MATRIX_MAX_STREAM_BYTES": "5000"})
    assert r.stdout == "5000"


def test_a_pull_is_cut_at_the_cap_and_leaves_no_temporary_file(fake, tmp_path):
    _owned_rules(fake, 172)
    fake.rule("pct exec 172", b"x" * 20000)
    dst, note = tmp_path / "install.log", tmp_path / "note.txt"
    r = fake.run(
        f"PVE_NOTE_FILE={shlex.quote(str(note))}\nct_pull 172 /var/log/a.log {shlex.quote(str(dst))}",
        env=_cap_env(),
    )
    assert r.returncode == 0, r.stderr
    assert dst.stat().st_size == int(CAP)
    assert "truncated=install.log" in note.read_text().splitlines()
    assert sorted(p.name for p in tmp_path.iterdir() if p.name != "fake") == [
        "install.log",
        "note.txt",
    ]


def _running_ssh(fake: Fake) -> None:
    """A fake ssh that runs the remote command for real, here, with a `pct`
    that runs the command a `pct exec V -- bash -c X` carries."""
    (fake.bin / "ssh").write_text(
        "#!/usr/bin/env bash\n"
        'cmd="${*: -1}"\n'
        'case "$cmd" in\n'
        '  "pct config "*) printf "hostname: hal0-mx-172\\ntags: hal0-matrix\\ndescription: hal0-matrix run '
        + NONCE
        + '%%0A\\n"; exit 0;;\n'
        '  "{ pct config "*) cmd="${cmd#*; \\} && }";;\n'
        "esac\n"
        'pct() { shift 3; "$@"; }\n'
        "export -f pct\n"
        # Bounded in time (a read of a FIFO must end by itself) and in size
        # (1 MiB, whatever the command does), so a wrong pull stays harmless.
        "exec > >(head -c 1048576) 2> >(head -c 1048576 >&2)\n"
        'exec timeout -s KILL 5 bash -c "$cmd"\n'
    )


def test_a_pull_takes_a_regular_file(fake, tmp_path):
    _running_ssh(fake)
    src = tmp_path / "report.txt"
    src.write_bytes(b"the report\n")
    dst = tmp_path / "out.txt"
    r = fake.run(f"ct_pull 172 {shlex.quote(str(src))} {shlex.quote(str(dst))}")
    assert r.returncode == 0, r.stderr
    assert dst.read_bytes() == b"the report\n"


def _fifo_with_a_writer(path: Path) -> threading.Thread:
    """A FIFO whose writer sends 64 KiB and closes, once somebody reads it. If
    nobody ever opens it for reading the writer is released by the caller."""
    os.mkfifo(path)

    def write() -> None:
        with open(path, "wb") as fh:
            fh.write(b"x" * 65536)

    t = threading.Thread(target=write, daemon=True)
    t.start()
    return t


@pytest.mark.parametrize(
    "kind", ["char-device", "symlink-to-char-device", "fifo", "symlink-to-fifo", "directory"]
)
def test_a_pull_never_follows_a_guest_path_to_a_device_or_fifo(fake, tmp_path, kind):
    # Harmless when the code is WRONG: no endless source is used (/dev/null is
    # empty, the FIFO carries 64 KiB), and the fake ssh cuts all output at 1 MiB.
    _running_ssh(fake)
    target = tmp_path / "chosen"
    writer = None
    if kind == "char-device":
        target = Path("/dev/null")
    elif kind == "symlink-to-char-device":
        target.symlink_to("/dev/null")
    elif kind == "fifo":
        writer = _fifo_with_a_writer(target)
    elif kind == "symlink-to-fifo":
        writer = _fifo_with_a_writer(tmp_path / "pipe")
        target.symlink_to(tmp_path / "pipe")
    else:
        target.mkdir()
    dst = tmp_path / "out.txt"
    try:
        r = fake.run(
            f"ct_pull 172 {shlex.quote(str(target))} {shlex.quote(str(dst))}; echo rc=$?",
            env=_cap_env(HAL0_MATRIX_TIMEOUT_PULL="8"),
        )
    finally:
        if writer is not None and writer.is_alive():  # nobody read it: release the writer
            fd = os.open(
                tmp_path / ("pipe" if kind == "symlink-to-fifo" else "chosen"),
                os.O_RDONLY | os.O_NONBLOCK,
            )
            os.close(fd)
            writer.join(timeout=5)
    assert "rc=0" not in r.stdout, "the pull must fail"
    assert not dst.exists()
    assert not list(tmp_path.glob("out.txt.*")), "no temporary file is left"


# --- every action on a guest carries the run's nonce -------------------------
# One ownership test (ct_guard, with the run's nonce from CT_NONCE) travels with
# start, exec, push, pull, the device rules and the network wait, exactly as it
# does with destroy.

OTHER_RUN_CONF = (
    "hostname: hal0-mx-172\ntags: hal0-matrix\ndescription: hal0-matrix run ffffffffffffffff%0A\n"
)
ACTIONS = [
    "ct_start 172",
    "ct_exec 172 id",
    "ct_push 172 {src} /root/x",
    "ct_pull 172 /root/x {dst}",
    "ct_forward_devices 172 1 gpu '/dev/dri/renderD128 render'",
    "ct_wait_network 172 1",
]
ACTION_RE = r"pct (start|exec)|/etc/pve/lxc/172\.conf"


def _acts(fake):
    return [c for c in fake.calls() if re.search(ACTION_RE, c)]


@pytest.mark.parametrize("conf", [BARE_CONF, OTHER_RUN_CONF], ids=["no-description", "other-nonce"])
@pytest.mark.parametrize("action", ACTIONS)
def test_an_action_refuses_and_sends_nothing_for_another_nonce_or_none(
    fake, tmp_path, action, conf
):
    src = tmp_path / "src.txt"
    src.write_text("x")
    _owned_rules(fake, 172, conf)
    body = f"CT_NONCE={NONCE}\n" + action.format(src=src, dst=tmp_path / "out")
    assert fake.run(body).returncode != 0
    assert _acts(fake) == []


@pytest.mark.parametrize("action", ACTIONS)
def test_an_action_carries_the_nonce_test_in_the_same_remote_command(fake, tmp_path, action):
    src = tmp_path / "src.txt"
    src.write_text("x")
    _owned_rules(fake, 172)
    fake.rule("pct start 172", "")
    fake.rule("pct exec 172", "")
    fake.rule("/etc/pve/lxc/172.conf", "")
    body = f"CT_NONCE={NONCE}\n" + action.format(src=src, dst=tmp_path / "out")
    fake.run(body)
    acts = _acts(fake)
    assert acts, action
    want = f"grep -Eq '^description: hal0-matrix(%20| )run(%20| ){NONCE}(%0A)?$'"
    for call in acts:
        assert want in call, call
        assert re.search(ACTION_RE, call.split(want, 1)[1]), call  # the action follows the test


@pytest.mark.parametrize("action", ACTIONS[:5])
def test_an_action_is_stopped_on_the_host_when_the_description_changes_under_us(
    fake, tmp_path, action
):
    log = fake.dir / "executed.log"
    conf_ok = shlex.quote(TAGGED_CONF.format(vmid=172))
    conf_bad = shlex.quote(OTHER_RUN_CONF)
    src = tmp_path / "src.txt"
    src.write_text("x")
    (fake.dir / "handler.sh").write_text(
        "#!/usr/bin/env bash\n"
        'cmd="$1"\n'
        f'if [[ "$cmd" == "pct config 172" ]]; then printf "%s" {conf_ok}; exit 0; fi\n'
        + GUARD_PREAMBLE.replace(
            'conf="$(bash "$0" "pct config $vm")" || exit 1', f"conf={conf_bad}"
        )
        + f'echo "ran: $cmd" >> {shlex.quote(str(log))}; exit 0\n'
    )
    body = f"CT_NONCE={NONCE}\n" + action.format(src=src, dst=tmp_path / "out")
    fake.run(body)
    ran = log.read_text() if log.exists() else ""
    assert not re.search(ACTION_RE, ran), ran
