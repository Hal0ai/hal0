#!/usr/bin/env bash
# Run one install-matrix shape end to end: create a throwaway container on the
# Proxmox host, install hal0 into it the way a newcomer would, measure the
# result, write result.json, destroy the container.
#
#   run-shape.sh <shape-id> [--source stable|preview|nightly|tree:<dir>]
#                [--vmid N] [--keep] [--uninstall none|default|purge] [--out DIR]
#                [--timeout SECONDS] [--dry-run] [--hold-on-agent-fail]
#                [--proof SCRIPT [--proof-allow-reboot]]
# A proof gets HAL0_MATRIX_TIMEOUT_PROOF seconds in all (default 5700; set it for
# the run: a long proof needs more, and a reboot is refused if too little is left).
#
# --hold-on-agent-fail (default off): when the Hermes probe records
# hermes_reply_ok=0, run post and diag, then neither uninstall nor destroy: the
# container is left in place as with --keep (and still holds its memory limit),
# run.txt gets ended=held_agent_no_reply and uninstall_exit=skipped_held, and the
# run exits 1. The memory watch ends with the run, as it does under --keep. Only a
# probe that recorded exactly hermes_reply_ok=0 holds. A run aborted by the memory
# watch (host memory low, watchdog or sentinel died) destroys the container even
# when it was to be held; plain --keep leaves it in place in that case too.
#
# Exit 0: the install exited 0 and the chat probe answered. 1: anything else
# after the run began. 2: usage error, a shape that is not runnable here, or a
# refused precondition (host memory, VMID, template, devices). stdout carries
# the path of result.json and nothing else; progress goes to stderr.
# --uninstall does not change the exit status: it is 0 even when the uninstaller
# failed or timed out. The uninstall verdict is in result.json, uninstall.items.
#
# --dry-run is decided once, below. It defines an `ssh` shell function that
# shadows the real binary, so no call made through lib/pve.sh can leave the
# machine; the terminal driver is printed, never started. The function prints
# each command it would have sent and answers the read-only questions from
# canned text. Nothing is created on the host or in the output directory.
#
# Diagnostics: after a successful install the probes and the post collection are
# followed, before any uninstall (and with --uninstall none too), by `collect.sh
# diag` (why the memory read or the Hermes reply failed), one guarded exec under its
# own deadline, HAL0_MATRIX_TIMEOUT_DIAG (default 180 s), written to diag.txt. Its
# exit goes to run.txt (diag_exit=<n>|timeout) and result.json `diag`; a failure or a
# hang there never changes the verdict and never stops the uninstall or the destroy.
#
# --proof SCRIPT: a long check of one behaviour on the installed guest. SCRIPT must
# be a regular file (not a symlink) directly inside scripts/install-matrix/proofs/;
# anything else is refused before any call to the host. After the probes, post and diag
# and before any uninstall, the script is copied to /root/proof.sh and run as root as
# one guarded exec in its own session (setsid -w, its pid in a pidfile, as the uninstall
# runs) under HAL0_MATRIX_TIMEOUT_PROOF (default 5700 s). Its output goes to proof.txt,
# capped like every stream; what it wrote under /root/hal0-proof/ is copied to proof/
# (names checked; journals and reports first; one deadline of 300 s for the whole copy,
# HAL0_MATRIX_TIMEOUT_PROOF_COPY; 32 MiB in all, HAL0_MATRIX_PROOF_MAX_BYTES, applied
# in the guest; 500 files, HAL0_MATRIX_PROOF_MAX_FILES; a cap that was hit is noted as
# truncated=proof and proof_cap=bytes|count|deadline). On the deadline the
# session is killed by its pidfile. run.txt gets proof_exit=<code|timeout|ssh_failed|
# interrupted> (ssh_failed also covers a status line lost to the output cap); the uninstall
# and the destroy follow whatever the proof did, and the proof never changes the exit
# status. result.json `proof` carries the exit and the `PROOF <id> PASS|FAIL <reason>`
# lines. A script that prints PROOF-REBOOT-REQUEST as its last line and exits 0 asks for
# one reboot: only with --proof-allow-reboot does the harness run `pct reboot` on its own
# container (ct_reboot, behind the same guard as the destroy), wait for the guest's
# network, and run the script again with --after-reboot under what is left of the
# deadline; at most one reboot per run (proof_reboot=done|refused|refused_no_time|failed
# in run.txt). The request may name the seconds part B needs (PROOF-REBOOT-REQUEST
# <seconds>); the reboot is refused when that plus the reboot's own bounds (240 s) is more
# than the proof has left. When part B does not run the harness says so: a
# `PROOF after-reboot FAIL not run: <reason>` line in proof.txt and result.json proof.part_b.
# A proof line that claims the id after-reboot or a harness- id is ignored by result.py.
# The memory watch stays on, and an abort for host memory destroys the container regardless.
#
# --uninstall (default none: nothing more is done or called than without it):
# after the install, the probes and the post collection, the artifacts are copied
# out of the guest (a purge deletes the install log), then the release's own
# uninstaller runs: `uninstall.sh --force` (default; --purge added for purge) from
# the same tree that installed hal0, that is /root/hal0-src for --source tree:<dir>
# (uninstall_source=tree) and /usr/lib/hal0/current/installer for every other source
# (uninstall_source=installed). Its output goes to uninstall.log, its exit to run.txt
# (uninstall_exit=<n>, taken only from the guest's own status line,
# `hal0-matrix-uninstall-rc=<n>`; `no_report` whenever that line is missing: the call
# to the host failed, the ownership check refused, the line was cut off, and the guest
# never reported; `interrupted` when a signal ended the run first). It runs in its
# own session in the guest (setsid), under its own deadline,
# HAL0_MATRIX_TIMEOUT_UNINSTALL (default 900 s), with the same kill as the install;
# on expiry, and on no_report, the uninstaller's whole process group is killed in
# the guest (its session outlives a lost connection): a guarded exec, which first runs
# an ownership check under its own deadline (60 s) and then the command (30 s), 90 s
# at most. On expiry run.txt says uninstall_exit=timeout, and nothing else: no `ended=`,
# so the install's verdict (result.json `aborted`) is untouched. A guest whose setsid has
# no -w (pre.txt: setsid_wait=no) runs it plain, run.txt says uninstall_session=none,
# and the kill has no group to end and says so. A collection in cleanup that is cut
# short writes collection_cut=1 (result.json `collection_cut`), also never `ended=`.
# Then `collect.sh leftovers` (deadline HAL0_MATRIX_TIMEOUT_LEFTOVERS, 120 s, plus its
# own 60 s ownership check) writes leftovers.txt, which result.py judges against the
# pre_ keys of pre.txt into result.json's `uninstall`. Whatever the uninstall does,
# the leftovers are collected and the container destroyed under the usual rules, and
# the memory watch stays on.
#
# Time: --timeout (default 5400 s) covers only the install. The uninstall phase adds,
# at its defaults and worst case, about 20 minutes: 900 s for the uninstaller, 90 s for
# the kill (60 + 30), 180 s for the leftovers (60 + 120), and the copy-out of the
# install's artifacts, which is normally seconds.
#
# Operating note: the guest takes a DHCP address on the host's bridge
# (HAL0_MATRIX_BRIDGE), and the product the install starts listens on all of its
# interfaces, so for the duration of the run the guest's services are reachable
# from the whole network that bridge is on. Run it on a network where that is
# acceptable; the container is destroyed at the end of the run.
#
# Settings (environment): HAL0_PVE, HAL0_MATRIX_VMID_MIN, HAL0_MATRIX_VMID_MAX,
# HAL0_MATRIX_BRIDGE, HAL0_MATRIX_STORAGE (see lib/pve.sh), and the optional
# HAL0_MATRIX_NAMESERVER: one to three IPv4 or IPv6 addresses separated by
# spaces, passed to `pct create` as --nameserver. Set it when a new container on
# your host inherits resolver settings that do not answer from the guest; unset,
# nothing is passed.
#
# What the network wait tests (ct_wait_network, before anything is installed):
# that the guest has a global address on its interface (else the state is
# no_address: look at the bridge and DHCP on the host) and that it resolves
# hal0.dev (else no_resolver: set HAL0_MATRIX_NAMESERVER). It does NOT test that
# the release site answers over HTTPS or that a route to it works. On a failed
# wait the guest's addresses and /etc/resolv.conf are saved to network.txt in the
# run folder.
# shellcheck disable=SC2329  # trap handlers, background jobs and the dry-run ssh shadow
set -euo pipefail
umask 077
# The run's own stdout and stderr, saved now. A trap (the watchdog's abort, a
# signal, the EXIT cleanup) can fire while a call has redirected fd 1 or 2 for
# itself (collect.err, /dev/null, post.txt); it restores these first, so that what
# cleanup says, LEFT BEHIND above all, always reaches the person running this.
exec 6>&1 7>&2

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "${HERE}/../.." && pwd)"
# shellcheck source-path=SCRIPTDIR source=lib/pve.sh
source "${HERE}/lib/pve.sh"

# Deadlines (seconds) for guest commands longer than ct_exec's default 120.
T_SLOW=300      # package install, unpacking a tree, downloading install.sh
# collect.sh probe (a chat, a memory write, a Hermes reply); HAL0_MATRIX_TIMEOUT_PROBE.
# Worst case of its parts at their defaults: health 180 s + doctor 120 s + chat 300 s
# + memory (write 60 + wait 600 + the last pass started before the bound: a recall 60
# + a queue read 30, then the one recall that follows a drained queue 60 = 810 s)
# + Hermes (start 60 + wait 900 + one last poll 30 = 990 s) = 2400 s, so 2700 s
# leaves about 300 s of margin.
T_PROBE="$(_pve_t PROBE 2700)"
T_DIAG="$(_pve_t DIAG 180)"                # collect.sh diag; HAL0_MATRIX_TIMEOUT_DIAG
T_PROOF="$(_pve_t PROOF 5700)"             # --proof, both parts together; HAL0_MATRIX_TIMEOUT_PROOF
T_UNINSTALL="$(_pve_t UNINSTALL 900)"      # the uninstaller; HAL0_MATRIX_TIMEOUT_UNINSTALL
T_LEFTOVERS="$(_pve_t LEFTOVERS 120)"      # collect.sh leftovers; HAL0_MATRIX_TIMEOUT_LEFTOVERS
T_READ="$(_pve_t READ 60)"                 # the ownership check every guarded exec runs first; HAL0_MATRIX_TIMEOUT_READ
T_KILL=30                                  # the guest-side kill itself, after its ownership check
# The cap on cleanup's collection (finish_result). Its worst case is the interrupted
# uninstall: the kill (ownership check + T_KILL = 60 + 30 = 90 s) and the leftovers
# (ownership check + T_LEFTOVERS = 60 + 120 = 180 s) = 270 s at the defaults, and the
# result is written locally after them. The cap is that sum plus 60 s of margin
# (330 s), and never below 240 s, which the shorter paths (the post collection and
# the copy-out) have always had.
# HAL0_MATRIX_TIMEOUT_FINISH sets it outright (the tests use a short one).
T_FINISH=$(((T_READ + T_KILL) + (T_READ + T_LEFTOVERS) + 60))
((T_FINISH >= 240)) || T_FINISH=240
T_FINISH="$(_pve_t FINISH "$T_FINISH")"

# The uninstaller runs in its own session in the guest; the first thing that
# session's shell does is write its pid here (as a session leader it is also the
# process group's id), and a timeout or a signal ends that group by the number.
UNINSTALL_PIDFILE="/root/.hal0-matrix-uninstall.pid"
# The guest's own shell prints this and the uninstaller's status as its last line,
# so a failed ssh (status 255, no such line) is told from the uninstaller's own 255.
UNINSTALL_RC_MARK="hal0-matrix-uninstall-rc="

