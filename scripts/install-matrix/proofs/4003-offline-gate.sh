#!/usr/bin/env bash
# Proof of the memory engine's offline start gate (#4003, ADR-0067) on a real
# guest. Run by `run-shape.sh --proof` as root in the guest, after an install of
# a release or tree that has the gate:
#
#   run-shape.sh <shape> --source tree:<dir> --proof scripts/install-matrix/proofs/4003-offline-gate.sh \
#       --proof-allow-reboot
#
# It prints one `PROOF <id> PASS|FAIL <reason>` line per check and saves, per
# check, `/root/hal0-proof/<id>.journal` (the engine's journal since the check
# began, capped) and `<id>.report-before.json` / `<id>.report-after.json` (what
# `hal0 memory offline-check --json` said before and after each restart).
#
# Part A runs the checks below in order and ends with the line
# PROOF-REBOOT-REQUEST <seconds>, the seconds part B needs (the harness reboots the
# container once, if it was allowed to and has that much proof time left besides the
# reboot's own bounds, and runs this script again with --after-reboot, which runs part B):
#
#   complete, incomplete-online, incomplete-offline (+ stop-hook-refused, recovers),
#   unit-forces, owner-mode, account-cannot, stop-hook-clean, leftover,
#   gate-removed, missing-dir, backoff
#   part B: owner-mode-boot, complete-boot, switch-refused-first, no-cst-offline
#
# A check passes only if what `hal0 memory offline-check` predicted before a
# restart (offline, online or refused) equals what the start did, and the report
# after it agrees with the state seen (a complete snapshot reads as offline, an
# incomplete one as online or refused). A check that expects the engine to work offline
# (complete, no-cst-offline, complete-boot) also needs all three of: both variables in the
# engine process's own environment, /health answered within HAL0_PROOF_HEALTH_WAIT, and no
# name-resolution or hub-retry line in the unit's journal since the start (since the boot
# for complete-boot): an engine that is active while it retries the hub is #4003 itself.
# Every check runs even if an earlier one
# failed: each is its own process under its own `timeout`, and the resolver is put
# back after each.
#
# The network is cut one way only: /etc/resolv.conf is swapped for a file that
# names 127.0.0.9 (the original is saved first). A trap restores it on EXIT, INT,
# TERM and HUP, and each cut is followed by an explicit restore. Nothing else on
# the network is touched, no command here reaches the host, and the memory
# queue's retains are never forced: switch-refused-first waits for the queue to
# drain and does not run, and says so, when it does not.
#
# Time: the checks take roughly 90 minutes together (backoff alone about 45); set
# HAL0_MATRIX_TIMEOUT_PROOF for the run to at least 9000 s. Every wait has a
# bound that an environment variable can change (HAL0_PROOF_*, below).

# The single-quoted programs run as the engine's account or in python: the $1
# in them is theirs, not this shell's.
# shellcheck disable=SC2016
set -u

SELF="$(readlink -f -- "${BASH_SOURCE[0]}")"
PROOF_DIR="${HAL0_PROOF_DIR:-/root/hal0-proof}"
RESOLV="${HAL0_PROOF_RESOLV:-/etc/resolv.conf}"
RUN_DIR="${HAL0_PROOF_RUN_DIR:-/run/hal0-hindsight}"
UNIT_DIR="${HAL0_PROOF_UNIT_DIR:-/etc/systemd/system/hindsight-api.service.d}"
GATE="${HAL0_PROOF_GATE:-/usr/lib/hal0/bin/hal0-hs-start-gate}"
PROC="${HAL0_PROOF_PROC:-/proc}"
ENGINE_URL="${HAL0_PROOF_ENGINE_URL:-http://127.0.0.1:9177}"
ACCOUNT="${HAL0_PROOF_ACCOUNT:-hal0}"
UNIT="hindsight-api"
OPERATOR_CONF="zz-proof-operator.conf"
NOSTOP_CONF="zz-proof-nostop.conf"
# the file the leftover check points a stray link at, and checks is untouched
HOSTNAME_FILE="${HAL0_PROOF_HOSTNAME_FILE:-/etc/hostname}"
ENTRY_IGNORED=""
CUT_ADDRESS="127.0.0.9"
POLL="${HAL0_PROOF_POLL:-5}"
START_WAIT="${HAL0_PROOF_START_WAIT:-180}"
RECOVER_WAIT="${HAL0_PROOF_RECOVER_WAIT:-360}"
BACKOFF_OBSERVE="${HAL0_PROOF_BACKOFF_OBSERVE:-1200}"
BACKOFF_STEP_WAIT="${HAL0_PROOF_BACKOFF_STEP_WAIT:-700}"
DRAIN_WAIT="${HAL0_PROOF_DRAIN_WAIT:-1200}"
SWITCH_WAIT="${HAL0_PROOF_SWITCH_WAIT:-2400}"
SWITCH_RESTORE_AFTER="${HAL0_PROOF_SWITCH_RESTORE_AFTER:-20}"
# how long an engine that is active may take to answer /health before the offline checks
# call it not healthy (each check also runs under its own deadline, see run_unit)
HEALTH_WAIT="${HAL0_PROOF_HEALTH_WAIT:-120}"
# What the engine's journal says while it retries the model hub with no name resolution
# (#4003: "Temporary failure in name resolution" for the embedder, from the hub client's
# retry loop). One place, one extended regular expression, matched without regard to case.
HUB_RETRY_PATTERN='Temporary failure in name resolution|Name or service not known|Failed to resolve|NameResolutionError|Max retries exceeded|MaxRetryError|huggingface\.co.*(retry|retrying|connection error)|(retry|retrying|connection error).*huggingface\.co'
SWITCH_MODEL="intfloat/e5-small-v2"
JOURNAL_CAP=400000

HAL0="" PY=""
EMB_REPO="" EMB_REV="" HF_HOME_DIR="" SNAP_LINK="" SAVED_TARGET=""
MARK=0 OUTCOME="" DETAIL="" S_PRED="" S_STATE="" S_AFTER="" PROOF_WHY=""

# ── small helpers ────────────────────────────────────────────────────────────

# t SECONDS COMMAND...: every command runs under its own deadline.
t() {
    local n="$1"
    shift
    # --foreground: the command stays in this script's process group, so a signal
    # sent to the group (the harness ends a proof that way) reaches it at once and
    # the traps below run in time to put the resolver back.
    timeout --foreground -k 2 "$n" "$@"
}

now() { date +%s; }

# nap SECONDS: a sleep that a trapped signal ends at once. A plain `sleep` in the
# foreground holds bash until it is done, and a trap only runs after that; waiting
# for a background sleep is interrupted by the signal itself.
nap() {
    local p
    sleep "$1" &
    p=$!
    wait "$p" 2>/dev/null
    kill "$p" 2>/dev/null
    return 0
}

# redact_text: stdin to stdout with token-shaped strings replaced by <redacted>:
# hf_ and sk- tokens, a Bearer credential, and the value of a key, token, secret or
# password setting that is 40 or more key characters (a plain 40-hex revision in
# running text is not one). The evidence scan uses the same patterns on the files.
redact_text() {
    sed -E \
        -e 's/hf_[A-Za-z0-9]{20,}/<redacted>/g' \
        -e 's/sk-[A-Za-z0-9]{20,}/<redacted>/g' \
        -e 's/(Bearer )[A-Za-z0-9._-]{16,}/\1<redacted>/g' \
        -e 's/((key|token|secret|password|passwd)[A-Za-z0-9_]*["'"'"']?[[:space:]]*[=:][[:space:]]*["'"'"']?)[A-Za-z0-9+\/_=-]{40,}/\1<redacted>/Ig'
}

# emit ID PASS|FAIL REASON...: one result line; the reason is printable ASCII,
# one line, at most 200 characters (what result.py keeps), never empty, never a token.
emit() {
    local id="$1" res="$2" why
    shift 2
    why="$(printf '%s' "$*" | redact_text | LC_ALL=C tr -c '\40-\176' ' ' | cut -c1-200)"
    [[ -n "${why// /}" ]] || why="no detail"
    printf 'PROOF %s %s %s\n' "$id" "$res" "$why"
}
pass() { emit "$1" PASS "${@:2}"; }
fail() { emit "$1" FAIL "${@:2}"; }
# verdict ID OK REASON...: PASS when OK is 0.
verdict() {
    local id="$1" ok="$2"
    shift 2
    if [[ "$ok" == 0 ]]; then pass "$id" "$@"; else fail "$id" "$@"; fi
}

