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
# PROOF-REBOOT-REQUEST (the harness reboots the container once, if it was
# allowed to, and runs this script again with --after-reboot, which runs part B):
#
#   complete, incomplete-online, incomplete-offline (+ stop-hook-refused, recovers),
#   unit-forces, owner-mode, account-cannot, stop-hook-clean, leftover,
#   gate-removed, missing-dir, backoff
#   part B: owner-mode-boot, complete-boot, switch-refused-first, no-cst-offline
#
# A check passes only if what `hal0 memory offline-check` predicted before a
# restart (offline, online or refused) equals what the start did, and the report
# after it agrees with the state seen (a complete snapshot reads as offline, an
# incomplete one as online or refused). Every check runs even if an earlier one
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
CUT_ADDRESS="127.0.0.9"
POLL="${HAL0_PROOF_POLL:-5}"
START_WAIT="${HAL0_PROOF_START_WAIT:-180}"
RECOVER_WAIT="${HAL0_PROOF_RECOVER_WAIT:-360}"
BACKOFF_OBSERVE="${HAL0_PROOF_BACKOFF_OBSERVE:-1200}"
BACKOFF_STEP_WAIT="${HAL0_PROOF_BACKOFF_STEP_WAIT:-700}"
DRAIN_WAIT="${HAL0_PROOF_DRAIN_WAIT:-1200}"
SWITCH_WAIT="${HAL0_PROOF_SWITCH_WAIT:-2400}"
SWITCH_RESTORE_AFTER="${HAL0_PROOF_SWITCH_RESTORE_AFTER:-20}"
SWITCH_MODEL="intfloat/e5-small-v2"
JOURNAL_CAP=400000

HAL0="" PY=""
EMB_REPO="" EMB_REV="" HF_HOME_DIR="" SNAP_LINK="" SAVED_TARGET=""
MARK=0 OUTCOME="" DETAIL="" S_PRED="" S_STATE="" S_AFTER=""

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

# emit ID PASS|FAIL REASON...: one result line; the reason is printable ASCII,
# one line, at most 180 characters, never empty.
emit() {
    local id="$1" res="$2" why
    shift 2
    why="$(printf '%s' "$*" | LC_ALL=C tr -c '\40-\176' ' ' | cut -c1-180)"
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

# save_resolver: keep the original once per run, never a cut one.
save_resolver() {
    mkdir -p "$PROOF_DIR"
    if grep -q "$CUT_ADDRESS" "$RESOLV" 2>/dev/null; then return 0; fi
    rm -f "$RESOLV_SAVED" "$RESOLV_LINK"
    if [[ -L "$RESOLV" ]]; then
        readlink "$RESOLV" >"$RESOLV_LINK"
    elif [[ -e "$RESOLV" ]]; then
        cp -p "$RESOLV" "$RESOLV_SAVED"
    fi
}

cut_network() {
    save_resolver
    rm -f "$RESOLV"
    printf 'nameserver %s\n' "$CUT_ADDRESS" >"$RESOLV"
}

restore_resolver() {
    if [[ -s "$RESOLV_LINK" ]]; then
        rm -f "$RESOLV"
        ln -s "$(cat "$RESOLV_LINK")" "$RESOLV"
    elif [[ -e "$RESOLV_SAVED" ]]; then
        rm -f "$RESOLV"
        cp -p "$RESOLV_SAVED" "$RESOLV"
    fi
    return 0
}

# ── cleanup on every way out ─────────────────────────────────────────────────

cleanup() {
    restore_resolver
    if [[ -e "$UNIT_DIR/$OPERATOR_CONF" ]]; then
        rm -f "$UNIT_DIR/$OPERATOR_CONF"
        t 60 systemctl daemon-reload >/dev/null 2>&1
    fi
    if [[ ! -e "$GATE" && -e "$PROOF_DIR/gate.aside" ]]; then
        mv -f "$PROOF_DIR/gate.aside" "$GATE" 2>/dev/null
    fi
    return 0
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
    "$PY" -I -c 'import json, sys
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
    EMB_REPO="" EMB_REV="" HF_HOME_DIR="" SNAP_LINK=""
    line="$("$PY" -I -c 'import json, sys
try:
    m = json.load(open(sys.argv[1]))["models"][0]
    print(m["repo"], m["revision"])
except Exception:
    pass' "$1" 2>/dev/null)"
    read -r EMB_REPO EMB_REV <<<"$line"
    env="$(t 20 systemctl show "$UNIT" -p Environment --value 2>/dev/null)"
    for line in $env; do
        case "$line" in HF_HOME=*) HF_HOME_DIR="${line#HF_HOME=}" ;; esac
    done
    if [[ -z "$HF_HOME_DIR" ]]; then
        HF_HOME_DIR="$(find /var/lib/hal0 -maxdepth 8 -type d -name 'models--*' 2>/dev/null | head -n 1)"
        HF_HOME_DIR="${HF_HOME_DIR%/hub/*}"
    fi
    if [[ -n "$EMB_REPO" && -n "$EMB_REV" && -n "$HF_HOME_DIR" ]]; then
        SNAP_LINK="$HF_HOME_DIR/hub/models--${EMB_REPO//\//--}/snapshots/$EMB_REV/modules.json"
    fi
    [[ -n "$SNAP_LINK" ]]
}