# uninstall_kill_script <pidfile>: the guest-side command that ends the process
# group of the uninstaller. It acts only on a plain number above 1 read from the
# pidfile, and only when that process's command line holds the uninstaller's script
# name: init (1), a recycled pid and collect.sh are left alone. The pattern's
# bracket keeps this command's own text from matching it. No name-based kill.
uninstall_kill_script() {
  # shellcheck disable=SC2016  # the text is for the guest's shell: nothing expands here
  printf '%s' 'p=$(cat '"$1"' 2>/dev/null); case "$p" in "" | *[!0-9]*) exit 0 ;; esac; [ "$p" -gt 1 ] || exit 0; tr "\0" " " </proc/$p/cmdline 2>/dev/null | grep -q "installer/[u]ninstall\.sh" || exit 0; kill -KILL -- -$p 2>/dev/null; exit 0'
}

# The proof script runs the same way: its own session, its pid in a pidfile, the
# status as the last line the guest's shell prints. Its end differs in one thing:
# the group first gets TERM (the script's trap puts /etc/resolv.conf back) and, 3 s
# later, KILL. Same rules as above: a plain number above 1, and only a process whose
# command line holds the proof script's name; the bracket keeps this text from matching.
PROOF_PIDFILE="/root/.hal0-matrix-proof.pid"
PROOF_RC_MARK="hal0-matrix-proof-rc="
PROOF_GUEST_DIR="/root/hal0-proof"
proof_kill_script() {
  # shellcheck disable=SC2016  # the text is for the guest's shell: nothing expands here
  printf '%s' 'p=$(cat '"$1"' 2>/dev/null); case "$p" in "" | *[!0-9]*) exit 0 ;; esac; [ "$p" -gt 1 ] || exit 0; tr "\0" " " </proc/$p/cmdline 2>/dev/null | grep -q "root/[p]roof\.sh" || exit 0; kill -TERM -- -$p 2>/dev/null; sleep 3; kill -KILL -- -$p 2>/dev/null; exit 0'
}

INSTALL_URL="https://hal0.dev/install.sh"
SUMMARY_PATH="/root/hal0-summary.json"

# A message that cannot be written (the terminal or the pipe it goes to is gone)
# is lost and never an error: under set -e a failed write must not end a
# handler or the cleanup before the work in it is done.
log() { printf '[run-shape] %s\n' "$*" >&2 || true; }
die2() {
  log "$*"
  exit 2
}
usage() { sed -n '2,29p' "${BASH_SOURCE[0]}" >&2; }

# end_run <reason> <detail> <message>: the run ends before the install (a failed
# create, start, network wait, precondition or push). The reason key and a
# one-line detail go into run.txt FIRST, then the message to the terminal, then
# the exit with status 1; cleanup writes them into result.json (aborted,
# abort_detail), saves what it can and destroys the container. A line that
# cannot be written (a full disk, a gone folder) is lost and never an error.
end_run() {
  END_REASON="$1"
  [[ -z "${ART:-}" ]] || printf 'ended=%s\nended_detail=%s\n' "$1" "$2" >>"${ART}/run.txt" 2>/dev/null || true
  log "$3"
  exit 1
}

# ── arguments ────────────────────────────────────────────────────────────────
SHAPE_ID="" SOURCE="stable" VMID="" KEEP=0 UNINSTALL="none" OUT="" TIMEOUT=5400 DRY_RUN=0 HOLD=0 HELD=0
PROOF_SCRIPT="" PROOF_ALLOW_REBOOT=0 PROOF_FILE=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --source | --vmid | --out | --timeout | --uninstall | --proof)
      [[ $# -ge 2 ]] || die2 "$1 needs a value"
      case "$1" in
        --proof) PROOF_SCRIPT="$2" ;;
        --source) SOURCE="$2" ;;
        --vmid) VMID="$2" ;;
        --out) OUT="$2" ;;
        --timeout) TIMEOUT="$2" ;;
        --uninstall) UNINSTALL="$2" ;;
      esac
      shift 2
      ;;
    --keep) KEEP=1; shift ;;
    --hold-on-agent-fail) HOLD=1; shift ;;
    --proof-allow-reboot) PROOF_ALLOW_REBOOT=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h | --help) usage; exit 0 ;;
    -*) usage; die2 "unknown option: $1" ;;
    *)
      [[ -z "$SHAPE_ID" ]] || die2 "more than one shape id given"
      SHAPE_ID="$1"
      shift
      ;;
  esac
done
[[ -n "$SHAPE_ID" ]] || { usage; die2 "no shape id given"; }
[[ "$SHAPE_ID" =~ ^[A-Za-z0-9._-]+$ ]] || die2 "bad shape id: ${SHAPE_ID}"
[[ "$TIMEOUT" =~ ^[1-9][0-9]{0,6}$ ]] || die2 "--timeout must be a number of seconds"
case "$UNINSTALL" in
  none | default | purge) ;;
  *) die2 "--uninstall must be none, default or purge (got '${UNINSTALL}')" ;;
esac
[[ -z "$VMID" || "$VMID" =~ ^[1-9][0-9]{0,8}$ ]] || die2 "--vmid must be a number"
[[ -n "$PROOF_SCRIPT" || "$PROOF_ALLOW_REBOOT" == "0" ]] || die2 "--proof-allow-reboot needs --proof"
# --proof names a script that runs as root in the guest: a regular file, not a
# symlink, directly inside this tree's proofs/ directory, by a plain name.
if [[ -n "$PROOF_SCRIPT" ]]; then
  proofs_dir="$(cd "${HERE}/proofs" 2>/dev/null && pwd -P)" || die2 "--proof: there is no proofs directory in the harness"
  proof_real="$(realpath -e -- "$PROOF_SCRIPT" 2>/dev/null)" || die2 "--proof: no such file: ${PROOF_SCRIPT}"
  [[ -f "$proof_real" && ! -L "$PROOF_SCRIPT" ]] || die2 "--proof: not a regular file: ${PROOF_SCRIPT}"
  [[ "$(dirname -- "$proof_real")" == "$proofs_dir" ]] || die2 "--proof: the script must be inside ${proofs_dir}/ (got ${PROOF_SCRIPT})"
  [[ "$(basename -- "$proof_real")" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*\.sh$ ]] || die2 "--proof: the script's name must be plain and end in .sh"
  PROOF_FILE="$proof_real"
fi

CHANNEL="" TREE_DIR=""
case "$SOURCE" in
  stable) ;;
  preview | nightly) CHANNEL="$SOURCE" ;;
  tree:*)
    TREE_DIR="${SOURCE#tree:}"
    [[ -n "$TREE_DIR" && -d "$TREE_DIR" ]] || die2 "--source tree: not a directory: ${TREE_DIR}"
    [[ "$(git -C "$TREE_DIR" rev-parse --is-inside-work-tree 2>/dev/null)" == "true" ]] \
      || die2 "--source tree: not a git work tree: ${TREE_DIR}"
    ;;
  *) die2 "--source must be stable, preview, nightly or tree:<dir> (got ${SOURCE})" ;;
esac

PVE_ALIAS="${HAL0_PVE:-pve}"
if [[ "$PVE_ALIAS" == -* || ! "$PVE_ALIAS" =~ ^[^[:space:]]+$ ]]; then
  die2 "bad HAL0_PVE alias: ${PVE_ALIAS}"
fi

# ── the shape ────────────────────────────────────────────────────────────────
SHAPE_ROW="" SHAPE_TEMPLATE="" SHAPE_UNPRIVILEGED="" SHAPE_HARDWARE="" SHAPE_ENTRY=""
SHAPE_CORES="" SHAPE_MEMORY_MB="" SHAPE_DISK_GB="" SHAPE_RUNNABLE="" SHAPE_ANSWERS=""
shape_text="$(python3 -I "${HERE}/shape.py" get "$SHAPE_ID")" || die2 "unknown or invalid shape: ${SHAPE_ID}"
while IFS='=' read -r key value; do
  case "$key" in
    SHAPE_ROW) SHAPE_ROW="$value" ;;
    SHAPE_TEMPLATE) SHAPE_TEMPLATE="$value" ;;
    SHAPE_UNPRIVILEGED) SHAPE_UNPRIVILEGED="$value" ;;
    SHAPE_HARDWARE) SHAPE_HARDWARE="$value" ;;
    SHAPE_ENTRY) SHAPE_ENTRY="$value" ;;
    SHAPE_CORES) SHAPE_CORES="$value" ;;
    SHAPE_MEMORY_MB) SHAPE_MEMORY_MB="$value" ;;
    SHAPE_DISK_GB) SHAPE_DISK_GB="$value" ;;
    SHAPE_RUNNABLE) SHAPE_RUNNABLE="$value" ;;
    SHAPE_ANSWERS) SHAPE_ANSWERS="$value" ;;
    *) ;;
  esac
done <<<"$shape_text"
[[ "$SHAPE_RUNNABLE" == "yes" ]] || die2 "shape ${SHAPE_ID} is not runnable here (${SHAPE_RUNNABLE})"
case "$SHAPE_ENTRY" in
  oneliner | oneliner-unattended | terminal | box) ;;
  *) die2 "shape ${SHAPE_ID}: unsupported entry type ${SHAPE_ENTRY}" ;;
esac
[[ -z "$TREE_DIR" || "$SHAPE_ENTRY" != "box" ]] || die2 "--source tree: cannot be combined with the box entry"
# A privileged, unconfined guest (the GPU shape) is as strong as root on the
# host: refuse it, before any call to the host, unless the operator says so.
# A dry run only warns, so the plan can still be read.
if [[ "$SHAPE_UNPRIVILEGED" == "0" && "${HAL0_MATRIX_ALLOW_PRIVILEGED:-}" != "1" ]]; then
  privileged_msg="shape ${SHAPE_ID} runs a privileged, unconfined guest: its root is equal to root on the host. It belongs on a host with no production guests. Set HAL0_MATRIX_ALLOW_PRIVILEGED=1 to run it there."
  if [[ "$DRY_RUN" == "1" ]]; then
    log "warning: ${privileged_msg}"
  else
    die2 "refusing: ${privileged_msg}"
  fi
fi
ANSWERS_FILE="/dev/null"
if [[ -n "$SHAPE_ANSWERS" ]]; then
  [[ "$SHAPE_ANSWERS" =~ ^[A-Za-z0-9._-]+\.tsv$ && -f "${HERE}/answers/${SHAPE_ANSWERS}" ]] \
    || die2 "shape ${SHAPE_ID}: no such answers file: ${SHAPE_ANSWERS}"
  ANSWERS_FILE="${HERE}/answers/${SHAPE_ANSWERS}"
fi

# This run's nonce: 16 hex characters from the kernel, written into the
# guest's description so cleanup destroys only the guest this run created.
NONCE="$(head -c 8 /dev/urandom | od -An -tx1 | tr -d ' \n')"
[[ "$NONCE" =~ ^[0-9a-f]{16}$ ]] || die2 "could not generate a run nonce"
CT_NONCE="$NONCE"

pve_check_range || die2 "refusing: the VMID range is not usable (see above)"
# The optional nameserver for the guest, checked before any call to the host.
NAMESERVER="$(pve_nameserver)" || die2 "refusing: HAL0_MATRIX_NAMESERVER is not usable (see above)"

# One run at a time: a local lock for the whole run, taken before any call to
# the host. A dry run touches no host and creates no files, so it takes none.
REPORT_ROOT="${HAL0_MATRIX_REPORT_ROOT:-${REPO}/tests/harness/reports/install-matrix}"
if [[ "$DRY_RUN" != "1" ]]; then
  mkdir -p "$REPORT_ROOT" || die2 "cannot create ${REPORT_ROOT}"
  exec 8>"${REPORT_ROOT}/.lock" || die2 "cannot open the lock file in ${REPORT_ROOT}"
  flock -n 8 || die2 "another install matrix run holds ${REPORT_ROOT}/.lock; only one harness container may exist at a time"
