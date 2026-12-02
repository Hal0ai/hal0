"""The install-matrix orchestrator (scripts/install-matrix/run-shape.sh).

Real bash under subprocess. Every run puts a FAKE ``ssh`` first on PATH: it
records its arguments and plays a small Proxmox host and guest from a state
directory. No real host is ever contacted; the pct/pveam/pvesm/pvesh names are
stubbed to fail loudly in case a code path ran them locally.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import stat
import subprocess
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
RUN_SHAPE = REPO / "scripts" / "install-matrix" / "run-shape.sh"
WRAPPER = REPO / "scripts" / "fresh-test-ct.sh"

FAKE_SSH = r"""#!/usr/bin/env bash
# Fake Proxmox host + guest. State lives in $FAKE_STATE.
# A description reads back the way Proxmox VE prints it: literal spaces and a
# trailing `%0A` (an encoded newline). FAKE_DESC_SUFFIX= (set, empty) drops it;
# FAKE_DESC_PCT20=1 writes the spaces as %20.
desc_line() {
  local d
  d="$(cat "$FAKE_STATE/description")"
  [[ -z "${FAKE_DESC_PCT20:-}" ]] || d="${d// /%20}"
  printf 'description: %s%s\n' "$d" "${FAKE_DESC_SUFFIX-%0A}"
}
# snapshot <key prefix> <overrides>: the leftovers a clean guest shows after a
# purge (and before any install), as collect.sh prints them. Overrides are
# "key=value" words applied on top.
snapshot() {
  local -a keys=(hal0_uid_procs hal0_uid_proc_names hal0_user hal0_group units_loaded unit_files
    unit_dropin_dirs quadlet_slot_files podman_containers podman_images podman_images_hal0ai memory_dropins
    path_etc_hal0 path_var_lib_hal0 path_usr_lib_hal0 path_var_log_hal0 path_run_hal0
    path_usr_local_bin_hal0 path_opt_hal0 path_usr_local_bin_hal0_agent
    path_usr_local_bin_hermes path_usr_local_bin_hal0_hermes sudoers_files wants_links
    containers_conf_sha256 avahi_conf_sha256 avahi_conf_active_hostname avahi_conf_hal0_marker
    avahi_hal0_services apparmor_record)
  local -A v=([hal0_uid_procs]=0 [hal0_uid_proc_names]= [hal0_user]=absent [hal0_group]=absent
    [units_loaded]= [unit_files]= [unit_dropin_dirs]= [avahi_conf_active_hostname]=absent
    [avahi_conf_hal0_marker]=absent [quadlet_slot_files]= [podman_containers]=0 [podman_images]=0
    [podman_images_hal0ai]=0 [memory_dropins]= [path_etc_hal0]=absent [path_var_lib_hal0]=absent
    [path_usr_lib_hal0]=absent [path_var_log_hal0]=absent [path_run_hal0]=absent
    [path_usr_local_bin_hal0]=absent [path_opt_hal0]=absent [path_usr_local_bin_hal0_agent]=absent
    [path_usr_local_bin_hermes]=absent [path_usr_local_bin_hal0_hermes]=absent [sudoers_files]=
    [wants_links]= [containers_conf_sha256]=absent
    [avahi_conf_sha256]=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
    [avahi_hal0_services]= [apparmor_record]=absent)
  local w k
  for w in $2; do v[${w%%=*}]="${w#*=}"; done
  for k in "${keys[@]}"; do printf '%s%s=%s\n' "$1" "$k" "${v[$k]}"; done
}
printf '%s\n' "$*" >> "$FAKE_STATE/ssh.log"
printf '%s\n' "${LC_ALL-unset}" >> "$FAKE_STATE/locale.log"
printf '%s %s\n' "$(date +%s.%N)" "${*: -1}" >> "$FAKE_STATE/ssh.times"
cmd="${*: -1}"
plain="${cmd//\\/}"
# An action arrives as `{ pct config V | grep ... ; } && <action>`: run the
# guard for real against the fake guest's config, then answer the action.
if [[ "$cmd" == "{ pct config "* ]]; then
  guard="${cmd%%; \} && *}; }"
  vm="${cmd#\{ pct config }"; vm="${vm%% *}"
  [[ -e "$FAKE_STATE/present" ]] || exit 1
  conf="$(printf 'hostname: hal0-mx-%s\ntags: hal0-matrix\ncores: 8\n' "$vm"
    [[ -z "${FAKE_LOCK:-}" ]] || echo 'lock: create'
    [[ ! -s "$FAKE_STATE/description" ]] || desc_line)"
  GUARD="$guard" CONF="$conf" bash -c 'pct() { printf "%s\n" "$CONF"; }; export -f pct; exec bash -c "$GUARD"' || exit 1
  cmd="${cmd#*; \} && }"
  plain="${cmd//\\/}"
fi
if [[ " $* " != *" -n "* && " $* " != *" -tt "* ]]; then
  if [[ "$cmd" == *"hal0-src.tgz"* ]]; then cat > "$FAKE_STATE/tree.tgz"; else cat > "$FAKE_STATE/stdin.dump"; fi
fi
case "$cmd" in
  "free -g"*)
    # FAKE_MEM_AFTER: what every read after the first one shows (the memory
    # guard reads first, the watchdog after it). FAKE_MEM_FAIL_AFTER=N: reads
    # after the Nth cannot be made. FAKE_MEM_FAIL_ON=N: only the Nth fails.
    n=$(cat "$FAKE_STATE/free-reads" 2>/dev/null || echo 0); n=$((n + 1))
    echo "$n" > "$FAKE_STATE/free-reads"
    if [[ -n "${FAKE_MEM_FAIL_AFTER:-}" && "$n" -gt "$FAKE_MEM_FAIL_AFTER" ]]; then exit 255; fi
    [[ "${FAKE_MEM_FAIL_ON:-0}" != "$n" ]] || exit 255
    mem="${FAKE_MEM:-100}"
    # FAKE_SUM_SLEEP: memory is low from the moment the summary pull starts.
    [[ -z "${FAKE_SUM_SLEEP:-}" || ! -e "$FAKE_STATE/sum-started" ]] || mem=5
    # FAKE_LOW_DURING_UNINSTALL: memory is low from the moment the uninstall starts.
    [[ -z "${FAKE_LOW_DURING_UNINSTALL:-}" || ! -e "$FAKE_STATE/uninstall-started" ]] || mem=5
    # FAKE_LOW_DURING_PROOF: memory is low from the moment the proof starts.
    [[ -z "${FAKE_LOW_DURING_PROOF:-}" || ! -e "$FAKE_STATE/proof-started" ]] || mem=5
    if [[ -n "${FAKE_MEM_AFTER:-}" && "$n" -gt 1 ]]; then
      mem="$FAKE_MEM_AFTER"
      [[ -e "$FAKE_STATE/low-read-at" ]] || date +%s.%N > "$FAKE_STATE/low-read-at"
    fi
    printf '              total used free shared buff/cache available\nMem: 125 20 60 1 45 %s\n' "$mem"
    [[ -z "${FAKE_GPU_MEM:-}" ]] || printf 'gpu %s\n' "$FAKE_GPU_MEM"
    exit 0 ;;
  "pveam list local")
    printf 'Volume Size\nlocal:vztmpl/ubuntu-26.04-standard_26.04-1_amd64.tar.zst 1\nlocal:vztmpl/ubuntu-24.04-standard_24.04-1_amd64.tar.zst 1\n'
    exit 0 ;;
  "pvesm status"*)
    printf 'Name Type Status Total Used Available %%\nlocal dir active 1000000000 1 %s 1.0%%\n' "${FAKE_STORAGE_AVAIL:-500000000}"
    exit 0 ;;
  "pvesh get"*)
    if [[ -e "$FAKE_STATE/range-guest" ]]; then
      printf '[{"vmid": %s, "type": "lxc", "name": "other"}]\n' "$(cat "$FAKE_STATE/range-guest")"
    else echo '[]'; fi
    exit 0 ;;
  "if test -e /etc/pve/lxc/"*)
    # FAKE_PRESENT_AFTER=N: someone else's guest appears after N presence reads.
    if [[ -n "${FAKE_PRESENT_AFTER:-}" ]]; then
      n=$(cat "$FAKE_STATE/presence-reads" 2>/dev/null || echo 0); n=$((n + 1))
      echo "$n" > "$FAKE_STATE/presence-reads"
      [[ "$n" -le "$FAKE_PRESENT_AFTER" ]] || touch "$FAKE_STATE/present"
    fi
    if [[ -e "$FAKE_STATE/present" ]]; then echo present; else echo absent; fi
    exit 0 ;;
  "bash -s -- gpu"*)
    printf 'dev /dev/dri/renderD128,gid=44\nmajor 226\n'; exit 0 ;;
  "pct config "*)
    [[ -e "$FAKE_STATE/present" ]] || exit 2
    vm="${cmd#pct config }"
    printf 'hostname: hal0-mx-%s\ntags: hal0-matrix\ncores: 8\n' "${vm%% *}"
    [[ -z "${FAKE_LOCK:-}" ]] || echo 'lock: create'
    [[ ! -s "$FAKE_STATE/description" ]] || desc_line
    exit 0 ;;
  "pct create "*)
    # What a real pct create prints on its standard output (the unpacking, the
    # host key fingerprints); FAKE_CREATE_NOISE stands for it.
    [[ -z "${FAKE_CREATE_NOISE:-}" ]] || printf '%s\n' "$FAKE_CREATE_NOISE"
    # What a real pct create prints on its standard error when it fails.
    [[ -z "${FAKE_CREATE_ERR:-}" ]] || printf '%s\n' "$FAKE_CREATE_ERR" >&2
    [[ -z "${FAKE_CREATE_FAILS:-}" ]] || exit 1
    touch "$FAKE_STATE/create-started"
    [[ -z "${FAKE_CREATE_SLEEP:-}" ]] || sleep "$FAKE_CREATE_SLEEP"
    # The description this run asked for, as `pct config` would show it.
    d="${cmd#*--description }"; d="${d%% --*}"; d="${d//\\/}"
    [[ "$cmd" == *"--description "* ]] && printf '%s' "$d" > "$FAKE_STATE/description"
    # FAKE_DESC_ODD: the description reads back in a form the harness does not
    # know (its second line is the bare nonce). FAKE_CREATE_RC: the create made
    # the guest but its ssh call returned this status.
    [[ -z "${FAKE_DESC_ODD:-}" ]] || printf 'hal0-matrix run\n%s' "${d##* }" > "$FAKE_STATE/description"
    touch "$FAKE_STATE/present"
    [[ -z "${FAKE_CREATE_RC:-}" ]] || exit "$FAKE_CREATE_RC"
    exit 0 ;;
  *"pgrep -f"*)
    # FAKE_PGREP_BUSY_READS=N: the first N reads say a pct create is running.
    n=$(cat "$FAKE_STATE/pgrep-reads" 2>/dev/null || echo 0); n=$((n + 1))
    echo "$n" > "$FAKE_STATE/pgrep-reads"
    if [[ "$n" -le "${FAKE_PGREP_BUSY_READS:-0}" ]]; then echo busy; else echo idle; fi
    exit 0 ;;
  "pct reboot "*)
    touch "$FAKE_STATE/reboot-started"; printf '%s\n' "$cmd" >> "$FAKE_STATE/reboot.cmds"
    [[ -z "${FAKE_REBOOT_FAILS:-}" ]] || exit 1
    exit 0 ;;
  "pct start "*)
    [[ -z "${FAKE_START_FAILS:-}" ]] || exit 1
    [[ -z "${FAKE_START_HANGS:-}" ]] || exec sleep 5
    exit 0 ;;
  *"pct destroy "*)
    touch "$FAKE_STATE/destroy-started"
    [[ -z "${FAKE_DESTROY_HANGS:-}" ]] || exec sleep 5
    [[ -z "${FAKE_DESTROY_SLEEP:-}" ]] || sleep "$FAKE_DESTROY_SLEEP"
    [[ -z "${FAKE_DESTROY_FAILS:-}" ]] || exit 1
    rm -f "$FAKE_STATE/present"; exit 0 ;;
esac
case "$plain" in
  # The network wait asks for a global address first: FAKE_NO_ADDR=1 has none.
  *"ip -o -4 addr show"*)
    [[ -n "${FAKE_NO_ADDR:-}" ]] || echo '2: eth0    inet 192.0.2.7/24 brd 192.0.2.255 scope global dynamic eth0'
    exit 0 ;;
  *"ip -o -6 addr show"*) exit 0 ;;
  # The failed wait's one read of the guest's addresses and resolver file.
  *"cat /etc/resolv.conf"*)
    printf '2: eth0    inet 192.0.2.7/24 scope global eth0\n--- /etc/resolv.conf\nnameserver 192.0.2.1\n'
    exit 0 ;;
  *"getent hosts"*)
    # FAKE_NO_RESOLVER=1: the guest has an address, and no name resolves.
    [[ -z "${FAKE_NO_RESOLVER:-}" ]] || exit 2
    exit 0 ;;
  *"command -v curl"*) [[ -z "${FAKE_PREREQ_FAILS:-}" ]] || exit 1; exit 0 ;;
  # FAKE_PUSH_FAILS=<file name>: copying that file into the guest fails.
  *"cat > "*)
    [[ -z "${FAKE_PUSH_FAILS:-}" || "$plain" != *"cat > /root/${FAKE_PUSH_FAILS}"* ]] || exit 1
    exit 0 ;;
  *"mkdir -p /root/hal0-src"*) [[ -z "${FAKE_UNPACK_FAILS:-}" ]] || exit 1; exit 0 ;;
  *"-o /root/install.sh"*) [[ -z "${FAKE_DOWNLOAD_FAILS:-}" ]] || exit 1; exit 0 ;;
  *"collect.sh pre"*)
    [[ -z "${FAKE_BIG_PRE:-}" ]] || head -c "$FAKE_BIG_PRE" /dev/zero | tr '\0' x
    printf 'disk_used_bytes=1000\nnet_rx_bytes=100\nsetsid_wait=%s\n' "${FAKE_SETSID_WAIT:-yes}"
    snapshot pre_ "${FAKE_PRE_OVERRIDE:-}"
    exit 0 ;;
  *"collect.sh leftovers"*)
    # The snapshot after an uninstall: clean unless FAKE_LEFT_OVERRIDE says
    # otherwise ("key=value key=value", values without spaces).
    touch "$FAKE_STATE/leftovers-started"
    [[ -z "${FAKE_LEFTOVERS_SLEEP:-}" ]] || exec sleep "$FAKE_LEFTOVERS_SLEEP"
    [[ -z "${FAKE_LEFTOVERS_FAILS:-}" ]] || exit 1
    snapshot "" "${FAKE_LEFT_OVERRIDE:-}"
    exit 0 ;;
  # The proof step. The kill of its session (by its pidfile) comes first: the
  # run's own text names the pidfile too.
  *"hal0-matrix-proof.pid"*"kill -KILL -- -"*)
    touch "$FAKE_STATE/proof-killed"; printf '%s\n' "$plain" >> "$FAKE_STATE/proof-kill.cmds"; exit 0 ;;
  *"bash /root/proof.sh"*)
    # FAKE_PROOF_SLEEP hangs it; FAKE_PROOF_SSH_FAILS: the transport fails; FAKE_PROOF_OUT /
    # FAKE_PROOF_OUT_B: what part A / the --after-reboot run prints; FAKE_PROOF_REBOOT: part A
    # ends with the reboot request (FAKE_PROOF_REBOOT_ALWAYS: so does part B); FAKE_PROOF_RC;
    # FAKE_PROOF_BIG: bytes of noise first; FAKE_PROOF_SWAP_DESC: the guest's description
    # turns into another run's while the proof runs.
    n=$(cat "$FAKE_STATE/proof-runs" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "$FAKE_STATE/proof-runs"
    printf '%s\n' "$plain" >> "$FAKE_STATE/proof.cmds"
    date +%s.%N > "$FAKE_STATE/proof-started"
    [[ -z "${FAKE_PROOF_SWAP_DESC:-}" ]] || printf 'hal0-matrix run 0000000000000000' > "$FAKE_STATE/description"
    [[ -z "${FAKE_PROOF_SLEEP:-}" ]] || exec sleep "$FAKE_PROOF_SLEEP"
    [[ -z "${FAKE_PROOF_SSH_FAILS:-}" ]] || exit 255
    [[ -z "${FAKE_PROOF_BIG:-}" ]] || head -c "$FAKE_PROOF_BIG" /dev/zero | tr '\0' x
    if [[ "$plain" == *"--after-reboot"* ]]; then
      printf '%s\n' "${FAKE_PROOF_OUT_B-PROOF boot-check PASS the engine came up}"
      [[ -z "${FAKE_PROOF_REBOOT_ALWAYS:-}" ]] || echo PROOF-REBOOT-REQUEST
    else
      printf '%s\n' "${FAKE_PROOF_OUT-PROOF smoke PASS the proof ran}"
      # FAKE_PROOF_REBOOT_SECONDS: the request names the time part B needs
      [[ -z "${FAKE_PROOF_REBOOT:-}" ]] || echo "PROOF-REBOOT-REQUEST${FAKE_PROOF_REBOOT_SECONDS:+ $FAKE_PROOF_REBOOT_SECONDS}"
    fi
    printf 'hal0-matrix-proof-rc=%s\n' "${FAKE_PROOF_RC:-0}"
    exit "${FAKE_PROOF_RC:-0}" ;;
  *"find /root/hal0-proof"*)
    # `size name` lines; FAKE_PROOF_SIZES="name=bytes ..." overrides FAKE_PROOF_FILE_BYTES
    for f in ${FAKE_PROOF_FILES-smoke.txt}; do
      s="${FAKE_PROOF_FILE_BYTES:-20}"
      for o in ${FAKE_PROOF_SIZES:-}; do [[ "${o%%=*}" != "$f" ]] || s="${o#*=}"; done
      printf '%s %s\n' "$s" "$f"
    done
    exit 0 ;;
  *"random/boot_id"*)
    # a reboot gives the guest a new boot id (FAKE_BOOT_ID_SAME: it never comes back new)
    if [[ -e "$FAKE_STATE/reboot-started" && -z "${FAKE_BOOT_ID_SAME:-}" ]]; then echo aaaaaaaa-2; else echo aaaaaaaa-1; fi
    exit 0 ;;
  *"test -f /root/hal0-proof/"*)
    # a pull: `test -f FILE && head -c N FILE` (the cap is the guest's own)
    # FAKE_PROOF_PULL_SLEEP makes every pull slow
    [[ "$plain" =~ test\ -f\ /root/hal0-proof/([A-Za-z0-9._-]+) ]] || exit 1
    name="${BASH_REMATCH[1]}"
    printf '%s\n' "$plain" >> "$FAKE_STATE/pull.cmds"
    if [[ -n "${FAKE_PROOF_PULL_SLEEP:-}" && ( -z "${FAKE_PROOF_SLOW_FILES:-}" || " $FAKE_PROOF_SLOW_FILES " == *" $name "* ) ]]; then
      sleep "$FAKE_PROOF_PULL_SLEEP"
    fi
    n="${FAKE_PROOF_FILE_BYTES:-20}"
    for o in ${FAKE_PROOF_SIZES:-}; do [[ "${o%%=*}" != "$name" ]] || n="${o#*=}"; done
    if [[ "$plain" =~ head\ -c\ ([0-9]+) && "${BASH_REMATCH[1]}" -lt "$n" ]]; then n="${BASH_REMATCH[1]}"; fi
    head -c "$n" /dev/zero | tr '\0' f
    exit 0 ;;
  *"installer/uninstall.sh"*)
    touch "$FAKE_STATE/uninstall-started"
    printf '%s\n' "$plain" >> "$FAKE_STATE/uninstall.cmds"
    echo "uninstalling hal0"
    [[ -z "${FAKE_BIG_UNINSTALL:-}" ]] || head -c "$FAKE_BIG_UNINSTALL" /dev/zero | tr '\0' x
    if [[ -n "${FAKE_UNINSTALL_SLEEP:-}" ]]; then exec sleep "$FAKE_UNINSTALL_SLEEP"; fi
    # FAKE_UNINSTALL_SSH_FAILS: the transport fails (ssh's own 255, nothing from the guest).
    [[ -z "${FAKE_UNINSTALL_SSH_FAILS:-}" ]] || exit 255
    # FAKE_UNINSTALL_NO_LINE: the call ends with status 1 and the guest printed no status line
    # (what a refused ownership check or a lost connection looks like from here).
    [[ -z "${FAKE_UNINSTALL_NO_LINE:-}" ]] || exit 1
    # the guest's own shell reports the uninstaller's status on its last line
    printf 'hal0-matrix-uninstall-rc=%s\n' "${FAKE_UNINSTALL_RC:-0}"
    exit "${FAKE_UNINSTALL_RC:-0}" ;;
  *"kill -KILL -- -"*) touch "$FAKE_STATE/uninstall-killed"; printf '%s\n' "$plain" >> "$FAKE_STATE/kill.cmds"; exit 0 ;;
  *"collect.sh post"*)
    printf 'disk_used_bytes=5000\nnet_rx_bytes=900\nslot_count=2\nslots=a,b\nfailed_units=\ninstall_log=/var/log/hal0/install-1.log\nfailure_report=/tmp/hal0-install-report-1.txt\n'
    exit 0 ;;
  *"collect.sh probe"*)
    date +%s.%N > "$FAKE_STATE/probe-started"
    [[ -z "${FAKE_PROBE_SLEEP:-}" ]] || exec sleep "$FAKE_PROBE_SLEEP"
    # FAKE_PROBE_EMPTY: the probe printed nothing (a probe that died, no reply line at all).
    [[ -z "${FAKE_PROBE_EMPTY:-}" ]] || exit 0
    printf 'api_health_s=3\ndoctor_ok=10\ndoctor_warn=1\ndoctor_critical=0\ndoctor_exit=0\nchat_ok=1\nchat_first_token_s=0.5\nchat_model=m\nmemory_write_ok=1\nmemory_read_ok=1\nhermes_reply_ok=%s\nhermes_reply_s=2\n' "${FAKE_HERMES_OK:-1}"
    exit 0 ;;
  *"collect.sh diag"*)
    # The diagnostic collector: text in sections. FAKE_DIAG_SLEEP hangs it,
    # FAKE_DIAG_RC is the status of the call.
    touch "$FAKE_STATE/diag-started"
    [[ -z "${FAKE_DIAG_SLEEP:-}" ]] || exec sleep "$FAKE_DIAG_SLEEP"
    [[ -z "${FAKE_BIG_DIAG:-}" ]] || { head -c "$FAKE_BIG_DIAG" /dev/zero | tr '\0' x; exit 0; }
    printf '### recall\nfake recall diag\n### agent\nfake agent diag\n'
    exit "${FAKE_DIAG_RC:-0}" ;;
  *"cat /var/log/hal0/install-1.log"*)
    [[ -z "${FAKE_BIG_LOG:-}" ]] || head -c "$FAKE_BIG_LOG" /dev/zero | tr '\0' x
    echo "the install log"; exit 0 ;;
  *"cat /tmp/hal0-install-report-1.txt"*) echo "the failure report"; exit 0 ;;
  *"cat /root/hal0-summary.json"*)
    touch "$FAKE_STATE/sum-started"
    [[ -z "${FAKE_SUM_SLEEP:-}" ]] || exec sleep "$FAKE_SUM_SLEEP"
    echo '{"hal0_version": "9.9.9", "elapsed_seconds": 7, "step_durations_seconds": {"Pre-flight checks": 2}, "warnings": 0, "errors": 0}'
    exit 0 ;;
  *"hal0 --version"*) printf '%s\n' "${FAKE_VERSION-hal0 1.8.2}"; exit 0 ;;
  *"summary-json"*)
    touch "$FAKE_STATE/install-started"
    echo "installing hal0"
    [[ -z "${FAKE_BIG_INSTALL:-}" ]] || head -c "$FAKE_BIG_INSTALL" /dev/zero | tr '\0' x
    if [[ -n "${FAKE_INSTALL_SLEEP:-}" ]]; then exec sleep "$FAKE_INSTALL_SLEEP"; fi
    exit "${FAKE_INSTALL_RC:-0}" ;;