# snapshot_complete: the embedder's modules.json link is there.
snapshot_complete() { [[ -n "$SNAP_LINK" && ( -L "$SNAP_LINK" || -e "$SNAP_LINK" ) ]]; }

# unlink_recorded: remove the snapshot's modules.json link, remembering its target.
unlink_recorded() {
    [[ -n "$SNAP_LINK" ]] || return 1
    if [[ -L "$SNAP_LINK" ]]; then SAVED_TARGET="$(readlink "$SNAP_LINK")"; fi
    rm -f "$SNAP_LINK"
}

# relink: put the link back (the engine's account owns the cache).
relink() {
    [[ -n "$SNAP_LINK" && -n "$SAVED_TARGET" ]] || return 1
    [[ -e "$SNAP_LINK" || -L "$SNAP_LINK" ]] || ln -s "$SAVED_TARGET" "$SNAP_LINK"
    chown -h "$ACCOUNT:" "$SNAP_LINK" 2>/dev/null
    return 0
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
            DETAIL="not active (${st:-unknown}); ${line:0:70}"
            return 0
        fi
        sleep "$POLL"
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
    if [[ -z "$SNAP_LINK" ]]; then return 0; fi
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
    after_agrees "$PROOF_DIR/$id.report-after.json" || { ok=1; S_AFTER="$S_AFTER disagrees with the files"; }
    [[ "$S_PRED" == "$expect" ]] || ok=1
    [[ "$OUTCOME" == "$expect" ]] || ok=1
    return "$ok"
}

describe() { printf 'predicted %s, start %s (%s), %s' "$S_PRED" "$OUTCOME" "$DETAIL" "$S_AFTER"; }

# ensure_complete: the snapshot is whole again (a link this run removed is put back).
ensure_complete() {
    capture setup before
    find_snapshot "$PROOF_DIR/setup.report-before.json" || true
    snapshot_complete || relink || true
}

# wait_active SECONDS: true when the unit is active within the bound.
wait_active() {
    local until
    until=$(($(now) + $1))
    while (($(now) <= until)); do
        [[ "$(unit_state)" == active ]] && return 0
        sleep "$POLL"
    done
    return 1
}

# ── the checks ───────────────────────────────────────────────────────────────