fi

# The watchdog's two settings, read now so a bad value stops the run before any
# host call: how often to read the host's memory, and the floor below which the
# install is stopped (the same variable the start guard uses).
WATCH_EVERY="${HAL0_MATRIX_WATCH_SECONDS:-30}"
WATCH_FLOOR="${HAL0_MATRIX_MIN_AVAILABLE_GB:-12}"
[[ "$WATCH_EVERY" =~ ^[1-9][0-9]{0,5}$ ]] || die2 "HAL0_MATRIX_WATCH_SECONDS must be a whole number of seconds"
[[ "$WATCH_FLOOR" =~ ^[0-9]{1,9}$ ]] || die2 "HAL0_MATRIX_MIN_AVAILABLE_GB must be a whole number"

# ── dry run: decided once, here ──────────────────────────────────────────────
if [[ "$DRY_RUN" == "1" ]]; then
  exec 9>&1
  ssh() {
    local cmd="${*: -1}" a feed=1 vm=""
    for a in "$@"; do
      [[ "$a" == "--" ]] && break
      [[ "$a" == "-n" ]] && feed=0
    done
    [[ "$feed" == "0" ]] || cat >/dev/null
    printf '[dry-run] ssh %s\n' "$cmd" >&9
    case "$cmd" in
      "free -g"*) printf 'Mem: 125 20 60 1 45 100\n' ;;
      "pveam list local") printf 'Volume Size\nlocal:vztmpl/%s_amd64.tar.zst 1\n' "$SHAPE_TEMPLATE" ;;
      "pvesm status"*) printf 'Name Type Status Total Used Available %%\nlocal dir active 1000000000 1 500000000 1.0%%\n' ;;
      "pvesh get"*) printf '[]\n' ;;
      "if test -e"*) printf 'absent\n' ;;
      "bash -s -- gpu"*) printf 'dev /dev/dri/renderD128\nmajor 226\n' ;;
      *'ip\ -o\ -4\ addr\ show'*) printf '2: eth0    inet 192.0.2.10/24 brd 192.0.2.255 scope global eth0\n' ;;
      "pct config "*)
        vm="${cmd#pct config }"
        printf 'hostname: hal0-mx-%s\ntags: hal0-matrix\ndescription: hal0-matrix run %s%%0A\n' "${vm%% *}" "$NONCE"
        ;;
      *) ;;
    esac
    return 0
  }
fi
plan() { [[ "$DRY_RUN" != "1" ]] || printf '[dry-run] %s\n' "$*" >&9; }

# ── state the cleanup trap reads ─────────────────────────────────────────────
ART=""             # artifact directory (the real --out, or scratch on a dry run)
SCRATCH=""         # dry-run artifact directory, removed on exit
TREE_TAR=""        # packed local tree, removed on exit
CT_MAYBE=0         # set once ct_create got as far as running pct create
CT_CREATED=0       # ct_create returned 0: this run certainly made the guest
GUEST_UP=0         # ct_start succeeded
WATCH_PID=""       # the memory watchdog, while a container exists
WATCH_START=""     # its start time (field 19 of /proc/<pid>/stat), so a reused pid is never signalled
SENT_PID=""        # the sentinel that watches the watchdog (and the watchdog it)
SENT_START=""
WATCH_FILE=""      # where the watchdog leaves its verdict
ABORT_REASON=""    # host_memory_low, host_unreachable, watchdog_died or sentinel_died, once the watch fired
ABORT_DETAIL=""
END_REASON=""      # why the run ended before the install (see end_run), once it did
INSTALL_RC=""      # the install's exit status, once known
INTERRUPTED=0      # signal number that stopped the run
PREREQS=""         # packages the harness installed before the installer ran
STARTED="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
POST_DONE=0 PULL_DONE=0 RESULT_WRITTEN=0
UNINSTALL_STARTED=0 LEFTOVERS_DONE=0   # the uninstall began / the leftovers were collected
UNINSTALL_SESSION="own"                # own: run under setsid -w; none: the guest's setsid has no -w
UNINSTALL_EXIT_NOTED=0                 # run.txt has an uninstall_exit line
PROOF_STARTED=0                        # the proof step began
PROOF_EXIT_NOTED=0                     # run.txt has its proof_exit line
PROOF_KILL_PENDING=0                   # the proof was cut short: cleanup ends its session in the guest
PROOF_SESSION="own"                    # own: run under setsid -w; none: the guest's setsid has no -w
PROOF_RESULT=""                        # the exit of the proof run just made: a code, timeout or ssh_failed
PROOF_DEADLINE=0                       # SECONDS when the proof's whole time is up
CHILD_PID="" CHILD_TREE=0
CUT_ON_VERDICT=0   # cleanup only: a verdict from the memory watch ends the collection
CLEANED=0
declare -a DEVS=() MAJORS=()

# The exact command that destroys this run's container by hand.
GUEST_LOCKED=0     # the guest's config shows a lock: line
destroy_hint() {
  if [[ "$GUEST_LOCKED" == "1" ]]; then
    printf "ssh %s 'pct unlock %s && pct destroy %s --force --purge'" "$PVE_ALIAS" "$VMID" "$VMID"
  else
    printf 'ssh %s pct destroy %s --force --purge' "$PVE_ALIAS" "$VMID"
  fi
}
announce_container() {
  log "container ${VMID} exists; if this run dies, destroy it with: $(destroy_hint)"
}

kv_get() { sed -n "s/^${2}=//p" "$1" 2>/dev/null | head -n 1; }