resolve_hal0() {
    local c line
    HAL0=""
    for c in "$(command -v hal0 2>/dev/null || true)" /usr/local/bin/hal0 /usr/lib/hal0/venv/bin/hal0; do
        if [[ -n "$c" && -x "$c" ]]; then
            HAL0="$c"
            break
        fi
    done
    PY=""
    if [[ -n "$HAL0" ]]; then
        IFS= read -r line <"$HAL0" || line=""
        line="${line#\#!}"
        line="${line%% *}"
        case "${line##*/}" in python*) [[ -x "$line" ]] && PY="$line" ;; esac
    fi
    if [[ -z "$PY" ]]; then PY="$(command -v python3 2>/dev/null || true)"; fi
    [[ -n "$HAL0" ]]
}

# ── the resolver ─────────────────────────────────────────────────────────────

RESOLV_SAVED="$PROOF_DIR/resolv.conf.orig"
RESOLV_LINK="$PROOF_DIR/resolv.conf.link"
RESOLV_ABSENT="$PROOF_DIR/resolv.conf.absent"

# save_resolver: keep the original once per run, never a cut one. A resolver that is
# absent is recorded as absent: the restore then removes the cut one instead of leaving it.
save_resolver() {
    mkdir -p "$PROOF_DIR"
    if grep -q "$CUT_ADDRESS" "$RESOLV" 2>/dev/null; then return 0; fi
    rm -f "$RESOLV_SAVED" "$RESOLV_LINK" "$RESOLV_ABSENT"
    if [[ -L "$RESOLV" ]]; then
        readlink "$RESOLV" >"$RESOLV_LINK"
    elif [[ -e "$RESOLV" ]]; then
        cp -p "$RESOLV" "$RESOLV_SAVED"
    else
        : >"$RESOLV_ABSENT"
    fi
}

# ignored_on_entry: the names of INT, HUP and TERM (HUP,INT,TERM order, comma list,
# "none" when none) that were ignored when this process started, from SigIgn in
# /proc/self/status. A signal ignored on entry stays ignored, and bash cannot trap
# it: the trap that would put the resolver back would be a no-op. Read once,
# before any trap is set.
ignored_on_entry() {
    local mask out="" bits
    mask="$(grep '^SigIgn:' /proc/self/status 2>/dev/null | cut -f2)"
    [[ "$mask" =~ ^[0-9a-fA-F]{1,16}$ ]] || { echo unknown; return 0; }
    bits=$((16#$mask))
    ((bits & 0x1)) && out="HUP"
    ((bits & 0x2)) && out="${out:+$out,}INT"
    ((bits & 0x4000)) && out="${out:+$out,}TERM"
    echo "${out:-none}"
}

# cut_network: swap the resolver for one that names the cut address. Refused (status
# 1, nothing touched) when TERM was ignored on entry: the cut could never be undone
# by a trap, so it is never made.
cut_network() {
    if [[ "$ENTRY_IGNORED" == *TERM* ]]; then return 1; fi
    save_resolver
    rm -f "$RESOLV"
    printf 'nameserver %s\n' "$CUT_ADDRESS" >"$RESOLV"
}

# no_cut_reason: the reason a check gives when cut_network refused.
no_cut_reason() { echo "TERM is ignored on entry (a trap cannot undo the cut): the resolver was not cut"; }

restore_resolver() {
    if [[ -s "$RESOLV_LINK" ]]; then
        rm -f "$RESOLV"
        ln -s "$(cat "$RESOLV_LINK")" "$RESOLV"
    elif [[ -e "$RESOLV_SAVED" ]]; then
        rm -f "$RESOLV"
        cp -p "$RESOLV_SAVED" "$RESOLV"
    elif [[ -e "$RESOLV_ABSENT" ]] && grep -q "$CUT_ADDRESS" "$RESOLV" 2>/dev/null; then
        # there was none to begin with: only the cut one is taken away
        rm -f "$RESOLV"
    fi
    return 0
}

# ── cleanup on every way out ─────────────────────────────────────────────────

# BG_PID: a command this process started in the background in a session of its own
# (the embedder switch); its recorded group is ended on every way out.
BG_PID=""
kill_background() {
    [[ -n "$BG_PID" ]] || return 0
    kill -TERM -- "-$BG_PID" 2>/dev/null
    sleep 1
    kill -KILL -- "-$BG_PID" 2>/dev/null
    BG_PID=""
    return 0
}

# leftovers: what this proof changed on the guest and has not undone, one word each:
# resolver (the cut one is in place), operator-conf and nostop-conf (its two drop-ins),
# gate-aside (the gate is set aside), snapshot-link (a removed modules.json link is not back).
leftovers() {
    local out="" recorded
    if grep -q "$CUT_ADDRESS" "$RESOLV" 2>/dev/null; then out="resolver"; fi
    [[ -e "$UNIT_DIR/$OPERATOR_CONF" ]] && out="${out:+$out,}operator-conf"
    [[ -e "$UNIT_DIR/$NOSTOP_CONF" ]] && out="${out:+$out,}nostop-conf"
    if [[ ! -e "$GATE" && -e "$PROOF_DIR/gate.aside" ]]; then out="${out:+$out,}gate-aside"; fi
    if [[ -e "$LINK_RECORD" ]]; then
        recorded=""
        IFS= read -r recorded <"$LINK_RECORD" || true
        if [[ -z "$recorded" || ( ! -e "$recorded" && ! -L "$recorded" ) ]]; then out="${out:+$out,}snapshot-link"; fi
    fi
    echo "$out"
}

# undo_all: put back what leftovers names. Each word that is still named afterwards
# could not be undone: the words are printed, comma list, empty when all is undone.
undo_all() {
    restore_resolver
    restore_link_record || true
    if [[ -e "$UNIT_DIR/$OPERATOR_CONF" || -e "$UNIT_DIR/$NOSTOP_CONF" ]]; then
        rm -f "$UNIT_DIR/$OPERATOR_CONF" "$UNIT_DIR/$NOSTOP_CONF"
        t 60 systemctl daemon-reload >/dev/null 2>&1
    fi
    if [[ ! -e "$GATE" && -e "$PROOF_DIR/gate.aside" ]]; then
        mv -f "$PROOF_DIR/gate.aside" "$GATE" 2>/dev/null
    fi
    leftovers
}

cleanup() {
    local left
    kill_unit_group
    kill_background
    left="$(undo_all)"
    [[ -z "$left" ]] || fail cleanup "could not undo: ${left}"
    return 0
}

# report_leftovers ID WHY: after a check that was cut off, or a start on what a run that
# was killed left: undo what is there and say what was undone and what could not be.
# Prints nothing when there was nothing.
report_leftovers() {
    local id="$1" why="$2" found left
    found="$(leftovers)"
    [[ -n "$found" ]] || return 0
    left="$(undo_all)"
    fail "$id" "$why: undone: ${found}; could not undo: ${left:-none}"
}

# ── reading the box ──────────────────────────────────────────────────────────

unit_state() { t 20 systemctl is-active "$UNIT" 2>/dev/null || true; }
unit_prop() { t 20 systemctl show "$UNIT" -p "$1" --value 2>/dev/null | head -n 1; }

# envfile_kind: offline | empty | other | missing
envfile_kind() {
    local f="$RUN_DIR/offline.env" text
    [[ -e "$f" ]] || { echo missing; return 0; }
    text="$(cat "$f" 2>/dev/null)" || { echo other; return 0; }
    if [[ -z "${text//[[:space:]]/}" ]]; then
        echo empty
    elif grep -qx 'HF_HUB_OFFLINE=1' <<<"$text" && grep -qx 'TRANSFORMERS_OFFLINE=1' <<<"$text"; then
        echo offline
    else
        echo other
    fi
}

# json_get FILE FIELD: a top-level field of a JSON file, as text.
json_get() {
    t 20 "$PY" -I -c 'import json, sys
try:
    v = json.load(open(sys.argv[1])).get(sys.argv[2])
    print("" if v is None else v)
except Exception:
    pass' "$1" "$2" 2>/dev/null
}

# capture ID before|after: what the box says its next start does.
capture() {
    local f="$PROOF_DIR/$1.report-$2.json"
    t 90 "$HAL0" memory offline-check --json >"$f" 2>"$f.err"
    return 0
}

report_state() {
    local s
    s="$(json_get "$1" state)"
    echo "${s:-unreadable}"
}

# predicted FILE: offline | online | refused | unknown, from the report's state.
predicted() {
    # a runtime directory or file that is wrong refuses every start, whatever the files hold
    if [[ -n "$(json_get "$1" runtime_problem)" ]]; then
        echo refused
        return 0
    fi
    case "$(report_state "$1")" in
        offline) echo offline ;;
        online | cannot_tell | not_installed | gate_missing) echo online ;;
        refuse) echo refused ;;
        *) echo unknown ;;
    esac
}