esac
echo "fake ssh: unexpected command: $cmd" >&2
exit 97
"""


# Rule for every fake ssh in these tests: a test must stay harmless when the
# code under test is wrong, so the fake cuts its own output and never reads an endless source.
class Host:
    def __init__(self, tmp_path: Path):
        self.root = tmp_path / "host"
        self.root.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.state = self.root / "state"
        self.state.mkdir()
        self.log = self.state / "ssh.log"
        self.log.write_text("")
        (self.bin / "ssh-body").write_text(FAKE_SSH)
        ssh = self.bin / "ssh"
        # Whatever the fake emits is cut at 1 MiB, whatever the code under test
        # does: a wrong implementation must stay harmless. The cut on stdout is
        # a pipeline stage, so this script exits only after every byte was
        # forwarded: a relay left running after the exit would be hung up with
        # the output unread when the pty's session leader (this script) is gone.
        # stderr's relay ignores that hang-up for the same reason.
        ssh.write_text(
            "#!/usr/bin/env bash\n"
            "set -o pipefail\n"
            "exec 2> >(trap '' HUP; head -c 1048576 >&2)\n"
            f'bash {self.bin}/ssh-body "$@" | head -c 1048576\n'
        )
        ssh.chmod(0o755)
        for name in ("pct", "pveam", "pvesm", "pvesh"):
            p = self.bin / name
            p.write_text(f"#!/bin/sh\necho 'real {name} called locally' >&2\nexit 98\n")
            p.chmod(0o755)
        self.out = tmp_path / "out"

    def env(self, **extra: str) -> dict[str, str]:
        return {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "HOME": str(self.root),
            "HAL0_PVE": "testpve",
            "HAL0_MATRIX_DESTROY_SLEEP": "0",
            "FAKE_STATE": str(self.state),
            "HAL0_MATRIX_REPORT_ROOT": str(self.root / "reports"),
            **extra,
        }

    def calls(self) -> list[str]:
        return [x for x in self.log.read_text().splitlines() if x]

    def run(self, *args: str, script: Path = RUN_SHAPE, **env: str):
        # Own session, so that whatever the code under test leaves running
        # (a watchdog, a sleep) is killed with its group on every exit path.
        proc = subprocess.Popen(
            ["bash", str(script), *args],
            env=self.env(**env),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            out, err = proc.communicate(timeout=180)
        finally:
            kill_group(proc)
        return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)

    def dry(self, shape: str, *args: str, **env: str):
        return self.run(shape, "--dry-run", "--out", str(self.out), *args, **env)


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path)


def kill_group(proc: subprocess.Popen) -> None:
    """Kill the whole process group of a test's process (it runs in its own
    session); only "no such process" is ignored."""
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)


def spawn(host: Host, *args: str, **env: str) -> subprocess.Popen:
    """Start run-shape.sh in a new session; the caller kills the group in a finally."""
    return subprocess.Popen(
        ["bash", str(RUN_SHAPE), *args],
        env=host.env(**env),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )


def plan_lines(proc) -> list[str]:
    return [x for x in proc.stdout.splitlines() if x.startswith("[dry-run]")]


# --- refusals --------------------------------------------------------------


def test_refuses_shape_not_runnable(host):
    r = host.run("baremetal-amd")
    assert r.returncode == 2
    assert "not runnable" in r.stderr
    assert host.calls() == []


def test_refuses_unknown_shape_and_bad_source(host):
    assert host.run("no-such-shape").returncode == 2
    assert host.run("u2404-cpu", "--source", "weird").returncode == 2
    assert host.run("u2404-cpu", "--source", "tree:/no/such/dir/anywhere").returncode == 2
    assert host.calls() == []


def test_refuses_when_host_low_on_memory(host):
    r = host.run("u2404-cpu", "--out", str(host.out), FAKE_MEM="5")
    assert r.returncode == 2
    assert "5 GB" in r.stderr
    assert not any("pct create" in c for c in host.calls())
    assert not host.out.exists()


def test_run_shape_passes_devices_to_the_guard(host):
    gpu_mem = f"{2 * 1024**3} {96 * 1024**3}"
    r = host.run("u2604-gpu", "--out", str(host.out), FAKE_MEM="16", FAKE_GPU_MEM=gpu_mem)
    assert r.returncode == 2
    assert "16 GB available now, the floor is 22 GB" in r.stderr
    assert "limit is 32 GB, so 54 GB are needed" in r.stderr  # floor 22 + 32 GB
    assert "gpu memory: 2 GB used of 96 GB" in r.stderr
    assert not any("pct create" in c for c in host.calls())
    cpu = host.run("u2404-cpu", "--dry-run", "--out", str(host.out), FAKE_MEM="20")
    assert cpu.returncode == 0, cpu.stderr


def test_the_start_guard_counts_the_containers_whole_memory(host):
    r = host.run("u2404-cpu", "--out", str(host.out), FAKE_MEM="19")
    assert r.returncode == 2
    assert (
        "19 GB available now, the floor is 12 GB, the container's limit is 8 GB, "
        "so 20 GB are needed"
    ) in r.stderr
    assert not any("pct create" in c for c in host.calls())
    assert not host.out.exists()


def test_the_start_guard_lets_a_cpu_shape_start_at_the_sum(host):
    r = host.dry("u2404-cpu", FAKE_MEM="20")
    assert r.returncode == 0, r.stderr


def test_dry_run_plan_shows_the_needed_sum(host):
    r = host.dry("u2404-cpu")
    assert r.returncode == 0, r.stderr
    plan = "\n".join(plan_lines(r))
    assert "host must show 20 GB available to start" in plan
    assert "8192 MB" in plan
    gpu = "\n".join(plan_lines(host.dry("u2604-gpu")))
    assert "host must show 54 GB available to start" in gpu


NS = "192.0.2.53 2001:db8::53"  # documentation addresses only


def test_dry_run_plan_shows_the_nameserver_and_the_create_carries_it(host):
    r = host.dry("u2604-cpu-unattended", HAL0_MATRIX_NAMESERVER=NS)
    assert r.returncode == 0, r.stderr
    lines = plan_lines(r)
    assert any(f"nameserver for the guest: {NS}" in ln for ln in lines), lines
    create = next(ln for ln in lines if ln.startswith("[dry-run] ssh pct create"))
    assert "--nameserver 192.0.2.53,2001:db8::53 " in create
    none = plan_lines(host.dry("u2604-cpu-unattended"))
    assert any("nameserver for the guest: none set" in ln for ln in none)
    assert not any(
        ln.startswith("[dry-run] ssh pct create") and "--nameserver" in ln for ln in none
    )


@pytest.mark.parametrize(
    "value", ["192.0.2.53; id", "dns.example", "192.0.2.1 192.0.2.2 192.0.2.3 192.0.2.4"]
)
def test_a_bad_nameserver_is_refused_before_any_call_to_the_host(host, value):
    r = host.run(
        "u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out),
        HAL0_MATRIX_NAMESERVER=value,
    )  # fmt: skip
    assert r.returncode == 2
    assert "HAL0_MATRIX_NAMESERVER" in r.stderr
    assert host.calls() == []
    assert not host.out.exists()


def test_a_real_run_passes_the_nameserver_to_pct_create(host):
    r = host.run(
        "u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out),
        HAL0_MATRIX_NAMESERVER=NS,
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    create = next(c for c in host.calls() if "pct create" in c)
    assert "--nameserver 192.0.2.53,2001:db8::53 " in create


def test_a_guest_that_resolves_nothing_says_so_and_names_the_variable(host):
    r = host.run(
        "u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out),
        FAKE_NO_RESOLVER="1", HAL0_MATRIX_TIMEOUT_NETWORK="1", HAL0_MATRIX_POLL_SLEEP="0.2",
    )  # fmt: skip
    assert r.returncode == 1
    assert (
        "guest 172 did not resolve hal0.dev within 1s; if the host's resolver does not "
        "answer from a new container, set HAL0_MATRIX_NAMESERVER"
    ) in r.stderr
    assert "net_state=no_resolver" in (host.out / "run.txt").read_text().splitlines()
    assert "nameserver 192.0.2.1" in (host.out / "network.txt").read_text()
    assert not (host.state / "present").exists(), "the container is still destroyed"
    assert not any("install.sh" in c or "summary-json" in c for c in host.calls())


def test_a_guest_with_no_address_says_so_with_advice_about_the_bridge(host):
    r = host.run(
        "u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out),
        FAKE_NO_ADDR="1", HAL0_MATRIX_TIMEOUT_NETWORK="1", HAL0_MATRIX_POLL_SLEEP="0.2",
    )  # fmt: skip
    assert r.returncode == 1
    assert "has no global address" in r.stderr and "DHCP" in r.stderr
    assert "HAL0_MATRIX_NAMESERVER" not in r.stderr
    assert "net_state=no_address" in (host.out / "run.txt").read_text().splitlines()
    assert not (host.state / "present").exists()


NO_NET = {"HAL0_MATRIX_TIMEOUT_NETWORK": "1", "HAL0_MATRIX_POLL_SLEEP": "0.2"}
EARLY_ENDS = [
    pytest.param("create_failed", "u2604-cpu-unattended", {"FAKE_CREATE_FAILS": "1"}, id="create"),
    pytest.param("start_failed", "u2604-cpu-unattended", {"FAKE_START_FAILS": "1"}, id="start"),
    pytest.param(
        "no_network", "u2604-cpu-unattended", {"FAKE_NO_RESOLVER": "1", **NO_NET}, id="no-resolver"
    ),
    pytest.param(
        "no_network", "u2604-cpu-unattended", {"FAKE_NO_ADDR": "1", **NO_NET}, id="no-address"
    ),
    pytest.param("prereq_failed", "u2604-cpu-unattended", {"FAKE_PREREQ_FAILS": "1"}, id="prereqs"),
    pytest.param(
        "push_failed", "u2604-cpu-unattended", {"FAKE_PUSH_FAILS": "collect.sh"}, id="push"
    ),
    pytest.param(
        "download_failed", "u2604-cpu-terminal", {"FAKE_DOWNLOAD_FAILS": "1"}, id="download"
    ),
]


def _assert_early_end(host, r, reason: str, *, destroyed: bool = True):
    assert r.returncode == 1, r.stderr
    lines = (host.out / "run.txt").read_text().splitlines()
    assert f"ended={reason}" in lines, lines
    at = lines.index(f"ended={reason}")
    assert lines[at + 1].startswith("ended_detail="), lines
    detail = lines[at + 1].removeprefix("ended_detail=")
    assert detail and len(detail) <= 200
    if destroyed:
        assert lines.index("destroyed=172") > at, "the reason is recorded before the destroy"
    result = json.loads((host.out / "result.json").read_text())
    assert result["aborted"] == reason
    assert result["abort_detail"] == detail
    assert result["install_exit_code"] is None
    assert not (host.state / "present").exists()
    return detail


@pytest.mark.parametrize(("reason", "shape", "env"), EARLY_ENDS)
def test_every_early_end_records_its_reason_in_run_txt_and_result_json(host, reason, shape, env):
    r = host.run(shape, "--vmid", "172", "--out", str(host.out), **env)
    detail = _assert_early_end(host, r, reason, destroyed=reason != "create_failed")
    if reason == "no_network":
        assert detail.split(":")[0] in ("no_resolver", "no_address")
    assert not any("summary-json" in c for c in host.calls()), "the install never started"


@pytest.mark.parametrize(
    "env",
    [
        pytest.param({"FAKE_NO_RESOLVER": "1", **NO_NET}, id="no-network"),
        pytest.param({"FAKE_PUSH_FAILS": "collect.sh"}, id="push-failed"),
        pytest.param({"FAKE_PREREQ_FAILS": "1"}, id="prereqs"),
    ],
)
def test_the_collector_is_not_run_when_it_was_never_copied_in(host, env):
    r = host.run("u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out), **env)
    assert r.returncode == 1
    assert "collect post failed" not in r.stderr and "collect pre failed" not in r.stderr
    assert r.stderr.count("collection skipped: collect.sh was never copied into the guest") == 1
    assert not any(
        f"collect.sh\\ {step}" in c for step in ("pre", "post", "probe") for c in host.calls()
    )
    assert not any("hal0-summary.json" in c for c in host.calls()), "nothing to pull either"
    err = host.out / "collect.err"
    assert not err.exists() or err.read_text() == ""
    assert not (host.state / "present").exists(), "the container is still destroyed"


def test_a_run_that_copied_the_collector_in_still_collects_after_a_failed_install(host):
    r = host.run(
        "u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out), FAKE_INSTALL_RC="1"
    )
    assert "collection skipped" not in r.stderr
    assert any("collect.sh\\ post" in c for c in host.calls())


NOISE = "extracting archive 'template.tar.zst'\nCreating SSH host key 'ssh_host_ed25519_key'"


def test_standard_output_carries_only_the_result_path_and_the_create_output_is_kept(host):
    r = host.run(
        "u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out), FAKE_CREATE_NOISE=NOISE
    )
    assert r.returncode == 0, r.stderr
    assert r.stdout.splitlines() == [str(host.out / "result.json")]
    log = (host.out / "create.log").read_text()
    assert "extracting archive" in log and "Creating SSH host key" in log
    assert "extracting archive" not in r.stderr


def test_a_failed_create_says_where_its_output_is(host):
    r = host.run(
        "u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out),
        FAKE_CREATE_NOISE=NOISE, FAKE_CREATE_FAILS="1",
    )  # fmt: skip
    assert r.returncode == 1
    assert r.stdout == ""
    assert f"could not create container 172; pct's output is in {host.out}/create.log" in r.stderr
    assert "extracting archive" in (host.out / "create.log").read_text()


def test_a_failed_create_keeps_pcts_error_output_in_create_log_too(host):
    err = "unable to create CT 172 - storage 'local' does not support container directories"
    r = host.run(
        "u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out),
        FAKE_CREATE_NOISE=NOISE, FAKE_CREATE_ERR=err, FAKE_CREATE_FAILS="1",
    )  # fmt: skip
    assert r.returncode == 1
    log = (host.out / "create.log").read_text()
    assert err in log and "extracting archive" in log, "both streams are kept"
    assert f"pct's output is in {host.out}/create.log" in r.stderr


def test_a_create_refused_before_pct_ran_does_not_point_at_create_log(host):
    r = host.run(
        "u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out),
        HAL0_MATRIX_BRIDGE="not a bridge",
    )  # fmt: skip
    assert r.returncode == 1
    assert not any("pct create" in c for c in host.calls())
    assert "pct's output is in" not in r.stderr
    assert "create.log" not in r.stderr
    assert "bad HAL0_MATRIX_BRIDGE" in r.stderr, (
        "the reason for the refusal still reaches the person"
    )


def test_the_dry_run_creates_no_create_log(host):
    r = host.dry("u2604-cpu-unattended")
    assert r.returncode == 0, r.stderr
    assert not host.out.exists()


@pytest.mark.parametrize("shape", ["u2604-cpu-unattended", "u2604-cpu-terminal"])
def test_every_guest_command_runs_with_lc_all_c_whatever_the_operators_locale(host, shape):
    # The operator's en_US.UTF-8 reached the guest through ssh's SendEnv and made
    # every guest bash print a setlocale warning ahead of the real error.
    r = host.run(
        shape, "--vmid", "172", "--out", str(host.out),
        LC_ALL="en_US.UTF-8", LANG="en_US.UTF-8",
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    execs = [c for c in host.calls() if "pct exec 172" in c]
    assert execs
    for call in execs:
        assert (
            "pct exec 172 -- env LC_ALL=C.UTF-8 LANG=C.UTF-8 PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin bash -c"
            in call
        ), call
    seen = (host.state / "locale.log").read_text().split()
    assert seen and set(seen) == {"C"}, "no call to the host carries the operator's locale"


def test_the_tree_push_and_unpack_failures_record_their_reasons(host, tmp_path):
    tree = _git_tree(tmp_path)
    r = host.run(
        "u2404-cpu", "--vmid", "172", "--out", str(host.out),
        "--source", f"tree:{tree}", FAKE_PUSH_FAILS="hal0-src.tgz",
    )  # fmt: skip
    _assert_early_end(host, r, "tree_push_failed")
    out2 = tmp_path / "out2"
    r = host.run(
        "u2404-cpu", "--vmid", "172", "--out", str(out2),
        "--source", f"tree:{tree}", FAKE_UNPACK_FAILS="1",
    )  # fmt: skip
    host.out = out2
    _assert_early_end(host, r, "tree_unpack_failed")


def test_the_report_row_of_a_run_that_ended_early_is_not_empty(host):
    host.run(
        "u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out / "run1"),
        FAKE_NO_RESOLVER="1", **NO_NET,
    )  # fmt: skip
    r = subprocess.run(
        ["python3", "-I", str(REPO / "scripts" / "install-matrix" / "report.py"), str(host.out)],
        capture_output=True, text=True, check=False, timeout=30,
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    assert "no network" in r.stdout
    assert "aborted: no_network" in r.stdout


def test_dry_run_plan_shows_the_probe_deadline_and_its_override(host):
    default = "\n".join(plan_lines(host.dry("u2604-cpu-unattended")))
    assert "probe deadline: 2700 s" in default
    set_to = "\n".join(
        plan_lines(host.dry("u2604-cpu-unattended", HAL0_MATRIX_TIMEOUT_PROBE="1200"))
    )
    assert "probe deadline: 1200 s" in set_to
    for bad in ("0", "12x", "-5", ""):
        got = "\n".join(plan_lines(host.dry("u2604-cpu-unattended", HAL0_MATRIX_TIMEOUT_PROBE=bad)))
        assert "probe deadline: 2700 s" in got, bad


def test_the_probe_deadline_override_ends_a_slow_probe(host):
    """HAL0_MATRIX_TIMEOUT_PROBE=2 against a probe that sleeps 6 s: the probe
    is cut by its 2 s deadline, the run goes on and still destroys its container."""
    r = host.run(
        "u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out),
        HAL0_MATRIX_TIMEOUT_PROBE="2", FAKE_PROBE_SLEEP="6",
    )  # fmt: skip
    assert "collect probe failed" in r.stderr, r.stderr
    assert (host.state / "probe-started").exists()
    note = (host.out / "collect.err").read_text()
    assert "passed its 2s deadline" in note, note
    assert not (host.state / "present").exists()


def _watch_env(**extra):
    return {"HAL0_MATRIX_WATCH_SECONDS": "1", **extra}


def test_watchdog_stops_the_install_when_host_memory_falls(host):
    r = host.run(
        "u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out),
        **_watch_env(FAKE_MEM_AFTER="5", FAKE_INSTALL_SLEEP="20"),
    )  # fmt: skip
    assert r.returncode == 1, r.stderr
    assert "host memory fell below 12 GB (5 GB available)" in r.stderr
    note = (host.out / "run.txt").read_text().splitlines()
    assert "aborted=host_memory_low" in note
    result = json.loads((host.out / "result.json").read_text())
    assert result["aborted"] == "host_memory_low"
    assert result["abort_detail"] == "host memory fell below 12 GB (5 GB available)"
    assert not (host.state / "present").exists(), "the normal cleanup destroyed it"
    assert "LEFT BEHIND" not in r.stderr
    assert (host.out / "result.json").exists(), "what was measured is still saved"


def test_a_low_reading_stops_the_host_call_in_progress_at_once(host):
    """N1: the probe is a long host call. A low reading while it runs must
    start cleanup within 3 seconds, not when the call returns."""
    proc = spawn(
        host, "u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out),
        **_watch_env(
            HAL0_MATRIX_WATCH_SECONDS="3", FAKE_MEM_AFTER="5", FAKE_PROBE_SLEEP="15"
        ),
    )  # fmt: skip
    try:
        proc.communicate(timeout=60)
    finally:
        kill_group(proc)
    probe_at = float((host.state / "probe-started").read_text())
    low_at = float((host.state / "low-read-at").read_text())
    assert probe_at < low_at, "the low reading must come while the probe call is running"
    # Cleanup's first host call is the wait for a running `pct create`.
    times = [x.split(" ", 1) for x in (host.state / "ssh.times").read_text().splitlines()]
    cleanup_at = next(float(t) for t, c in times if "pgrep -f" in c and float(t) > low_at)
    assert cleanup_at - low_at < 3, (
        f"cleanup began {cleanup_at - low_at:.1f}s after the low reading"
    )
    assert json.loads((host.out / "result.json").read_text())["aborted"] == "host_memory_low"
    assert not (host.state / "present").exists()


def _run_within(host, seconds, *args, **env):
    """run-shape.sh in its own session, killed by group in a finally; returns
    (status, stdout, stderr)."""
    proc = subprocess.Popen(
        ["bash", str(RUN_SHAPE), *args],
        env=host.env(**env),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=seconds)
    finally:
        kill_group(proc)
    return proc.returncode, out, err


def _assert_cleanup_reached_the_runs_stderr(host, rc, out, err):
    assert rc == 1, err
    assert "aborting: host memory fell below 12 GB (5 GB available)" in err
    assert "LEFT BEHIND: 172 (destroy it with: ssh testpve pct destroy 172 --force --purge)" in err
    line = "container 172 exists; if this run dies, destroy it with: ssh testpve pct destroy 172"
    assert err.count(line) >= 2, "once after the create, once at the start of cleanup"
    note = (host.out / "run.txt").read_text().splitlines()
    assert "left_behind=172" in note
    assert "aborted=host_memory_low" in note
    ce = host.out / "collect.err"
    text = ce.read_text(errors="replace") if ce.exists() else ""
    assert "LEFT BEHIND" not in text and "aborting:" not in text, "cleanup wrote into collect.err"
    assert out == "", "cleanup's messages stay off stdout, which carries only the result path"


def test_an_abort_during_the_probe_reports_left_behind_on_the_runs_stderr(host):
    """M1: the probe call redirects stderr to collect.err. Cleanup, started by
    the abort while that call runs, must still write to the run's own stderr."""
    rc, out, err = _run_within(
        host, 60, "u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out),
        **_watch_env(
            HAL0_MATRIX_WATCH_SECONDS="2", FAKE_MEM_AFTER="5", FAKE_PROBE_SLEEP="8",
            FAKE_DESTROY_FAILS="1",
        ),
    )  # fmt: skip
    _assert_cleanup_reached_the_runs_stderr(host, rc, out, err)