# Single-quote a value for the Proxmox host's shell.
sq() {
  local s="$1"
  s=${s//\'/\'\\\'\'}
  printf "'%s'" "$s"
}

kill_tree() {
  local c
  for c in $(pgrep -P "$1" 2>/dev/null || true); do kill_tree "$c"; done
  # KILL, not TERM: cleanup runs with INT/TERM/HUP ignored, and children
  # started from there inherit that.
  kill -KILL "$1" 2>/dev/null || true
}

# Stop the background job (if any) the way its kind needs: the terminal driver
# gets TERM alone, so it can record the interruption; a function subshell is
# killed together with the ssh below it.
stop_child() {
  local n=0
  [[ -n "$CHILD_PID" ]] || return 0
  if kill -0 "$CHILD_PID" 2>/dev/null; then
    if [[ "$CHILD_TREE" == "1" ]]; then
      kill_tree "$CHILD_PID"
    else
      kill -TERM "$CHILD_PID" 2>/dev/null || true
      while kill -0 "$CHILD_PID" 2>/dev/null && ((n < 100)); do
        sleep 0.1
        n=$((n + 1))
      done
      kill_tree "$CHILD_PID"
    fi
  fi
  wait "$CHILD_PID" 2>/dev/null || true
  CHILD_PID=""
}

# run_driver <argv...>: a direct child that handles its own timeouts.
run_driver() {
  local rc=0
  "$@" &
  CHILD_PID=$!
  CHILD_TREE=0
  wait "$CHILD_PID" || rc=$?
  CHILD_PID=""
  return "$rc"
}

# run_bounded <seconds> <argv...>: a background job with a deadline; 124 when
# it ran out. Waiting on a short `sleep` keeps a signal handled promptly.
run_bounded() {
  local limit="$1" rc=0 deadline
  shift
  "$@" &
  CHILD_PID=$!
  CHILD_TREE=1
  deadline=$((SECONDS + limit))
  while kill -0 "$CHILD_PID" 2>/dev/null; do
    if [[ "$CUT_ON_VERDICT" == "1" && -n "$WATCH_FILE" && -s "$WATCH_FILE" ]]; then
      kill_tree "$CHILD_PID"
      wait "$CHILD_PID" 2>/dev/null || true
      CHILD_PID=""
      return 125
    fi
    if ((SECONDS >= deadline)); then
      kill_tree "$CHILD_PID"
      wait "$CHILD_PID" 2>/dev/null || true
      CHILD_PID=""
      return 124
    fi
    sleep 0.2 &
    wait $! 2>/dev/null || true
  done
  wait "$CHILD_PID" 2>/dev/null || rc=$?
  CHILD_PID=""
  return "$rc"
}

# ── result pipeline (idempotent; also run from the cleanup trap) ─────────────
synth_driver() { # <exit code> <timed_out true|false>
  printf '{"exit_code": %s, "questions_answered": 0, "timed_out": %s, "idle_timed_out": false, "unanswered_tail": ""}\n' \
    "$1" "$2" >"${ART}/driver.json"
}

# record_version: the hal0 version the install really put in the guest, so a
# result says which version it measured (the stable source installs whatever
# the release site serves at run time). The fixed command prints one line;
# what comes back is untrusted: one line of at most 100 characters that looks
# like `hal0 <version>`, else nothing is recorded.
record_version() {
  local out line
  out="$(_PVE_STREAM=version ct_exec "$VMID" 'hal0 --version 2>/dev/null | head -n 1' 2>/dev/null)" || return 0
  IFS= read -r line <<<"$out" || true
  [[ ${#line} -le 100 ]] || return 0
  if [[ "$line" =~ ^hal0\ ([0-9][0-9A-Za-z.+~_-]{0,63}(\ \(release\ [0-9A-Za-z.+~_-]{1,64}\))?)$ ]]; then
    printf 'installed_version=%s\n' "${BASH_REMATCH[1]}" >>"${ART}/run.txt"
  fi
}

# The collector is copied into the guest only at step 7. A run that ended before
# that has nothing to run there and nothing to pull: cleanup says so in one line
# and moves on, and does not count it as a failed collection.
COLLECTOR_PUSHED=0
collection_skipped() {
  [[ "$COLLECTOR_PUSHED" == "0" ]] || return 1
  POST_DONE=1
  PULL_DONE=1
  log "collection skipped: collect.sh was never copied into the guest"
}

collect_post() {
  collection_skipped && return 0
  POST_DONE=1
  _PVE_STREAM=post ct_exec "$VMID" "bash /root/collect.sh post" >"${ART}/post.txt" 2>>"${ART}/collect.err" \
    || log "collect post failed"
  record_version
}

pull_artifacts() {
  local path
  [[ "$COLLECTOR_PUSHED" == "1" ]] || { PULL_DONE=1; return 0; }
  PULL_DONE=1
  ct_pull "$VMID" "$SUMMARY_PATH" "${ART}/summary.json" 2>/dev/null || true
  path="$(kv_get "${ART}/post.txt" install_log)"
  if [[ "$path" =~ ^/[A-Za-z0-9._/-]+$ ]]; then
    ct_pull "$VMID" "$path" "${ART}/install.log" 2>/dev/null || log "could not copy the install log"
  fi
  path="$(kv_get "${ART}/post.txt" failure_report)"
  if [[ "$path" =~ ^/[A-Za-z0-9._/-]+$ ]]; then
    ct_pull "$VMID" "$path" "${ART}/failure-report.txt" 2>/dev/null || log "could not copy the failure report"
  fi
}

write_result() {
  RESULT_WRITTEN=1
  if [[ -n "$INSTALL_RC" && ! -s "${ART}/driver.json" ]]; then
    synth_driver "$INSTALL_RC" false
  fi
  python3 -I "${HERE}/result.py" assemble \
    --shape "$SHAPE_ID" --source "$SOURCE" --vmid "$VMID" \
    --pre "${ART}/pre.txt" --post "${ART}/post.txt" --probe "${ART}/probe.txt" \
    --leftovers "${ART}/leftovers.txt" \
    --driver "${ART}/driver.json" --summary "${ART}/summary.json" --run "${ART}/run.txt" \
    --proof "${ART}/proof.txt" \
    --prereqs "$PREREQS" --started "$STARTED" --out "${ART}/result.json" \
    || log "could not write result.json"
}

# collect_leftovers: what the uninstall left in the guest, under its own
# deadline. A failure is noted and never stops the run: the destroy follows.
collect_leftovers() {
  LEFTOVERS_DONE=1
  CT_EXEC_TIMEOUT=$T_LEFTOVERS _PVE_STREAM=leftovers ct_exec "$VMID" "bash /root/collect.sh leftovers" \
    >"${ART}/leftovers.txt" 2>>"${ART}/collect.err" || log "collect leftovers failed"
}

# kill_guest_uninstall: end the uninstaller's process group in the guest. One
# guarded exec: its ownership check (own deadline, T_READ = 60 s) and then the
# command (T_KILL = 30 s), so 90 s at most, not 30; whatever goes wrong here is lost.
kill_guest_uninstall() {
  if [[ "$UNINSTALL_SESSION" == "none" ]]; then
    log "the uninstaller ran without its own session (no setsid -w in the guest): there is no process group to end"
    return 0
  fi
  CT_EXEC_TIMEOUT=$T_KILL ct_exec "$VMID" "$(uninstall_kill_script "$UNINSTALL_PIDFILE")" >/dev/null 2>&1 || true
}

# ── the proof step (--proof) ─────────────────────────────────────────────────
# kill_guest_proof: end the proof's process group in the guest (TERM, then KILL
# 3 s later: see proof_kill_script). One guarded exec; whatever goes wrong is lost.
kill_guest_proof() {
  if [[ "$PROOF_SESSION" == "none" ]]; then
    log "the proof ran without its own session (no setsid -w in the guest): there is no process group to end"
    return 0
  fi
  CT_EXEC_TIMEOUT=$((T_KILL + 10)) ct_exec "$VMID" "$(proof_kill_script "$PROOF_PIDFILE")" >/dev/null 2>&1 || true
}

# ct_exec_proof: one run of the script, merged output cut at the stream cap on
# this side. PROOF_CMD and PROOF_LEFT are set by run_proof_once.
ct_exec_proof() {
  CT_EXEC_TIMEOUT=$((PROOF_LEFT + 60)) _PVE_STREAM=proof.txt ct_exec "$VMID" "$PROOF_CMD" 2>&1 \
    | _pve_cap_stream proof.txt "$(_pve_cap)" >"${ART}/proof.run"
}

# run_proof_once [--after-reboot]: runs the pushed script as root in its own
# session (setsid -w; its shell first writes its pid, then the outer shell prints
# the status, which is how a lost call is told from the script's own 255) under
# what is left of the proof's deadline. Sets PROOF_RESULT to the script's exit
# code, timeout, or ssh_failed (no status line: the call failed or the output was
# cut), appends the output to proof.txt, and ends the guest's session when the
# deadline or a missing status line says it may still be running.
run_proof_once() {
  local args="${1:-}" brc=0 mark=""
  PROOF_LEFT=$((PROOF_DEADLINE - SECONDS))
  if ((PROOF_LEFT < 1)); then
    PROOF_RESULT="timeout"
    return 0
  fi
  # shellcheck disable=SC2016  # the text is for the guest's shell: $$, $? and $rc are its own
  PROOF_CMD='rm -f '"${PROOF_PIDFILE}"'; '"${PROOF_SETSID}"'bash -c "echo \$\$ >'"${PROOF_PIDFILE}"'; bash /root/proof.sh'"${args:+ ${args}}"' < /dev/null"; rc=$?; echo "'"${PROOF_RC_MARK}"'$rc"; exit $rc'
  : >"${ART}/proof.run"
  run_bounded "$PROOF_LEFT" ct_exec_proof || brc=$?
  cat "${ART}/proof.run" >>"${ART}/proof.txt" 2>/dev/null || true
  if [[ "$brc" == "124" ]]; then
    PROOF_RESULT="timeout"
    log "the proof passed its ${T_PROOF}s deadline and was stopped"
    kill_guest_proof
    return 0
  fi
  mark="$(grep -x "${PROOF_RC_MARK}[0-9]\{1,3\}" "${ART}/proof.run" 2>/dev/null | tail -n 1)" || mark=""
  mark="${mark#"${PROOF_RC_MARK}"}"
  if [[ -z "$mark" ]]; then
    PROOF_RESULT="ssh_failed"
    log "the guest never reported the proof's exit status"
    kill_guest_proof
    return 0
  fi
  PROOF_RESULT="$mark"
}

# proof_asked_for_reboot: the last line the script printed (the status line and
# an empty line do not count) is PROOF-REBOOT-REQUEST, optionally followed by the
# seconds its part B needs, and it exited 0. Sets PROOF_PART_B_NEED (0 when the
# request names none).
proof_asked_for_reboot() {
  local last
  PROOF_PART_B_NEED=0
  [[ "$PROOF_RESULT" == "0" ]] || return 1
  last="$(grep -v -x "${PROOF_RC_MARK}[0-9]\{1,3\}" "${ART}/proof.run" 2>/dev/null | grep -v '^$' | tail -n 1)" || last=""
  [[ "$last" =~ ^PROOF-REBOOT-REQUEST(\ ([0-9]{1,6}))?$ ]] || return 1
  PROOF_PART_B_NEED="${BASH_REMATCH[2]:-0}"
}

# proof_part_b_missing REASON: the reboot was asked for and part B did not run. A
# stated failure, in proof.txt (the harness's own line) and in run.txt, which
# result.py turns into the result's part_b field and its own after-reboot line.
proof_part_b_missing() {
  local why
  why="$(printf '%s' "$1" | LC_ALL=C tr -c '\40-\176' ' ' | cut -c1-160)"
  printf 'PROOF after-reboot FAIL not run: %s\n' "$why" >>"${ART}/proof.txt"
  printf 'proof_part_b=not_run\nproof_part_b_reason=%s\n' "$why" >>"${ART}/run.txt"
}

# proof_time_for_reboot: the proof's deadline covers the reboot, the network wait
# and part B. Needs what the request named for part B plus the reboot's own bounds
# (HAL0_MATRIX_TIMEOUT_REBOOT 120 s + HAL0_MATRIX_TIMEOUT_NETWORK 120 s = 240 s by
# default); a request that names nothing needs the 240 s alone. Sets PROOF_NEED and
# PROOF_LEFT_NOW for the message.
proof_time_for_reboot() {
  PROOF_LEFT_NOW=$((PROOF_DEADLINE - SECONDS))
  PROOF_NEED=$((PROOF_PART_B_NEED + $(_pve_t REBOOT 120) + $(_pve_t NETWORK 120)))
  ((PROOF_LEFT_NOW >= PROOF_NEED))
}

# guest_boot_id: the guest's boot id, so a reboot is told from a guest that has
# not gone down yet. One guarded exec; prints nothing and fails when it cannot be read.
guest_boot_id() {
  local out
  out="$(CT_EXEC_TIMEOUT=30 ct_exec "$VMID" 'cat /proc/sys/kernel/random/boot_id' 2>/dev/null)" || return 1
  [[ "$out" =~ ^[0-9a-f-]{8,64}$ ]] || return 1
  printf '%s' "$out"
}

# proof_reboot: reboot this run's own guest through ct_reboot (the destroy's
# guard, in pve.sh), wait until its boot id is a new one (HAL0_MATRIX_TIMEOUT_REBOOT_WAIT,
# default 300 s), then until it has network as after create. Fails, with nothing
# rebooted, when the boot id cannot be read first or the guard refuses.
proof_reboot() {
  local before after wait_s deadline net left
  before="$(guest_boot_id)" || { log "the guest's boot id could not be read: it is not rebooted"; return 1; }
  ct_reboot "$VMID" || { log "the guest was not rebooted"; return 1; }
  # Every wait here ends by the proof's own deadline too.
  wait_s="$(_pve_t REBOOT_WAIT 300)"
  left=$((PROOF_DEADLINE - SECONDS))
  ((wait_s <= left)) || wait_s="$left"
  deadline=$((SECONDS + wait_s))
  while :; do
    after="$(guest_boot_id)" || after=""
    [[ -z "$after" || "$after" == "$before" ]] || break
    if ((SECONDS >= deadline)); then
      log "the guest did not come back with a new boot within ${wait_s}s"
      return 1
    fi
    sleep "${HAL0_MATRIX_POLL_SLEEP:-2}"
  done
  net="$(_pve_t NETWORK 120)"
  left=$((PROOF_DEADLINE - SECONDS))
  ((left >= 1)) || { log "the proof's time ran out before the guest's network was checked"; return 1; }
  ((net <= left)) || net="$left"
  ct_wait_network "$VMID" "$net" || { log "the guest has no network after its reboot"; return 1; }
}

# proof_order: stdin is the guest's `size name` lines; prints the valid ones with
# the journals first, then the reports, the tables and the rest, so a cap cuts the
# least useful files. The guest names the files, so each name is checked (plain, at
# most 80 characters, no leading dot) before it becomes a path.
proof_order() {
  local line size name
  local -a j=() r=() t=() o=()
  while IFS= read -r line; do
    [[ "$line" =~ ^([0-9]{1,15})\ ([A-Za-z0-9][A-Za-z0-9._-]{0,79})$ ]] || continue
    size="${BASH_REMATCH[1]}"
    name="${BASH_REMATCH[2]}"
    case "$name" in
      *.journal) j+=("$size $name") ;;
      *.json) r+=("$size $name") ;;
      *.tsv) t+=("$size $name") ;;
      *) o+=("$size $name") ;;
    esac
  done
  printf '%s\n' ${j[@]+"${j[@]}"} ${r[@]+"${r[@]}"} ${t[@]+"${t[@]}"} ${o[@]+"${o[@]}"}
}