check_complete() {
    local id=complete ok=0 pid environ="" extra=""
    ensure_complete
    scenario "$id" offline || ok=1
    pid="$(unit_prop MainPID)"
    if [[ "$pid" =~ ^[1-9][0-9]*$ ]]; then environ="$(tr '\0' '\n' <"$PROC/$pid/environ" 2>/dev/null)"; fi
    if grep -qx 'HF_HUB_OFFLINE=1' <<<"$environ" && grep -qx 'TRANSFORMERS_OFFLINE=1' <<<"$environ"; then
        extra="engine environ has both"
    else
        ok=1
        extra="engine environ lacks the offline variables (pid ${pid:-none})"
    fi
    if health_ok; then extra="$extra, /health ok"; else ok=1; extra="$extra, /health not ok"; fi
    verdict "$id" "$ok" "$extra; $(describe)"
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
    local id=incomplete-offline ok=0 mark first extra line nr delay up
    ensure_complete
    unlink_recorded || { fail "$id" "could not find the embedder snapshot's modules.json"; return 0; }
    cut_network
    scenario "$id" refused || ok=1
    mark="$MARK"
    first="$(refusal_since "$mark")"
    if [[ "$first" == *modules.json* ]]; then extra="the gate's line names modules.json"; else ok=1; extra="the gate's line does not name modules.json"; fi
    verdict "$id" "$ok" "$extra; $(describe)"
    # the refused start still emptied the runtime file
    if [[ "$(envfile_kind)" == empty ]]; then
        pass stop-hook-refused "offline.env is empty after the refused start"
    else
        fail stop-hook-refused "offline.env is $(envfile_kind) after the refused start"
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
    local id=unit-forces ok=0 line="" extra=""
    ensure_complete
    mkdir -p "$UNIT_DIR"
    printf '[Service]\nEnvironment=HF_HUB_OFFLINE=1\n' >"$UNIT_DIR/$OPERATOR_CONF"
    t 60 systemctl daemon-reload >/dev/null 2>&1
    unlink_recorded || { fail "$id" "could not find the embedder snapshot's modules.json"; return 0; }
    scenario "$id" refused || ok=1
    line="$(refusal_since "$MARK")"
    if [[ "$line" == *"the unit sets"* ]]; then extra="the gate's line says the unit forces it"; else ok=1; extra="the gate's line does not say the unit forces it"; fi
    relink || true
    if scenario "$id-complete" offline; then extra="$extra; with the snapshot whole: offline"; else ok=1; extra="$extra; with the snapshot whole: $(describe)"; fi
    rm -f "$UNIT_DIR/$OPERATOR_CONF"
    t 60 systemctl daemon-reload >/dev/null 2>&1
    verdict "$id" "$ok" "$S_PRED/$OUTCOME; $extra"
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
    [[ -e "$RUN_DIR/proof-new" ]] && { ok=1; rm -f "$RUN_DIR/proof-new"; }
    refused ln ln -s /etc/hostname "$RUN_DIR/proof-link"
    [[ -L "$RUN_DIR/proof-link" ]] && { ok=1; rm -f "$RUN_DIR/proof-link"; }
    refused mv-away mv "$f" "$RUN_DIR/proof-x"
    [[ -e "$RUN_DIR/proof-x" ]] && { ok=1; mv -f "$RUN_DIR/proof-x" "$f"; }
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
    before="$(sha256sum /etc/hostname 2>/dev/null | cut -d' ' -f1)"
    rm -rf "$RUN_DIR"
    mkdir -p "$RUN_DIR"
    : >"$RUN_DIR/stray-file"
    ln -s /etc/hostname "$RUN_DIR/stray-link"
    mkfifo "$RUN_DIR/stray-fifo"
    mkdir "$RUN_DIR/stray-dir"
    chown -R "$ACCOUNT:" "$RUN_DIR"
    chown -h "$ACCOUNT:" "$RUN_DIR/stray-link"
    mark="$(now)"
    t 180 "$HAL0" doctor wrappers --fix >"$PROOF_DIR/$id.fix.txt" 2>&1
    notes="fix exit $?;"
    [[ "$(stat -c '%U:%G %a' "$RUN_DIR" 2>/dev/null)" == "root:root 755" ]] || { ok=1; notes="$notes directory not root:root 755;"; }
    entries="$(find "$RUN_DIR" -mindepth 1 -maxdepth 1 -printf '%f\n' 2>/dev/null | sort | tr '\n' ' ')"
    [[ "$entries" == "offline.env " ]] || { ok=1; notes="$notes directory holds: ${entries:-nothing};"; }
    after="$(sha256sum /etc/hostname 2>/dev/null | cut -d' ' -f1)"
    [[ -n "$before" && "$before" == "$after" ]] || { ok=1; notes="$notes /etc/hostname changed;"; }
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
    if grep -qi 'not installed' <<<"$st"; then notes="$notes status says not installed;"; else ok=1; notes="$notes status does not say not installed;"; fi
    if grep -qi 'not installed' <<<"$doc"; then notes="$notes doctor says not installed;"; else ok=1; notes="$notes doctor does not say not installed;"; fi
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
    [[ "$S_PRED" == unknown ]] && { ok=1; notes="$notes the report before was unreadable;"; }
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
        sleep "$POLL"
    done
    return 1
}