def test_an_abort_during_a_pull_reports_left_behind_on_the_runs_stderr(host):
    """M1: the pulls redirect stderr to /dev/null; the abort's messages and
    LEFT BEHIND must not go there."""
    rc, out, err = _run_within(
        host, 60, "u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out),
        **_watch_env(
            HAL0_MATRIX_WATCH_SECONDS="2", FAKE_SUM_SLEEP="8", FAKE_DESTROY_FAILS="1",
        ),
    )  # fmt: skip
    _assert_cleanup_reached_the_runs_stderr(host, rc, out, err)


@pytest.mark.parametrize(
    "env",
    [
        {"FAKE_MEM_AFTER": "5"},
        {"FAKE_MEM_FAIL_AFTER": "1"},
    ],
    ids=["host_memory_low", "host_unreachable"],
)
def test_after_an_abort_cleanup_destroys_first_and_collects_nothing(host, env):
    """N2: with the host short of memory, the container goes before anything is
    collected from it; the result comes from what is already on this side."""
    r = host.run(
        "u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out),
        **_watch_env(FAKE_INSTALL_SLEEP="10", **env),
    )  # fmt: skip
    assert r.returncode == 1, r.stderr
    calls = host.calls()
    install_at = max(i for i, c in enumerate(calls) if "summary-json" in c)
    after = calls[install_at + 1 :]
    destroy_at = next(i for i, c in enumerate(after) if "pct destroy 172" in c)
    assert not [c for c in after[:destroy_at] if "pct exec" in c], "nothing is run in the guest"
    assert not [c for c in after if "collect.sh post" in c or "install-1.log" in c], after
    assert not [c for c in after if "hal0-summary.json" in c]
    result = json.loads((host.out / "result.json").read_text())
    assert result["aborted"] in ("host_memory_low", "host_unreachable")
    assert result["abort_detail"]
    assert not (host.state / "present").exists()


def _session_members(sid: int) -> list[str]:
    out = subprocess.run(
        ["pgrep", "-a", "-s", str(sid)], capture_output=True, text=True, check=False, timeout=10
    )
    return [x for x in out.stdout.splitlines() if x]