# proof_copy_out: what the script wrote under /root/hal0-proof/ comes back under
# proof/ in the run folder. The whole copy-out has ONE deadline (HAL0_MATRIX_TIMEOUT_
# PROOF_COPY, 300 s); each file goes through ct_pull (a regular file only) with
# the guest's own byte cap (`head -c` of what is left of HAL0_MATRIX_PROOF_MAX_BYTES,
# 32 MiB) and at most HAL0_MATRIX_PROOF_MAX_FILES files (500) are taken. A pull
# that hits its deadline uses up its file's listed size of the byte budget. A cap
# that was hit is noted: truncated=proof and proof_cap=bytes|count|deadline.
proof_copy_out() {
  local listing name size budget cap per maxfiles copy_dl left pdl pull_dl hit="" n=0 got rc
  budget="${HAL0_MATRIX_PROOF_MAX_BYTES:-}"
  [[ "$budget" =~ ^[1-9][0-9]{0,14}$ ]] || budget=33554432
  maxfiles="${HAL0_MATRIX_PROOF_MAX_FILES:-}"
  [[ "$maxfiles" =~ ^[1-9][0-9]{0,5}$ ]] || maxfiles=500
  copy_dl=$((SECONDS + $(_pve_t PROOF_COPY 300)))
  listing="$(CT_EXEC_TIMEOUT=60 _PVE_STREAM=proof-list ct_exec "$VMID" "find ${PROOF_GUEST_DIR} -maxdepth 1 -type f -printf '%s %f\\n' 2>/dev/null | head -n 2000" 2>/dev/null)" || return 0
  mkdir -p "${ART}/proof" && chmod 700 "${ART}/proof" || return 0
  cap="$(_pve_cap)"
  pdl="$(_pve_t PULL 300)"
  while read -r size name; do
    [[ -n "$name" ]] || continue
    if ((n >= maxfiles)); then hit+=" count"; break; fi
    left=$((copy_dl - SECONDS))
    if ((left <= 0)); then hit+=" deadline"; break; fi
    if ((budget <= 0)); then hit+=" bytes"; break; fi
    n=$((n + 1))
    per=$((budget < cap ? budget : cap))
    pull_dl=$((left < pdl ? left : pdl))
    rc=0
    HAL0_MATRIX_TIMEOUT_PULL="$pull_dl" HAL0_MATRIX_MAX_STREAM_BYTES="$per" \
      ct_pull "$VMID" "${PROOF_GUEST_DIR}/${name}" "${ART}/proof/${name}" "$budget" 2>/dev/null || rc=$?
    if ((rc == 124 || rc == 137)); then
      hit+=" deadline"
      budget=$((budget - size))
      log "proof/${name}: the pull passed its ${pull_dl}s deadline"
      continue
    fi
    if ((rc != 0)); then
      log "could not copy proof/${name}"
      continue
    fi
    got="$(stat -c %s -- "${ART}/proof/${name}" 2>/dev/null)" || got=0
    budget=$((budget - got))
    if ((size > got)); then hit+=" bytes"; fi
  done < <(proof_order <<<"$listing")
  if [[ -n "$hit" ]]; then
    printf 'truncated=proof\n' >>"${ART}/run.txt" 2>/dev/null || true
    hit="$(printf '%s\n' "${hit# }" | tr ' ' '\n' | sort -u)"
    while read -r cap; do
      printf 'proof_cap=%s\n' "$cap" >>"${ART}/run.txt" 2>/dev/null || true
    done <<<"$hit"
    log "the proof's files were cut short (caps hit: ${hit//$'\n'/ })"
  fi
}

# run_proof: push the script, run it, maybe reboot once and run it again, note the
# result, copy the files out. Whatever happens here is noted and never stops the
# uninstall or the destroy that follow, and never changes the run's exit status.
run_proof() {
  PROOF_STARTED=1
  PROOF_SESSION="own"
  PROOF_SETSID="setsid -w "
  if grep -qx 'setsid_wait=no' "${ART}/pre.txt" 2>/dev/null; then
    PROOF_SESSION="none"
    PROOF_SETSID=""
  fi
  PROOF_DEADLINE=$((SECONDS + T_PROOF))
  : >"${ART}/proof.txt"
  if ! ct_push "$VMID" "$PROOF_FILE" /root/proof.sh; then
    log "the proof script could not be copied into the guest"
    printf 'proof_exit=ssh_failed\n' >>"${ART}/run.txt"
    PROOF_EXIT_NOTED=1
    return 0
  fi
  log "running the proof ${PROOF_FILE##*/} (deadline ${T_PROOF}s)"
  run_proof_once ""
  if proof_asked_for_reboot; then
    if [[ "$PROOF_ALLOW_REBOOT" != "1" ]]; then
      printf 'proof_reboot=refused\n' >>"${ART}/run.txt"
      log "the proof asked for a reboot: refused (no --proof-allow-reboot)"
      proof_part_b_missing "the proof asked for a reboot and --proof-allow-reboot was not given"
    elif ! proof_time_for_reboot; then
      printf 'proof_reboot=refused_no_time\n' >>"${ART}/run.txt"
      log "the proof asked for a reboot: refused (${PROOF_LEFT_NOW}s left, ${PROOF_NEED}s needed)"
      proof_part_b_missing "part B needs ${PROOF_NEED}s (${PROOF_PART_B_NEED}s of its own and the reboot's) and the proof has ${PROOF_LEFT_NOW}s left; raise HAL0_MATRIX_TIMEOUT_PROOF"
    elif proof_reboot; then
      printf 'proof_reboot=done\n' >>"${ART}/run.txt"
      run_proof_once "--after-reboot"
      printf 'proof_part_b=ran\n' >>"${ART}/run.txt"
      if proof_asked_for_reboot; then
        printf 'proof_reboot_again=refused\n' >>"${ART}/run.txt"
        log "the proof asked for a second reboot: refused (one per run)"
      fi
    else
      printf 'proof_reboot=failed\n' >>"${ART}/run.txt"
      proof_part_b_missing "the reboot did not complete: the guest was not rebooted or did not come back (see the harness log)"
    fi
  fi
  printf 'proof_exit=%s\n' "$PROOF_RESULT" >>"${ART}/run.txt"
  PROOF_EXIT_NOTED=1
  log "proof exited ${PROOF_RESULT}"
  proof_copy_out
}

finish_result() {
  [[ "$RESULT_WRITTEN" == "0" ]] || return 0
  if [[ "$GUEST_UP" == "1" ]]; then
    # A proof that was cut short (a signal) may still be running in the guest:
    # end it first, before anything is collected or copied beside it.
    if [[ "$PROOF_KILL_PENDING" == "1" ]]; then
      PROOF_KILL_PENDING=0
      kill_guest_proof
    fi
    [[ "$POST_DONE" == "1" ]] || collect_post
    [[ "$PULL_DONE" == "1" ]] || pull_artifacts
    # An uninstall that began and was cut short (a signal) has no exit status:
    # say so, end what is left of it, and still take its leftovers.
    if [[ "$UNINSTALL_STARTED" == "1" && "$UNINSTALL_EXIT_NOTED" == "0" ]]; then
      UNINSTALL_EXIT_NOTED=1
      printf 'uninstall_exit=interrupted\n' >>"${ART}/run.txt" 2>/dev/null || true
      kill_guest_uninstall
    fi
    [[ "$UNINSTALL_STARTED" == "0" || "$LEFTOVERS_DONE" == "1" ]] || collect_leftovers
  fi
  write_result
}

# ── watchdog: while a container exists, keep reading the host's memory ───────
# A background job reads the available memory every WATCH_EVERY seconds with
# the one fixed `free -g` call. Below WATCH_FLOOR it records why and sends the
# main shell USR1, which stops the run through the normal cleanup. A reading
# that cannot be made is not a reason to stop; three in a row are.
#
# Bash runs a trap only after the foreground command returns, so the watchdog
# also ends whatever the main shell is waiting on (a probe, a pull, a push):
# it sends USR1 first (the trap is then pending), then kills every process
# below the main shell except itself. Cleanup runs its own ownership-checked
# destroy afterwards, and reports LEFT BEHIND if that fails.
#
# A second, tiny process (the sentinel) watches the watchdog: the main shell is
# blocked in a foreground call for most of a run and cannot notice a dead
# watchdog itself. Every second the sentinel checks that the watchdog is still
# running; if it is not, and cleanup did not stop it, the run aborts with the
# reason watchdog_died through the same path (USR1, normal cleanup). The
# watchdog's own verdict, when it already spoke, stands. The watchdog in turn
# checks the sentinel every second (its pid and start time are in
# ${WATCH_FILE}.sent) and aborts with sentinel_died when it is gone.
#
# Neither blames the other at a normal shutdown: stop_watchdog first creates
# ${WATCH_FILE}.stop, and both check it (and the verdict file) before they
# blame, and again before they signal; only then does it end them, so the first
# to see the other gone finds the stop marker. A blame writes the verdict file
# and ends the blamer, so the other one, if still alive, finds a verdict and
# leaves. Both are started with SIGPIPE ignored: a closed terminal can never
# end them, and the one line the watchdog prints when its run is gone is
# allowed to fail.
#
# Both stay in force until cleanup has destroyed the container or reported it
# left behind (stop_watchdog is the last step before the result is written).
# During cleanup (the marker file ${WATCH_FILE}.cleanup) they only record a
# verdict: they send no signal and kill nothing, so a destroy in progress is
# never cut; the collection loop in cleanup reads the verdict itself and ends
# the collection.
#
# The watchdog also ends by itself when the run that started it is gone (kill -9, the
# kernel's OOM killer): every second it checks that its parent is still that
# process, and when it is not it ends what the run had started (found by
# pid and start time, so a reused pid is left alone), says so, and exits. It
# holds neither the run lock nor the run's stdout.

# stat_field <pid> <n>: field n (0 = state, 1 = ppid, 19 = start time) of /proc/<pid>/stat.
stat_field() {
  local s f
  { read -r s <"/proc/$1/stat"; } 2>/dev/null || return 1
  s="${s##*) }"
  read -ra f <<<"$s"
  [[ -n "${f[$2]:-}" ]] || return 1
  printf '%s' "${f[$2]}"
}

# snap_tree <pid> <skip>: pid:starttime of everything below pid except <skip>.
snap_tree() {
  local c st
  for c in $(pgrep -P "$1" 2>/dev/null || true); do
    [[ "$c" != "$2" ]] || continue
    st="$(stat_field "$c" 19)" || continue
    printf '%s:%s\n' "$c" "$st"
    snap_tree "$c" "$2"
  done
}

watchdog() {
  local parent="$1" me="$BASHPID" n bad=0 reason="" detail="" c i e sp ss
  local -a seen=()
  trap '' PIPE
  exec 6>&- 8>&- >/dev/null
  while :; do
    for ((i = 0; i < WATCH_EVERY; i++)); do
      sleep 1
      if [[ "$(stat_field "$me" 1)" != "$parent" ]]; then
        for e in ${seen[@]+"${seen[@]}"}; do
          [[ "$(stat_field "${e%%:*}" 19)" != "${e#*:}" ]] || kill_tree "${e%%:*}"
        done
        log "the run that started this watchdog is gone; container ${VMID} may still exist: $(destroy_hint)" 2>&7
        exit 0
      fi
      mapfile -t seen < <(snap_tree "$parent" "$me")
      # The sentinel's identity is in a file the run writes right after it starts it.
      if [[ -s "${WATCH_FILE}.sent" ]] && read -r sp ss <"${WATCH_FILE}.sent" \
        && [[ "$sp" =~ ^[0-9]{1,9}$ && "$ss" =~ ^[0-9]{1,20}$ ]] \
        && ! proc_running "$sp" "$ss"; then
        [[ ! -e "${WATCH_FILE}.stop" && ! -s "$WATCH_FILE" ]] || exit 0
        reason="sentinel_died"
        detail="the sentinel that watches the memory watchdog ended while the run was in progress"
        break 2
      fi
    done
    if n="$(pve_mem_available_gb 2>/dev/null)" && [[ "$n" =~ ^[0-9]{1,9}$ ]]; then
      bad=0
      if ((10#$n < 10#$WATCH_FLOOR)); then
        reason="host_memory_low"
        detail="host memory fell below ${WATCH_FLOOR} GB (${n} GB available)"
        break
      fi
    else
      bad=$((bad + 1))
      if ((bad >= 3)); then
        reason="host_unreachable"
        detail="the host's memory could not be read 3 times in a row"
        break
      fi
    fi
  done
  printf 'reason=%s\ndetail=%s\n' "$reason" "$detail" >"$WATCH_FILE"
  [[ "$(stat_field "$me" 1)" == "$parent" ]] || exit 0
  [[ ! -e "${WATCH_FILE}.cleanup" ]] || exit 0
  kill -USR1 "$parent" 2>/dev/null || true
  for c in $(pgrep -P "$parent" 2>/dev/null || true); do
    [[ ! -e "${WATCH_FILE}.cleanup" ]] || exit 0
    [[ "$c" == "$me" ]] || kill_tree "$c"
  done
}

# proc_running <pid> <start time>: the process is alive, not a zombie, and is
# the one started at that time (a reused pid does not count).
proc_running() {
  local st
  st="$(stat_field "$1" 0)" || return 1
  [[ "$st" != "Z" && "$st" != "X" ]] || return 1
  [[ "$(stat_field "$1" 19)" == "$2" ]]
}

sentinel() {
  local parent="$1" wd="$2" wd_start="$3" me="$BASHPID" c
  trap '' PIPE
  exec 6>&- 8>&- >/dev/null
  while :; do
    sleep 1
    [[ "$(stat_field "$me" 1)" == "$parent" ]] || exit 0
    [[ ! -e "${WATCH_FILE}.stop" && ! -s "$WATCH_FILE" ]] || exit 0
    if ! proc_running "$wd" "$wd_start"; then
      [[ ! -e "${WATCH_FILE}.stop" && ! -s "$WATCH_FILE" ]] || exit 0
      printf 'reason=watchdog_died\ndetail=the memory watchdog ended while the run was in progress\n' >"$WATCH_FILE"
      [[ ! -e "${WATCH_FILE}.cleanup" ]] || exit 0
      kill -USR1 "$parent" 2>/dev/null || true
      for c in $(pgrep -P "$parent" 2>/dev/null || true); do
        [[ ! -e "${WATCH_FILE}.cleanup" ]] || exit 0
        [[ "$c" == "$me" ]] || kill_tree "$c"
      done
      exit 0
    fi
  done
}

start_watchdog() {
  local wd_start
  WATCH_FILE="$(mktemp "${ART}/watch.XXXXXX")"
  watchdog "$$" &
  WATCH_PID=$!
  wd_start="$(stat_field "$WATCH_PID" 19)" || wd_start=""
  printf '%s\n' "$WATCH_PID" >"${ART}/watchdog.pid"
  WATCH_START="$wd_start"
  sentinel "$$" "$WATCH_PID" "$wd_start" &
  SENT_PID=$!
  SENT_START="$(stat_field "$SENT_PID" 19)" || SENT_START=""
  # The watchdog finds the sentinel through this file (pid and start time).
  if [[ -n "$SENT_START" ]]; then
    printf '%s %s\n' "$SENT_PID" "$SENT_START" >"${WATCH_FILE}.sent"
    printf '%s\n' "$SENT_PID" >"${ART}/sentinel.pid"
  fi
}

# end_watch_proc <pid> <start time>: end that process and what it started, but
# only while it is still the process this run started. A pid that ended long
# ago and was reused (start time differs, or the process is gone) is left alone.
end_watch_proc() {
  [[ -n "$1" ]] || return 0
  if proc_running "$1" "$2"; then
    kill_tree "$1"
    wait "$1" 2>/dev/null || true
  fi
}

# stop_watchdog: the end of the memory watch. Called once, by cleanup, after
# the container is destroyed or reported left behind (or when there was none).
stop_watchdog() {
  [[ -z "$WATCH_FILE" ]] || : >"${WATCH_FILE}.stop"
  end_watch_proc "$SENT_PID" "$SENT_START"
  SENT_PID="" SENT_START=""
  end_watch_proc "$WATCH_PID" "$WATCH_START"
  WATCH_PID="" WATCH_START=""
}

# load_verdict: take the watchdog's verdict from its file. The file is local,
# but its text is still checked before it is kept.
load_verdict() {
  local reason detail
  [[ -n "$WATCH_FILE" && -s "$WATCH_FILE" ]] || return 1
  reason="$(kv_get "$WATCH_FILE" reason)"
  detail="$(kv_get "$WATCH_FILE" detail)"
  case "$reason" in host_memory_low | host_unreachable | watchdog_died | sentinel_died) ;; *) return 1 ;; esac
  [[ "$detail" =~ ^[A-Za-z0-9\ ().,_-]+$ ]] || detail="the host check failed"
  ABORT_REASON="$reason"
  ABORT_DETAIL="$detail"
}

on_watchdog() {
  trap '' PIPE USR1
  exec 1>&6 2>&7
  load_verdict || { ABORT_REASON="host_memory_low"; ABORT_DETAIL="the host check failed"; }
  log "aborting: ${ABORT_DETAIL}"
  exit 1
}

# note_abort: once, record an abort the memory watch decided on.
ABORT_NOTED=0
note_abort() {
  [[ -n "$ABORT_REASON" && "$ABORT_NOTED" == "0" ]] || return 0
  ABORT_NOTED=1
  [[ -n "$INSTALL_RC" ]] || INSTALL_RC=143
  [[ -z "$ART" ]] || printf 'aborted=%s\nabort_detail=%s\n' "$ABORT_REASON" "$ABORT_DETAIL" >>"${ART}/run.txt"
}

# ── cleanup: runs once, on EXIT and (via on_signal) on INT, TERM and HUP ─────
cleanup() {
  local rc=$? state="absent" foreign=0 unsure=0 cut_rc=0
  # First of all, before anything else can run: no further signal and no broken
  # pipe may end this function. A write to a closed terminal then fails with an
  # error status (and set +e below makes that harmless) instead of killing the
  # shell, and the record in run.txt always comes before the message that tells
  # the terminal.
  trap '' PIPE INT TERM HUP USR1
  exec 1>&6 2>&7
  trap - EXIT
  set +e +u
  [[ "$CLEANED" == "0" ]] || exit "$rc"
  CLEANED=1
  # From here the memory watch only records: it signals and kills nothing.
  [[ -z "$WATCH_FILE" ]] || : >"${WATCH_FILE}.cleanup"
  [[ "$CT_CREATED" != "1" ]] || announce_container
  # The watchdog may have ended the call in progress before its USR1 was acted on.
  [[ -n "$ABORT_REASON" ]] || load_verdict || true
  stop_child
  note_abort
  # A proof that was running when the run stopped: say so (a local note), and have
  # finish_result end its session in the guest when the guest is still collected from.
  if [[ "$PROOF_STARTED" == "1" && "$PROOF_EXIT_NOTED" == "0" && -n "$ART" ]]; then
    PROOF_EXIT_NOTED=1
    PROOF_KILL_PENDING=1
    printf 'proof_exit=interrupted\n' >>"${ART}/run.txt" 2>/dev/null || true
  fi
  if [[ "$INTERRUPTED" != "0" && -z "$INSTALL_RC" ]]; then
    INSTALL_RC=$((128 + INTERRUPTED))
  fi
  if [[ -n "$VMID" && "$CT_MAYBE" == "1" ]]; then
    if [[ "$DRY_RUN" == "1" ]]; then
      state="present"
    else
      # An interrupted create may still be running on the host: let it finish
      # (bounded) before looking, and note a lock it left behind.
      ct_wait_create_done "$VMID" || log "a pct create for ${VMID} may still be running; checking anyway"
      state="$(_ct_presence "$VMID")"
      # This run's create did not return 0, yet a guest may exist. Ownership is
      # decided only by its description: this run's nonce (proven: the usual
      # destroy and LEFT BEHIND apply), another run's nonce (foreign: not
      # named, no destroy command), anything else (unsure: the run started a
      # create for this VMID, so the guest may be its own, but it cannot be
      # proven; the person is told to look, with no destroy command).
      if [[ "$state" != "absent" && "$CT_CREATED" != "1" ]]; then
        case "$(ct_mark_state "$VMID" "$NONCE")" in
          mine) ;;
          other) foreign=1 ;;
          *) unsure=1 ;;
        esac
      fi
      if [[ "$foreign" != "1" && "$unsure" != "1" ]] && ct_lock_held "$VMID"; then
        GUEST_LOCKED=1
        announce_container
      fi
    fi
    if [[ "$state" == "absent" ]]; then
      log "no container ${VMID} exists; nothing to clean up"
    elif [[ "$unsure" == "1" ]]; then
      [[ -z "$ART" ]] || printf 'unsure=%s\n' "$VMID" >>"${ART}/run.txt"
      printf "UNSURE: guest %s exists and this run started a create for it; it may be this run's. Check it by hand: pct config %s\n" "$VMID" "$VMID" >&2
      [[ "$rc" -ne 0 ]] || rc=1
    elif [[ "$foreign" == "1" ]]; then
      [[ -z "$ART" ]] || printf 'created_nothing=1\n' >>"${ART}/run.txt"
      log "this run created no container: what exists at the VMID it tried was made by someone else and was left alone"
    else
      if [[ -n "$ABORT_REASON" ]]; then
        # The host is short of memory or gone: the container goes first and
        # nothing is collected from the guest. The result is written below,
        # from what is already on this side.
        POST_DONE=1
        PULL_DONE=1
      elif [[ "$DRY_RUN" != "1" && "$RESULT_WRITTEN" == "0" ]]; then
        log "saving what the run measured before the container goes"
        # The memory watch is still running: a verdict from it ends the collection.
        CUT_ON_VERDICT=1
        run_bounded "$T_FINISH" finish_result
        cut_rc=$?
        CUT_ON_VERDICT=0
        # The cap cut the collection (not the memory watch: that is handled below):
        # say so, and make sure a result is still written, from what is on this side.
        if [[ "$cut_rc" == "124" && -z "$ABORT_REASON" && -z "$END_REASON" && -n "$ART" ]]; then
          END_REASON="collection_cut"
          # Its own fields, never `ended=`: a cut collection is not why the install failed.
          printf 'collection_cut=1\ncollection_cut_detail=the collection in cleanup passed its %ss limit and was cut short\n' \
            "$T_FINISH" >>"${ART}/run.txt" 2>/dev/null || true
          log "the collection passed its ${T_FINISH}s limit and was cut short"
          [[ -s "${ART}/result.json" ]] || RESULT_WRITTEN=0
        fi
        if [[ -z "$ABORT_REASON" ]] && load_verdict; then
          log "aborting: ${ABORT_DETAIL}; the collection was cut short"
          POST_DONE=1
          PULL_DONE=1
          note_abort
        fi
      fi
      # A hold yields to an abort (host memory low, a dead watchdog): the container
      # goes. Plain --keep does not yield: its text promises the container is left.
      if [[ "$HELD" == "1" && -n "$ABORT_REASON" ]]; then
        KEEP=0
        log "the run was aborted (${ABORT_REASON}): the held container is destroyed after all"
      fi
      if [[ "$KEEP" == "1" ]]; then
        # A kept guest keeps running whatever was running in it: after an abort
        # (finish_result did not run) a proof still in flight is ended here.
        if [[ "$PROOF_KILL_PENDING" == "1" ]]; then
          PROOF_KILL_PENDING=0
          kill_guest_proof
        fi
        log "--keep: container ${VMID} left in place; destroy it with: $(destroy_hint)"
      elif ct_destroy "$VMID" "$NONCE"; then
        [[ -z "$ART" ]] || printf 'destroyed=%s\n' "$VMID" >>"${ART}/run.txt"
        log "destroyed container ${VMID}"
      else
        [[ -z "$ART" ]] || printf 'left_behind=%s\ndestroy_command=%s\n' "$VMID" "$(destroy_hint)" >>"${ART}/run.txt"
        printf 'LEFT BEHIND: %s (destroy it with: %s)\n' "$VMID" "$(destroy_hint)" >&2
        [[ "$rc" -ne 0 ]] || rc=1
      fi
    fi
  fi
  # The end of the memory watch: the container is gone or reported left behind.
  stop_watchdog
  # After an abort the result is written last, from local files only.
  [[ ( -z "$ABORT_REASON" && -z "$END_REASON" ) || -z "$ART" || "$RESULT_WRITTEN" != "0" ]] || write_result
  [[ -z "$TREE_TAR" ]] || rm -f -- "$TREE_TAR"
  [[ -z "$WATCH_FILE" ]] || rm -f -- "$WATCH_FILE" "${WATCH_FILE}.cleanup" "${WATCH_FILE}.stop" "${WATCH_FILE}.sent"
  [[ -z "$ART" ]] || rm -f -- "${ART}/watchdog.pid" "${ART}/sentinel.pid"
  [[ -z "$SCRATCH" ]] || rm -rf -- "$SCRATCH"
  exit "$rc"
}