# find_snapshot FILE: the report's embedder and the snapshot's modules.json link.
find_snapshot() {
    local line env
    local -a words=()
    EMB_REPO="" EMB_REV="" HF_HOME_DIR="" SNAP_LINK=""
    line="$(t 20 "$PY" -I -c 'import json, sys
try:
    m = json.load(open(sys.argv[1]))["models"][0]
    print(m["repo"], m["revision"])
except Exception:
    pass' "$1" 2>/dev/null)"
    read -r EMB_REPO EMB_REV <<<"$line"
    env="$(t 20 systemctl show "$UNIT" -p Environment --value 2>/dev/null)"
    # split on blanks only: an unquoted expansion would also expand a glob character
    # in the unit's environment against the files of the current directory
    read -r -a words <<<"$env"
    for line in "${words[@]}"; do
        case "$line" in HF_HOME=*) HF_HOME_DIR="${line#HF_HOME=}" ;; esac
    done
    if [[ -z "$HF_HOME_DIR" ]]; then
        HF_HOME_DIR="$(t 60 find /var/lib/hal0 -maxdepth 8 -type d -name 'models--*' 2>/dev/null | head -n 1)"
        HF_HOME_DIR="${HF_HOME_DIR%/hub/*}"
    fi
    if [[ -n "$EMB_REPO" && -n "$EMB_REV" && -n "$HF_HOME_DIR" ]]; then
        SNAP_LINK="$HF_HOME_DIR/hub/models--${EMB_REPO//\//--}/snapshots/$EMB_REV/modules.json"
    fi
    [[ -n "$SNAP_LINK" ]]
}

# snapshot_complete: the embedder's modules.json link is there.
snapshot_complete() { [[ -n "$SNAP_LINK" && ( -L "$SNAP_LINK" || -e "$SNAP_LINK" ) ]]; }

# The removed link's target is kept in a file in the proof directory, not only in
# SAVED_TARGET: each check is its own process, and one that is killed between the unlink
# and the relink would otherwise leave the link missing with nothing that can put it back.
# The record is two lines, the link's path and its target, written by a temp file and a
# rename, and removed once the link is back.
LINK_RECORD="$PROOF_DIR/snapshot-link.record"
REC_LINK="" REC_TARGET="" REC_ERR=""

write_link_record() { # LINK TARGET
    local tmp="$LINK_RECORD.tmp.$$"
    mkdir -p "$PROOF_DIR"
    printf '%s\n%s\n' "$1" "$2" >"$tmp" && mv -f "$tmp" "$LINK_RECORD"
}