def test_a_killed_run_leaves_no_watchdog_and_no_lock_behind(host):
    """N3: after kill -9 of the main shell the watchdog ends by itself, with the
    processes the run had started, and a new run can take the lock."""
    import fcntl

    proc = spawn(
        host, "u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out),
        **_watch_env(FAKE_INSTALL_SLEEP="20"),
    )  # fmt: skip
    try:
        deadline = time.monotonic() + 60
        while not (host.state / "install-started").exists():
            assert proc.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        time.sleep(2.5)  # a few watchdog ticks while the install runs
        assert len(_session_members(proc.pid)) > 2, "the run's processes should be there"
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=30)
        deadline = time.monotonic() + 8
        left = _session_members(proc.pid)
        while left and time.monotonic() < deadline:
            time.sleep(0.2)
            left = _session_members(proc.pid)
        assert not left, f"processes of the killed run remain: {left}"
        with open(host.root / "reports" / ".lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        kill_group(proc)


def test_watchdog_aborts_after_three_unreadable_readings_in_a_row(host):
    r = host.run(
        "u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out),
        **_watch_env(FAKE_MEM_FAIL_AFTER="1", FAKE_INSTALL_SLEEP="20"),
    )  # fmt: skip
    assert r.returncode == 1, r.stderr
    assert "aborted=host_unreachable" in (host.out / "run.txt").read_text().splitlines()
    assert json.loads((host.out / "result.json").read_text())["aborted"] == "host_unreachable"
    assert not (host.state / "present").exists()
    assert int((host.state / "free-reads").read_text()) == 4  # the guard + three


def test_one_unreadable_reading_is_not_a_reason_to_abort(host):
    r = host.run(
        "u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out),
        **_watch_env(FAKE_MEM_FAIL_ON="2", FAKE_INSTALL_SLEEP="4"),
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    assert "aborted=" not in (host.out / "run.txt").read_text()
    assert json.loads((host.out / "result.json").read_text())["aborted"] is None


def _wait_for(path: Path, proc: subprocess.Popen, seconds: float = 60) -> None:
    deadline = time.monotonic() + seconds
    while not path.exists():
        assert proc.poll() is None and time.monotonic() < deadline, f"{path.name} never appeared"
        time.sleep(0.05)


def test_a_watchdog_that_dies_ends_the_run_as_an_abort_through_cleanup(host):
    """The watchdog is killed (SIGKILL) while the install runs. The run must not
    go on unmonitored: within a watch interval and a small margin it aborts with
    watchdog_died and the usual cleanup destroys the container."""
    proc = spawn(
        host, "u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out),
        **_watch_env(FAKE_INSTALL_SLEEP="25"),
    )  # fmt: skip
    try:
        _wait_for(host.state / "install-started", proc)
        _wait_for(host.out / "watchdog.pid", proc)
        pid = int((host.out / "watchdog.pid").read_text().strip())
        killed_at = time.monotonic()
        os.kill(pid, signal.SIGKILL)
        err = proc.communicate(timeout=40)[1]
        took = time.monotonic() - killed_at
    finally:
        kill_group(proc)
    assert proc.returncode == 1, err
    assert took < 10, f"the run took {took:.1f}s to notice, the install sleeps 25s"
    assert "aborting:" in err and "watchdog" in err
    assert "aborted=watchdog_died" in (host.out / "run.txt").read_text().splitlines()
    assert json.loads((host.out / "result.json").read_text())["aborted"] == "watchdog_died"
    assert not (host.state / "present").exists(), "the normal cleanup destroyed it"
    assert "LEFT BEHIND" not in err


def test_a_dead_watchdog_with_a_failing_destroy_reports_left_behind(host):
    proc = spawn(
        host, "u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out),
        **_watch_env(FAKE_INSTALL_SLEEP="25", FAKE_DESTROY_FAILS="1"),
    )  # fmt: skip
    try:
        _wait_for(host.state / "install-started", proc)
        _wait_for(host.out / "watchdog.pid", proc)
        os.kill(int((host.out / "watchdog.pid").read_text().strip()), signal.SIGKILL)
        err = proc.communicate(timeout=60)[1]
    finally:
        kill_group(proc)
    assert proc.returncode == 1, err
    assert "LEFT BEHIND: 172 (destroy it with: ssh testpve pct destroy 172 --force --purge)" in err


def test_the_memory_watch_stays_in_force_while_cleanup_collects(host):
    """An interrupted run collects from the guest in cleanup. Host memory
    falling then must cut the collection short and let the destroy go on: the
    summary pull would hang for 40s, the run must be done well before."""
    proc = spawn(
        host, "u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out),
        **_watch_env(FAKE_INSTALL_SLEEP="25", FAKE_SUM_SLEEP="40"),
    )  # fmt: skip
    try:
        _wait_for(host.state / "install-started", proc)
        time.sleep(1.5)
        os.kill(proc.pid, signal.SIGTERM)
        started = time.monotonic()
        err = proc.communicate(timeout=60)[1]
        took = time.monotonic() - started
    finally:
        kill_group(proc)
    assert (host.state / "sum-started").exists(), "the collection reached the summary pull"
    assert took < 20, f"cleanup took {took:.1f}s: the collection was not cut short"
    assert not (host.state / "present").exists(), "the destroy went on"
    assert "LEFT BEHIND" not in err
    assert "aborted=host_memory_low" in (host.out / "run.txt").read_text().splitlines()


def test_the_result_says_which_hal0_version_was_installed(host):
    r = host.run("u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out))
    assert r.returncode == 0, r.stderr
    assert json.loads((host.out / "result.json").read_text())["installed_version"] == "1.8.2"
    assert any("hal0 --version" in c.replace("\\", "") for c in host.calls())


@pytest.mark.parametrize(
    "answer",
    ["", "hal0 1.8.2; id", "something else entirely", "hal0 " + "9" * 300, "no version here"],
    ids=["empty", "injection", "wrong-shape", "too-long", "none"],
)
def test_a_guest_answer_that_is_not_a_version_is_not_recorded(host, answer):
    r = host.run(
        "u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out), FAKE_VERSION=answer
    )
    assert r.returncode == 0, r.stderr
    assert json.loads((host.out / "result.json").read_text())["installed_version"] is None
    assert "installed_version" not in (host.out / "run.txt").read_text()


def test_the_harness_makes_its_small_files_in_the_runs_output_folder(host, tmp_path):
    """TMPDIR (RAM on the machine that runs the harness) points nowhere: a run
    that needed the default temp directory for the watchdog or the create
    status file would fail."""
    r = host.run(
        "u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out),
        TMPDIR=str(tmp_path / "no-such-temp-dir"),
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    assert not (tmp_path / "no-such-temp-dir").exists()
    assert not [p.name for p in host.out.iterdir() if p.name.startswith(("watch.", "create-rc."))]


def _capped(**extra):
    return {"HAL0_MATRIX_MAX_STREAM_BYTES": "4096", **extra}


def _notes(host) -> list[str]:
    return (host.out / "run.txt").read_text().splitlines()


def test_the_unattended_transcript_is_cut_at_the_cap(host):
    r = host.run(
        "u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out),
        **_capped(FAKE_BIG_INSTALL="20000"),
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    assert (host.out / "transcript.txt").stat().st_size == 4096
    assert "truncated=transcript" in _notes(host)
    assert (host.out / "result.json").exists()


def test_a_transcript_under_the_cap_is_not_noted(host):
    r = host.run("u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out), **_capped())
    assert r.returncode == 0, r.stderr
    assert not [x for x in _notes(host) if x.startswith("truncated=")]


def test_collect_output_is_cut_at_the_cap(host):
    r = host.run(
        "u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out),
        **_capped(FAKE_BIG_PRE="20000"),
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    assert (host.out / "pre.txt").stat().st_size == 4096
    assert "truncated=pre" in _notes(host)


def test_a_huge_install_log_pull_is_cut_at_the_cap(host):
    r = host.run(
        "u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out),
        **_capped(FAKE_BIG_LOG="20000"),
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    assert (host.out / "install.log").stat().st_size == 4096
    assert "truncated=install.log" in _notes(host)


def test_refuses_a_vmid_that_already_exists(host):
    (host.state / "present").touch()
    r = host.run("u2404-cpu", "--vmid", "172", "--out", str(host.out))
    assert r.returncode == 2
    assert not any("pct create" in c or "pct destroy" in c for c in host.calls())


def test_a_refused_create_never_destroys_the_guest_it_found(host):
    """Another run's guest appears at the VMID after this run's pre-check. The
    create refuses; cleanup must leave that guest alone (it carries the tag and
    the hostname, but not this run's nonce, and this run never created it)."""
    r = host.run("u2404-cpu", "--vmid", "172", "--out", str(host.out), FAKE_PRESENT_AFTER="1")
    assert r.returncode == 1, r.stderr
    calls = host.calls()
    assert not any("pct create" in c for c in calls)
    assert not any("pct destroy" in c for c in calls)
    assert "LEFT BEHIND" not in r.stderr
    assert "UNSURE" not in r.stderr, (
        "a run that never started a create has nothing to be unsure about"
    )
    assert (host.state / "present").exists()


def test_a_lost_race_for_the_vmid_names_no_container_and_no_destroy_command(host):
    """N5: another run's guest appears at the VMID after this run's checks, and
    this run's own pct create fails. It created nothing: no LEFT BEHIND, no
    destroy command, no VMID named, and the other guest is not touched. The
    other guest is known to be foreign because its description carries
    another run's nonce."""
    (host.state / "description").write_text("hal0-matrix run " + "f" * 16)
    r = host.run(
        "u2404-cpu", "--vmid", "172", "--out", str(host.out),
        FAKE_PRESENT_AFTER="2", FAKE_CREATE_FAILS="1",
    )  # fmt: skip
    assert r.returncode == 1, r.stderr
    assert "LEFT BEHIND" not in r.stderr
    assert "destroy it with" not in r.stderr
    assert "pct destroy" not in r.stderr
    assert "created no container" in r.stderr
    assert "left_behind" not in (host.out / "run.txt").read_text()
    assert not any("pct destroy" in c for c in host.calls())
    assert (host.state / "present").exists()
    said = [x for x in r.stderr.splitlines() if "created no container" in x]
    assert said and "172" not in said[0]
    assert "UNSURE" not in r.stderr


UNSURE_LINE = (
    "UNSURE: guest 172 exists and this run started a create for it; it may be this run's. "
    "Check it by hand: pct config 172"
)


def test_an_unrecognised_description_after_a_failed_create_is_unsure_not_silent(host):
    """L1: this run's pct create made the guest but returned 1, and the
    description reads back in a form the nonce check does not recognise. The
    run cannot prove the guest is its own, so it says so with the VMID, gives
    no destroy command, records unsure= and exits non-zero."""
    r = host.run(
        "u2404-cpu", "--vmid", "172", "--out", str(host.out),
        FAKE_DESC_ODD="1", FAKE_CREATE_RC="1",
    )  # fmt: skip
    assert r.returncode == 1, r.stderr
    assert UNSURE_LINE in r.stderr.splitlines()
    for text in ("LEFT BEHIND", "destroy it with", "pct destroy", "created no container"):
        assert text not in r.stderr, text
    note = (host.out / "run.txt").read_text().splitlines()
    assert "unsure=172" in note
    assert not any(
        x.startswith(("left_behind=", "created_nothing=", "destroy_command=")) for x in note
    )
    assert not any("pct destroy" in c for c in host.calls())
    assert (host.state / "present").exists(), "an unproven guest is left alone"


def test_a_failed_create_with_the_right_description_is_proven_and_destroyed(host):
    """The create returned 1 but the guest carries this run's nonce: it is
    this run's, and the nonce-checked destroy removes it."""
    r = host.run(
        "u2404-cpu", "--vmid", "172", "--out", str(host.out), FAKE_CREATE_RC="1"
    )  # fmt: skip
    assert r.returncode == 1, r.stderr
    assert "UNSURE" not in r.stderr
    assert "destroyed container 172" in r.stderr
    assert not (host.state / "present").exists()
    assert "unsure=" not in (host.out / "run.txt").read_text()


@pytest.mark.parametrize(
    "env",
    [{"FAKE_DESC_SUFFIX": ""}, {"FAKE_DESC_PCT20": "1"}, {}],
    ids=["no-suffix", "pct20-and-suffix", "real-form"],
)
def test_every_form_of_the_real_description_proves_the_guest_and_it_is_destroyed(host, env):
    r = host.run(
        "u2404-cpu", "--vmid", "172", "--out", str(host.out), FAKE_CREATE_RC="1", **env
    )  # fmt: skip
    assert r.returncode == 1, r.stderr
    assert "UNSURE" not in r.stderr and "LEFT BEHIND" not in r.stderr
    assert "destroyed container 172" in r.stderr
    assert not (host.state / "present").exists()


def test_the_guest_this_run_created_carries_its_nonce(host):
    r = host.run("u2404-cpu", "--vmid", "172", "--out", str(host.out))
    assert r.returncode == 0, r.stderr
    create = next(c for c in host.calls() if "pct create" in c)
    m = re.search(r"--description hal0-matrix\\ run\\ ([0-9a-f]{16})(?: |$)", create)
    assert m, create


def test_a_second_run_exits_at_once_while_one_holds_the_lock(host):
    import fcntl

    root = host.root / "reports"
    root.mkdir()
    with open(root / ".lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        r = host.run("u2404-cpu", "--vmid", "172", "--out", str(host.out))
    assert r.returncode == 2
    assert "another install matrix run" in r.stderr
    assert host.calls() == []
    # Released: the same run goes through.
    again = host.run("u2404-cpu", "--vmid", "172", "--out", str(host.out))
    assert again.returncode == 0, again.stderr


def test_refuses_when_any_guest_sits_in_the_range(host):
    (host.state / "range-guest").write_text("171")
    r = host.run("u2404-cpu", "--out", str(host.out))
    assert r.returncode == 2
    assert "171" in r.stderr
    assert not any("pct create" in c for c in host.calls())


def test_refuses_a_privileged_shape_before_any_host_call(host):
    r = host.run("u2604-gpu-privileged", "--out", str(host.out))
    assert r.returncode == 2
    assert "equal to root on the host" in r.stderr
    assert "no production guests" in r.stderr
    assert "HAL0_MATRIX_ALLOW_PRIVILEGED=1" in r.stderr
    assert host.calls() == []
    assert not host.out.exists()


def test_a_privileged_shape_is_allowed_only_with_the_explicit_variable(host):
    r = host.dry("u2604-gpu-privileged", HAL0_MATRIX_ALLOW_PRIVILEGED="1")
    assert r.returncode == 0, r.stderr
    assert "--unprivileged 0" in "\n".join(plan_lines(r))
    bad = host.run(
        "u2604-gpu-privileged", "--out", str(host.out), HAL0_MATRIX_ALLOW_PRIVILEGED="yes"
    )
    assert bad.returncode == 2 and host.calls() == []


def test_a_dry_run_of_a_privileged_shape_still_prints_the_plan(host):
    r = host.dry("u2604-gpu-privileged")
    assert r.returncode == 0, r.stderr
    plan = "\n".join(plan_lines(r))
    assert "pct create 170" in plan and "--unprivileged 0" in plan
    assert "equal to root on the host" in r.stderr  # the warning is still shown
    assert host.calls() == []


def test_refuses_when_the_storage_is_too_small_for_the_disk(host):
    # 40 GB disk + 10: 49 GB free is not enough, 50 is
    r = host.run("u2404-cpu", "--out", str(host.out), FAKE_STORAGE_AVAIL=str(49 * 1048576))
    assert r.returncode == 2
    assert "storage local: 49 GB free, need 50" in r.stderr
    assert not any("pct create" in c for c in host.calls())
    assert not host.out.exists()
    ok = host.run("u2404-cpu", "--out", str(host.out), FAKE_STORAGE_AVAIL=str(50 * 1048576))
    assert ok.returncode == 0, ok.stderr
    assert "storage local: 50 GB free" in ok.stderr


@pytest.mark.parametrize(
    "lo,hi", [("1", "999999999"), ("99", "150"), ("170", "234"), ("180", "170"), ("x", "y")]
)
def test_refuses_a_silly_vmid_range_before_any_host_call(host, lo, hi):
    r = host.run(
        "u2404-cpu", "--out", str(host.out),
        HAL0_MATRIX_VMID_MIN=lo, HAL0_MATRIX_VMID_MAX=hi,
    )  # fmt: skip
    assert r.returncode == 2
    assert "VMID range" in r.stderr
    assert host.calls() == []


def test_refuses_a_vmid_outside_the_range(host):
    r = host.run("u2404-cpu", "--vmid", "100", "--out", str(host.out))
    assert r.returncode == 2
    assert not any("pct create" in c for c in host.calls())


def test_tree_source_refuses_the_box_entry(host):
    r = host.dry("u2604-box", "--source", f"tree:{REPO}")
    assert r.returncode == 2


# --- dry run ---------------------------------------------------------------


def test_dry_run_creates_nothing(host):
    r = host.dry("u2604-gpu")
    assert r.returncode == 0, r.stderr
    calls = host.calls()
    assert calls == [], "a dry run must never reach ssh"
    plan = "\n".join(plan_lines(r))
    assert "pct create 170" in plan  # the plan names what it would do
    assert "--dev0" in plan and "renderD128" in plan
    assert "pct destroy 170" in plan
    assert not host.out.exists()


def test_oneliner_runs_in_a_terminal_and_passes_summary_flag(host):
    r = host.dry("u2404-cpu")
    assert r.returncode == 0, r.stderr
    plan = "\n".join(plan_lines(r))
    assert "ssh -tt" in plan
    assert "| bash -s -- --summary-json=/root/hal0-summary.json" in plan
    assert (
        "pct exec 170 -- env LC_ALL=C.UTF-8 LANG=C.UTF-8 PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin bash -c '"
        in plan
    )
    assert "HAL0_NONINTERACTIVE" not in plan
    assert "cpu-consent.tsv" in plan


def test_box_adds_the_box_flag(host):
    r = host.dry("u2604-box")
    plan = "\n".join(plan_lines(r))
    assert "| bash -s -- --box --summary-json=/root/hal0-summary.json" in plan


def test_unattended_sets_both_variables_and_no_terminal(host):
    r = host.dry("u2604-cpu-unattended")
    assert r.returncode == 0, r.stderr
    plan = "\n".join(plan_lines(r))
    assert "HAL0_NONINTERACTIVE=1" in plan
    assert "HAL0_ALLOW_CPU_ONLY=1" in plan
    assert "-tt" not in plan
    assert "tty:" not in plan


def test_terminal_entry_downloads_first_then_runs_with_a_terminal(host):
    r = host.dry("u2604-cpu-terminal")
    plan = "\n".join(plan_lines(r))
    assert "-o /root/install.sh" in plan.replace("\\", "")
    assert "bash /root/install.sh --summary-json=/root/hal0-summary.json" in plan
    assert "ssh -tt" in plan
    assert "terminal-defaults.tsv" in plan


def test_the_debian_12_shape_plans_like_the_debian_13_one(host):
    old, new = host.dry("deb12-cpu"), host.dry("deb13-cpu")
    assert old.returncode == 0, old.stderr
    assert "shape deb12-cpu (row 13)" in old.stderr and "debian-12-standard" in old.stdout

    def plan(r) -> str:
        text = re.sub(r"[0-9a-f]{16}", "<nonce>", "\n".join(plan_lines(r)))
        return re.sub(r"/tmp/tmp\.[A-Za-z0-9]+", "<scratch>", text)

    assert plan(new).replace("debian-13-standard", "debian-12-standard") == plan(old)


def test_prereqs_never_include_python(host):
    r = host.dry("deb13-cpu")
    plan = "\n".join(plan_lines(r)).replace("\\", "")
    installs = re.findall(r"install -y(?: -\w+)* ([^;|>}&]+)", plan)
    assert installs, "the prerequisite install should be planned"
    for tail in installs:
        assert set(tail.split()) <= {"curl", "ca-certificates"}, tail
    # Only the one guarded install line may name packages at all.
    assert "python" not in plan.split("command -v curl")[1].split("prereqs=")[0]


@pytest.mark.parametrize("source", ["stable", "preview", "nightly"])
def test_cosign_not_skipped(host, source):
    r = host.dry("u2404-cpu", "--source", source)
    plan = "\n".join(plan_lines(r))
    assert "HAL0_UPDATE_SKIP_COSIGN" not in plan
    assert "HAL0_INSTALL_SKIP_VERIFY" not in plan
    assert "https://hal0.dev/install.sh" in plan
    if source != "stable":
        assert f"HAL0_CHANNEL={source} bash -s --" in plan


def _git_tree(tmp_path: Path) -> Path:
    """A git work tree: one tracked file, one untracked file that is not
    ignored, files that .gitignore hides, and an earlier report."""
    tree = tmp_path / "my tree"
    (tree / "installer").mkdir(parents=True)
    (tree / "installer" / "install.sh").write_text("echo hi\n")
    (tree / ".gitignore").write_text(".env\nlocal-notes/\n")
    (tree / ".env").write_text("SECRET=1\n")
    (tree / "local-notes").mkdir()
    (tree / "local-notes" / "plan.md").write_text("private\n")
    (tree / "untracked.txt").write_text("new work\n")
    reports = tree / "tests" / "harness" / "reports" / "install-matrix" / "run1"
    reports.mkdir(parents=True)
    (reports / "transcript.txt").write_text("a secret printed to a terminal\n")
    (tree / "tests" / "harness" / "keep.sh").write_text("echo keep\n")
    for args in (["init", "-q"], ["add", "installer/install.sh", ".gitignore"]):
        subprocess.run(["git", "-C", str(tree), *args], check=True, timeout=30)
    return tree


def test_tree_source_leaves_out_ignored_files_and_earlier_reports(host, tmp_path):
    import tarfile

    tree = _git_tree(tmp_path)
    r = host.run("u2404-cpu", "--vmid", "172", "--out", str(host.out), "--source", f"tree:{tree}")
    assert r.returncode == 0, r.stderr
    with tarfile.open(host.state / "tree.tgz") as tf:
        names = {n.removeprefix("./") for n in tf.getnames()}
    assert "installer/install.sh" in names and ".gitignore" in names
    assert "untracked.txt" in names, "untracked files that are not ignored still go in"
    assert "tests/harness/keep.sh" in names
    assert ".env" not in names
    assert not [n for n in names if n.startswith("local-notes")]
    assert not [n for n in names if n.startswith("tests/harness/reports")]
    assert not [n for n in names if n.startswith(".git/")]


def test_tree_source_refuses_a_directory_that_is_not_a_git_work_tree(host, tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "installer").mkdir()
    for extra in ([], ["--dry-run"]):
        r = host.run("u2404-cpu", "--out", str(host.out), "--source", f"tree:{plain}", *extra)
        assert r.returncode == 2
        assert "not a git work tree" in r.stderr
    assert host.calls() == [], "refused before any host call"


def test_tree_source_packs_and_skips_verify_only_there(host, tmp_path):
    tree = _git_tree(tmp_path)
    r = host.dry("u2404-cpu", "--source", f"tree:{tree}")
    assert r.returncode == 0, r.stderr
    plan = "\n".join(plan_lines(r))
    assert "HAL0_INSTALL_SKIP_VERIFY=1 bash installer/install.sh" in plan
    assert str(tree) not in plan, "a local path must never reach the host"
    assert "HAL0_UPDATE_SKIP_COSIGN" not in plan


def test_dry_run_still_validates_the_source(host):
    r = host.dry("u2404-cpu", "--source", "tree:/definitely/not/here")
    assert r.returncode == 2


# --- cleanup and results ---------------------------------------------------


def test_cleanup_destroys_on_interrupt(host):
    proc = subprocess.Popen(
        ["bash", str(RUN_SHAPE), "u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out)],
        env=host.env(FAKE_INSTALL_SLEEP="20"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        started = host.state / "install-started"
        deadline = time.monotonic() + 90
        while not started.exists():
            assert proc.poll() is None, "run ended before the install started"
            assert time.monotonic() < deadline, "install never started"
            time.sleep(0.05)
        os.killpg(proc.pid, signal.SIGINT)
        _, err = proc.communicate(timeout=120)
        assert proc.returncode == 130, err
        calls = host.calls()
        install_at = max(i for i, c in enumerate(calls) if "summary-json" in c)
        destroy_at = [i for i, c in enumerate(calls) if "pct destroy 172" in c]
        assert destroy_at and destroy_at[0] > install_at
        assert not (host.state / "present").exists(), "the container must be gone"
        assert "LEFT BEHIND" not in err
        result = json.loads((host.out / "result.json").read_text())
        assert result["install_exit_code"] == 130
    finally:
        kill_group(proc)


def test_failed_destroy_prints_left_behind(host):
    r = host.run("u2404-cpu", "--vmid", "172", "--out", str(host.out), FAKE_DESTROY_FAILS="1")
    assert "LEFT BEHIND: 172" in r.stderr
    assert "pct destroy 172" in r.stderr
    assert r.returncode == 1


DESTROY_CMD = "ssh testpve pct destroy 172 --force --purge"


def test_left_behind_is_also_written_to_run_txt(host):
    r = host.run("u2404-cpu", "--vmid", "172", "--out", str(host.out), FAKE_DESTROY_FAILS="1")
    note = (host.out / "run.txt").read_text().splitlines()
    assert "left_behind=172" in note
    assert f"destroy_command={DESTROY_CMD}" in note, r.stderr


def test_the_destroy_command_is_printed_as_soon_as_the_container_exists(host):
    r = host.run("u2404-cpu", "--vmid", "172", "--out", str(host.out))
    assert r.returncode == 0, r.stderr
    line = f"container 172 exists; if this run dies, destroy it with: {DESTROY_CMD}"
    assert r.stderr.count(line) == 2, r.stderr  # after create, and at the start of cleanup
    first = r.stderr.index(line)
    assert first < r.stderr.index("installing (")


def test_an_interrupt_during_pct_create_waits_for_it_and_then_cleans_up(host):
    proc = subprocess.Popen(
        ["bash", str(RUN_SHAPE), "u2404-cpu", "--vmid", "172", "--out", str(host.out)],
        env=host.env(FAKE_CREATE_SLEEP="3"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 90
        while not (host.state / "create-started").exists():
            assert proc.poll() is None and time.monotonic() < deadline
            time.sleep(0.02)
        os.killpg(proc.pid, signal.SIGINT)
        _, err = proc.communicate(timeout=120)
        assert proc.returncode == 130, err
        calls = host.calls()
        created = [i for i, c in enumerate(calls) if "pct create" in c]
        destroyed = [i for i, c in enumerate(calls) if "pct destroy 172" in c]
        assert created and destroyed and destroyed[0] > created[0], (
            "the create ran to its end, then was cleaned up"
        )
        assert not (host.state / "present").exists()
        assert "LEFT BEHIND" not in err
    finally:
        kill_group(proc)


def test_cleanup_waits_until_no_pct_create_runs_before_checking_presence(host):
    r = host.run(
        "u2404-cpu", "--vmid", "172", "--out", str(host.out),
        FAKE_PGREP_BUSY_READS="2", HAL0_MATRIX_POLL_SLEEP="0",
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    calls = host.calls()
    pgreps = [i for i, c in enumerate(calls) if "pgrep -f" in c]
    assert len(pgreps) == 3  # busy, busy, idle
    assert "pgrep -f '[p]ct create 172( |$)'" in calls[pgreps[0]]
    after = [i for i, c in enumerate(calls) if "if test -e" in c and i > pgreps[-1]]
    assert after, "the presence check comes after the wait"
    assert not [i for i, c in enumerate(calls) if "pct destroy" in c and i < pgreps[-1]]


def test_a_locked_guest_gets_the_unlock_in_the_manual_command(host):
    r = host.run(
        "u2404-cpu", "--vmid", "172", "--out", str(host.out),
        FAKE_LOCK="1", FAKE_DESTROY_FAILS="1",
    )  # fmt: skip
    cmd = "ssh testpve 'pct unlock 172 && pct destroy 172 --force --purge'"
    assert f"LEFT BEHIND: 172 (destroy it with: {cmd})" in r.stderr
    assert f"destroy_command={cmd}" in (host.out / "run.txt").read_text().splitlines()


def test_a_hung_start_is_cut_off_and_the_container_is_still_destroyed(host):
    r = host.run(
        "u2404-cpu", "--vmid", "172", "--out", str(host.out),
        FAKE_START_HANGS="1", HAL0_MATRIX_TIMEOUT_START="1",
    )  # fmt: skip
    assert r.returncode == 1, r.stderr
    assert "could not start container 172" in r.stderr
    assert not (host.state / "present").exists()


def test_a_hung_destroy_ends_in_left_behind_not_a_hang(host):
    r = host.run(
        "u2404-cpu", "--vmid", "172", "--out", str(host.out),
        FAKE_DESTROY_HANGS="1", HAL0_MATRIX_TIMEOUT_DESTROY="1",
    )  # fmt: skip
    assert r.returncode == 1
    assert "LEFT BEHIND: 172" in r.stderr
    assert "left_behind=172" in (host.out / "run.txt").read_text()


def test_a_second_interrupt_during_cleanup_still_reports_left_behind(host):
    proc = subprocess.Popen(
        ["bash", str(RUN_SHAPE), "u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out)],
        env=host.env(FAKE_INSTALL_SLEEP="20", FAKE_DESTROY_SLEEP="3", FAKE_DESTROY_FAILS="1"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 90
        while not (host.state / "install-started").exists():
            assert proc.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        os.killpg(proc.pid, signal.SIGINT)
        while not (host.state / "destroy-started").exists():
            assert proc.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        os.killpg(proc.pid, signal.SIGINT)
        os.killpg(proc.pid, signal.SIGTERM)
        _, err = proc.communicate(timeout=120)
        assert "LEFT BEHIND: 172" in err, err
        assert "left_behind=172" in (host.out / "run.txt").read_text()
    finally:
        kill_group(proc)


# --- a broken pipe on the run's stderr never ends the cleanup -----------------
# `run-shape.sh ... 2>&1 | tee log`, Ctrl-C: the reader dies with the run. The
# first line the run writes after that raises SIGPIPE. Bash still runs the EXIT
# trap, but with SIGPIPE at its default the next write inside it ended the trap
# too: no destroy, no LEFT BEHIND, no record. Here the reader of stderr is closed
# once the install is running, and (a) the run is interrupted, or (b) it is not
# and meets the dead pipe at its next message.


def _run_with_a_reader_that_goes_away(host, interrupt: bool, **env: str):
    proc = spawn(
        host, "u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out),
        **_watch_env(FAKE_INSTALL_SLEEP="4", **env),
    )  # fmt: skip
    try:
        _wait_for(host.state / "install-started", proc)
        proc.stderr.close()
        if interrupt:
            os.killpg(proc.pid, signal.SIGINT)
        proc.wait(timeout=120)
    finally:
        kill_group(proc)
    return proc


@pytest.mark.parametrize("interrupt", [True, False], ids=["interrupted", "not-interrupted"])
def test_cleanup_destroys_and_records_when_stderr_is_a_closed_pipe(host, interrupt):
    proc = _run_with_a_reader_that_goes_away(host, interrupt)
    assert proc.returncode != 0
    assert any("pct destroy 172" in c for c in host.calls()), "the destroy was never sent"
    assert not (host.state / "present").exists(), "the container must be gone"
    note = (host.out / "run.txt").read_text().splitlines()
    assert "destroyed=172" in note, note
    assert not [n for n in note if n.startswith(("left_behind=", "unsure="))]


@pytest.mark.parametrize("interrupt", [True, False], ids=["interrupted", "not-interrupted"])
def test_a_failed_destroy_is_recorded_when_nothing_can_be_printed(host, interrupt):
    proc = _run_with_a_reader_that_goes_away(host, interrupt, FAKE_DESTROY_FAILS="1")
    assert proc.returncode != 0
    assert any("pct destroy 172" in c for c in host.calls())
    note = (host.out / "run.txt").read_text().splitlines()
    assert "left_behind=172" in note, note
    assert "destroy_command=ssh testpve pct destroy 172 --force --purge" in note


# --- the memory watch: who is stopped, and who blames whom -------------------


def _functions(*names: str) -> str:
    """The source of the named top-level functions of run-shape.sh, so a test can
    run one without running the whole script."""
    text = RUN_SHAPE.read_text()
    out = []
    for name in names:
        m = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", text, re.S | re.M)
        assert m, name
        out.append(m.group(0))
    return "\n".join(out)


def _stop_watchdog_script(sent_start: str, watch_start: str) -> str:
    funcs = _functions("stat_field", "kill_tree", "proc_running", "end_watch_proc", "stop_watchdog")
    return (
        (
            funcs
            + """
sleep 30 & victim=$!
sleep 30 & victim2=$!
st() { stat_field "$1" 19; }
WATCH_FILE="" SENT_PID=$victim WATCH_PID=$victim2
SENT_START=@SENT@
WATCH_START=@WATCH@
stop_watchdog
alive=0; kill -0 $victim 2>/dev/null && alive=$((alive + 1))
kill -0 $victim2 2>/dev/null && alive=$((alive + 10))
echo "alive=$alive"
kill -KILL $victim $victim2 2>/dev/null
exit 0
"""
        )
        .replace("@SENT@", sent_start)
        .replace("@WATCH@", watch_start)
    )


def _run_bash(script: str) -> str:
    proc = subprocess.Popen(
        ["bash", "-c", script], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        start_new_session=True,
    )  # fmt: skip
    try:
        out, _ = proc.communicate(timeout=20)
    finally:
        kill_group(proc)
    return out


def test_stop_watchdog_signals_nothing_when_the_start_time_does_not_match():
    # pids that are alive but were not started at the recorded time: a reused pid
    out = _run_bash(_stop_watchdog_script("1", "2"))
    assert "alive=11" in out, out


def test_stop_watchdog_still_ends_the_processes_it_started():
    out = _run_bash(_stop_watchdog_script('"$(st $victim)"', '"$(st $victim2)"'))
    assert "alive=0" in out, out


def test_a_sentinel_that_dies_ends_the_run_as_an_abort_through_cleanup(host):
    proc = spawn(
        host, "u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out),
        **_watch_env(FAKE_INSTALL_SLEEP="25"),
    )  # fmt: skip
    try:
        _wait_for(host.state / "install-started", proc)
        _wait_for(host.out / "sentinel.pid", proc)
        killed_at = time.monotonic()
        os.kill(int((host.out / "sentinel.pid").read_text().strip()), signal.SIGKILL)
        err = proc.communicate(timeout=40)[1]
        took = time.monotonic() - killed_at
    finally:
        kill_group(proc)
    assert proc.returncode == 1, err
    assert took < 10, f"the run took {took:.1f}s to notice, the install sleeps 25s"
    assert "aborting:" in err and "sentinel" in err
    assert "aborted=sentinel_died" in (host.out / "run.txt").read_text().splitlines()
    assert not (host.state / "present").exists(), "the normal cleanup destroyed it"
    assert "LEFT BEHIND" not in err


def test_a_normal_shutdown_ends_the_watch_without_either_blaming_the_other(host):
    r = host.run(
        "u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out),
        **_watch_env(FAKE_INSTALL_SLEEP="3"),
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    note = (host.out / "run.txt").read_text()
    assert "aborted=" not in note
    assert "died" not in r.stderr and "aborting:" not in r.stderr
    assert not (host.out / "sentinel.pid").exists() and not (host.out / "watchdog.pid").exists()


def test_the_packed_tree_is_made_under_the_runs_own_folder_not_the_temp_directory(host, tmp_path):
    tree = _git_tree(tmp_path)
    tmpdir = tmp_path / "ram"
    tmpdir.mkdir()
    tmpdir.chmod(0o500)  # nothing can be created there: a stray mktemp would fail the run
    try:
        r = host.run(
            "u2404-cpu", "--vmid", "172", "--out", str(host.out), "--source", f"tree:{tree}",
            TMPDIR=str(tmpdir),
        )  # fmt: skip
    finally:
        tmpdir.chmod(0o700)
    assert r.returncode == 0, r.stderr
    assert (host.state / "tree.tgz").stat().st_size > 0
    assert not list(host.out.glob("tree.*")), "the packed tree is removed at the end"


def test_failed_install_still_writes_result(host):
    r = host.run(
        "u2604-cpu-unattended", "--vmid", "172", "--out", str(host.out), FAKE_INSTALL_RC="1"
    )
    assert r.returncode == 1
    result = json.loads((host.out / "result.json").read_text())
    assert result["install_exit_code"] == 1
    assert result["schema"] == "hal0.install-matrix.v1"
    assert result["chat"] is None  # the probe only runs after a good install
    assert (host.out / "install.log").read_text().strip() == "the install log"
    assert (host.out / "failure-report.txt").read_text().strip() == "the failure report"
    assert not (host.state / "present").exists()


def test_nothing_alarming_when_create_fails(host):
    r = host.run("u2404-cpu", "--vmid", "172", "--out", str(host.out), FAKE_CREATE_FAILS="1")
    assert r.returncode == 1
    assert "LEFT BEHIND" not in r.stderr
    assert not any("pct destroy" in c for c in host.calls())


def test_successful_terminal_run(host):
    r = host.run("u2604-cpu-terminal", "--vmid", "172", "--out", str(host.out))
    assert r.returncode == 0, r.stderr
    path = Path(r.stdout.strip().splitlines()[-1])
    assert path == host.out / "result.json"
    result = json.loads(path.read_text())
    assert result["install_exit_code"] == 0
    assert result["hal0_version"] == "9.9.9"
    assert result["chat"]["ok"] is True
    assert result["bytes_downloaded"] == 800
    assert result["disk_used_bytes"] == 4000
    assert result["uninstall"] is None and "vmid" not in result
    note = (host.out / "run.txt").read_text().splitlines()
    assert note == ["vmid=172", "installed_version=1.8.2", "diag_exit=0", "destroyed=172"]
    assert result["harness_prereqs"] == []
    assert stat.S_IMODE(host.out.stat().st_mode) == 0o700
    for f in host.out.iterdir():
        assert stat.S_IMODE(f.stat().st_mode) == 0o600, f.name
    assert "installing hal0" in (host.out / "transcript.txt").read_text()
    assert not (host.state / "present").exists()
    assert any("-tt" in c and "pct exec 172" in c for c in host.calls())
    tty = next(c for c in host.calls() if "-tt" in c)
    assert "-o ServerAliveInterval=15 -o ServerAliveCountMax=4" in tty


def test_terminal_transcript_keeps_output_of_an_ssh_that_exits_at_once(host):
    # The fake ssh prints and exits; a real terminal hangs up whatever is still
    # running in the session when its leader exits. So the fake must not leave
    # its output cap running after it exits: a `head` that is slow to start
    # (a busy CI machine) would be hung up with the output unread and the
    # transcript would be empty. This `head` is slow whenever it writes to a
    # terminal, which makes that ordering happen every time.
    slow = host.bin / "head"
    slow.write_text('#!/bin/sh\n[ ! -t 1 ] || sleep 0.5\nexec /usr/bin/head "$@"\n')
    slow.chmod(0o755)
    r = host.run("u2604-cpu-terminal", "--vmid", "172", "--out", str(host.out))
    assert r.returncode == 0, r.stderr
    assert "installing hal0" in (host.out / "transcript.txt").read_text()


def test_the_terminal_ssh_has_no_escape_character(host):
    # Under -tt a line starting with ~ would be read by the local ssh: -e none
    # switches that off, and it must come before the host alias.
    r = host.run("u2604-cpu-terminal", "--vmid", "172", "--out", str(host.out))
    assert r.returncode == 0, r.stderr
    tty = next(c for c in host.calls() if " -tt " in f" {c} ")
    before_alias = tty.split(" -- ")[0]
    assert " -e none" in f" {before_alias}"
    dry = "\n".join(plan_lines(host.dry("u2404-cpu")))
    assert "ssh -tt -e none " in dry


def test_keep_leaves_the_container(host):
    r = host.run("u2404-cpu", "--vmid", "172", "--keep", "--out", str(host.out))
    assert r.returncode == 0, r.stderr
    assert (host.state / "present").exists()
    assert "pct destroy 172" in r.stderr  # printed as the manual command
    assert not any("pct destroy" in c for c in host.calls())


# --- the uninstall phase and the leftovers collector ---------------------------

UNATT = "u2604-cpu-unattended"


def _plain_calls(host) -> list[str]:
    """The calls to the host with the shell quoting and the run's nonce removed."""
    return [re.sub(r"[0-9a-f]{16}", "<nonce>", c.replace("\\", "")) for c in host.calls()]


def _first(calls: list[str], needle: str) -> int:
    hits = [i for i, c in enumerate(calls) if needle in c]
    assert hits, (needle, calls)
    return hits[0]


def _result(host) -> dict:
    return json.loads((host.out / "result.json").read_text())


def test_without_uninstall_a_run_makes_no_uninstall_call_and_none_means_the_same(host, tmp_path):
    plain = host.run(UNATT, "--vmid", "172", "--out", str(host.out))
    assert plain.returncode == 0, plain.stderr
    first = _plain_calls(host)
    first_note = (host.out / "run.txt").read_text()
    (host.state / "ssh.log").write_text("")
    out2 = tmp_path / "out2"
    none = host.run(UNATT, "--vmid", "172", "--uninstall", "none", "--out", str(out2))
    assert none.returncode == 0, none.stderr
    second = _plain_calls(host)
    assert first == second, "--uninstall none changes nothing"
    for calls in (first, second):
        assert not [c for c in calls if "uninstall" in c or "collect.sh leftovers" in c]
        assert not [c for c in calls if "kill -KILL" in c]
    assert (out2 / "run.txt").read_text() == first_note
    for out in (host.out, out2):
        assert not (out / "uninstall.log").exists() and not (out / "leftovers.txt").exists()
        assert json.loads((out / "result.json").read_text())["uninstall"] is None
    assert not (host.state / "uninstall-started").exists()


@pytest.mark.parametrize("value", ["", "yes", "Purge", "purge;id", "all"])
def test_a_bad_uninstall_mode_is_refused_before_any_host_call(host, value):
    r = host.run(UNATT, "--uninstall", value, "--out", str(host.out))
    assert r.returncode == 2
    assert "--uninstall must be none, default or purge" in r.stderr
    assert host.calls() == [] and not host.out.exists()


def test_uninstall_without_a_value_does_not_swallow_the_shape(host):
    for args in ((UNATT, "--uninstall"), ("--uninstall", UNATT)):
        r = host.run(*args, "--out", str(host.out))
        assert r.returncode == 2, args
        assert host.calls() == []


def test_the_pre_snapshot_has_the_leftover_keys_with_a_pre_prefix(host):
    r = host.run(UNATT, "--vmid", "172", "--out", str(host.out))
    assert r.returncode == 0, r.stderr
    pre = (host.out / "pre.txt").read_text().splitlines()
    assert "pre_hal0_user=absent" in pre and "pre_apparmor_record=absent" in pre
    assert not [ln for ln in pre if ln.startswith(("hal0_user", "units_loaded"))]


INSTALLED = "bash /usr/lib/hal0/current/installer/uninstall.sh --force"
FROM_TREE = "cd /root/hal0-src && bash installer/uninstall.sh --force"


@pytest.mark.parametrize(
    ("mode", "kind", "want_cmd", "want_source"),
    [
        ("purge", "stable", f"{INSTALLED} --purge", "installed"),
        ("default", "stable", INSTALLED, "installed"),
        ("purge", "nightly", f"{INSTALLED} --purge", "installed"),
        ("purge", "tree", f"{FROM_TREE} --purge", "tree"),
        ("default", "tree", FROM_TREE, "tree"),
    ],
    ids=["stable-purge", "stable-default", "nightly-purge", "tree-purge", "tree-default"],
)
def test_the_uninstall_runs_from_the_tree_that_installed_hal0(
    host, tmp_path, mode, kind, want_cmd, want_source
):
    args = {
        "stable": [],
        "nightly": ["--source", "nightly"],
        "tree": ["--source", f"tree:{_git_tree(tmp_path)}"],
    }[kind]
    extra = {"FAKE_LEFT_OVERRIDE": "path_var_lib_hal0=present"} if mode == "default" else {}
    r = host.run(
        UNATT, "--vmid", "172", "--uninstall", mode, "--out", str(host.out), *args, **extra
    )
    assert r.returncode == 0, r.stderr
    cmds = (host.state / "uninstall.cmds").read_text().splitlines()
    assert len(cmds) == 1
    assert f"{want_cmd} < /dev/null" in cmds[0], cmds[0]
    assert ("--purge" in cmds[0]) == (mode == "purge")
    # its own session, and the pid that session's group is killed by is written first
    assert "setsid -w bash -c" in cmds[0]
    assert cmds[0].index("echo $$ >/root/.hal0-matrix-uninstall.pid") < cmds[0].index(want_cmd)
    note = (host.out / "run.txt").read_text().splitlines()
    assert f"uninstall_mode={mode}" in note
    assert f"uninstall_source={want_source}" in note
    assert "uninstall_exit=0" in note
    un = _result(host)["uninstall"]
    assert (un["mode"], un["source"], un["exit"]) == (mode, want_source, 0)
    assert [i["name"] for i in un["items"] if not i["pass"]] == []
    assert "uninstalling hal0" in (host.out / "uninstall.log").read_text()
    assert str(tmp_path) not in cmds[0], "a local path never reaches the guest"


def test_the_phases_run_in_order_and_artifacts_are_pulled_before_the_uninstall(host):
    r = host.run(UNATT, "--vmid", "172", "--uninstall", "purge", "--out", str(host.out))
    assert r.returncode == 0, r.stderr
    calls = _plain_calls(host)
    pre = _first(calls, "collect.sh pre")
    install = _first(calls, "summary-json")
    post = _first(calls, "collect.sh post")
    probe = _first(calls, "collect.sh probe")
    summary = _first(calls, "cat /root/hal0-summary.json")
    install_log = _first(calls, "cat /var/log/hal0/install-1.log")
    uninstall = _first(calls, "installer/uninstall.sh")
    leftovers = _first(calls, "collect.sh leftovers")
    destroy = _first(calls, "pct destroy 172")
    assert pre < install < post < probe < uninstall < leftovers < destroy
    assert summary < uninstall and install_log < uninstall, (
        "a purge deletes the install log: it is copied out first"
    )
    assert (host.out / "install.log").read_text().strip() == "the install log"
    text = (host.out / "leftovers.txt").read_text()
    assert "hal0_user=absent" in text and "pre_" not in text
    assert len([c for c in calls if "collect.sh leftovers" in c]) == 1


def test_a_failed_uninstall_is_recorded_and_the_leftovers_are_still_collected(host):
    r = host.run(
        UNATT, "--vmid", "172", "--uninstall", "purge", "--out", str(host.out),
        FAKE_UNINSTALL_RC="3",
    )  # fmt: skip
    note = (host.out / "run.txt").read_text().splitlines()
    assert "uninstall_exit=3" in note
    assert (host.state / "leftovers-started").exists()
    assert _result(host)["uninstall"]["exit"] == 3
    assert "destroyed=172" in note and not (host.state / "present").exists()
    assert r.returncode == 0, "the run's own status is about the install and the chat"


def test_a_hung_uninstall_is_cut_the_leftovers_are_collected_and_the_guest_is_destroyed(host):
    started = time.monotonic()
    r = host.run(
        UNATT, "--vmid", "172", "--uninstall", "purge", "--out", str(host.out),
        HAL0_MATRIX_TIMEOUT_UNINSTALL="2", FAKE_UNINSTALL_SLEEP="60",
    )  # fmt: skip
    assert time.monotonic() - started < 90
    note = (host.out / "run.txt").read_text().splitlines()
    assert "uninstall_exit=timeout" in note
    assert not [n for n in note if n.startswith("ended")], "the uninstall is not why a run ended"
    calls = _plain_calls(host)
    assert _first(calls, "installer/uninstall.sh") < _first(calls, "kill -KILL -- -") < _first(
        calls, "collect.sh leftovers"
    ) < _first(calls, "pct destroy 172")  # fmt: skip
    assert (host.state / "uninstall-killed").exists(), "the hung uninstaller is ended in the guest"
    assert "destroyed=172" in note and not (host.state / "present").exists()
    res = _result(host)
    assert res["aborted"] is None and res["abort_detail"] is None
    assert res["uninstall"]["exit"] == "timeout"
    assert res["install_exit_code"] == 0, "the install's own verdict stands"
    assert (host.out / "leftovers.txt").read_text().strip() != ""
    assert "LEFT BEHIND" not in r.stderr


def test_a_hung_uninstall_whose_guest_cannot_be_destroyed_reports_left_behind(host):
    r = host.run(
        UNATT, "--vmid", "172", "--uninstall", "purge", "--out", str(host.out),
        HAL0_MATRIX_TIMEOUT_UNINSTALL="2", FAKE_UNINSTALL_SLEEP="60", FAKE_DESTROY_FAILS="1",
    )  # fmt: skip
    assert r.returncode == 1
    assert "LEFT BEHIND: 172" in r.stderr
    assert "left_behind=172" in (host.out / "run.txt").read_text()
    assert (host.state / "leftovers-started").exists()


def test_a_leftovers_collector_that_hangs_is_cut_and_the_guest_is_still_destroyed(host):
    started = time.monotonic()
    host.run(
        UNATT, "--vmid", "172", "--uninstall", "purge", "--out", str(host.out),
        HAL0_MATRIX_TIMEOUT_LEFTOVERS="2", FAKE_LEFTOVERS_SLEEP="6",
    )  # fmt: skip
    assert time.monotonic() - started < 90
    assert "destroyed=172" in (host.out / "run.txt").read_text()
    assert not (host.state / "present").exists()
    items = _result(host)["uninstall"]["items"]
    assert items == [
        {"name": "leftovers_collected", "expect": "collected", "found": "missing", "pass": False}
    ]


def test_a_leftovers_collector_that_fails_is_a_failure_not_a_clean_bill(host):
    r = host.run(
        UNATT, "--vmid", "172", "--uninstall", "purge", "--out", str(host.out),
        FAKE_LEFTOVERS_FAILS="1",
    )  # fmt: skip
    assert "collect leftovers failed" in r.stderr
    assert [i["pass"] for i in _result(host)["uninstall"]["items"]] == [False]
    assert not (host.state / "present").exists()


def test_the_leftovers_judgement_reaches_result_json_with_names_and_values(host):
    host.run(
        UNATT, "--vmid", "172", "--uninstall", "purge", "--out", str(host.out),
        FAKE_LEFT_OVERRIDE="hal0_uid_procs=2 hal0_uid_proc_names=hal0-api,python3 hal0_user=present",
    )  # fmt: skip
    items = {i["name"]: i for i in _result(host)["uninstall"]["items"]}
    assert items["hal0_uid_procs"] == {
        "name": "hal0_uid_procs", "expect": "0", "found": "2 (hal0-api, python3)", "pass": False,
    }  # fmt: skip
    assert items["hal0_user"]["pass"] is False
    assert items["path_etc_hal0"]["pass"] is True


def test_something_the_template_already_had_is_judged_against_the_pre_snapshot(host):
    both = "avahi_hal0_services=hal0.service containers_conf_sha256=" + "c" * 64
    host.run(
        UNATT, "--vmid", "172", "--uninstall", "purge", "--out", str(host.out),
        FAKE_PRE_OVERRIDE=both, FAKE_LEFT_OVERRIDE=both,
    )  # fmt: skip
    un = _result(host)["uninstall"]
    assert [i["name"] for i in un["items"] if not i["pass"]] == []


def test_a_guest_that_prints_hostile_leftovers_gets_sanitised_values_in_result_json(host):
    host.run(
        UNATT, "--vmid", "172", "--uninstall", "purge", "--out", str(host.out),
        FAKE_LEFT_OVERRIDE="units_loaded=$(touch${IFS}/x),<b>.service avahi_hal0_services=" + "q" * 900,
    )  # fmt: skip
    for i in _result(host)["uninstall"]["items"]:
        assert len(i["found"]) <= 200 and all(" " <= c <= "~" for c in i["found"]), i
        assert "$" not in i["found"] and "<" not in i["found"] and ";" not in i["found"]


def test_an_interrupt_during_the_uninstall_still_collects_the_leftovers_and_destroys(host):
    proc = spawn(
        host, UNATT, "--vmid", "172", "--uninstall", "purge", "--out", str(host.out),
        FAKE_UNINSTALL_SLEEP="60",
    )  # fmt: skip
    try:
        _wait_for(host.state / "uninstall-started", proc)
        os.killpg(proc.pid, signal.SIGINT)
        err = proc.communicate(timeout=120)[1]
    finally:
        kill_group(proc)
    assert proc.returncode == 130, err
    calls = _plain_calls(host)
    assert _first(calls, "installer/uninstall.sh") < _first(calls, "collect.sh leftovers")
    assert _first(calls, "collect.sh leftovers") < _first(calls, "pct destroy 172")
    assert not (host.state / "present").exists()
    assert "LEFT BEHIND" not in err
    assert _result(host)["uninstall"]["mode"] == "purge"
    # a signal leaves no exit code of the uninstaller: say so, and end its session
    assert "uninstall_exit=interrupted" in (host.out / "run.txt").read_text().splitlines()
    assert _result(host)["uninstall"]["exit"] == "interrupted"
    assert (host.state / "uninstall-killed").exists()
    assert _first(calls, "kill -KILL -- -") < _first(calls, "collect.sh leftovers")


def test_an_uninstall_that_ended_by_itself_is_not_killed_or_called_interrupted(host):
    host.run(UNATT, "--vmid", "172", "--uninstall", "purge", "--out", str(host.out))
    note = (host.out / "run.txt").read_text()
    assert "uninstall_exit=0" in note and "interrupted" not in note
    assert not (host.state / "uninstall-killed").exists()


def test_an_ssh_failure_is_not_recorded_as_the_uninstallers_own_exit(host):
    host.run(
        UNATT, "--vmid", "172", "--uninstall", "purge", "--out", str(host.out),
        FAKE_UNINSTALL_SSH_FAILS="1",
    )  # fmt: skip
    note = (host.out / "run.txt").read_text().splitlines()
    assert "uninstall_exit=no_report" in note
    assert not [n for n in note if n == "uninstall_exit=255"]
    assert _result(host)["uninstall"]["exit"] == "no_report"
    assert (host.state / "leftovers-started").exists()
    assert "destroyed=172" in note


def test_a_call_that_ends_without_the_guests_status_line_is_no_report_not_its_own_status(host):
    # a refused ownership check makes the call return 1 before anything ran
    host.run(
        UNATT, "--vmid", "172", "--uninstall", "purge", "--out", str(host.out),
        FAKE_UNINSTALL_NO_LINE="1",
    )  # fmt: skip
    note = (host.out / "run.txt").read_text().splitlines()
    assert "uninstall_exit=no_report" in note
    assert "uninstall_exit=1" not in note
    assert _result(host)["uninstall"]["exit"] == "no_report"


def test_the_exit_is_the_number_on_the_guests_status_line(host):
    host.run(
        UNATT, "--vmid", "172", "--uninstall", "purge", "--out", str(host.out),
        FAKE_UNINSTALL_RC="3",
    )  # fmt: skip
    assert "uninstall_exit=3" in (host.out / "run.txt").read_text().splitlines()
    assert _result(host)["uninstall"]["exit"] == 3


def test_no_report_ends_the_uninstalls_session_in_the_guest_before_the_leftovers(host):
    host.run(
        UNATT, "--vmid", "172", "--uninstall", "purge", "--out", str(host.out),
        FAKE_UNINSTALL_SSH_FAILS="1",
    )  # fmt: skip
    assert (host.state / "uninstall-killed").exists()
    calls = _plain_calls(host)
    assert _first(calls, "kill -KILL -- -") < _first(calls, "collect.sh leftovers")


def test_a_reported_exit_does_not_kill_anything(host):
    host.run(
        UNATT, "--vmid", "172", "--uninstall", "default", "--out", str(host.out),
        FAKE_UNINSTALL_RC="1",
    )  # fmt: skip
    assert not (host.state / "uninstall-killed").exists()


def test_a_cap_that_cuts_the_collection_in_cleanup_still_leaves_a_result_that_says_so(host):
    proc = spawn(
        host, UNATT, "--vmid", "172", "--uninstall", "purge", "--out", str(host.out),
        FAKE_UNINSTALL_SLEEP="60", FAKE_LEFTOVERS_SLEEP="60",
        HAL0_MATRIX_TIMEOUT_FINISH="3", HAL0_MATRIX_TIMEOUT_LEFTOVERS="40",
    )  # fmt: skip
    try:
        _wait_for(host.state / "uninstall-started", proc)
        os.killpg(proc.pid, signal.SIGINT)
        err = proc.communicate(timeout=120)[1]
    finally:
        kill_group(proc)
    assert proc.returncode == 130, err
    res = _result(host)
    assert res["aborted"] is None and res["abort_detail"] is None
    assert res["collection_cut"] is True
    assert "cut short" in res["collection_cut_detail"]
    note = (host.out / "run.txt").read_text().splitlines()
    assert "collection_cut=1" in note and not [n for n in note if n.startswith("ended")]
    assert "destroyed=172" in note


def test_a_run_whose_collection_was_not_cut_says_so(host):
    host.run(UNATT, "--vmid", "172", "--uninstall", "purge", "--out", str(host.out))
    res = _result(host)
    assert res["collection_cut"] is False and res["collection_cut_detail"] is None


def test_a_guest_whose_setsid_has_no_wait_runs_the_uninstaller_plain(host):
    host.run(
        UNATT, "--vmid", "172", "--uninstall", "purge", "--out", str(host.out),
        FAKE_SETSID_WAIT="no",
    )  # fmt: skip
    cmds = (host.state / "uninstall.cmds").read_text().splitlines()
    assert len(cmds) == 1 and "setsid" not in cmds[0]
    assert "bash -c" in cmds[0] and "installer/uninstall.sh" in cmds[0]
    note = (host.out / "run.txt").read_text().splitlines()
    assert "uninstall_session=none" in note and "uninstall_exit=0" in note


def test_a_guest_with_setsid_wait_runs_it_in_its_own_session(host):
    host.run(UNATT, "--vmid", "172", "--uninstall", "purge", "--out", str(host.out))
    assert "setsid -w bash -c" in (host.state / "uninstall.cmds").read_text()
    assert "uninstall_session=none" not in (host.out / "run.txt").read_text()


def test_a_timeout_without_a_session_kills_nothing_and_says_so(host):
    r = host.run(
        UNATT, "--vmid", "172", "--uninstall", "purge", "--out", str(host.out),
        FAKE_SETSID_WAIT="no", HAL0_MATRIX_TIMEOUT_UNINSTALL="2", FAKE_UNINSTALL_SLEEP="60",
    )  # fmt: skip
    assert not (host.state / "uninstall-killed").exists()
    assert r.stderr.count("no process group to end") == 1
    note = (host.out / "run.txt").read_text().splitlines()
    assert "uninstall_exit=timeout" in note
    res = _result(host)
    assert res["aborted"] is None and res["uninstall"]["exit"] == "timeout"


def test_an_uninstaller_that_itself_exits_255_is_recorded_as_255(host):
    host.run(
        UNATT, "--vmid", "172", "--uninstall", "purge", "--out", str(host.out),
        FAKE_UNINSTALL_RC="255",
    )  # fmt: skip
    note = (host.out / "run.txt").read_text().splitlines()
    assert "uninstall_exit=255" in note and "uninstall_exit=ssh_failed" not in note


def test_a_timeout_ends_the_uninstalls_session_through_the_guarded_exec_bounded(host):
    host.run(
        UNATT, "--vmid", "172", "--uninstall", "purge", "--out", str(host.out),
        HAL0_MATRIX_TIMEOUT_UNINSTALL="2", FAKE_UNINSTALL_SLEEP="60",
    )  # fmt: skip
    kills = (host.state / "kill.cmds").read_text().splitlines()
    assert len(kills) == 1 and "/root/.hal0-matrix-uninstall.pid" in kills[0]
    assert "pkill" not in kills[0] and "killall" not in kills[0]
    # the call is the guarded exec, and short: the ssh timeout for it is 30 s
    times = [c for c in _plain_calls(host) if "kill -KILL" in c]
    assert len(times) == 1 and "pct config 172" in times[0] and "pct exec 172" in times[0]


def _kill_script_run(tmp_path: Path, pidfile_text: str | None, victim_cmd: list[str] | None):
    """Run the guest-side kill script locally against a decoy. ``kill`` is a shell
    function that only records what it was asked to do, so nothing is ever signalled."""
    script = _functions("uninstall_kill_script")
    pidfile = tmp_path / "pid"
    log = tmp_path / "kills"
    victim = None
    if victim_cmd is not None:
        victim = subprocess.Popen(victim_cmd, start_new_session=True)
        pidfile.write_text(f"{victim.pid}\n")
    elif pidfile_text is not None:
        pidfile.write_text(pidfile_text)
    try:
        run = (
            script
            + f'\nkill() {{ echo "kill $*" >> {log}; }}\nexport -f kill\n'
            + f'bash -c "$(uninstall_kill_script {pidfile})"\n'
        )
        out = subprocess.run(
            ["bash", "-c", run], capture_output=True, text=True, timeout=20, check=False
        )
        assert out.returncode == 0, out.stderr
        return (log.read_text().splitlines() if log.exists() else []), victim
    finally:
        if victim is not None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(victim.pid, signal.SIGKILL)
            victim.wait(timeout=10)


@pytest.mark.parametrize(
    "pidfile_text", [None, "", "\n", "abc\n", "1\n", "0\n", "-1\n", "12 34\n", "5; id\n", "1e3\n"]
)
def test_the_guest_kill_never_acts_on_a_pidfile_that_is_missing_or_not_a_plain_pid(
    tmp_path, pidfile_text
):
    kills, _ = _kill_script_run(tmp_path, pidfile_text, None)
    assert kills == []


def test_the_guest_kill_ends_the_group_of_a_process_that_is_the_uninstaller(tmp_path):
    # two commands, so bash does not replace itself by the sleep and keeps this command line
    victim_cmd = ["bash", "-c", "sleep 30; : # installer/uninstall.sh --force"]
    kills, victim = _kill_script_run(tmp_path, None, victim_cmd)
    assert kills == [f"kill -KILL -- -{victim.pid}"]


@pytest.mark.parametrize(
    "victim_cmd",
    [
        ["bash", "-c", "sleep 30; : # /root/collect.sh leftovers"],
        ["bash", "-c", "sleep 30; : # init"],
        ["sleep", "30"],
        ["bash", "-c", "sleep 30; : # installer/[u]ninstall.sh the kill script's own text"],
    ],
    ids=["collect", "init-like", "plain", "own-pattern-text"],
)
def test_the_guest_kill_leaves_every_process_that_is_not_the_uninstaller_alone(
    tmp_path, victim_cmd
):
    kills, _ = _kill_script_run(tmp_path, None, victim_cmd)
    assert kills == []


def test_the_guest_kill_text_cannot_match_itself_or_the_collector():
    out = subprocess.run(
        ["bash", "-c", _functions("uninstall_kill_script") + "\nuninstall_kill_script /p"],
        capture_output=True, text=True, timeout=20, check=False,
    )  # fmt: skip
    text = out.stdout
    assert out.returncode == 0
    assert "installer/uninstall.sh" not in text, "the script's own command line must not match"
    assert "collect.sh" not in text
    assert "-gt 1" in text, "a pid of 1 or less is refused"
    assert "pkill" not in text and "killall" not in text


def test_the_usage_says_the_exit_status_ignores_the_uninstall_and_where_its_verdict_is(host):
    r = host.run("--help")
    assert r.returncode == 0
    assert "uninstall" in r.stderr and "result.json" in r.stderr and "uninstall.items" in r.stderr


def test_the_memory_watch_stays_on_during_the_uninstall(host):
    """Host memory falls while the uninstaller runs: the run is aborted through
    the normal cleanup, the container goes first and nothing is collected."""
    started = time.monotonic()
    r = host.run(
        UNATT, "--vmid", "172", "--uninstall", "purge", "--out", str(host.out),
        **_watch_env(FAKE_LOW_DURING_UNINSTALL="1", FAKE_UNINSTALL_SLEEP="60"),
    )  # fmt: skip
    assert time.monotonic() - started < 40
    assert r.returncode == 1, r.stderr
    note = (host.out / "run.txt").read_text().splitlines()
    assert "aborted=host_memory_low" in note
    calls = _plain_calls(host)
    destroy = _first(calls, "pct destroy 172")
    assert not [c for c in calls[:destroy] if "collect.sh leftovers" in c]
    assert not (host.state / "leftovers-started").exists()
    assert not (host.state / "present").exists()
    assert _result(host)["aborted"] == "host_memory_low"


def test_the_uninstall_log_is_cut_at_the_cap(host):
    r = host.run(
        UNATT, "--vmid", "172", "--uninstall", "purge", "--out", str(host.out),
        **_capped(FAKE_BIG_UNINSTALL="20000"),
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    assert (host.out / "uninstall.log").stat().st_size == 4096
    assert "truncated=uninstall.log" in _notes(host)


def test_the_dry_run_plans_the_uninstall_and_touches_nothing(host, tmp_path):
    r = host.dry(UNATT, "--uninstall", "purge")
    assert r.returncode == 0, r.stderr
    plan = "\n".join(plan_lines(r)).replace("\\", "")
    assert "uninstall: purge, run from the installed release" in plan
    assert "bash /usr/lib/hal0/current/installer/uninstall.sh --force --purge" in plan
    assert "collect.sh leftovers" in plan
    assert host.calls() == [] and not host.out.exists()
    tree = _git_tree(tmp_path)
    r = host.dry("u2404-cpu", "--uninstall", "default", "--source", f"tree:{tree}")
    plan = "\n".join(plan_lines(r)).replace("\\", "")
    assert "uninstall: default, run from the tree that installed hal0" in plan
    assert "cd /root/hal0-src && bash installer/uninstall.sh --force" in plan
    assert "--force --purge" not in plan.split("uninstall: default")[1].split("collect.sh")[0]


def test_the_uninstall_deadline_default_and_its_override(host):
    default = "\n".join(plan_lines(host.dry(UNATT, "--uninstall", "purge")))
    assert "uninstall deadline: 900 s" in default
    custom = "\n".join(
        plan_lines(host.dry(UNATT, "--uninstall", "purge", HAL0_MATRIX_TIMEOUT_UNINSTALL="120"))
    )
    assert "uninstall deadline: 120 s" in custom
    for bad in ("0", "9x", "-3"):
        got = "\n".join(
            plan_lines(host.dry(UNATT, "--uninstall", "purge", HAL0_MATRIX_TIMEOUT_UNINSTALL=bad))
        )
        assert "uninstall deadline: 900 s" in got, bad


# --- the wrapper -----------------------------------------------------------


def test_wrapper_prints_the_old_row_shape(host):
    r = host.run("--vmid", "172", "--out", str(host.out), script=WRAPPER)
    assert r.returncode == 0, r.stderr
    row = json.loads(r.stdout.strip().splitlines()[-1])
    assert set(row) == {
        "row", "clone_id", "install_ok", "smoke_ok", "uninstall_ok", "residue", "ip", "elapsed_s",
    }  # fmt: skip
    assert row["row"] == "install-smoke"
    assert row["clone_id"] == 172
    assert row["install_ok"] is True and row["smoke_ok"] is True
    assert row["uninstall_ok"] is True and row["residue"] == "clean"


def test_wrapper_runs_a_purge_and_names_what_was_left_behind(host):
    r = host.run(
        "--vmid", "172", "--out", str(host.out), script=WRAPPER,
        FAKE_LEFT_OVERRIDE="path_etc_hal0=present hal0_user=present",
    )  # fmt: skip
    assert r.returncode != 0
    row = json.loads(r.stdout.strip().splitlines()[-1])
    assert row["uninstall_ok"] is False
    assert row["residue"] == "hal0_user path_etc_hal0"
    assert any("uninstall.sh --force --purge" in c.replace("\\", "") for c in host.calls())


def test_wrapper_ignores_with_models_once(host):
    r = host.run("--vmid", "172", "--with-models", "--with-models", "--out", str(host.out),
                 script=WRAPPER)  # fmt: skip
    assert r.stderr.count("--with-models") == 1


def test_wrapper_fails_when_the_destroy_failed(host):
    r = host.run("--vmid", "172", "--out", str(host.out), script=WRAPPER, FAKE_DESTROY_FAILS="1")
    assert "LEFT BEHIND: 172" in r.stderr
    assert r.returncode != 0, "an orphaned container must never read as a pass"
    row = json.loads(r.stdout.strip().splitlines()[-1])
    assert set(row) == {
        "row", "clone_id", "install_ok", "smoke_ok", "uninstall_ok", "residue", "ip", "elapsed_s",
    }  # fmt: skip


# --- hold on an agent that does not reply ---------------------------------------


@pytest.mark.parametrize("mode", ["none", "purge"])
def test_a_held_run_collects_post_and_diag_then_neither_uninstalls_nor_destroys(host, mode):
    r = host.run(
        UNATT, "--vmid", "172", "--uninstall", mode, "--hold-on-agent-fail", "--out", str(host.out),
        FAKE_HERMES_OK="0",
    )  # fmt: skip
    assert r.returncode == 1
    calls = _plain_calls(host)
    assert _first(calls, "collect.sh post") < _first(calls, "collect.sh diag")
    assert not [c for c in calls if "installer/uninstall.sh" in c or "collect.sh leftovers" in c]
    assert not [c for c in calls if "pct destroy" in c]
    assert (host.state / "present").exists(), "the container is still there"
    note = (host.out / "run.txt").read_text().splitlines()
    assert "ended=held_agent_no_reply" in note
    assert "uninstall_exit=skipped_held" in note
    assert "diag_exit=0" in note
    assert not [n for n in note if n.startswith(("destroyed=", "left_behind="))]
    # as --keep: the container named, the destroy command given, and that it holds memory
    assert "container 172 is held" in r.stderr and "memory limit" in r.stderr
    assert "ssh testpve pct destroy 172 --force --purge" in r.stderr
    assert "--keep: container 172 left in place" in r.stderr
    assert (host.out / "diag.txt").exists() and (host.out / "post.txt").exists()
    res = _result(host)
    assert res["aborted"] == "held_agent_no_reply"
    assert res["diag"] == {"exit": 0, "file": "diag.txt"}


def test_a_held_run_whose_agent_replied_goes_on_as_usual(host):
    r = host.run(
        UNATT, "--vmid", "172", "--uninstall", "purge", "--hold-on-agent-fail",
        "--out", str(host.out),
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    note = (host.out / "run.txt").read_text().splitlines()
    assert "uninstall_exit=0" in note and "destroyed=172" in note
    assert not [n for n in note if "held" in n]


def test_a_probe_with_no_output_does_not_hold_the_container(host):
    """Only a recorded hermes_reply_ok=0 holds: a probe that printed nothing says
    nothing about the agent, and the run goes on as without the flag."""
    host.run(
        UNATT, "--vmid", "172", "--uninstall", "purge", "--hold-on-agent-fail",
        "--out", str(host.out), FAKE_PROBE_EMPTY="1",
    )  # fmt: skip
    note = (host.out / "run.txt").read_text().splitlines()
    assert "destroyed=172" in note
    assert not (host.state / "present").exists()
    assert not [n for n in note if "held" in n or n.startswith("ended=held")]


def test_a_probe_that_says_the_reply_was_something_else_does_not_hold(host):
    r = host.run(
        UNATT, "--vmid", "172", "--hold-on-agent-fail", "--out", str(host.out),
        FAKE_HERMES_OK="2",
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    assert "destroyed=172" in (host.out / "run.txt").read_text().splitlines()


def test_a_memory_abort_destroys_a_container_that_was_to_be_held(host):
    """The agent did not reply, so the run would hold the container, but the host
    runs short of memory while cleanup collects: the container goes anyway."""
    r = host.run(
        UNATT, "--vmid", "172", "--hold-on-agent-fail", "--out", str(host.out),
        FAKE_HERMES_OK="0",
        **_watch_env(HAL0_MATRIX_WATCH_SECONDS="2", FAKE_SUM_SLEEP="8"),
    )  # fmt: skip
    assert r.returncode == 1, r.stderr
    note = (host.out / "run.txt").read_text().splitlines()
    assert "aborted=host_memory_low" in note
    assert "destroyed=172" in note
    assert not (host.state / "present").exists()
    assert "--keep: container 172 left in place" not in r.stderr


def test_a_memory_abort_leaves_the_container_when_keep_was_asked_with_the_hold(host):
    """--keep came from the operator: an abort overrides only a keep the hold set."""
    r = host.run(
        UNATT, "--vmid", "172", "--keep", "--hold-on-agent-fail", "--out", str(host.out),
        FAKE_HERMES_OK="0",
        **_watch_env(HAL0_MATRIX_WATCH_SECONDS="2", FAKE_SUM_SLEEP="8"),
    )  # fmt: skip
    assert r.returncode == 1, r.stderr
    assert "aborted=host_memory_low" in (host.out / "run.txt").read_text().splitlines()
    assert (host.state / "present").exists()
    assert "--keep: container 172 left in place" in r.stderr


def test_a_memory_abort_still_leaves_a_plain_keep_container_in_place(host):
    """--keep's own text promises the container is left; a watchdog abort does not
    change that (only --hold-on-agent-fail yields to it)."""
    r = host.run(
        UNATT, "--vmid", "172", "--keep", "--out", str(host.out),
        **_watch_env(HAL0_MATRIX_WATCH_SECONDS="2", FAKE_SUM_SLEEP="8"),
    )  # fmt: skip
    assert r.returncode == 1, r.stderr
    assert "aborted=host_memory_low" in (host.out / "run.txt").read_text().splitlines()
    assert (host.state / "present").exists()
    assert "--keep: container 172 left in place" in r.stderr


def test_without_the_flag_a_silent_agent_changes_nothing(host):
    r = host.run(
        UNATT, "--vmid", "172", "--uninstall", "purge", "--out", str(host.out),
        FAKE_HERMES_OK="0",
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    note = (host.out / "run.txt").read_text().splitlines()
    assert "uninstall_exit=0" in note and "destroyed=172" in note
    assert not [n for n in note if "held" in n or n.startswith("ended")]


def test_the_usage_text_names_the_flag(host):
    r = host.run("--help")
    assert "--hold-on-agent-fail" in r.stderr


# --- the diagnostic step before the uninstall ------------------------------------


@pytest.mark.parametrize("mode", ["none", "default", "purge"])
def test_the_diag_runs_after_post_and_probe_and_before_the_uninstall(host, mode):
    extra = {"FAKE_LEFT_OVERRIDE": "path_var_lib_hal0=present"} if mode == "default" else {}
    r = host.run(UNATT, "--vmid", "172", "--uninstall", mode, "--out", str(host.out), **extra)
    assert r.returncode == 0, r.stderr
    calls = _plain_calls(host)
    assert len([c for c in calls if "collect.sh diag" in c]) == 1
    post = _first(calls, "collect.sh post")
    probe = _first(calls, "collect.sh probe")
    diag = _first(calls, "collect.sh diag")
    destroy = _first(calls, "pct destroy 172")
    assert post < probe < diag < destroy
    if mode != "none":
        uninstall = _first(calls, "installer/uninstall.sh")
        leftovers = _first(calls, "collect.sh leftovers")
        assert diag < uninstall < leftovers < destroy
    # a guarded exec, like every other call into the guest
    assert "pct config 172" in calls[diag] and "pct exec 172" in calls[diag]
    assert (host.out / "diag.txt").read_text() == (
        "### recall\nfake recall diag\n### agent\nfake agent diag\n"
    )
    assert "diag_exit=0" in (host.out / "run.txt").read_text().splitlines()
    assert oct((host.out / "diag.txt").stat().st_mode & 0o777) == "0o600"


def test_the_diag_is_recorded_in_result_json(host):
    host.run(UNATT, "--vmid", "172", "--out", str(host.out))
    assert _result(host)["diag"] == {"exit": 0, "file": "diag.txt"}


def test_a_hung_diag_times_out_and_the_uninstall_and_the_destroy_still_happen(host):
    started = time.monotonic()
    r = host.run(
        UNATT, "--vmid", "172", "--uninstall", "purge", "--out", str(host.out),
        HAL0_MATRIX_TIMEOUT_DIAG="2", FAKE_DIAG_SLEEP="6",
    )  # fmt: skip
    assert time.monotonic() - started < 90
    assert r.returncode == 0, "a diag that hung does not change the verdict"
    note = (host.out / "run.txt").read_text().splitlines()
    assert "diag_exit=timeout" in note
    assert not [n for n in note if n.startswith("ended")]
    assert "uninstall_exit=0" in note and (host.state / "uninstall-started").exists()
    assert (host.state / "leftovers-started").exists()
    assert "destroyed=172" in note and not (host.state / "present").exists()
    res = _result(host)
    assert res["aborted"] is None and res["install_exit_code"] == 0
    assert res["diag"] == {"exit": "timeout", "file": "diag.txt"}
    assert res["chat"]["ok"] is True


def test_a_failed_diag_is_recorded_and_changes_nothing_else(host):
    r = host.run(
        UNATT, "--vmid", "172", "--uninstall", "purge", "--out", str(host.out),
        FAKE_DIAG_RC="3",
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    note = (host.out / "run.txt").read_text().splitlines()
    assert "diag_exit=3" in note and "uninstall_exit=0" in note and "destroyed=172" in note
    assert _result(host)["diag"]["exit"] == 3
    assert "LEFT BEHIND" not in r.stderr


def test_the_diag_has_its_own_deadline_that_the_plan_shows(host):
    default = "\n".join(plan_lines(host.dry(UNATT)))
    assert "diag deadline: 180 s (HAL0_MATRIX_TIMEOUT_DIAG)" in default
    set_to = "\n".join(plan_lines(host.dry(UNATT, HAL0_MATRIX_TIMEOUT_DIAG="240")))
    assert "diag deadline: 240 s" in set_to


def test_no_diag_runs_when_the_install_failed_and_the_result_says_not_run(host):
    host.run(UNATT, "--vmid", "172", "--out", str(host.out), FAKE_INSTALL_RC="1")
    assert not [c for c in _plain_calls(host) if "collect.sh diag" in c]
    assert not (host.out / "diag.txt").exists()
    assert not [n for n in (host.out / "run.txt").read_text().splitlines() if "diag_exit" in n]
    assert _result(host)["diag"] is None


def test_the_probe_deadline_covers_the_probes_worst_cases_with_margin():
    collect = (REPO / "scripts" / "install-matrix" / "collect.sh").read_text()
    shape = RUN_SHAPE.read_text()

    def default(name: str) -> int:
        return int(re.search(rf"{name}:-([0-9]+)", collect).group(1))

    memory, hermes, chat = (
        default(f"HAL0_COLLECT_{n}_TIMEOUT") for n in ("MEMORY", "HERMES", "CHAT")
    )
    assert (memory, hermes) == (600, 900)
    # health 180 + doctor 120 + chat; memory: write 60 + wait + a last recall 60;
    # hermes: start 60 + wait + a last poll 30
    worst = 180 + 120 + chat + (60 + memory + 60) + (60 + hermes + 30)
    probe = int(re.search(r'T_PROBE="\$\(_pve_t PROBE ([0-9]+)\)"', shape).group(1))
    assert probe >= worst + 300, (probe, worst)


# --- the proof step ---------------------------------------------------------------

PROOFS = REPO / "scripts" / "install-matrix" / "proofs"
SMOKE = str(PROOFS / "smoke.sh")


def _proof_run(host, *extra: str, **env: str):
    return host.run(UNATT, "--vmid", "172", "--out", str(host.out), "--proof", SMOKE, *extra, **env)


def _count(host, name: str) -> int:
    f = host.state / name
    return int(f.read_text()) if f.exists() else 0


def test_the_proof_runs_between_the_diag_and_the_uninstall(host):
    r = _proof_run(host, "--uninstall", "purge")
    assert r.returncode == 0, r.stderr
    calls = _plain_calls(host)
    diag = _first(calls, "collect.sh diag")
    push = _first(calls, "cat > /root/proof.sh")
    run = _first(calls, "bash /root/proof.sh")
    uninstall = _first(calls, "installer/uninstall.sh")
    assert diag < push < run < uninstall < _first(calls, "pct destroy 172")
    # one guarded exec, in its own session with a pidfile, like the uninstall
    assert "pct config 172" in calls[run] and "pct exec 172" in calls[run]
    assert "setsid -w" in calls[run] and "hal0-matrix-proof.pid" in calls[run]
    assert "proof_exit=0" in _notes(host)
    text = (host.out / "proof.txt").read_text()
    assert "PROOF smoke PASS the proof ran" in text


def test_the_proof_lines_reach_result_json(host):
    r = _proof_run(host, FAKE_PROOF_OUT="PROOF a PASS fine\nPROOF b FAIL not fine\nnoise")
    assert r.returncode == 0, r.stderr
    proof = _result(host)["proof"]
    assert proof["exit"] == 0 and proof["file"] == "proof.txt" and proof["reboot"] is None
    assert [(x["id"], x["result"]) for x in proof["lines"]] == [("a", "PASS"), ("b", "FAIL")]


def test_a_run_without_the_flag_has_a_null_proof_block(host):
    host.run(UNATT, "--vmid", "172", "--out", str(host.out))
    assert _result(host)["proof"] is None


def test_the_smoke_proof_prints_the_signals_it_was_started_with(tmp_path):
    """A first real run records what the guest's exec path left ignored (SigIgn)."""
    out = tmp_path / "proofdir"
    proc = subprocess.run(
        ["bash", SMOKE], env={**os.environ, "HAL0_PROOF_DIR": str(out)},
        capture_output=True, text=True, timeout=30, check=False,
    )  # fmt: skip
    assert proc.returncode == 0, proc.stderr
    assert re.search(r"^PROOF smoke PASS .*SigIgn=[0-9a-f]{16}$", proc.stdout, re.MULTILINE)
    assert (out / "smoke.txt").exists()


def test_a_proof_cut_off_by_the_harness_is_sent_term_and_then_kill_and_nothing_else(host):
    r = _proof_run(host, FAKE_PROOF_SLEEP="60", HAL0_MATRIX_TIMEOUT_PROOF="2")
    assert r.returncode == 0, r.stderr
    script = (host.state / "proof-kill.cmds").read_text().replace("\\", "")
    signals = re.findall(r"\bkill -([A-Z0-9]+) --", script)
    assert signals == ["TERM", "KILL"], script
    # TERM first, then a pause that lets the proof's own trap run, then KILL
    assert script.index("kill -TERM") < script.index("sleep") < script.index("kill -KILL")


def test_a_run_without_the_flag_makes_no_proof_calls(host):
    r = host.run(UNATT, "--vmid", "172", "--out", str(host.out))
    assert r.returncode == 0, r.stderr
    assert not [c for c in _plain_calls(host) if "proof" in c]
    assert not [n for n in _notes(host) if n.startswith("proof")]
    assert not (host.out / "proof.txt").exists()


def test_the_proof_files_are_copied_out_under_proof(host):
    r = _proof_run(host, FAKE_PROOF_FILES="smoke.txt check.journal", FAKE_PROOF_FILE_BYTES="30")
    assert r.returncode == 0, r.stderr
    assert (host.out / "proof" / "smoke.txt").read_text() == "f" * 30
    assert (host.out / "proof" / "check.journal").exists()
    assert oct((host.out / "proof").stat().st_mode & 0o777) == "0o700"
    assert oct((host.out / "proof" / "smoke.txt").stat().st_mode & 0o777) == "0o600"


def test_the_names_the_guest_lists_are_checked_before_they_become_paths(host):
    r = _proof_run(host, FAKE_PROOF_FILES="ok.txt ../evil bad;name .hidden sp\\ace")
    assert r.returncode == 0, r.stderr
    assert sorted(p.name for p in (host.out / "proof").iterdir()) == ["ok.txt"]
    assert not (host.out / "evil").exists()


def test_the_copied_files_are_capped_in_total_and_the_cap_is_the_guests_own(host):
    r = _proof_run(
        host,
        FAKE_PROOF_FILES="a.txt b.txt c.txt d.txt", FAKE_PROOF_FILE_BYTES="1000",
        HAL0_MATRIX_PROOF_MAX_BYTES="2500",
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    sizes = {p.name: p.stat().st_size for p in (host.out / "proof").iterdir()}
    assert sum(sizes.values()) <= 2500, sizes
    assert "d.txt" not in sizes
    notes = _notes(host)
    assert "truncated=proof" in notes and "proof_cap=bytes" in notes
    # the byte cap is applied in the guest: every pull reads at most what is left
    pulls = (host.state / "pull.cmds").read_text()
    assert "head -c 2500 " in pulls and "head -c 1500 " in pulls and "head -c 500 " in pulls


def test_more_than_a_hundred_files_are_copied_by_default(host):
    names = " ".join(f"f{i:03d}.txt" for i in range(130))
    r = _proof_run(host, FAKE_PROOF_FILES=names)
    assert r.returncode == 0, r.stderr
    assert len(list((host.out / "proof").iterdir())) == 130
    assert "proof_cap=count" not in _notes(host)


def test_the_file_count_cap_is_noted_with_its_name(host):
    r = _proof_run(
        host, FAKE_PROOF_FILES="a.txt b.txt c.txt d.txt e.txt", HAL0_MATRIX_PROOF_MAX_FILES="3",
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    assert len(list((host.out / "proof").iterdir())) == 3
    notes = _notes(host)
    assert "truncated=proof" in notes and "proof_cap=count" in notes


def test_the_whole_copy_out_has_one_deadline_and_a_slow_pull_cuts_it(host):
    started = time.monotonic()
    r = _proof_run(
        host, FAKE_PROOF_FILES="a.txt b.txt c.txt d.txt e.txt f.txt", FAKE_PROOF_PULL_SLEEP="2",
        HAL0_MATRIX_TIMEOUT_PROOF_COPY="5",
    )  # fmt: skip
    assert time.monotonic() - started < 60
    assert r.returncode == 0, r.stderr
    got = list((host.out / "proof").iterdir())
    assert 1 <= len(got) < 6, got
    notes = _notes(host)
    assert "truncated=proof" in notes and "proof_cap=deadline" in notes
    assert "destroyed=172" in notes


def test_a_pull_that_hits_its_deadline_uses_up_its_files_share_of_the_byte_budget(host):
    r = _proof_run(
        host, FAKE_PROOF_FILES="a.journal b.journal c.journal", FAKE_PROOF_FILE_BYTES="1000",
        FAKE_PROOF_PULL_SLEEP="6", FAKE_PROOF_SLOW_FILES="a.journal",
        HAL0_MATRIX_TIMEOUT_PULL="2", HAL0_MATRIX_PROOF_MAX_BYTES="2500",
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    assert "proof_cap=deadline" in _notes(host)
    pulls = (host.state / "pull.cmds").read_text().replace("\\", "")
    # a.journal timed out: its 1000 listed bytes are spent, so b gets 1500 and c 500
    assert re.search(r"head -c 1500 /root/hal0-proof/b\.journal", pulls), pulls
    assert re.search(r"head -c 500 /root/hal0-proof/c\.journal", pulls), pulls
    assert not (host.out / "proof" / "a.journal").exists()


def test_journals_and_verdict_files_are_copied_before_the_rest_when_there_is_not_room(host):
    r = _proof_run(
        host, FAKE_PROOF_FILES="z.txt b.report-before.json a.journal y.log c.tsv",
        FAKE_PROOF_FILE_BYTES="1000", HAL0_MATRIX_PROOF_MAX_BYTES="2000",
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    got = {p.name: p.stat().st_size for p in (host.out / "proof").iterdir()}
    assert got.get("a.journal") == 1000 and got.get("b.report-before.json") == 1000, got
    assert "z.txt" not in got and "y.log" not in got


def test_the_proofs_output_is_cut_at_the_stream_cap(host):
    r = _proof_run(host, **_capped(FAKE_PROOF_BIG="20000"))
    assert r.returncode == 0, r.stderr
    assert (host.out / "proof.txt").stat().st_size <= 4096
    assert "truncated=proof.txt" in _notes(host)
    # the status line was cut off with the rest: the harness says so, never guesses a code
    assert "proof_exit=ssh_failed" in _notes(host)


def test_a_proof_that_hangs_is_killed_by_its_pidfile_and_the_run_goes_on(host):
    started = time.monotonic()
    r = _proof_run(
        host, "--uninstall", "purge", FAKE_PROOF_SLEEP="60", HAL0_MATRIX_TIMEOUT_PROOF="2",
    )  # fmt: skip
    assert time.monotonic() - started < 60
    assert r.returncode == 0, "a proof never changes the install's verdict"
    notes = _notes(host)
    assert "proof_exit=timeout" in notes
    assert (host.state / "proof-killed").exists()
    kill = (host.state / "proof-kill.cmds").read_text()
    assert "hal0-matrix-proof.pid" in kill and "[p]roof" in kill, "only its own script is matched"
    assert "uninstall_exit=0" in notes and "destroyed=172" in notes
    assert not (host.state / "present").exists()


def test_a_proof_whose_call_fails_is_noted_and_the_run_goes_on(host):
    r = _proof_run(host, FAKE_PROOF_SSH_FAILS="1")
    assert r.returncode == 0, r.stderr
    assert "proof_exit=ssh_failed" in _notes(host)
    assert "destroyed=172" in _notes(host)


def test_a_proof_that_fails_keeps_its_exit_code_and_the_destroy(host):
    r = _proof_run(host, FAKE_PROOF_RC="3", FAKE_PROOF_OUT="PROOF smoke FAIL it broke")
    assert r.returncode == 0, r.stderr
    assert "proof_exit=3" in _notes(host)
    assert "destroyed=172" in _notes(host)


def test_the_proof_gets_the_deadline_it_was_given(host):
    dry = host.dry(UNATT, "--proof", SMOKE, HAL0_MATRIX_TIMEOUT_PROOF="1234")
    assert any("proof" in x and "1234 s" in x for x in plan_lines(dry)), dry.stdout


def test_the_proof_default_deadline_is_5700_seconds(host):
    dry = host.dry(UNATT, "--proof", SMOKE)
    assert any("proof" in x and "5700 s" in x for x in plan_lines(dry)), dry.stdout


@pytest.mark.parametrize(
    "bad",
    [
        "/etc/hostname",
        str(RUN_SHAPE),
        str(PROOFS / ".." / "collect.sh"),
        str(PROOFS / "no-such-proof.sh"),
        str(PROOFS),
        str(PROOFS / ".." / "proofs" / ".." / "shapes.json"),
    ],
)
def test_a_proof_script_outside_the_proofs_directory_is_refused(host, bad):
    r = host.run(UNATT, "--out", str(host.out), "--proof", bad)
    assert r.returncode == 2
    assert "proof" in r.stderr
    assert host.calls() == []


def test_a_symlink_in_the_proofs_directory_is_refused(host, tmp_path):
    outside = tmp_path / "outside.sh"
    outside.write_text("echo hi\n")
    link = PROOFS / "zz-test-link.sh"
    link.symlink_to(outside)
    try:
        r = host.run(UNATT, "--out", str(host.out), "--proof", str(link))
    finally:
        link.unlink()
    assert r.returncode == 2
    assert host.calls() == []


def test_allowing_a_reboot_without_a_proof_is_refused(host):
    r = host.run(UNATT, "--out", str(host.out), "--proof-allow-reboot")
    assert r.returncode == 2
    assert host.calls() == []


def test_the_usage_text_names_the_proof_flags(host):
    r = host.run("--help")
    assert "--proof" in r.stderr and "--proof-allow-reboot" in r.stderr


def test_a_reboot_request_is_refused_without_the_flag(host):
    r = _proof_run(host, FAKE_PROOF_REBOOT="1")
    assert r.returncode == 0, r.stderr
    assert "proof_reboot=refused" in _notes(host)
    assert _count(host, "proof-runs") == 1
    assert not [c for c in host.calls() if "pct reboot" in c]


def test_a_reboot_request_with_the_flag_reboots_once_and_runs_part_b(host):
    r = _proof_run(host, "--proof-allow-reboot", FAKE_PROOF_REBOOT="1")
    assert r.returncode == 0, r.stderr
    notes = _notes(host)
    assert "proof_reboot=done" in notes and "proof_exit=0" in notes
    calls = _plain_calls(host)
    first = _first(calls, "bash /root/proof.sh")
    reboot = _first(calls, "pct reboot 172")
    second = [i for i, c in enumerate(calls) if "bash /root/proof.sh" in c][1]
    waited = [i for i, c in enumerate(calls) if "getent hosts" in c and i > reboot]
    assert first < reboot < waited[0] < second
    assert "--after-reboot" in calls[second] and "--after-reboot" not in calls[first]
    assert len([c for c in calls if "pct reboot" in c]) == 1
    text = (host.out / "proof.txt").read_text()
    assert "PROOF smoke PASS" in text and "PROOF boot-check PASS" in text


def test_the_reboot_goes_through_the_destroy_guard(host):
    r = _proof_run(host, "--proof-allow-reboot", FAKE_PROOF_REBOOT="1")
    assert r.returncode == 0, r.stderr
    raw = [c for c in host.calls() if "pct reboot" in c]
    assert len(raw) == 1
    nonce = (host.state / "description").read_text().rsplit(" ", 1)[1]
    guard = raw[0].split("-- testpve ", 1)[1]
    assert guard.startswith("{ pct config 172 | grep -q '^hostname: hal0-mx-172$'")
    assert "hal0-matrix" in guard and nonce in guard, (
        "the description check carries this run's nonce"
    )
    assert guard.rstrip().endswith("&& pct reboot 172 --timeout 90")
    # the very text the destroy puts in front of its action
    destroy = [c.split("-- testpve ", 1)[1] for c in host.calls() if "pct destroy" in c]
    assert destroy
    assert destroy[0][: destroy[0].index("; } && ")] == guard[: guard.index("; } && ")]


def test_a_guest_with_another_runs_description_is_not_rebooted(host):
    r = _proof_run(host, "--proof-allow-reboot", FAKE_PROOF_REBOOT="1", FAKE_PROOF_SWAP_DESC="1")
    assert not [c for c in host.calls() if "pct reboot" in c]
    assert "proof_reboot=failed" in _notes(host)
    assert _count(host, "proof-runs") == 1
    assert "refusing" in r.stderr


def test_a_failed_reboot_skips_part_b_and_the_run_goes_on(host):
    r = _proof_run(host, "--proof-allow-reboot", FAKE_PROOF_REBOOT="1", FAKE_REBOOT_FAILS="1")
    assert r.returncode == 0, r.stderr
    assert "proof_reboot=failed" in _notes(host)
    assert _count(host, "proof-runs") == 1
    assert "destroyed=172" in _notes(host)


def test_a_guest_that_never_comes_back_with_a_new_boot_is_not_trusted(host):
    """pct reboot returning is not proof the guest went down and came up: part B
    waits for a new boot id, and a guest that keeps the old one fails the reboot."""
    r = _proof_run(
        host, "--proof-allow-reboot", FAKE_PROOF_REBOOT="1", FAKE_BOOT_ID_SAME="1",
        HAL0_MATRIX_TIMEOUT_REBOOT_WAIT="2", HAL0_MATRIX_POLL_SLEEP="0.2",
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    assert "proof_reboot=failed" in _notes(host)
    assert _count(host, "proof-runs") == 1
    assert "destroyed=172" in _notes(host)


def test_the_boot_id_is_read_before_the_reboot_and_again_after_it(host):
    r = _proof_run(host, "--proof-allow-reboot", FAKE_PROOF_REBOOT="1")
    assert r.returncode == 0, r.stderr
    calls = _plain_calls(host)
    reboot = _first(calls, "pct reboot 172")
    ids = [i for i, c in enumerate(calls) if "random/boot_id" in c]
    assert ids[0] < reboot < ids[-1]


def test_at_most_one_reboot_per_run(host):
    r = _proof_run(
        host, "--proof-allow-reboot", FAKE_PROOF_REBOOT="1", FAKE_PROOF_REBOOT_ALWAYS="1",
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    assert len([c for c in host.calls() if "pct reboot" in c]) == 1
    assert _count(host, "proof-runs") == 2
    assert "proof_reboot=done" in _notes(host)


def test_a_reboot_is_asked_only_by_the_last_line(host):
    r = _proof_run(
        host, "--proof-allow-reboot",
        FAKE_PROOF_OUT="PROOF-REBOOT-REQUEST\nPROOF smoke PASS not the last line",
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    assert not [c for c in host.calls() if "pct reboot" in c]
    assert not [n for n in _notes(host) if n.startswith("proof_reboot")]


def test_a_failing_part_a_is_not_followed_by_a_reboot(host):
    r = _proof_run(
        host, "--proof-allow-reboot", FAKE_PROOF_REBOOT="1", FAKE_PROOF_RC="1",
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    assert not [c for c in host.calls() if "pct reboot" in c]
    assert "proof_exit=1" in _notes(host)


def test_a_host_memory_abort_during_the_proof_destroys_the_container_whatever_the_flags(host):
    started = time.monotonic()
    r = _proof_run(
        host, "--proof-allow-reboot", FAKE_PROOF_SLEEP="60", FAKE_LOW_DURING_PROOF="1",
        **_watch_env(),
    )  # fmt: skip
    assert time.monotonic() - started < 50
    assert r.returncode == 1, r.stderr
    notes = _notes(host)
    assert "aborted=host_memory_low" in notes
    assert "destroyed=172" in notes
    assert not (host.state / "present").exists()
    assert _result(host)["aborted"] == "host_memory_low"


def test_a_proof_cut_short_in_a_kept_guest_is_killed_before_anything_is_copied_out(host):
    """--keep leaves the guest running: the proof's session must be ended first, or
    it runs on beside the copy-out and into whatever the operator does next."""
    proc = spawn(
        host, UNATT, "--vmid", "172", "--keep", "--proof", SMOKE, "--out", str(host.out),
        FAKE_PROOF_SLEEP="60",
    )  # fmt: skip
    try:
        deadline = time.monotonic() + 40
        while not (host.state / "proof-started").exists():
            assert time.monotonic() < deadline, "the proof never started"
            time.sleep(0.1)
        os.kill(proc.pid, signal.SIGTERM)
        proc.communicate(timeout=90)
    finally:
        kill_group(proc)
    calls = _plain_calls(host)
    kill = _first(calls, "kill -TERM -- -")
    assert kill < _first(calls, "cat /root/hal0-summary.json")
    assert (host.state / "present").exists()


def test_an_abort_under_keep_still_ends_the_proof_in_the_kept_guest(host):
    r = host.run(
        UNATT, "--vmid", "172", "--keep", "--proof", SMOKE, "--out", str(host.out),
        FAKE_PROOF_SLEEP="60", FAKE_LOW_DURING_PROOF="1", **_watch_env(),
    )  # fmt: skip
    assert r.returncode == 1, r.stderr
    assert "aborted=host_memory_low" in _notes(host)
    assert (host.state / "present").exists(), "--keep leaves the guest"
    assert (host.state / "proof-killed").exists(), "its proof is ended all the same"


def test_a_destroyed_guest_is_not_sent_a_kill_after_an_abort(host):
    r = host.run(
        UNATT, "--vmid", "172", "--proof", SMOKE, "--out", str(host.out),
        FAKE_PROOF_SLEEP="60", FAKE_LOW_DURING_PROOF="1", **_watch_env(),
    )  # fmt: skip
    assert r.returncode == 1, r.stderr
    assert not (host.state / "present").exists()
    assert not (host.state / "proof-killed").exists()


def test_pct_reboot_gets_a_timeout_below_the_harnesss_own_wait(host):
    r = _proof_run(host, "--proof-allow-reboot", FAKE_PROOF_REBOOT="1")
    assert r.returncode == 0, r.stderr
    raw = [c for c in host.calls() if "pct reboot" in c]
    assert len(raw) == 1 and raw[0].rstrip().endswith("&& pct reboot 172 --timeout 90"), raw
    # inside the same guarded remote command
    assert raw[0].split("-- testpve ", 1)[1].startswith("{ pct config 172 | grep -q")


def test_the_reboot_timeout_follows_the_harnesss_deadline_by_thirty_seconds(host):
    r = _proof_run(
        host, "--proof-allow-reboot", FAKE_PROOF_REBOOT="1", HAL0_MATRIX_TIMEOUT_REBOOT="200",
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    raw = [c for c in host.calls() if "pct reboot" in c]
    assert raw[0].rstrip().endswith("pct reboot 172 --timeout 170"), raw


def test_a_reboot_is_refused_when_the_proofs_remaining_time_cannot_cover_part_b(host):
    r = _proof_run(
        host, "--proof-allow-reboot", FAKE_PROOF_REBOOT="1", FAKE_PROOF_REBOOT_SECONDS="9000"
    )
    assert r.returncode == 0, r.stderr
    assert "proof_reboot=refused_no_time" in _notes(host)
    assert not [c for c in host.calls() if "pct reboot" in c]
    assert _count(host, "proof-runs") == 1
    text = (host.out / "proof.txt").read_text()
    assert re.search(r"^PROOF after-reboot FAIL not run: .*9000", text, re.MULTILINE), text


def test_the_reboot_is_refused_when_the_time_left_is_under_the_named_seconds_plus_240(host):
    # need = 500 + 120 (reboot) + 120 (network) = 740 s; the proof has 600 s in all
    r = _proof_run(
        host, "--proof-allow-reboot", FAKE_PROOF_REBOOT="1", FAKE_PROOF_REBOOT_SECONDS="500",
        HAL0_MATRIX_TIMEOUT_PROOF="600",
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    assert "proof_reboot=refused_no_time" in _notes(host)
    assert not [c for c in host.calls() if "pct reboot" in c]
    assert _count(host, "proof-runs") == 1


def test_the_reboot_goes_ahead_when_the_time_left_covers_the_named_seconds_plus_240(host):
    r = _proof_run(
        host, "--proof-allow-reboot", FAKE_PROOF_REBOOT="1", FAKE_PROOF_REBOOT_SECONDS="500",
        HAL0_MATRIX_TIMEOUT_PROOF="2000",
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    assert "proof_reboot=done" in _notes(host)
    assert _count(host, "proof-runs") == 2


def test_a_reboot_goes_ahead_when_the_time_left_covers_part_b_and_the_reboot(host):
    r = _proof_run(
        host, "--proof-allow-reboot", FAKE_PROOF_REBOOT="1", FAKE_PROOF_REBOOT_SECONDS="9000",
        HAL0_MATRIX_TIMEOUT_PROOF="20000",
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    assert "proof_reboot=done" in _notes(host)
    assert _count(host, "proof-runs") == 2


def test_the_reboot_and_its_waits_count_against_the_proofs_deadline(host):
    """The reboot's own waits end by the proof's deadline: with 3 s of proof time and a
    guest that never comes back, the run is not held for the 300 s boot wait."""
    started = time.monotonic()
    r = _proof_run(
        host, "--proof-allow-reboot", FAKE_PROOF_REBOOT="1", FAKE_BOOT_ID_SAME="1",
        HAL0_MATRIX_TIMEOUT_PROOF="6", HAL0_MATRIX_POLL_SLEEP="0.2",
    )  # fmt: skip
    assert time.monotonic() - started < 60
    assert r.returncode == 0, r.stderr
    assert "proof_reboot=failed" in _notes(host) or "proof_reboot=refused_no_time" in _notes(host)


def test_a_missing_part_b_is_a_stated_failure_in_the_proof_and_in_the_result(host):
    r = _proof_run(host, FAKE_PROOF_REBOOT="1")  # no --proof-allow-reboot
    assert r.returncode == 0, r.stderr
    text = (host.out / "proof.txt").read_text()
    assert re.search(
        r"^PROOF after-reboot FAIL not run: .*--proof-allow-reboot", text, re.MULTILINE
    )
    notes = _notes(host)
    assert "proof_part_b=not_run" in notes
    proof = _result(host)["proof"]
    assert proof["part_b"] == "not_run" and "--proof-allow-reboot" in proof["part_b_reason"]
    ids = [(x["id"], x["result"]) for x in proof["lines"]]
    assert ("after-reboot", "FAIL") in ids


def test_a_failed_reboot_is_a_stated_failure_of_part_b(host):
    r = _proof_run(host, "--proof-allow-reboot", FAKE_PROOF_REBOOT="1", FAKE_REBOOT_FAILS="1")
    assert r.returncode == 0, r.stderr
    proof = _result(host)["proof"]
    assert proof["part_b"] == "not_run" and "reboot" in proof["part_b_reason"]
    assert ("after-reboot", "FAIL") in [(x["id"], x["result"]) for x in proof["lines"]]


def test_part_b_that_ran_is_recorded_as_ran(host):
    r = _proof_run(host, "--proof-allow-reboot", FAKE_PROOF_REBOOT="1")
    assert r.returncode == 0, r.stderr
    proof = _result(host)["proof"]
    assert proof["part_b"] == "ran" and proof["part_b_reason"] is None
    assert "after-reboot" not in [x["id"] for x in proof["lines"]]


def test_a_proof_without_a_reboot_request_has_no_part_b_field_set(host):
    r = _proof_run(host)
    assert r.returncode == 0, r.stderr
    proof = _result(host)["proof"]
    assert proof["part_b"] is None and proof["part_b_reason"] is None


def test_a_proof_cannot_write_the_harnesss_own_lines(host):
    r = _proof_run(
        host, FAKE_PROOF_OUT="PROOF after-reboot PASS forged\nPROOF harness-x PASS forged\nPROOF a PASS real",
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    ids = [x["id"] for x in _result(host)["proof"]["lines"]]
    assert ids == ["a"]


def test_the_usage_names_the_proof_deadline_variable(host):
    r = host.run("--help")
    assert "HAL0_MATRIX_TIMEOUT_PROOF" in r.stderr


def test_the_dry_run_plans_the_proof_and_touches_nothing(host):
    r = host.dry(UNATT, "--proof", SMOKE, "--proof-allow-reboot")
    assert r.returncode == 0, r.stderr
    plan = "\n".join(plan_lines(r))
    assert "proof: smoke.sh" in plan and "reboot" in plan
    assert not host.out.exists()


def test_a_huge_diag_is_cut_at_the_stream_cap(host):
    r = host.run(UNATT, "--vmid", "172", "--out", str(host.out), **_capped(FAKE_BIG_DIAG="20000"))
    assert r.returncode == 0, r.stderr
    assert (host.out / "diag.txt").stat().st_size == 4096
    assert "truncated=diag.txt" in _notes(host)