on_signal() {
  # A second signal must not cut the cleanup short, and a closed terminal must
  # not either: ignore both from the first line.
  trap '' PIPE INT TERM HUP USR1
  exec 1>&6 2>&7
  INTERRUPTED="$1"
  log "interrupted (signal $1); cleaning up"
  exit $((128 + $1))
}

# ── step 2: host headroom and the VMID ───────────────────────────────────────
if [[ "$DRY_RUN" == "1" ]]; then
  NEED_FIGURES="$(pve_headroom_need "$SHAPE_HARDWARE" "$SHAPE_MEMORY_MB")" || die2 "refusing: bad headroom figures"
  read -r NEED_GB _ <<<"$NEED_FIGURES"
  plan "host must show ${NEED_GB} GB available to start: the floor plus the container's ${SHAPE_MEMORY_MB} MB memory limit, rounded up to whole GB"
  if [[ -n "$NAMESERVER" ]]; then
    plan "nameserver for the guest: ${NAMESERVER} (HAL0_MATRIX_NAMESERVER), passed to pct create as --nameserver"
  else
    plan "nameserver for the guest: none set (HAL0_MATRIX_NAMESERVER); the host's resolver settings apply"
  fi
fi
pve_require_headroom "$SHAPE_HARDWARE" "$SHAPE_MEMORY_MB" || die2 "refusing: the Proxmox host does not have enough free memory"
picked="$(pve_pick_vmid)" || die2 "refusing: no usable VMID (see above)"
if [[ -n "$VMID" ]]; then
  _pve_in_range "$VMID" || die2 "refusing: VMID ${VMID} is outside the harness range"
  [[ "$(_ct_presence "$VMID")" == "absent" ]] || die2 "refusing: guest ${VMID} exists or cannot be checked"