# read_link_record: REC_LINK and REC_TARGET from the record, only when both are what this
# script itself would have recorded, checked against the snapshot directory the link is in
# (nothing in the file is ever followed blindly into `ln`). The link is an absolute
# .../hub/models--*/snapshots/<rev>/modules.json in a real directory, with no dot segments;
# the target is exactly ../../blobs/<name> and resolves to an existing file inside that
# model's own blobs directory. Fails with REC_ERR saying what was wrong.
read_link_record() {
    local link="" target="" extra="" dir resolved blobs
    REC_LINK="" REC_TARGET="" REC_ERR=""
    if [[ ! -f "$LINK_RECORD" || -L "$LINK_RECORD" ]]; then
        REC_ERR="the record is not a plain file"
        return 1
    fi
    { IFS= read -r link; IFS= read -r target; IFS= read -r extra; } <"$LINK_RECORD" || true
    if [[ -n "$extra" ]]; then REC_ERR="the record has more than two lines"; return 1; fi
    if [[ "$link" != /*/hub/models--*/snapshots/*/modules.json || "$link" == *"/../"* || "$link" == *"/./"* ]]; then
        REC_ERR="the recorded link is not a snapshot's modules.json"
        return 1
    fi
    dir="${link%/*}"
    if [[ ! -d "$dir" || -L "$dir" ]]; then REC_ERR="the recorded link's directory is not a real directory"; return 1; fi
    if [[ ! "$target" =~ ^\.\./\.\./blobs/[A-Za-z0-9._-]+$ ]]; then
        REC_ERR="the recorded target is not ../../blobs/<name>"
        return 1
    fi
    resolved="$(readlink -f -- "$dir/$target" 2>/dev/null)"
    blobs="$(readlink -f -- "$dir/../../blobs" 2>/dev/null)"
    if [[ -z "$blobs" || "$resolved" != "$blobs"/* || ! -f "$resolved" ]]; then
        REC_ERR="the recorded target is not a file in the model's blobs directory"
        return 1
    fi
    REC_LINK="$link"
    REC_TARGET="$target"
}

# restore_link_record: put back the link the record names. 0 when there is no record or the
# link is back (the record is then removed); 1 when the record was refused (REC_ERR says
# why; the record stays, as evidence) or the link could not be made.
restore_link_record() {
    [[ -e "$LINK_RECORD" || -L "$LINK_RECORD" ]] || return 0
    read_link_record || return 1
    if [[ ! -e "$REC_LINK" && ! -L "$REC_LINK" ]]; then
        ln -s -- "$REC_TARGET" "$REC_LINK" 2>/dev/null
        chown -h "$ACCOUNT:" "$REC_LINK" 2>/dev/null
    fi
    if [[ -e "$REC_LINK" || -L "$REC_LINK" ]]; then
        rm -f "$LINK_RECORD"
        return 0
    fi
    REC_ERR="the link could not be made"
    return 1
}

# unlink_recorded: remove the snapshot's modules.json link, recording its target first.
unlink_recorded() {
    [[ -n "$SNAP_LINK" ]] || return 1
    if [[ -L "$SNAP_LINK" ]]; then
        SAVED_TARGET="$(readlink "$SNAP_LINK")"
        write_link_record "$SNAP_LINK" "$SAVED_TARGET" || return 1
    fi
    rm -f "$SNAP_LINK"
}

# relink: put the link back (the engine's account owns the cache). In the process that
# removed it the target is in SAVED_TARGET; in any other it is read from the record.
relink() {
    REC_ERR=""
    if [[ -n "$SNAP_LINK" && -n "$SAVED_TARGET" ]]; then
        [[ -e "$SNAP_LINK" || -L "$SNAP_LINK" ]] || ln -s "$SAVED_TARGET" "$SNAP_LINK"
        chown -h "$ACCOUNT:" "$SNAP_LINK" 2>/dev/null
        if [[ -e "$SNAP_LINK" || -L "$SNAP_LINK" ]]; then rm -f "$LINK_RECORD"; fi
        return 0
    fi
    restore_link_record
}

refusal_since() {
    t 30 journalctl -u "$UNIT" --since "@$1" --no-pager -o cat 2>/dev/null | grep -m1 'refusing the start'
}

save_journal() { # ID SINCE
    t 60 journalctl -u "$UNIT" --since "@$2" --no-pager -o short-iso 2>&1 | tail -n 500 | head -c "$JOURNAL_CAP" >"$PROOF_DIR/$1.journal"
    return 0
}

health_ok() {
    t 15 curl -fsS --max-time 10 -o /dev/null "$ENGINE_URL/health" 2>/dev/null
}

# hub_retry_since SINCE|boot: the first journal line of the engine, since the epoch second
# SINCE (or since the guest's boot), that shows it retrying the model hub; empty when none.
hub_retry_since() {
    local -a window=(--since "@$1")
    [[ "$1" == boot ]] && window=(-b)
    t 30 journalctl -u "$UNIT" "${window[@]}" --no-pager -o cat 2>/dev/null | grep -m1 -o -E -i -e "$HUB_RETRY_PATTERN"
}

# engine_offline_proof SINCE|boot: the engine works offline, which "active, and offline.env
# holds the variables" does not show (#4003 is an engine that stays active while it retries
# the hub). Passes (status 0) only with all three: both variables in the engine process's own
# environment, /health answered within HEALTH_WAIT, and no name-resolution or hub-retry line
# in the unit's journal since SINCE. PROOF_WHY says what each one found.
engine_offline_proof() {
    local ok=0 pid environ="" hit until healthy=0
    PROOF_WHY=""
    pid="$(unit_prop MainPID)"
    if [[ "$pid" =~ ^[1-9][0-9]*$ ]]; then environ="$(tr '\0' '\n' <"$PROC/$pid/environ" 2>/dev/null)"; fi
    if grep -qx 'HF_HUB_OFFLINE=1' <<<"$environ" && grep -qx 'TRANSFORMERS_OFFLINE=1' <<<"$environ"; then
        PROOF_WHY="engine environ has both"
    else
        ok=1
        PROOF_WHY="engine environ lacks the offline variables (pid ${pid:-none})"
    fi
    until=$(($(now) + HEALTH_WAIT))
    while :; do
        if health_ok; then healthy=1; break; fi
        # a unit that is not active will not start answering: no wait for it
        [[ "$(unit_state)" == active ]] || break
        (($(now) >= until)) && break
        nap "$POLL"
    done
    if ((healthy)); then
        PROOF_WHY="$PROOF_WHY, /health ok"
    else
        ok=1
        PROOF_WHY="$PROOF_WHY, /health not ok within ${HEALTH_WAIT}s"
    fi
    hit="$(hub_retry_since "$1")"
    if [[ -n "$hit" ]]; then
        ok=1
        PROOF_WHY="$PROOF_WHY, journal shows a hub retry: ${hit:0:50}"
    else
        PROOF_WHY="$PROOF_WHY, journal has no hub retry"
    fi
    return "$ok"
}

# start_unit restart|start: begin a start and note the time.
start_unit() {
    # a whole second after what came before, so the journal window (--since takes
    # whole seconds) holds none of an earlier attempt
    sleep 1
    MARK="$(now)"
    t 220 systemctl "$1" "$UNIT" >/dev/null 2>&1
    return 0
}

# observe: decide what the start did, from the unit and the runtime file.
# OUTCOME is offline | online | refused | unknown; DETAIL says how.
observe() {
    local until st line
    until=$(($(now) + START_WAIT))
    OUTCOME="unknown"
    DETAIL="no decision within ${START_WAIT}s"
    while (($(now) <= until)); do
        st="$(unit_state)"
        if [[ "$st" == active ]]; then
            case "$(envfile_kind)" in
                offline) OUTCOME="offline"; DETAIL="active, offline.env holds both variables" ;;
                empty) OUTCOME="online"; DETAIL="active, offline.env empty" ;;
                *) OUTCOME="unknown"; DETAIL="active, offline.env is neither empty nor the two variables" ;;
            esac
            return 0
        fi
        line="$(refusal_since "$MARK")"
        if [[ -n "$line" ]]; then
            OUTCOME="refused"
            DETAIL="not active (${st:-unknown}); ${line#*refusing the start: }"
            DETAIL="${DETAIL:0:75}"
            return 0
        fi
        nap "$POLL"
    done
    return 0
}

# after_agrees: the report after agrees with the state seen: a complete snapshot
# reads as offline, an incomplete one as online or refused.
after_agrees() {
    local s
    s="$(report_state "$1")"
    S_STATE="$s"
    # no gate on the box: the report says so and the engine starts online, whatever the files hold
    case "$s" in gate_missing | not_installed) return 0 ;; esac
    # without the snapshot's path nothing can be compared with the files: a failure
    if [[ -z "$SNAP_LINK" ]]; then
        S_STATE="$s (the embedder snapshot link was not found)"
        return 1
    fi
    if snapshot_complete; then
        [[ "$s" == offline ]]
    else
        [[ "$s" == online || "$s" == refuse || "$s" == cannot_tell ]]
    fi
}

# scenario ID EXPECT [VERB]: report before, a start, report after. Returns 0 when
# the prediction, the start and EXPECT are one word and the report after agrees.
# Sets S_PRED, OUTCOME, DETAIL, S_AFTER (a note) and MARK.
scenario() {
    local id="$1" expect="$2" verb="${3:-restart}" ok=0
    capture "$id" before
    S_PRED="$(predicted "$PROOF_DIR/$id.report-before.json")"
    start_unit "$verb"
    observe
    capture "$id" after
    save_journal "$id" "$MARK"
    S_AFTER="after-report $(report_state "$PROOF_DIR/$id.report-after.json")"
    after_agrees "$PROOF_DIR/$id.report-after.json" || { ok=1; S_AFTER="after-report $S_STATE disagrees with the files"; }
    [[ "$S_PRED" == "$expect" ]] || ok=1
    [[ "$OUTCOME" == "$expect" ]] || ok=1
    return "$ok"
}

describe() { printf 'predicted %s, start %s (%s), %s' "$S_PRED" "$OUTCOME" "$DETAIL" "$S_AFTER"; }

# ensure_complete: the snapshot is whole again (a link this run removed is put back).
ensure_complete() {
    capture setup before
    find_snapshot "$PROOF_DIR/setup.report-before.json" || true
    if ! snapshot_complete && ! relink && [[ -n "$REC_ERR" ]]; then
        fail snapshot-link "the saved link target was refused: $REC_ERR; the snapshot link was not put back"
    fi
}

# wait_active SECONDS: true when the unit is active within the bound.
wait_active() {
    local until
    until=$(($(now) + $1))
    while (($(now) <= until)); do
        [[ "$(unit_state)" == active ]] && return 0
        nap "$POLL"
    done
    return 1
}

# ── the checks ───────────────────────────────────────────────────────────────

check_complete() {
    local id=complete ok=0
    ensure_complete
    scenario "$id" offline || ok=1
    engine_offline_proof "$MARK" || ok=1
    verdict "$id" "$ok" "$PROOF_WHY; $(describe)"
}

check_incomplete_online() {
    local id=incomplete-online ok=0 extra=""
    ensure_complete
    unlink_recorded || { fail "$id" "could not find the embedder snapshot's modules.json"; return 0; }
    scenario "$id" online || ok=1
    if [[ "$(unit_state)" == active ]] && health_ok; then extra="engine active and healthy"; else ok=1; extra="engine not active and healthy"; fi
    if snapshot_complete; then extra="$extra, the file is back"; else ok=1; extra="$extra, the file is not back"; fi
    verdict "$id" "$ok" "$extra; $(describe)"
}

check_incomplete_offline() {
    local id=incomplete-offline ok=0 mark first extra line nr delay up kind why
    ensure_complete
    unlink_recorded || { fail "$id" "could not find the embedder snapshot's modules.json"; return 0; }
    if ! cut_network; then
        why="$(no_cut_reason)"
        fail "$id" "$why"
        fail stop-hook-refused "$why"
        fail recovers "$why"
        relink || true
        return 0
    fi
    scenario "$id" refused || ok=1
    mark="$MARK"
    first="$(refusal_since "$mark")"
    if [[ "$first" == *modules.json* ]]; then extra="the gate's line names modules.json"; else ok=1; extra="the gate's line does not name modules.json"; fi
    verdict "$id" "$ok" "$extra; $(describe)"
    # stop-hook-refused: after a refused start the runtime file is empty, but the
    # stop phase (ExecStopPost=) empties it too, so an empty file alone cannot say who
    # did it. Here the unit's stop hook is taken away (a drop-in that resets
    # ExecStopPost=), the engine is stopped, the file is filled with STALE=1 (nothing
    # empties it now) and the engine is started: the refused start's own gate is the
    # only thing left that can empty the file. The drop-in is removed again at once.
    mkdir -p "$UNIT_DIR"
    printf '[Service]\nExecStopPost=\n' >"$UNIT_DIR/$NOSTOP_CONF"
    t 60 systemctl daemon-reload >/dev/null 2>&1
    t 120 systemctl stop "$UNIT" >/dev/null 2>&1
    printf 'STALE=1\n' >"$RUN_DIR/offline.env"
    start_unit start
    observe
    kind="$(envfile_kind)"
    rm -f "$UNIT_DIR/$NOSTOP_CONF"
    t 60 systemctl daemon-reload >/dev/null 2>&1
    if [[ "$OUTCOME" == refused && "$kind" == empty ]]; then
        pass stop-hook-refused "the gate itself emptied offline.env (the stop hook was out of the way and it held STALE=1 before the refused start)"
    else
        fail stop-hook-refused "offline.env is $kind after a refused start with the stop hook out of the way (start $OUTCOME); it held STALE=1 before"
    fi
    restore_resolver
    if wait_active "$RECOVER_WAIT"; then
        nr="$(unit_prop NRestarts)"
        line="$(t 30 journalctl -u "$UNIT" --since "@$mark" --no-pager -o short-unix 2>/dev/null | grep 'refusing the start' | tail -n 1 | cut -d' ' -f1)"
        up="$(date -d "$(unit_prop ActiveEnterTimestamp)" +%s 2>/dev/null)"
        delay="unknown"
        if [[ -n "$line" && "$up" =~ ^[0-9]+$ ]]; then delay="$((up - ${line%%.*}))s after the last refused attempt"; fi
        save_journal recovers "$mark"
        pass recovers "engine active by itself on retry NRestarts=${nr:-?}, $delay"
    else
        save_journal recovers "$mark"
        fail recovers "engine not active within ${RECOVER_WAIT}s of the resolver coming back (NRestarts=$(unit_prop NRestarts))"
    fi
    relink || true
}

check_unit_forces() {
    local id=unit-forces ok=0 line="" extra="" first
    ensure_complete
    mkdir -p "$UNIT_DIR"
    printf '[Service]\nEnvironment=HF_HUB_OFFLINE=1\n' >"$UNIT_DIR/$OPERATOR_CONF"
    t 60 systemctl daemon-reload >/dev/null 2>&1
    unlink_recorded || { fail "$id" "could not find the embedder snapshot's modules.json"; return 0; }
    scenario "$id" refused || ok=1
    first="forced start: predicted $S_PRED, start $OUTCOME"
    line="$(refusal_since "$MARK")"
    if [[ "$line" == *"the unit sets"* ]]; then extra="the gate's line says the unit forces it"; else ok=1; extra="the gate's line does not say the unit forces it"; fi
    relink || true
    if scenario "$id-complete" offline; then extra="$extra; with the snapshot whole: offline"; else ok=1; extra="$extra; with the snapshot whole: $(describe)"; fi
    rm -f "$UNIT_DIR/$OPERATOR_CONF"
    t 60 systemctl daemon-reload >/dev/null 2>&1
    verdict "$id" "$ok" "$first; $extra"
}

check_owner_mode() { # ID
    local id="${1:-owner-mode}" ok=0 dir file
    dir="$(stat -c '%U:%G %a' "$RUN_DIR" 2>/dev/null)"
    file="$(stat -c '%U:%G %a' "$RUN_DIR/offline.env" 2>/dev/null)"
    [[ "$dir" == "root:root 755" ]] || ok=1
    [[ "$file" == "$ACCOUNT:$ACCOUNT 600" ]] || ok=1
    verdict "$id" "$ok" "directory ${dir:-missing}, offline.env ${file:-missing} (want root:root 755 and $ACCOUNT:$ACCOUNT 600)"
}

# as_account CMD...: run as the engine's account, under a deadline; prints the
# first line of whatever it said on stderr.
as_account() {
    t 30 runuser -u "$ACCOUNT" -- "$@" 2>&1 >/dev/null | head -n 1 | cut -c1-60
    return "${PIPESTATUS[0]}"
}

check_account_cannot() {
    local id=account-cannot ok=0 notes="" dir f before after tmp
    f="$RUN_DIR/offline.env"
    before="$(stat -c %i "$f" 2>/dev/null)"
    tmp="$(mktemp -d)"
    chown "$ACCOUNT:" "$tmp"
    refused() { # LABEL CMD...: the command must fail
        local label="$1"
        shift
        if as_account "$@" >/dev/null; then
            ok=1
            notes="$notes $label allowed;"
        else
            notes="$notes $label refused;"
        fi
    }
    refused touch touch "$RUN_DIR/proof-new"
    [[ -e "$RUN_DIR/proof-new" ]] && { ok=1; notes="$notes touch left a file;"; rm -f "$RUN_DIR/proof-new"; }
    refused ln ln -s /etc/hostname "$RUN_DIR/proof-link"
    [[ -L "$RUN_DIR/proof-link" ]] && { ok=1; notes="$notes ln left a link;"; rm -f "$RUN_DIR/proof-link"; }
    refused mv-away mv "$f" "$RUN_DIR/proof-x"
    [[ -e "$RUN_DIR/proof-x" ]] && { ok=1; notes="$notes mv moved offline.env away;"; mv -f "$RUN_DIR/proof-x" "$f"; }
    t 30 runuser -u "$ACCOUNT" -- sh -c 'printf "other\n" > "$1"' sh "$tmp/other" >/dev/null 2>&1
    refused rename-over mv -f "$tmp/other" "$f"
    refused unlink rm -f "$f"
    after="$(stat -c %i "$f" 2>/dev/null)"
    if [[ -z "$after" || "$after" != "$before" ]]; then ok=1; notes="$notes offline.env was replaced or removed;"; fi
    if t 30 runuser -u "$ACCOUNT" -- sh -c 'printf "X=1\n" > "$1"' sh "$f" >/dev/null 2>&1 \
        && [[ "$(cat "$f" 2>/dev/null)" == "X=1" ]]; then
        notes="$notes can write content;"
    else
        ok=1
        notes="$notes cannot write content;"
    fi
    t 30 runuser -u "$ACCOUNT" -- sh -c ': > "$1"' sh "$f" >/dev/null 2>&1
    [[ -z "$(cat "$f" 2>/dev/null)" ]] || { ok=1; notes="$notes could not empty it again;"; }
    rm -rf "$tmp"
    dir="$(stat -c '%U:%G %a' "$RUN_DIR" 2>/dev/null)"
    verdict "$id" "$ok" "as $ACCOUNT in $dir:$notes"
}

check_stop_hook_clean() {
    local id=stop-hook-clean ok=0 extra=""
    ensure_complete
    scenario "$id" offline || ok=1
    t 120 systemctl stop "$UNIT" >/dev/null 2>&1
    if [[ "$(envfile_kind)" == empty ]]; then extra="offline.env empty after the stop"; else ok=1; extra="offline.env is $(envfile_kind) after the stop"; fi
    start_unit start
    if wait_active "$START_WAIT"; then extra="$extra; started again"; else ok=1; extra="$extra; did not start again"; fi
    verdict "$id" "$ok" "$extra; $(describe)"
}

check_leftover() {
    local id=leftover ok=0 notes="" before after entries mark
    t 120 systemctl stop "$UNIT" >/dev/null 2>&1
    before="$(sha256sum "$HOSTNAME_FILE" 2>/dev/null | cut -d' ' -f1)"
    rm -rf "$RUN_DIR"
    mkdir -p "$RUN_DIR"
    : >"$RUN_DIR/stray-file"
    ln -s "$HOSTNAME_FILE" "$RUN_DIR/stray-link"
    mkfifo "$RUN_DIR/stray-fifo"
    mkdir "$RUN_DIR/stray-dir"
    chown -R "$ACCOUNT:" "$RUN_DIR"
    chown -h "$ACCOUNT:" "$RUN_DIR/stray-link"
    mark="$(now)"
    t 180 "$HAL0" doctor wrappers --fix >"$PROOF_DIR/$id.fix.txt" 2>&1
    notes="fix exit $?;"
    [[ "$(stat -c '%U:%G %a' "$RUN_DIR" 2>/dev/null)" == "root:root 755" ]] || { ok=1; notes="$notes directory not root:root 755;"; }
    entries="$(t 20 find "$RUN_DIR" -mindepth 1 -maxdepth 1 -printf '%f\n' 2>/dev/null | sort | tr '\n' ' ')"
    [[ "$entries" == "offline.env " ]] || { ok=1; notes="$notes directory holds: ${entries:-nothing};"; }
    after="$(sha256sum "$HOSTNAME_FILE" 2>/dev/null | cut -d' ' -f1)"
    [[ -n "$before" && "$before" == "$after" ]] || { ok=1; notes="$notes the hostname file changed;"; }
    start_unit start
    wait_active "$START_WAIT" || { ok=1; notes="$notes engine did not start;"; }
    save_journal "$id" "$mark"
    verdict "$id" "$ok" "simulated by hand (an account-owned directory with a file, a link, a FIFO and a directory, not a real fault):$notes"
}

check_gate_removed() {
    local id=gate-removed ok=0 notes="" st doc
    ensure_complete
    mkdir -p "$PROOF_DIR"
    mv -f "$GATE" "$PROOF_DIR/gate.aside" || { fail "$id" "could not move the gate aside"; return 0; }
    scenario "$id" online || ok=1
    st="$(t 90 "$HAL0" memory status 2>&1)"
    doc="$(t 180 "$HAL0" doctor all 2>&1)"
    # the product's own words (offline_start.py, _GATE_MISSING): "gate not installed:",
    # looked for exactly, in each output on its own
    if grep -qF 'gate not installed' <<<"$st"; then notes="$notes status says gate not installed;"; else ok=1; notes="$notes status does not say gate not installed;"; fi
    if grep -qF 'gate not installed' <<<"$doc"; then notes="$notes doctor says gate not installed;"; else ok=1; notes="$notes doctor does not say gate not installed;"; fi
    t 180 "$HAL0" doctor wrappers --fix >"$PROOF_DIR/$id.fix.txt" 2>&1
    if [[ -e "$GATE" ]]; then
        notes="$notes doctor wrappers --fix put the gate back;"
        rm -f "$PROOF_DIR/gate.aside"
    else
        ok=1
        notes="$notes doctor wrappers --fix did not put the gate back;"
        mv -f "$PROOF_DIR/gate.aside" "$GATE"
    fi
    verdict "$id" "$ok" "$notes $(describe)"
}

check_missing_dir() {
    local id=missing-dir ok=0 notes="" st mark how
    t 120 systemctl stop "$UNIT" >/dev/null 2>&1
    rm -rf "$RUN_DIR"
    capture "$id" before
    S_PRED="$(predicted "$PROOF_DIR/$id.report-before.json")"
    start_unit start
    mark="$MARK"
    observe
    [[ "$OUTCOME" == refused ]] || { ok=1; notes="start $OUTCOME (want refused);"; }
    st="$(t 90 "$HAL0" memory status 2>&1)"
    if ! { grep -q "$RUN_DIR" <<<"$st" && grep -q 'doctor wrappers --fix' <<<"$st"; }; then
        st="$(t 90 "$HAL0" memory offline-check 2>&1)"
        how="offline-check"
    else
        how="status"
    fi
    if grep -q "$RUN_DIR" <<<"$st" && grep -q 'doctor wrappers --fix' <<<"$st"; then
        notes="$notes $how names the directory and the fix command;"
    else
        ok=1
        notes="$notes neither status nor offline-check names the directory and the fix command;"
    fi
    t 180 "$HAL0" doctor wrappers --fix >"$PROOF_DIR/$id.fix.txt" 2>&1
    if wait_active "$RECOVER_WAIT"; then
        notes="$notes after the fix the engine came up by itself;"
    else
        start_unit restart
        if wait_active "$START_WAIT"; then notes="$notes after the fix the engine came up only on a manual restart;"; else ok=1; notes="$notes the engine did not come up after the fix;"; fi
    fi
    capture "$id" after
    save_journal "$id" "$mark"
    S_AFTER="$(report_state "$PROOF_DIR/$id.report-after.json")"
    # the report before the start must have foretold the refusal, like every other check
    [[ "$S_PRED" == refused ]] || { ok=1; notes="$notes the report did not predict a refusal;"; }
    verdict "$id" "$ok" "predicted $S_PRED before, after-report $S_AFTER;$notes"
}

# attempt_times MARK: the epoch seconds of every refused start since MARK, one per line.
attempt_times() {
    t 60 journalctl -u "$UNIT" --since "@$1" --no-pager -o short-unix 2>/dev/null \
        | grep 'refusing the start' | cut -d' ' -f1 | cut -d. -f1
}

# wait_attempts MARK N BOUND: wait until N refused starts since MARK, or BOUND seconds.
wait_attempts() {
    local until
    until=$(($(now) + $3))
    while (($(now) < until)); do
        (($(attempt_times "$1" | grep -c .) >= $2)) && return 0
        nap "$POLL"
    done
    return 1
}

check_backoff() {
    local id=backoff ok=0 mark m2 m3 lines until max=0 d prev="" i n x first="-" up=1 npre why1 why2 why3 rec
    local -a times=() all=() gaps=() p2=()
    ensure_complete
    unlink_recorded || { fail "$id" "could not find the embedder snapshot's modules.json"; return 0; }
    if ! cut_network; then
        fail "$id" "$(no_cut_reason)"
        relink || true
        return 0
    fi
    capture "$id" before
    S_PRED="$(predicted "$PROOF_DIR/$id.report-before.json")"
    start_unit restart
    mark="$MARK"
    until=$((mark + BACKOFF_OBSERVE))
    while (($(now) < until)); do
        nap "$POLL"
    done
    # the first window: the delays must step up from the bottom to the ceiling
    mapfile -t times < <(attempt_times "$mark")
    n="${#times[@]}"
    lines="$(t 60 journalctl -u "$UNIT" --since "@$mark" --no-pager -o short-iso 2>/dev/null | grep -c .)"
    for x in "${times[@]}"; do
        if [[ -n "$prev" ]]; then
            d=$((x - prev))
            gaps+=("$d")
            ((d > max)) && max="$d"
        fi
        prev="$x"
    done
    [[ "${#gaps[@]}" -eq 0 ]] || first="${gaps[0]}"
    for ((i = 1; i < ${#gaps[@]}; i++)); do
        ((gaps[i] >= gaps[i - 1] - 2)) || up=0
    done
    # (at least three attempts is implied by the two checks below: a first delay under
    # 100 s and a longest delay of 240 s or more need two different gaps, so three attempts)
    ((up == 1)) || ok=1
    [[ "$first" =~ ^[0-9]+$ ]] && ((first < 100)) || ok=1
    ((max >= 240 && max <= 360)) || ok=1
    why1="first delay ${first}s, longest delay ${max}s, $([[ "$up" == 1 ]] && echo stepped up || echo did not step up)"
    # a manual restart: one attempt at once, then (what the unit's source predicts) the
    # delays go on at the ceiling; what was seen is recorded either way
    sleep 1
    m2="$(now)"
    t 220 systemctl restart "$UNIT" >/dev/null 2>&1
    why2="after a manual restart: "
    if [[ -z "$(refusal_since "$m2")" ]]; then
        ok=1
        why2="after a manual restart: no attempt at once;"
    fi
    if wait_attempts "$m2" 3 "$BACKOFF_STEP_WAIT"; then
        mapfile -t p2 < <(attempt_times "$m2")
        d=$((p2[1] - p2[0]))
        i=$((p2[2] - p2[1]))
        why2="$why2$d,$i"
        ((d >= 240 && i >= 240)) || { ok=1; why2="$why2 (not the ceiling)"; }
    else
        ok=1
        why2="${why2}a wait timed out"
    fi
    # reset-failed: the next delay after the attempt already waiting is the bottom's
    sleep 1
    m3="$(now)"
    t 30 systemctl reset-failed "$UNIT" >/dev/null 2>&1
    why3="after reset-failed "
    if wait_attempts "$m3" 2 "$BACKOFF_STEP_WAIT"; then
        # the first two attempts since the command: the one already waiting, then the next
        mapfile -t p2 < <(attempt_times "$m3")
        mapfile -t all < <(attempt_times "$mark")
        npre=0
        for ((i = 0; i < ${#all[@]}; i++)); do
            [[ "${all[i]}" == "${p2[0]}" ]] && { npre=$i; break; }
        done
        d=$((npre > 0 ? all[npre] - all[npre - 1] : 0))
        i=$((p2[1] - p2[0]))
        if ((i <= 20)); then
            why3="${why3}restarted from the bottom: $d,$i"
        else
            ok=1
            why3="${why3}did not restart from the bottom: $d,$i"
        fi
    else
        ok=1
        why3="${why3}a wait timed out"
    fi
    {
        printf 'index\tepoch\tdelay_s\n'
        prev=""
        i=0
        for x in "${all[@]}"; do
            i=$((i + 1))
            printf '%s\t%s\t%s\n' "$i" "$x" "$([[ -n "$prev" ]] && echo $((x - prev)) || echo -)"
            prev="$x"
        done
    } >"$PROOF_DIR/backoff.tsv"
    save_journal "$id" "$mark"
    restore_resolver
    relink || true
    rec=""
    wait_active "$RECOVER_WAIT" || { ok=1; rec="engine did not recover; "; }
    capture "$id" after
    [[ "$S_PRED" == refused ]] || ok=1
    verdict "$id" "$ok" "${rec}predicted $S_PRED; $n refused starts, $lines journal lines in ${BACKOFF_OBSERVE}s; $why1; $why2; $why3"
}

# ── part B ───────────────────────────────────────────────────────────────────

check_complete_boot() {
    local id=complete-boot ok=0 want prior="$PROOF_DIR/complete-boot.report-before.json"
    if ! wait_active "$RECOVER_WAIT"; then
        capture "$id" after
        fail "$id" "the engine was not active ${RECOVER_WAIT}s after the boot (state $(unit_state))"
        return 0
    fi
    want="$(predicted "$prior")"
    capture "$id" after
    find_snapshot "$PROOF_DIR/$id.report-after.json" || true
    case "$(envfile_kind)" in offline) S_PRED="offline" ;; empty) S_PRED="online" ;; *) S_PRED="unknown" ;; esac
    [[ "$want" == offline && "$S_PRED" == "$want" ]] || ok=1
    after_agrees "$PROOF_DIR/$id.report-after.json" || ok=1
    # the engine started on its own at boot: its journal since the boot is the window
    engine_offline_proof boot || ok=1
    verdict "$id" "$ok" "$PROOF_WHY; predicted $want before the reboot, the engine came up $S_PRED, after-report $(report_state "$PROOF_DIR/$id.report-after.json")"
}

# queue_read: prints "DEPTH OLDEST" (pending or running retain-type operations and
# the age of the oldest in seconds, - when unknown); fails when the queue cannot
# be read. The same reading as the harness's memory probe.
queue_read() {
    local out
    out="$(t 40 "$HAL0" memory ops list --json 2>/dev/null)" || return 1
    printf '%s' "$out" | t 20 "$PY" -I -c '
import json, sys
from datetime import datetime, timezone
try:
    ops = json.load(sys.stdin)["operations"]
    live = ("pending", "processing", "claimed")
    now = datetime.now(timezone.utc)
    depth, oldest = 0, -1
    for op in ops:
        if str(op.get("status")).lower() not in live or "retain" not in str(op.get("task_type")).lower():
            continue
        depth += 1
        try:
            when = datetime.fromisoformat(str(op.get("created_at")).replace("Z", "+00:00"))
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            oldest = max(oldest, int((now - when).total_seconds()), 0)
        except Exception:
            pass
    print(depth, oldest if oldest >= 0 else "-")
except Exception:
    sys.exit(1)
' 2>/dev/null
}

# drain_wait: wait (DRAIN_WAIT) for the memory queue to hold no retain in two
# reads in a row. DRAIN_DEPTH and DRAIN_AGE say what the last reading was.
DRAIN_DEPTH="?" DRAIN_AGE="?"
drain_wait() {
    local until clean=0 reading
    until=$(($(now) + DRAIN_WAIT))
    while :; do
        if reading="$(queue_read)"; then
            read -r DRAIN_DEPTH DRAIN_AGE <<<"$reading"
            if [[ "$DRAIN_DEPTH" == 0 ]]; then clean=$((clean + 1)); else clean=0; fi
        else
            clean=0
        fi
        ((clean >= 2)) && return 0
        (($(now) >= until)) && return 1
        nap "$POLL"
    done
}

check_switch() {
    local id=switch-refused-first ok=0 spid began until rc=0 notes="" refusals
    if ! drain_wait; then
        printf 'not run: queue not drained (age %s, depth %s)' "$DRAIN_AGE" "$DRAIN_DEPTH" >"$PROOF_DIR/drain-failed"
        fail "$id" "$(cat "$PROOF_DIR/drain-failed")"
        return 0
    fi
    rm -f "$PROOF_DIR/drain-failed"
    capture "$id" before
    S_PRED="$(predicted "$PROOF_DIR/$id.report-before.json")"
    MARK="$(now)"
    if ! cut_network; then
        fail "$id" "$(no_cut_reason)"
        return 0
    fi
    # Never --allow-pending: the queue is drained, and a switch must not run over
    # retains. The switch runs in a session of its own (setsid, so no signal sent to
    # this script's group reaches it by accident) with its own deadline; its pid is the
    # group recorded in BG_PID, ended on every way out (kill_background).
    setsid timeout --foreground -k 2 $((SWITCH_WAIT + 60)) "$HAL0" memory embedder switch "$SWITCH_MODEL" --apply --json \
        >"$PROOF_DIR/switch.out" 2>"$PROOF_DIR/switch.err" &
    spid=$!
    BG_PID="$spid"
    began="$MARK"
    until=$((began + SWITCH_WAIT))
    nap "$SWITCH_RESTORE_AFTER"
    restore_resolver
    while kill -0 "$spid" 2>/dev/null && (($(now) < until)); do
        nap "$POLL"
    done
    if kill -0 "$spid" 2>/dev/null; then
        kill_background
        ok=1
        notes="the switch was still running after ${SWITCH_WAIT}s and was stopped;"
    else
        wait "$spid" || rc=$?
        BG_PID=""
        [[ "$rc" == 0 ]] || { ok=1; notes="the switch exited $rc;"; }
    fi
    refusals="$(t 60 journalctl -u "$UNIT" --since "@$MARK" --no-pager -o cat 2>/dev/null | grep -c 'refusing the start')"
    ((${refusals:-0} >= 1)) || { ok=1; notes="$notes no start was refused during the cut;"; }
    save_journal "$id" "$MARK"
    capture "$id" after
    find_snapshot "$PROOF_DIR/$id.report-after.json" || true
    after_agrees "$PROOF_DIR/$id.report-after.json" || { ok=1; notes="$notes after-report $S_STATE disagrees with the files;"; }
    verdict "$id" "$ok" "$notes ${refusals:-0} starts refused during the cut, the switch took about $(($(now) - began))s, predicted $S_PRED before"
}

check_no_cst_offline() {
    local id=no-cst-offline ok=0
    if [[ -s "$PROOF_DIR/drain-failed" ]]; then
        fail "$id" "$(cat "$PROOF_DIR/drain-failed")"
        return 0
    fi
    capture setup before
    find_snapshot "$PROOF_DIR/setup.report-before.json" || true
    if ! cut_network; then
        fail "$id" "$(no_cut_reason)"
        return 0
    fi
    scenario "$id" offline || ok=1
    # still cut: an engine that retries the hub shows it here, not once the network is back
    engine_offline_proof "$MARK" || ok=1
    restore_resolver
    verdict "$id" "$ok" "$PROOF_WHY; $(describe)"
}

# ── evidence ─────────────────────────────────────────────────────────────────

# check_evidence_scan: before anything leaves the guest, every file this proof saved
# (the top of the proof directory) is scanned for token-shaped strings, which are
# replaced by <redacted> in place (the file's mode is kept): hf_ and sk- tokens, a
# Bearer credential, and the value of a key, token, secret or password setting that is
# 40 or more key characters. A plain revision in running text is left alone. PASS when
# every file was scanned (the count of replacements is the reason), FAIL naming the
# files that could not be read or rewritten.
check_evidence_scan() {
    local out replaced files bad
    out="$(t 120 "$PY" -I -c '
import os, re, stat, sys
pats = [
    (re.compile(r"hf_[A-Za-z0-9]{20,}"), "<redacted>"),
    (re.compile(r"sk-[A-Za-z0-9]{20,}"), "<redacted>"),
    (re.compile(r"(Bearer )[A-Za-z0-9._-]{16,}"), r"\1<redacted>"),
    (re.compile(r"((?:key|token|secret|password|passwd)[A-Za-z0-9_]*[\"\x27]?\s*[=:]\s*[\"\x27]?)[A-Za-z0-9+/_=-]{40,}", re.I), r"\1<redacted>"),
]
root = sys.argv[1]
replaced = files = 0
bad = []
for name in sorted(os.listdir(root)):
    path = os.path.join(root, name)
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            continue
        if st.st_size > 16 * 1024 * 1024:
            raise OSError("too large")
        with open(path, "rb") as fh:
            text = fh.read().decode("latin-1")
        n = 0
        for rx, sub in pats:
            text, k = rx.subn(sub, text)
            n += k
        if n:
            tmp = path + ".scan"
            with open(tmp, "wb") as fh:
                fh.write(text.encode("latin-1"))
            os.chmod(tmp, stat.S_IMODE(st.st_mode))
            os.replace(tmp, path)
            replaced += n
            files += 1
    except Exception:
        bad.append(name)
print(replaced, files, ",".join(bad) or "-")
' "$PROOF_DIR" 2>/dev/null)"
    read -r replaced files bad <<<"$out"
    if [[ ! "$replaced" =~ ^[0-9]+$ ]]; then
        fail evidence-scan "the scan did not run (no interpreter?)"
    elif [[ "$bad" != "-" ]]; then
        fail evidence-scan "could not scan: ${bad} (${replaced} replaced in ${files} files)"
    else
        pass evidence-scan "${replaced} replaced in ${files} files"
    fi
}

# ── running them ─────────────────────────────────────────────────────────────

run_only() {
    case "$1" in
        evidence-scan) check_evidence_scan ;;
        complete) check_complete ;;
        incomplete-online) check_incomplete_online ;;
        incomplete-offline) check_incomplete_offline ;;
        unit-forces) check_unit_forces ;;
        owner-mode) check_owner_mode owner-mode ;;
        account-cannot) check_account_cannot ;;
        stop-hook-clean) check_stop_hook_clean ;;
        leftover) check_leftover ;;
        gate-removed) check_gate_removed ;;
        missing-dir) check_missing_dir ;;
        backoff) check_backoff ;;
        owner-mode-boot) check_owner_mode owner-mode-boot ;;
        complete-boot) check_complete_boot ;;
        switch-refused-first) check_switch ;;
        no-cst-offline) check_no_cst_offline ;;
        *) echo "unknown check: $1" >&2; return 2 ;;
    esac
}

# UNIT_PID: the check being run, in a session (and so a process group) of its own.
UNIT_PID=""

# kill_unit_group: end the running check's whole group, the recorded pid's and
# nothing found by name: TERM (its trap restores what it changed), up to 6 s for it
# to go, then KILL.
kill_unit_group() {
    local n
    [[ -n "$UNIT_PID" ]] || return 0
    kill -TERM -- "-$UNIT_PID" 2>/dev/null
    for ((n = 0; n < 30; n++)); do
        kill -0 "$UNIT_PID" 2>/dev/null || break
        sleep 0.2
    done
    kill -KILL -- "-$UNIT_PID" 2>/dev/null
    UNIT_PID=""
    return 0
}

# run_unit NAME SECONDS ID...: one check in its own process group under its own
# deadline (when it runs out the group is ended, so a restart or a switch it started
# cannot run on into the next check); its PROOF lines are passed on, and an id it did
# not report is a FAIL. What it left undone (it was killed) is undone and reported.
run_unit() {
    local name="$1" secs="$2" id rc=0 out="$PROOF_DIR/$1.out" lines until
    shift 2
    [[ -z "${HAL0_PROOF_UNIT_TIMEOUT:-}" ]] || secs="$HAL0_PROOF_UNIT_TIMEOUT"
    setsid bash "$SELF" --only "$name" >"$out" 2>"$PROOF_DIR/$name.err" &
    UNIT_PID=$!
    until=$(($(now) + secs))
    while kill -0 "$UNIT_PID" 2>/dev/null && (($(now) < until)); do
        sleep 0.5
    done
    if kill -0 "$UNIT_PID" 2>/dev/null; then
        kill_unit_group
        rc=124
    else
        wait "$UNIT_PID" || rc=$?
        UNIT_PID=""
    fi
    lines="$(grep '^PROOF ' "$out" 2>/dev/null)"
    [[ -z "$lines" ]] || printf '%s\n' "$lines"
    for id in "$@"; do
        grep -q "^PROOF $id " <<<"$lines" || fail "$id" "check did not report (it ended with exit $rc)"
    done
    report_leftovers "cleanup-$name" "the check was cut off"
}

# part_b_budget: the seconds part B can take, from the bounds it waits on (so it follows
# the HAL0_PROOF_* overrides): the engine's start after the boot and its /health
# (RECOVER_WAIT, HEALTH_WAIT), the queue drain and the embedder switch with its own
# 60 s of slack (DRAIN_WAIT, SWITCH_WAIT), the last cut start and its /health (START_WAIT,
# HEALTH_WAIT), and PART_B_FIXED for the five report captures (90 s each) and the two short
# checks. The harness adds the reboot's own bounds. Never more than the 6 digits the
# harness reads.
PART_B_FIXED=600
part_b_budget() {
    local n=$((RECOVER_WAIT + HEALTH_WAIT + DRAIN_WAIT + SWITCH_WAIT + 60 + START_WAIT + HEALTH_WAIT + PART_B_FIXED))
    echo $((n > 999999 ? 999999 : n))
}

part_a() {
    run_unit complete 900 complete
    run_unit incomplete-online 900 incomplete-online
    run_unit incomplete-offline 1500 incomplete-offline stop-hook-refused recovers
    run_unit unit-forces 1500 unit-forces
    run_unit owner-mode 120 owner-mode
    run_unit account-cannot 300 account-cannot
    run_unit stop-hook-clean 900 stop-hook-clean
    run_unit leftover 900 leftover
    run_unit gate-removed 1200 gate-removed
    run_unit missing-dir 1500 missing-dir
    run_unit backoff 4800 backoff
    run_unit evidence-scan 300 evidence-scan
    # the prediction the boot is judged against: a whole snapshot, the network on
    capture complete-boot before
    printf 'PROOF-REBOOT-REQUEST %s\n' "$(part_b_budget)"
}

part_b() {
    run_unit owner-mode-boot 120 owner-mode-boot
    run_unit complete-boot 900 complete-boot
    run_unit switch-refused-first 4800 switch-refused-first
    run_unit no-cst-offline 900 no-cst-offline
    run_unit evidence-scan 300 evidence-scan
}

# entry_signals: one line saying which of INT, HUP and TERM were ignored when this
# run started (an ignored signal stays ignored and cannot be trapped). TERM ignored
# is a FAIL: no check that cuts the resolver will do so (see cut_network).
entry_signals() {
    if [[ "$ENTRY_IGNORED" == *TERM* ]]; then
        fail entry-signals "TERM is ignored on entry (${ENTRY_IGNORED}): no cut is made in this run"
    else
        pass entry-signals "ignored on entry: ${ENTRY_IGNORED}"
    fi
}

main() {
    # before any trap is set: a signal ignored on entry cannot be trapped afterwards
    ENTRY_IGNORED="$(ignored_on_entry)"
    trap cleanup EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    trap 'exit 129' HUP
    mkdir -p "$PROOF_DIR"
    if ! resolve_hal0; then
        fail setup "hal0 was not found in the guest"
        return 0
    fi
    if [[ "${1:-}" == "--only" ]]; then
        save_resolver
        run_only "${2:-}"
        return $?
    fi
    entry_signals
    # a start on what a run that was killed left behind: undo it, and say what
    report_leftovers startup-cleanup "a run that was killed left changes"
    save_resolver
    if [[ "${1:-}" == "--after-reboot" ]]; then
        part_b
    else
        part_a
    fi
    return 0
}

# run as a script, not when a test sources it for one of the functions
if [[ "${BASH_SOURCE[0]:-}" == "$0" ]]; then main "$@"; fi