# deltas_after MARK TIMES...: the first two delays between consecutive attempts
# that end at or after MARK (the delay from the last attempt before it counts), as
# a comma list.
deltas_after() {
    local mark="$1" prev="" out="" x n=0
    shift
    for x in "$@"; do
        if [[ -n "$prev" && "$x" -ge "$mark" && "$n" -lt 2 ]]; then
            out="$out${out:+,}$((x - prev))"
            n=$((n + 1))
        fi
        prev="$x"
    done
    echo "${out:-none}"
}

check_backoff() {
    local id=backoff ok=0 mark m2 m3 lines until max=0 d prev="" i n x
    local -a times=()
    ensure_complete
    unlink_recorded || { fail "$id" "could not find the embedder snapshot's modules.json"; return 0; }
    cut_network
    capture "$id" before
    S_PRED="$(predicted "$PROOF_DIR/$id.report-before.json")"
    start_unit restart
    mark="$MARK"
    until=$((mark + BACKOFF_OBSERVE))
    while (($(now) < until)); do
        sleep "$POLL"
    done
    mapfile -t times < <(attempt_times "$mark")
    n="${#times[@]}"
    lines="$(t 60 journalctl -u "$UNIT" --since "@$mark" --no-pager -o short-iso 2>/dev/null | grep -c .)"
    for x in "${times[@]}"; do
        if [[ -n "$prev" ]]; then
            d=$((x - prev))
            ((d > max)) && max="$d"
        fi
        prev="$x"
    done
    sleep 1
    m2="$(now)"
    t 220 systemctl restart "$UNIT" >/dev/null 2>&1
    wait_attempts "$m2" 3 "$BACKOFF_STEP_WAIT"
    sleep 1
    m3="$(now)"
    t 30 systemctl reset-failed "$UNIT" >/dev/null 2>&1
    wait_attempts "$m3" 2 "$BACKOFF_STEP_WAIT"
    mapfile -t times < <(attempt_times "$mark")
    {
        printf 'index\tepoch\tdelay_s\n'
        prev=""
        i=0
        for x in "${times[@]}"; do
            i=$((i + 1))
            printf '%s\t%s\t%s\n' "$i" "$x" "$([[ -n "$prev" ]] && echo $((x - prev)) || echo -)"
            prev="$x"
        done
    } >"$PROOF_DIR/backoff.tsv"
    save_journal "$id" "$mark"
    restore_resolver
    relink || true
    wait_active "$RECOVER_WAIT" || { ok=1; }
    capture "$id" after
    [[ "$S_PRED" == refused ]] || ok=1
    ((n >= 3)) || ok=1
    ((max >= 240 && max <= 360)) || ok=1
    verdict "$id" "$ok" "predicted $S_PRED; $n refused starts and $lines journal lines in ${BACKOFF_OBSERVE}s; longest delay ${max}s; after a manual restart: $(deltas_after "$m2" "${times[@]}"); after reset-failed: $(deltas_after "$m3" "${times[@]}"); recovered: $(unit_state)"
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
    verdict "$id" "$ok" "predicted $want before the reboot, the engine came up $S_PRED, after-report $(report_state "$PROOF_DIR/$id.report-after.json")"
}