else
  VMID="$picked"
fi
pve_storage "$SHAPE_DISK_GB" >/dev/null || die2 "refusing: the storage cannot hold the container's disk (see above)"
log "shape ${SHAPE_ID} (row ${SHAPE_ROW}), container ${VMID}, source ${SOURCE}"

if [[ "$DRY_RUN" == "1" ]]; then
  SCRATCH="$(mktemp -d)"
  ART="$SCRATCH"
  plan "would write artifacts to ${OUT:-tests/harness/reports/install-matrix/<UTC timestamp>-${SHAPE_ID}}"
  plan "probe deadline: ${T_PROBE} s (HAL0_MATRIX_TIMEOUT_PROBE)"
  plan "diag deadline: ${T_DIAG} s (HAL0_MATRIX_TIMEOUT_DIAG)"
  if [[ -n "$PROOF_FILE" ]]; then
    plan "proof: ${PROOF_FILE##*/} after the diag and before any uninstall, deadline ${T_PROOF} s (HAL0_MATRIX_TIMEOUT_PROOF)"
    if [[ "$PROOF_ALLOW_REBOOT" == "1" ]]; then
      plan "proof: one reboot of the container (pct reboot, behind the destroy's guard) if the script asks for it"
    else
      plan "proof: a reboot request is refused (no --proof-allow-reboot)"
    fi
  fi
  if [[ "$UNINSTALL" != "none" ]]; then
    plan "uninstall deadline: ${T_UNINSTALL} s (HAL0_MATRIX_TIMEOUT_UNINSTALL), leftovers deadline: ${T_LEFTOVERS} s (HAL0_MATRIX_TIMEOUT_LEFTOVERS)"
  fi
else
  [[ -n "$OUT" ]] || OUT="${REPORT_ROOT}/$(date -u +%Y%m%dT%H%M%SZ)-${SHAPE_ID}"
  mkdir -p "$OUT"
  chmod 700 "$OUT"
  ART="$OUT"
fi
# run.txt is the harness's own note (not part of result.json): the container id,
# and below the uninstall verdict. fresh-test-ct.sh reads it.
printf 'vmid=%s\n' "$VMID" >"${ART}/run.txt"
PVE_NOTE_FILE="${ART}/run.txt"  # a cut stream is noted there as truncated=<name>
CT_NET_REPORT_FILE="${ART}/network.txt"  # what a guest with no network reports (see ct_wait_network)

# ── step 3: from here on every exit path goes through cleanup ────────────────
trap cleanup EXIT
trap 'on_signal 2' INT
trap 'on_signal 15' TERM
trap 'on_signal 1' HUP
trap on_watchdog USR1

# ── step 4: template, devices, packed tree ───────────────────────────────────
VOLID="$(pve_template_volid "$SHAPE_TEMPLATE")" || die2 "refusing: template ${SHAPE_TEMPLATE} is not available on the host"
if [[ "$SHAPE_HARDWARE" == "gpu" || "$SHAPE_HARDWARE" == "gpu+npu" ]]; then
  dev_text="$(_pve_ssh 1 "bash -s -- ${SHAPE_HARDWARE}" <"${HERE}/lib/host-devices.sh")" \
    || die2 "refusing: could not read the host's device nodes"
  while read -r kind value; do
    case "$kind" in
      dev) DEVS+=("$value") ;;
      major) MAJORS+=("$value") ;;
      *) ;;
    esac
  done <<<"$dev_text"
  [[ ${#DEVS[@]} -gt 0 ]] || die2 "refusing: the host shows no GPU device nodes for a ${SHAPE_HARDWARE} shape"
fi
if [[ -n "$TREE_DIR" ]]; then
  # Under the run's own output folder, like the other temporary files: the
  # default temporary directory can be RAM, and the tree can be large.
  TREE_TAR="$(mktemp "${ART}/tree.XXXXXX")"
  # Only what git lists (tracked files, plus untracked ones that .gitignore does
  # not hide): .env files, local notes and earlier reports never go into the guest.
  git -C "$TREE_DIR" ls-files -z --cached --others --exclude-standard \
    | tar -C "$TREE_DIR" --exclude=tests/harness/reports \
      --exclude=.git --exclude=.venv --exclude=node_modules --exclude=ui/dist \
      --ignore-failed-read --null -czf "$TREE_TAR" -T - || die2 "could not pack ${TREE_DIR}"
fi

# ── step 5: create, start, wait for the network ──────────────────────────────
# INT, TERM and HUP are held while ct_create runs and acted on when it returns:
# the create runs in a subshell that ignores them (so the ssh under it keeps
# going and the remote `pct create` is not cut off half-way), and the main
# shell only records the signal.
HELD_SIG=""
trap 'HELD_SIG=2' INT
trap 'HELD_SIG=15' TERM
trap 'HELD_SIG=1' HUP
create_rcfile="$(mktemp "${ART}/create-rc.XXXXXX")"
(
  trap '' INT TERM HUP
  rc=0
  : >"${ART}/create.log"  # start empty; the appends below keep both streams in order
  # What pct create prints (unpacking, host key fingerprints on its standard
  # output; its errors on the standard error) goes to create.log in the run
  # folder: this script's standard output carries the path of result.json and
  # nothing else. A refusal's reason is written there too and is shown below.
  ct_create "$VMID" "$VOLID" "$SHAPE_UNPRIVILEGED" "$SHAPE_CORES" "$SHAPE_MEMORY_MB" "$SHAPE_DISK_GB" \
    ${DEVS[@]+"${DEVS[@]}"} >>"${ART}/create.log" 2>&1 || rc=$?
  printf '%s' "$rc" >"$create_rcfile"
) &
create_pid=$!
while kill -0 "$create_pid" 2>/dev/null; do
  wait "$create_pid" 2>/dev/null || true
done
create_rc="$(cat "$create_rcfile" 2>/dev/null || true)"
rm -f -- "$create_rcfile"
[[ "$create_rc" =~ ^[0-9]{1,3}$ ]] || create_rc=1
trap 'on_signal 2' INT
trap 'on_signal 15' TERM
trap 'on_signal 1' HUP
# Only a run that got as far as `pct create` may clean anything up; a refusal
# (status 90) created nothing, and what is at that VMID is not ours.
[[ "$create_rc" == "$_CT_REFUSED" ]] || CT_MAYBE=1
[[ "$create_rc" != "0" ]] || CT_CREATED=1
[[ -z "$HELD_SIG" ]] || on_signal "$HELD_SIG"
if [[ "$create_rc" != "0" ]]; then
  if [[ "$create_rc" == "$_CT_REFUSED" ]]; then
    create_detail="the create was refused before pct create ran"
    # pct never ran: the reason is the library's own line(s) in create.log
    head -c 2000 "${ART}/create.log" 1>&2 || true
    create_msg="could not create container ${VMID}: refused before pct create ran"
  else
    create_detail="pct create failed (exit ${create_rc})"
    create_msg="could not create container ${VMID}; pct's output is in ${ART}/create.log"
  fi
  end_run create_failed "$create_detail" "$create_msg"
fi
announce_container
[[ "$DRY_RUN" == "1" ]] || start_watchdog
if [[ ${#MAJORS[@]} -gt 0 ]]; then
  ct_apply_device_rules "$VMID" "$SHAPE_UNPRIVILEGED" "${MAJORS[@]}" \
    || end_run device_rules_failed "the device rules could not be applied to the container" "could not apply device rules"
fi
ct_start "$VMID" || end_run start_failed "the container could not be started" "could not start container ${VMID}"
GUEST_UP=1
if ! ct_wait_network "$VMID"; then
  # CT_NET_STATE is the state the wait found; a refusal leaves it empty.
  case "$CT_NET_STATE" in
    no_resolver) net_detail="no_resolver: the guest has an address but hal0.dev did not resolve" ;;
    no_address) net_detail="no_address: the guest has no global address on its interface" ;;
    *) net_detail="the network wait could not run" ;;
  esac
  end_run no_network "$net_detail" "container ${VMID} has no network"
fi

# ── step 6: curl and ca-certificates, only if curl is missing ────────────────
PREREQ_SCRIPT='command -v curl >/dev/null 2>&1 && exit 0
if command -v apt-get >/dev/null 2>&1; then
  { apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq curl ca-certificates; } >&2 || exit 1
elif command -v dnf >/dev/null 2>&1; then
  dnf install -y curl ca-certificates >&2 || exit 1
else
  echo "no supported package manager to install curl" >&2
  exit 1
fi
echo "prereqs=curl ca-certificates"'
prereq_out="$(CT_EXEC_TIMEOUT=$T_SLOW ct_exec "$VMID" "$PREREQ_SCRIPT")" || end_run prereq_failed "curl could not be installed in the guest" "could not install curl in the guest"
PREREQS="$(printf '%s\n' "$prereq_out" | sed -n 's/^prereqs=//p' | head -n 1)"
[[ "$PREREQS" == "curl ca-certificates" ]] || PREREQS=""

# ── step 7: baseline measurements ────────────────────────────────────────────
ct_push "$VMID" "${HERE}/collect.sh" /root/collect.sh \
  || end_run push_failed "collect.sh could not be copied into the guest" "could not copy collect.sh"
COLLECTOR_PUSHED=1
_PVE_STREAM=pre ct_exec "$VMID" "bash /root/collect.sh pre" >"${ART}/pre.txt" 2>>"${ART}/collect.err" || log "collect pre failed"

# ── step 8: the install ──────────────────────────────────────────────────────
ARGS="--summary-json=${SUMMARY_PATH}"
[[ "$SHAPE_ENTRY" != "box" ]] || ARGS="--box ${ARGS}"
CHAN_ENV="" UNATT_ENV=""
[[ -z "$CHANNEL" ]] || CHAN_ENV="HAL0_CHANNEL=${CHANNEL} "
[[ "$SHAPE_ENTRY" != "oneliner-unattended" ]] || UNATT_ENV="HAL0_NONINTERACTIVE=1 HAL0_ALLOW_CPU_ONLY=1 "

if [[ -n "$TREE_DIR" ]]; then
  ct_push "$VMID" "$TREE_TAR" /root/hal0-src.tgz \
    || end_run tree_push_failed "the packed tree could not be copied into the guest" "could not copy the tree"
  CT_EXEC_TIMEOUT=$T_SLOW ct_exec "$VMID" "mkdir -p /root/hal0-src && tar -xzf /root/hal0-src.tgz -C /root/hal0-src" \
    || end_run tree_unpack_failed "the packed tree could not be unpacked in the guest" "could not unpack the tree"
  # SKIP_VERIFY is the one thing a tree install must set: there is no signed
  # release to check. Stable, preview and nightly never set it.
  INSTALL_SCRIPT="cd /root/hal0-src && ${UNATT_ENV}HAL0_INSTALL_SKIP_VERIFY=1 bash installer/install.sh ${ARGS}"
  [[ "$SHAPE_ENTRY" == "terminal" ]] || INSTALL_SCRIPT+=" < /dev/null"
elif [[ "$SHAPE_ENTRY" == "terminal" ]]; then
  CT_EXEC_TIMEOUT=$T_SLOW ct_exec "$VMID" "curl -fsSL ${INSTALL_URL} -o /root/install.sh" \
    || end_run download_failed "install.sh could not be downloaded in the guest" "could not download install.sh"
  INSTALL_SCRIPT="${CHAN_ENV}bash /root/install.sh ${ARGS}"
else
  INSTALL_SCRIPT="set -o pipefail; curl -fsSL ${INSTALL_URL} | ${UNATT_ENV}${CHAN_ENV}bash -s -- ${ARGS}"
fi

install_in_terminal() {
  local remote tty_argv drv rc=0
  ct_owned "$VMID" "$NONCE" \
    || end_run not_owned "the container could not be proven to belong to this run" "refusing: container ${VMID} is not harness-owned"
  remote="$(ct_guard "$VMID" "$NONCE")pct exec ${VMID} -- ${_PVE_GUEST_ENV} bash -c $(sq "$INSTALL_SCRIPT")"
  # -e none: no escape character, so nothing the guest prints or a reply types can be taken for one.
  # env LC_ALL=C LANG=C: the operator's locale is not sent to the host (see _pve_ssh).
  tty_argv=(env LC_ALL=C LANG=C ssh -tt -e none -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=15 -o ServerAliveCountMax=4
    -- "$PVE_ALIAS" "$remote")
  drv=(python3 -I "${HERE}/tty_drive.py" --answers "$ANSWERS_FILE" --transcript "${ART}/transcript.txt"
    --result "${ART}/driver.json" --timeout "$TIMEOUT" -- "${tty_argv[@]}")
  if [[ "$DRY_RUN" == "1" ]]; then
    plan "tty: ${drv[*]}"
    synth_driver 0 false
    return 0
  fi
  run_driver "${drv[@]}" || rc=$?
  return "$rc"
}

install_unattended() {
  local rc=0
  run_bounded "$TIMEOUT" ct_exec_to_transcript || rc=$?
  if [[ "$rc" == "124" ]]; then
    synth_driver 124 true
  else
    synth_driver "$rc" false
  fi
  return "$rc"
}
# The install keeps its own --timeout (run_bounded); the ssh under it gets a
# little longer so the install's deadline is the one that fires.
# What the guest prints is cut on this side: ct_exec caps each of its streams,
# and the merged transcript is capped once more here.
ct_exec_to_transcript() {
  CT_EXEC_TIMEOUT=$((TIMEOUT + 60)) _PVE_STREAM=transcript ct_exec "$VMID" "$INSTALL_SCRIPT" 2>&1 \
    | _pve_cap_stream transcript "$(_pve_cap)" >"${ART}/transcript.txt"
}

log "installing (${SHAPE_ENTRY}, ${SOURCE})"
rc=0
if [[ "$SHAPE_ENTRY" == "oneliner-unattended" ]]; then
  install_unattended || rc=$?
else
  install_in_terminal || rc=$?
fi
INSTALL_RC="$rc"
log "install exited ${INSTALL_RC}"

# ── step 9: what the install left behind ─────────────────────────────────────
collect_post
if [[ "$INSTALL_RC" == "0" ]]; then
  CT_EXEC_TIMEOUT=$T_PROBE _PVE_STREAM=probe ct_exec "$VMID" "bash /root/collect.sh probe" >"${ART}/probe.txt" 2>>"${ART}/collect.err" || log "collect probe failed"
  # collect_diag: why a probe failed, read while the guest still exists. One
  # guarded exec under its own deadline. Whatever happens here (a failure, a hang
  # cut at the deadline) is only noted: it never changes the run's verdict and
  # never stops the uninstall or the destroy that follow. diag_exit is the call's
  # status, or `timeout` when the deadline ended it.
  diag_rc=0
  CT_EXEC_TIMEOUT=$T_DIAG _PVE_STREAM=diag.txt ct_exec "$VMID" "bash /root/collect.sh diag" >"${ART}/diag.txt" 2>>"${ART}/collect.err" || diag_rc=$?
  if [[ "$diag_rc" == "124" || "$diag_rc" == "137" ]]; then diag_rc="timeout"; fi
  printf 'diag_exit=%s\n' "$diag_rc" >>"${ART}/run.txt"
  [[ "$diag_rc" == "0" ]] || log "collect diag ended with ${diag_rc}"
  # --hold-on-agent-fail: an agent that did not reply keeps the guest. The run
  # behaves as --keep from here (cleanup collects, then leaves the container in
  # place and prints the destroy command), and ends with reason held_agent_no_reply.
  # Only a probe that recorded hermes_reply_ok=0 holds: missing or empty output
  # says nothing about the agent.
  if [[ "$HOLD" == "1" && "$DRY_RUN" != "1" ]] && grep -qx 'hermes_reply_ok=0' "${ART}/probe.txt" 2>/dev/null; then
    # An abort may undo only a keep the hold set, never one --keep asked for.
    [[ "$KEEP" == "1" ]] || HELD=1
    KEEP=1
    printf 'uninstall_exit=skipped_held\n' >>"${ART}/run.txt"
    UNINSTALL_EXIT_NOTED=1
    log "container ${VMID} is held: the agent did not reply, so it is neither uninstalled nor destroyed and it still holds its memory limit; destroy it with: $(destroy_hint)"
    end_run held_agent_no_reply "the Hermes probe recorded no reply; the container is held (--hold-on-agent-fail)" "held container ${VMID}: agent did not reply"
  fi
  # --proof: after the probes, post and diag, before any uninstall.
  if [[ -n "$PROOF_FILE" && "$DRY_RUN" != "1" ]]; then
    run_proof
  fi
fi

# ── step 10: optional uninstall, then what it left behind ────────────────────
# The release's own uninstaller, from the tree that installed hal0: the packed
# tree for --source tree:, the installed release for every other source. The
# artifacts are copied out first (a purge deletes the install log), and after
# that nothing here can stop the leftovers being collected or the guest being
# destroyed: a failure, a hang and a kill are all recorded and the run goes on.
ct_exec_uninstall() {
  CT_EXEC_TIMEOUT=$((T_UNINSTALL + 60)) _PVE_STREAM=uninstall.log ct_exec "$VMID" "$UNINSTALL_SCRIPT" 2>&1 \
    | _pve_cap_stream uninstall.log "$(_pve_cap)" >"${ART}/uninstall.log"
}

if [[ "$UNINSTALL" != "none" ]]; then
  UNINSTALL_FLAGS="--force"
  [[ "$UNINSTALL" != "purge" ]] || UNINSTALL_FLAGS+=" --purge"
  if [[ -n "$TREE_DIR" ]]; then
    UNINSTALL_SOURCE="tree"
    UNINSTALL_INNER="cd /root/hal0-src && bash installer/uninstall.sh ${UNINSTALL_FLAGS} < /dev/null"
    plan "uninstall: ${UNINSTALL}, run from the tree that installed hal0"
  else
    UNINSTALL_SOURCE="installed"
    UNINSTALL_INNER="bash /usr/lib/hal0/current/installer/uninstall.sh ${UNINSTALL_FLAGS} < /dev/null"
    plan "uninstall: ${UNINSTALL}, run from the installed release"
  fi
  # In its own session (setsid -w waits and passes the status on) whose shell first
  # writes its pid, so its whole process group can be ended by number; the outer
  # shell then prints the status, which is how a failed ssh is told from a failed
  # uninstaller. The inner text has no quote or dollar sign of its own.
  # shellcheck disable=SC2016  # the text is for the guest's shell: $$, $? and $rc are its own
  # When the pre snapshot says this guest's setsid has no -w, it runs plain, as before
  # Task 17, and run.txt says uninstall_session=none (the kill then has nothing to end).
  UNINSTALL_SESSION="own"
  UNINSTALL_SETSID="setsid -w "
  if grep -qx 'setsid_wait=no' "${ART}/pre.txt" 2>/dev/null; then
    UNINSTALL_SESSION="none"
    UNINSTALL_SETSID=""
  fi
  # shellcheck disable=SC2016  # the text is for the guest's shell: $$, $? and $rc are its own
  UNINSTALL_SCRIPT='rm -f '"${UNINSTALL_PIDFILE}"'; '"${UNINSTALL_SETSID}"'bash -c "echo \$\$ >'"${UNINSTALL_PIDFILE}"'; '"${UNINSTALL_INNER}"'"; rc=$?; echo "'"${UNINSTALL_RC_MARK}"'$rc"; exit $rc'
  [[ "$PULL_DONE" == "1" ]] || pull_artifacts
  printf 'uninstall_mode=%s\nuninstall_source=%s\n' "$UNINSTALL" "$UNINSTALL_SOURCE" >>"${ART}/run.txt"
  [[ "$UNINSTALL_SESSION" != "none" ]] || printf 'uninstall_session=none\n' >>"${ART}/run.txt"
  UNINSTALL_STARTED=1
  log "uninstalling (${UNINSTALL}, from the ${UNINSTALL_SOURCE} tree)"
  uninstall_rc=0
  run_bounded "$T_UNINSTALL" ct_exec_uninstall || uninstall_rc=$?
  UNINSTALL_EXIT_NOTED=1
  if [[ "$uninstall_rc" == "124" ]]; then
    # Only uninstall_exit: the uninstall never changes the install's verdict, so no `ended=`.
    printf 'uninstall_exit=timeout\n' >>"${ART}/run.txt"
    log "the uninstall passed its ${T_UNINSTALL}s deadline and was stopped"
    # The ssh that carried it is gone, the uninstaller may not be: end its whole
    # process group, so the leftovers show a settled guest.
    kill_guest_uninstall
  else
    # The uninstaller's exit is only what the guest's own shell printed (its last
    # status line). The status of the call is never used: a failed ownership check
    # returns 1 before anything ran, ssh has its own 255, and neither is the
    # uninstaller's. No line (a log cut at the stream cap loses it too): no_report.
    uninstall_rc="$(grep -x "${UNINSTALL_RC_MARK}[0-9]\{1,3\}" "${ART}/uninstall.log" 2>/dev/null | tail -n 1)" || uninstall_rc=""
    uninstall_rc="${uninstall_rc#"${UNINSTALL_RC_MARK}"}"
    if [[ -z "$uninstall_rc" ]]; then
      uninstall_rc="no_report"
      log "the guest never reported the uninstall's exit status"
      # Its session survives a lost connection: end it before the leftovers.
      kill_guest_uninstall
    fi
    printf 'uninstall_exit=%s\n' "$uninstall_rc" >>"${ART}/run.txt"
    log "uninstall exited ${uninstall_rc}"
  fi
  collect_leftovers
fi

# ── steps 11 and 12: copy out, assemble, report ──────────────────────────────
finish_result
if [[ "$DRY_RUN" == "1" ]]; then
  plan "would print the path of ${OUT:-<out>}/result.json"
  exit 0
fi
printf '%s\n' "${ART}/result.json"

if [[ "$INSTALL_RC" == "0" ]] && grep -qx 'chat_ok=1' "${ART}/probe.txt" 2>/dev/null; then
  exit 0
fi
exit 1