# queue_read: prints "DEPTH OLDEST" (pending or running retain-type operations and
# the age of the oldest in seconds, - when unknown); fails when the queue cannot
# be read. The same reading as the harness's memory probe.
queue_read() {
    local out
    out="$(t 40 "$HAL0" memory ops list --json 2>/dev/null)" || return 1
    printf '%s' "$out" | "$PY" -I -c '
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
        sleep "$POLL"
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
    cut_network
    # never --allow-pending: the queue is drained, and a switch must not run over retains
    "$HAL0" memory embedder switch "$SWITCH_MODEL" --apply --json >"$PROOF_DIR/switch.out" 2>"$PROOF_DIR/switch.err" &
    spid=$!
    began="$MARK"
    until=$((began + SWITCH_WAIT))
    sleep "$SWITCH_RESTORE_AFTER"
    restore_resolver
    while kill -0 "$spid" 2>/dev/null && (($(now) < until)); do
        sleep "$POLL"
    done
    if kill -0 "$spid" 2>/dev/null; then
        kill -TERM "$spid" 2>/dev/null
        ok=1
        notes="the switch was still running after ${SWITCH_WAIT}s and was stopped;"
    else
        wait "$spid" || rc=$?
        [[ "$rc" == 0 ]] || { ok=1; notes="the switch exited $rc;"; }
    fi
    refusals="$(t 60 journalctl -u "$UNIT" --since "@$MARK" --no-pager -o cat 2>/dev/null | grep -c 'refusing the start')"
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
    cut_network
    scenario "$id" offline || ok=1
    restore_resolver
    verdict "$id" "$ok" "$(describe)"
}

# ── running them ─────────────────────────────────────────────────────────────

run_only() {
    case "$1" in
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

# run_unit NAME SECONDS ID...: one check in its own process under its own deadline;
# its PROOF lines are passed on, and an id it did not report is a FAIL.
run_unit() {
    local name="$1" secs="$2" id rc=0 out="$PROOF_DIR/$1.out" lines
    shift 2
    [[ -z "${HAL0_PROOF_UNIT_TIMEOUT:-}" ]] || secs="$HAL0_PROOF_UNIT_TIMEOUT"
    timeout --foreground -k 5 "$secs" bash "$SELF" --only "$name" >"$out" 2>"$PROOF_DIR/$name.err" || rc=$?
    lines="$(grep '^PROOF ' "$out" 2>/dev/null)"
    [[ -z "$lines" ]] || printf '%s\n' "$lines"
    for id in "$@"; do
        grep -q "^PROOF $id " <<<"$lines" || fail "$id" "check did not report (it ended with exit $rc)"
    done
    cleanup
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
    # the prediction the boot is judged against: a whole snapshot, the network on
    capture complete-boot before
    printf 'PROOF-REBOOT-REQUEST\n'
}

part_b() {
    run_unit owner-mode-boot 120 owner-mode-boot
    run_unit complete-boot 900 complete-boot
    run_unit switch-refused-first 4800 switch-refused-first
    run_unit no-cst-offline 900 no-cst-offline
}

main() {
    trap cleanup EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    trap 'exit 129' HUP
    mkdir -p "$PROOF_DIR"
    if ! resolve_hal0; then
        fail setup "hal0 was not found in the guest"
        return 0
    fi
    save_resolver
    if [[ "${1:-}" == "--only" ]]; then
        run_only "${2:-}"
        return $?
    fi
    if [[ "${1:-}" == "--after-reboot" ]]; then
        part_b
    else
        part_a
    fi
    return 0
}

main "$@"
