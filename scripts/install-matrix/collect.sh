#!/usr/bin/env bash
# scripts/install-matrix/collect.sh — measure a hal0 install from inside the guest.
#
# Usage:  collect.sh pre|post|probe|leftovers     (run as root, in the guest)
#
# `pre` also prints the leftovers snapshot with every key prefixed pre_ (the
# guest's state before the install); `leftovers` prints it unprefixed, after an
# uninstall. See the leftovers section below.
#
# Prints key=value lines, one per key, values on a single line. A key whose
# value could not be measured prints its "unknown" value: -1 for a number, 0 for
# an _ok flag, empty for a name. The script always exits 0; the harness reads
# the keys, not the exit code. It needs only bash, coreutils, curl, systemctl
# and the hal0 command. JSON is parsed with the Python behind the hal0
# launcher's shebang, run with -I; with no such Python the JSON-dependent keys
# stay at their unknown value. Hermes's address and key come from the api_server
# block of its config.yaml first, then its .env, then the defaults; that YAML is
# read with the same Python, so without it a config.yaml-only key, host or port
# is invisible and only .env and the defaults are used.
#
# Test seams (all optional):
#   HAL0_COLLECT_ROOT          prefix for /sys/class/net, /etc/hal0/slots,
#                              /var/log/hal0 and /tmp
#   HAL0_COLLECT_API           API base URL (default http://127.0.0.1:8080)
#   HAL0_COLLECT_HEALTH_TRIES  health polls (default 90)
#   HAL0_COLLECT_HEALTH_SLEEP  seconds between health polls (default 2)
#   HAL0_COLLECT_POLL_SLEEP    seconds between memory/Hermes polls (default 5)
#   HAL0_COLLECT_CHAT_TIMEOUT / _MEMORY_TIMEOUT / _HERMES_TIMEOUT  (300/180/300)
#   HAL0_COLLECT_PYTHON        interpreter override (default: the hal0 shebang's)
# HAL0_COLLECT_ROOT also prefixes the two fixed hal0 locations tried after
# `command -v hal0` (usr/local/bin/hal0, usr/lib/hal0/venv/bin/hal0). The post
# section prints guest_path (the PATH this ran with) and hal0_bin (the resolved
# hal0, empty when none), each printable ASCII and at most 200 characters, and
# hal0_uid (digits, empty when there is no hal0 account), also kept in the
# root-only file /root/.hal0-matrix-uid for the leftovers snapshot after a purge.
set -euo pipefail

ROOT="${HAL0_COLLECT_ROOT:-}"
API="${HAL0_COLLECT_API:-http://127.0.0.1:8080}"
HEALTH_TRIES="${HAL0_COLLECT_HEALTH_TRIES:-90}"
HEALTH_SLEEP="${HAL0_COLLECT_HEALTH_SLEEP:-2}"
POLL_SLEEP="${HAL0_COLLECT_POLL_SLEEP:-5}"
CHAT_TIMEOUT="${HAL0_COLLECT_CHAT_TIMEOUT:-300}"
MEMORY_TIMEOUT="${HAL0_COLLECT_MEMORY_TIMEOUT:-180}"
HERMES_TIMEOUT="${HAL0_COLLECT_HERMES_TIMEOUT:-300}"
PROMPT="Reply with the single word ready."

# The hal0 command by a resolved path: the first of `command -v hal0`, the
# /usr/local/bin link the installer makes and the venv's own launcher that is
# executable, so a search path without /usr/local/bin cannot hide it. Empty when
# none is found. $ROOT is empty in a guest; the tests point it at a temp tree.
HAL0_BIN=""
resolve_hal0() {
    local cand
    for cand in "$(command -v hal0 2>/dev/null || true)" \
        "$ROOT/usr/local/bin/hal0" "$ROOT/usr/lib/hal0/venv/bin/hal0"; do
        if [[ -n "$cand" && -f "$cand" && -x "$cand" ]]; then
            HAL0_BIN="$cand"
            return 0
        fi
    done
    return 0
}
resolve_hal0

emit() { # key value — value forced onto one line
    local v="${2-}"
    v="${v//$'\r'/ }"
    v="${v//$'\n'/ }"
    printf '%s=%s\n' "$1" "$v"
}

# clean_text VALUE -> VALUE with only printable ASCII, at most 200 characters.
# The C locale makes [:print:] ASCII-only and the cap count bytes.
clean_text() {
    local LC_ALL=C v="${1-}"
    v="${v//[^[:print:]]/}"
    printf '%s' "${v:0:200}"
}

now_ns() { date +%s%N 2>/dev/null || echo 0; }

# fmt_ms NS_START NS_END -> seconds with millisecond precision, e.g. 12.345
fmt_ms() {
    local ms=$((($2 - $1) / 1000000))
    ((ms < 0)) && ms=0
    printf '%d.%03d' $((ms / 1000)) $((ms % 1000))
}

# newest PATTERN... -> the most recently modified existing file, or empty
newest() {
    local f best=""
    for f in "$@"; do
        [[ -f "$f" ]] || continue
        if [[ -z "$best" || "$f" -nt "$best" ]]; then best="$f"; fi
    done
    printf '%s' "$best"
}

# ---------------------------------------------------------------------------
# pre / post
# ---------------------------------------------------------------------------
measure_disk() {
    local v=-1 line
    if line="$(df -B1 --output=used / 2>/dev/null | tail -n 1)"; then
        line="${line//[[:space:]]/}"
        [[ "$line" =~ ^[0-9]+$ ]] && v="$line"
    fi
    emit disk_used_bytes "$v"
}

measure_rx() {
    local total=0 seen=0 d name val
    for d in "$ROOT"/sys/class/net/*; do
        [[ -d "$d" ]] || continue
        name="${d##*/}"
        [[ "$name" == lo ]] && continue
        [[ -r "$d/statistics/rx_bytes" ]] || continue
        val=""
        read -r val <"$d/statistics/rx_bytes" || true
        [[ "$val" =~ ^[0-9]+$ ]] || continue
        total=$((total + val))
        seen=1
    done
    if ((seen)); then emit net_rx_bytes "$total"; else emit net_rx_bytes -1; fi
}

measure_slots() {
    local f name count=0 names="" dir="$ROOT/etc/hal0/slots"
    if [[ ! -d "$dir" ]]; then
        emit slot_count -1
        emit slots ""
        return 0
    fi
    for f in "$dir"/*.toml; do
        [[ -f "$f" ]] || continue
        name="${f##*/}"
        name="${name%.toml}"
        count=$((count + 1))
        names="${names:+$names,}$name"
    done
    emit slot_count "$count"
    emit slots "$names"
}

measure_failed_units() {
    local out="" a b units=""
    out="$(systemctl --failed --no-legend --plain 2>/dev/null)" || out=""
    while read -r a b _; do
        [[ -n "$a" ]] || continue
        if [[ "$a" == "●" || "$a" == "*" ]]; then a="$b"; fi
        [[ -n "$a" ]] || continue
        units="${units:+$units,}$a"
    done <<<"$out"
    emit failed_units "$units"
}

# Diagnostics, so an empty hal0 probe is explained: the search path this script
# ran with and the hal0 it resolved (empty when none).
measure_diagnostics() {
    emit guest_path "$(clean_text "${PATH-}")"
    emit hal0_bin "$(clean_text "$HAL0_BIN")"
}

measure_logs() {
    local log report
    log="$(newest "$ROOT"/var/log/hal0/install-*.log)"
    [[ -n "$log" ]] || log="$(newest "$ROOT"/tmp/hal0-install-*.log)"
    report="$(newest "$ROOT"/var/log/hal0/hal0-install-report-*.txt "$ROOT"/tmp/hal0-install-report-*.txt)"
    emit install_log "$log"
    emit failure_report "$report"
}

# ---------------------------------------------------------------------------
# probe
# ---------------------------------------------------------------------------
find_python() {
    PY=""
    if [[ -n "${HAL0_COLLECT_PYTHON:-}" ]]; then
        PY="$HAL0_COLLECT_PYTHON"
        return 0
    fi
    local launcher first interp
    [[ -n "$HAL0_BIN" ]] || return 0
    launcher="$(readlink -f "$HAL0_BIN" 2>/dev/null)" || return 0
    [[ -r "$launcher" ]] || return 0
    first=""
    read -r first <"$launcher" || true
    [[ "$first" == "#!"* ]] || return 0
    interp="${first#\#!}"
    interp="${interp%% *}"
    case "${interp##*/}" in
        python*) [[ -x "$interp" ]] && PY="$interp" ;;
    esac
    return 0
}

probe_health() {
    local i code start t=-1
    start="$(now_ns)"
    for ((i = 0; i < HEALTH_TRIES; i++)); do
        code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "$API/api/health" 2>/dev/null)" || code=""
        if [[ "$code" == 200 ]]; then
            t="$(fmt_ms "$start" "$(now_ns)")"
            break
        fi
        (($(now_ns) - start >= 180000000000)) && break
        sleep "$HEALTH_SLEEP"
    done
    emit api_health_s "$t"
}

probe_doctor() {
    local out="" rc=0 counts="" ok=-1 warn=-1 crit=-1
    if [[ -n "$HAL0_BIN" ]]; then
        out="$(timeout 120 "$HAL0_BIN" doctor --json 2>/dev/null)" || rc=$?
    else
        rc=-1
    fi
    if [[ -n "$PY" && -n "$out" ]]; then
        counts="$(printf '%s' "$out" | "$PY" -I -c '
import json, sys
try:
    rows = json.load(sys.stdin)
    sev = [r.get("severity") for r in rows if isinstance(r, dict)]
    print(sev.count("ok"), sev.count("warn"), sev.count("critical"))
except Exception:
    pass
' 2>/dev/null)" || counts=""
        if [[ "$counts" =~ ^([0-9]+)\ ([0-9]+)\ ([0-9]+)$ ]]; then
            ok="${BASH_REMATCH[1]}"
            warn="${BASH_REMATCH[2]}"
            crit="${BASH_REMATCH[3]}"
        fi
    fi
    emit doctor_ok "$ok"
    emit doctor_warn "$warn"
    emit doctor_critical "$crit"
    emit doctor_exit "$rc"
}

probe_chat() {
    local ok=0 first=-1 model="" start line cpid
    local body
    body='{"model":"hal0/agent","stream":true,"messages":[{"role":"user","content":"'"$PROMPT"'"}]}'
    start="$(now_ns)"
    while IFS= read -r line; do
        if [[ -z "$model" && "$line" =~ \"model\":\ *\"([^\"]+)\" ]]; then
            model="${BASH_REMATCH[1]}"
        fi
        if [[ "$line" =~ \"content\":\ *\"[^\"] ]]; then
            first="$(fmt_ms "$start" "$(now_ns)")"
            ok=1
            break
        fi
    done < <(
        timeout "$CHAT_TIMEOUT" curl -sN --max-time "$CHAT_TIMEOUT" \
            -H 'Content-Type: application/json' -d "$body" \
            "$API/v1/chat/completions" 2>/dev/null
    ) || true
    cpid=$! # $! after a process substitution needs bash 4.4 or newer
    kill "$cpid" 2>/dev/null || true
    emit chat_ok "$ok"
    emit chat_first_token_s "$first"
    emit chat_model "$model"
}

probe_memory() {
    local wok=0 rok=0 tok code start out deadline_ns
    tok="hx$(od -An -N8 -tx1 /dev/urandom 2>/dev/null | tr -d ' \n')"
    [[ "$tok" == hx ]] && tok="hx$(now_ns)"
    start="$(now_ns)"
    deadline_ns=$((start + MEMORY_TIMEOUT * 1000000000))
    code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 60 \
        -H 'Content-Type: application/json' \
        -d '{"text":"The hal0 install check code is hal0check'"$tok"'."}' \
        "$API/api/memory/add" 2>/dev/null)" || code=""
    if [[ "$code" =~ ^2[0-9][0-9]$ ]]; then
        wok=1
        while :; do
            out=""
            if [[ -n "$HAL0_BIN" ]]; then
                out="$(timeout 60 "$HAL0_BIN" memory recall "install check code" --json 2>/dev/null)" || out=""
            fi
            if [[ "$out" == *"$tok"* ]]; then
                rok=1
                break
            fi
            (($(now_ns) >= deadline_ns)) && break
            sleep "$POLL_SLEEP"
        done
    fi
    emit memory_write_ok "$wok"
    emit memory_read_ok "$rok"
}

# dotenv_get FILE NAME -> value (quotes stripped); never evaluates the file
dotenv_get() {
    local line k v out=""
    [[ -r "$1" ]] || return 0
    while IFS= read -r line || [[ -n "$line" ]]; do
        line="${line#export }"
        k="${line%%=*}"
        [[ "$k" == "$2" ]] || continue
        v="${line#*=}"
        v="${v%\"}"
        v="${v#\"}"
        v="${v%\'}"
        v="${v#\'}"
        out="$v"
    done <"$1"
    printf '%s' "$out"
}

# usable_key VALUE -> true when hal0 would accept it (hermes_api.py _usable):
# at least 16 characters and not a placeholder.
usable_key() {
    [[ "${#1}" -ge 16 ]] || return 1
    case "$1" in changeme | placeholder | your-api-key | your_api_key | xxx) return 1 ;; esac
    return 0
}

probe_hermes() {
    local ok=0 secs=-1 home key host port base start deadline_ns resp rid st cfg
    local chost="" cport="" ckey="" ekey
    home="${HERMES_HOME:-/var/lib/hal0/.hermes}"
    # Host, port and key resolve as hermes_api.py does: the api_server block of
    # config.yaml first, then .env, then the defaults. Reading the YAML needs
    # the installed Python; without it only .env and the defaults are seen.
    if [[ -n "$PY" && -r "$home/config.yaml" ]]; then
        cfg="$("$PY" -I -c '
import sys
try:
    import yaml
    node = yaml.safe_load(open(sys.argv[1], encoding="utf-8").read()) or {}
    for part in ("gateway", "platforms", "api_server"):
        node = node.get(part) if isinstance(node, dict) else None
    blk = node if isinstance(node, dict) else {}
except Exception:
    blk = {}
host = str(blk.get("host") or "").strip()
try:
    port = int(str(blk.get("port")).strip())
    port = port if 0 < port < 65536 else ""
except ValueError:
    port = ""
key = blk.get("key")
key = key.strip() if isinstance(key, str) else ""
print(host.replace("\n", " "))
print(port)
print(key.replace("\n", " "))
' "$home/config.yaml" 2>/dev/null)" || cfg=""
        {
            read -r chost
            read -r cport
            read -r ckey
        } <<<"$cfg" || true
    fi
    host="${chost:-$(dotenv_get "$home/.env" API_SERVER_HOST)}"
    host="${host:-127.0.0.1}"
    [[ "$host" == *:* && "$host" != \[* ]] && host="[$host]"
    port="$cport"
    if [[ -z "$port" ]]; then
        port="$(dotenv_get "$home/.env" API_SERVER_PORT)"
        [[ "$port" =~ ^[0-9]+$ ]] || port=""
    fi
    base="http://${host}:${port:-8642}"
    key=""
    if usable_key "$ckey"; then
        key="$ckey"
    else
        ekey="$(dotenv_get "$home/.env" API_SERVER_KEY)"
        usable_key "$ekey" && key="$ekey"
    fi
    start="$(now_ns)"
    deadline_ns=$((start + HERMES_TIMEOUT * 1000000000))
    if [[ -n "$key" ]]; then
        # The key goes to curl on stdin (-H @-), never in a process argument.
        resp="$(printf 'Authorization: Bearer %s\n' "$key" | curl -s --max-time 60 -H @- \
            -H 'Content-Type: application/json' -d '{"input":"'"$PROMPT"'"}' \
            "$base/v1/runs" 2>/dev/null)" || resp=""
        if [[ "$resp" =~ \"run_id\":\ *\"([A-Za-z0-9_.:-]+)\" ]]; then
            rid="${BASH_REMATCH[1]}"
            while :; do
                resp="$(printf 'Authorization: Bearer %s\n' "$key" | curl -s --max-time 30 -H @- \
                    "$base/v1/runs/$rid" 2>/dev/null)" || resp=""
                st=""
                [[ "$resp" =~ \"status\":\ *\"([a-z_]+)\" ]] && st="${BASH_REMATCH[1]}"
                # A reply is a completed run whose "output" (the run view's text
                # field, hermes_client.py get_run, mcp/agents.py _view) holds text.
                if [[ "$st" == completed && "$resp" =~ \"output\":\ *\"(\\[^nrt]|[^\"\\\ ]) ]]; then
                    ok=1
                    secs="$(fmt_ms "$start" "$(now_ns)")"
                    break
                fi
                case "$st" in failed | cancelled | interrupted | completed) break ;; esac
                (($(now_ns) >= deadline_ns)) && break
                sleep "$POLL_SLEEP"
            done
        fi
    fi
    emit hermes_reply_ok "$ok"
    emit hermes_reply_s "$secs"
}

# ---------------------------------------------------------------------------
# leftovers: what an uninstall left in the guest
# ---------------------------------------------------------------------------
# Taken twice: before the install (`pre`, every key with a pre_ prefix, so the
# guest's own state is the baseline) and after the uninstall (`leftovers`, the
# plain key names). Fixed key names; values are printable ASCII, at most 200
# characters. A value that could not be measured prints its unknown value: -1
# for a count, `unknown` for a name list, a state or a checksum. A command that
# can hang runs under `timeout`. Nothing a guest prints is ever put in a key
# unfiltered: names keep only [A-Za-z0-9@._:+-], and a list that would not fit
# ends in `+more`.
#
# The hal0 account's uid is recorded by `post` (hal0_uid, and the root-only file
# /root/.hal0-matrix-uid), because a purge removes the account and, with it, the
# way to tell which processes were its: `leftovers` reads /etc/passwd while the
# account exists and the recorded number after that. With neither it reports -1
# (unknown), never 0; only the pre-install snapshot, taken before there was any
# record to make, reads an absent account as 0 processes.
#
# Test seams: HAL0_COLLECT_ROOT prefixes every path (and /proc);
# HAL0_COLLECT_LEFTOVERS_TIMEOUT (15) and HAL0_COLLECT_PODMAN_TIMEOUT (25) bound
# the commands. The worst case of one `leftovers` run is the sum of every bound
# that can be hit in turn: systemctl 15 + podman ps 25 + podman images 25 + two
# sha256sum 15 each = 95 s, inside run-shape.sh's 120 s deadline for this
# collector (HAL0_MATRIX_TIMEOUT_LEFTOVERS) with 25 s to spare.
LO_TIMEOUT="${HAL0_COLLECT_LEFTOVERS_TIMEOUT:-15}"
LO_PODMAN_TIMEOUT="${HAL0_COLLECT_PODMAN_TIMEOUT:-25}"
LO_UID_FILE="root/.hal0-matrix-uid"
LO_FILES_ONLY=0 # 1: lo_glob_names leaves out directories
LO_DIRS_ONLY=0 # 1: lo_glob_names leaves out everything but directories
LO_AVAHI_MARKER=absent # lo_avahi_scan: the installer's marker comment is in the file
LO_AVAHI_ACTIVE=absent # lo_avahi_scan: an active host-name= under [server] the installer did not write
LO_PREFIX=""
LO_MAX_NAMES=20
LO_LIST_CAP=170
# The drop-ins hal0 puts next to the memory engine's unit (extraction_env.py,
# installer/wrappers/hal0-systemctl, `hal0 memory embedder switch`, `hal0 memory
# migrate fold-in`).
LO_MEMORY_DROPINS=(
    extraction-model.conf
    showcase-lanes.conf
    zzzz-hal0-embedder-switch.conf
    zzzz-hal0-memory-fold-in.conf
)

lo_emit() { # key value
    emit "${LO_PREFIX}$1" "$(clean_text "$2")"
}

# lo_name VALUE -> VALUE with only [A-Za-z0-9@._:+-], at most 60 characters.
lo_name() {
    local LC_ALL=C v="${1-}"
    v="${v//[^A-Za-z0-9@._:+-]/}"
    printf '%s' "${v:0:60}"
}

# lo_add LIST NAME -> the list with the (cleaned) name added, comma-separated.
# Past LO_LIST_CAP characters or LO_MAX_NAMES names the list ends in +more.
lo_add() {
    local list="$1" name commas
    name="$(lo_name "$2")"
    [[ -n "$name" ]] || { printf '%s' "$list"; return 0; }
    commas="${list//[^,]/}"
    if [[ "$list" == *"+more" ]]; then
        printf '%s' "$list"
    elif ((${#list} + ${#name} + 1 > LO_LIST_CAP || ${#commas} + 1 >= LO_MAX_NAMES)) && [[ -n "$list" ]]; then
        printf '%s' "${list:+$list,}+more"
    else
        printf '%s' "${list:+$list,}$name"
    fi
}

lo_state() { # PATH -> present|absent (a dangling link is present)
    if [[ -e "$1" || -L "$1" ]]; then printf 'present'; else printf 'absent'; fi
}

# lo_glob_names DIR PATTERN... -> comma list of the base names matching a pattern
lo_glob_names() {
    local dir="$1" pat f list=""
    shift
    shopt -s nullglob
    for pat in "$@"; do
        for f in "$dir"/$pat; do
            # a pattern with no wildcard stays literal when nothing matches
            [[ -e "$f" || -L "$f" ]] || continue
            # a directory (a unit's drop-in directory, a .wants directory) is
            # not a unit file: when asked, leave directories out
            [[ "$LO_FILES_ONLY" == 1 && -d "$f" && ! -L "$f" ]] && continue
            [[ "$LO_DIRS_ONLY" == 1 && ! -d "$f" ]] && continue
            list="$(lo_add "$list" "${f##*/}")"
        done
    done
    printf '%s' "$list"
}

# lo_avahi_scan FILE: sets LO_AVAHI_MARKER and LO_AVAHI_ACTIVE (present|absent).
# The marker is the comment sync_avahi_hostname (installer/install.sh) writes above
# the host-name= line it manages; matched without its dash so the script stays
# ASCII. An active host-name= under [server] that the marker does not precede is
# the guest's own (a template's): the install replaces it and the uninstaller
# does not put it back. Reads at most 2000 lines.
lo_avahi_scan() {
    local line section="" prev="" n=0
    LO_AVAHI_MARKER=absent
    LO_AVAHI_ACTIVE=absent
    [[ -r "$1" ]] || return 0
    while IFS= read -r line || [[ -n "$line" ]]; do
        ((++n > 2000)) && break
        if [[ "$line" == "# managed by hal0 install.sh "*"HAL0_HOSTNAME sync"* ]]; then
            LO_AVAHI_MARKER=present
            prev="marker"
            continue
        fi
        case "$line" in
            "["*"]"*) section="${line%%]*}]" ;;
        esac
        if [[ "$section" == "[server]" && "$prev" != marker && "$line" =~ ^[[:space:]]*host-name[[:space:]]*= ]]; then
            LO_AVAHI_ACTIVE=present
        fi
        prev=""
    done <"$1" 2>/dev/null || true
    return 0
}

# lo_account FILE NAME -> present|absent|unknown, from a passwd or group file
lo_account() {
    local name uid
    [[ -r "$1" ]] || { printf 'unknown'; return 0; }
    while IFS=: read -r name _ uid _; do
        if [[ "$name" == "$2" ]]; then
            printf 'present'
            return 0
        fi
    done <"$1"
    printf 'absent'
}

lo_hal0_uid() { # -> the uid of the hal0 user, empty when there is none
    local name uid
    [[ -r "$ROOT/etc/passwd" ]] || return 0
    while IFS=: read -r name _ uid _; do
        if [[ "$name" == hal0 && "$uid" =~ ^[0-9]{1,10}$ ]]; then
            printf '%s' "$uid"
            return 0
        fi
    done <"$ROOT/etc/passwd"
}

lo_recorded_uid() { # -> the uid `post` recorded (digits only), empty when none
    local line=""
    [[ -r "$ROOT/$LO_UID_FILE" ]] || return 0
    read -r line <"$ROOT/$LO_UID_FILE" 2>/dev/null || true
    [[ "$line" =~ ^[0-9]{1,10}$ ]] && printf '%s' "$line"
    return 0
}

# measure_uid_record (post): the hal0 account's uid, printed as hal0_uid (empty
# when there is no account) and kept in a root-only file in the guest, so a
# purge's `leftovers` can still count the processes of that uid.
measure_uid_record() {
    local uid
    uid="$(lo_hal0_uid)"
    emit hal0_uid "$uid"
    [[ -n "$uid" ]] || return 0
    mkdir -p "$ROOT/root" 2>/dev/null || true
    (umask 077 && printf '%s\n' "$uid" >"$ROOT/$LO_UID_FILE") 2>/dev/null || true
}

# lo_processes: sets LO_PROCS (count, -1 unknown) and LO_PROC_NAMES for the
# processes of the hal0 uid, read from /proc (no ps needed). The uid comes from
# /etc/passwd while the account exists, else from the number `post` recorded;
# with neither, the count stays -1 (unknown), except in the pre-install
# snapshot (LO_PREFIX set), where no account means no process.
lo_processes() {
    local state uid="" d key a b n=0 scanned=0 pname ruid euid names=""
    LO_PROCS=-1
    LO_PROC_NAMES=""
    state="$(lo_account "$ROOT/etc/passwd" hal0)"
    [[ "$state" != present ]] || uid="$(lo_hal0_uid)"
    [[ -n "$uid" ]] || uid="$(lo_recorded_uid)"
    if [[ -z "$uid" ]]; then
        if [[ "$state" == absent && -n "$LO_PREFIX" ]]; then LO_PROCS=0; fi
        return 0
    fi
    [[ -d "$ROOT/proc" ]] || return 0
    for d in "$ROOT"/proc/[0-9]*; do
        [[ -r "$d/status" ]] || continue
        ((++scanned > 20000)) && break
        pname="" ruid="" euid=""
        while IFS=$' \t' read -r key a b _; do
            case "$key" in
                Name:) pname="$a" ;;
                Uid:) ruid="$a" euid="$b" ;;
            esac
        done 2>/dev/null <"$d/status" || true
        if [[ "$ruid" == "$uid" || "$euid" == "$uid" ]]; then
            n=$((n + 1))
            names="$(lo_add "$names" "$pname")"
        fi
    done
    LO_PROCS="$n"
    LO_PROC_NAMES="$names"
}

lo_units_loaded() { # -> comma list, or unknown
    local out a b c d list=""
    out="$(timeout "$LO_TIMEOUT" systemctl list-units --all --plain --no-legend 2>/dev/null)" \
        || { printf 'unknown'; return 0; }
    # Columns: UNIT LOAD ACTIVE SUB. A stopped unit whose file was removed stays in
    # the list as `not-found inactive dead` (or `masked`) until systemd reloads: it
    # counts only when it is loaded, or when it is doing something (not inactive).
    while read -r a b c d _; do
        if [[ "$a" == "●" || "$a" == "*" ]]; then a="$b" b="$c" c="$d"; fi
        case "$a" in
            hal0* | hindsight* | hermes*)
                if [[ "$b" == "loaded" || "$c" != "inactive" ]]; then
                    list="$(lo_add "$list" "$a")"
                fi
                ;;
        esac
    done <<<"$out"
    printf '%s' "$list"
}

# lo_podman: sets LO_PODMAN (containers images hal0ai-images; -1 each when podman
# fails or hangs, 0 each when there is no podman).
lo_podman() {
    local ps images id repo n_ps=0 n_img=0 n_hal=0 line
    local -A seen=() seen_hal=()
    LO_PODMAN="-1 -1 -1"
    if ! command -v podman >/dev/null 2>&1; then
        LO_PODMAN="0 0 0"
        return 0
    fi
    ps="$(timeout "$LO_PODMAN_TIMEOUT" podman ps -a -q 2>/dev/null)" || return 0
    images="$(timeout "$LO_PODMAN_TIMEOUT" podman images --format '{{.ID}} {{.Repository}}' 2>/dev/null)" || return 0
    while read -r line; do
        [[ -n "$line" ]] && n_ps=$((n_ps + 1))
    done <<<"$ps"
    while read -r id repo; do
        [[ -n "$id" ]] || continue
        if [[ -z "${seen[$id]:-}" ]]; then
            seen[$id]=1
            n_img=$((n_img + 1))
        fi
        if [[ "$repo" == ghcr.io/hal0ai/* && -z "${seen_hal[$id]:-}" ]]; then
            seen_hal[$id]=1
            n_hal=$((n_hal + 1))
        fi
    done <<<"$images"
    LO_PODMAN="$n_ps $n_img $n_hal"
}

lo_sha() { # FILE -> sha256, absent or unknown
    local out h
    [[ -e "$1" ]] || { printf 'absent'; return 0; }
    out="$(timeout "$LO_TIMEOUT" sha256sum "$1" 2>/dev/null)" || { printf 'unknown'; return 0; }
    h="${out%% *}"
    if [[ "$h" =~ ^[0-9a-f]{64}$ ]]; then printf '%s' "$h"; else printf 'unknown'; fi
}

lo_dropins() { # -> the hal0 memory drop-ins that exist
    local n list=""
    for n in "${LO_MEMORY_DROPINS[@]}"; do
        [[ -e "$ROOT/etc/systemd/system/hindsight-api.service.d/$n" || -L "$ROOT/etc/systemd/system/hindsight-api.service.d/$n" ]] \
            && list="$(lo_add "$list" "$n")"
    done
    printf '%s' "$list"
}

measure_leftovers() { # [key prefix]
    local c i h p
    LO_PREFIX="${1-}"
    lo_processes || true
    lo_emit hal0_uid_procs "$LO_PROCS"
    lo_emit hal0_uid_proc_names "$LO_PROC_NAMES"
    lo_emit hal0_user "$(lo_account "$ROOT/etc/passwd" hal0)"
    lo_emit hal0_group "$(lo_account "$ROOT/etc/group" hal0)"
    lo_emit units_loaded "$(lo_units_loaded)"
    # files only: a drop-in directory (hindsight-api.service.d) is reported
    # through memory_dropins, by the names of hal0's own files in it
    lo_emit unit_files "$(LO_FILES_ONLY=1 lo_glob_names "$ROOT/etc/systemd/system" 'hal0*' 'hindsight*' 'hermes*')"
    # the drop-in directories the uninstaller removes in both modes (the memory
    # engine's own, hindsight-api.service.d, is memory_dropins; hal0.target.wants
    # is left alone by the uninstaller)
    lo_emit unit_dropin_dirs "$(LO_DIRS_ONLY=1 lo_glob_names "$ROOT/etc/systemd/system" 'hal0-slot@*.service.d' 'hal0-agent@*.service.d' 'hermes-gateway.service.d')"
    lo_emit quadlet_slot_files "$(lo_glob_names "$ROOT/etc/containers/systemd" 'hal0-slot@*.container')"
    lo_podman || true
    read -r c i h <<<"$LO_PODMAN"
    lo_emit podman_containers "$c"
    lo_emit podman_images "$i"
    lo_emit podman_images_hal0ai "$h"
    lo_emit memory_dropins "$(lo_dropins)"
    for p in etc/hal0 var/lib/hal0 usr/lib/hal0 var/log/hal0 run/hal0 usr/local/bin/hal0 \
        opt/hal0 usr/local/bin/hal0-agent usr/local/bin/hermes usr/local/bin/hal0-hermes; do
        # the key is path_ and the path with _ for every / and -
        lo_emit "path_${p//[\/-]/_}" "$(lo_state "$ROOT/$p")"
    done
    # the sudoers grants and the enablement links hal0's uninstaller sweeps
    lo_emit sudoers_files "$(lo_glob_names "$ROOT/etc/sudoers.d" 'hal0-*')"
    lo_emit wants_links "$(lo_glob_names "$ROOT/etc/systemd/system/multi-user.target.wants" 'hal0*' 'hindsight*' 'hermes*')"
    lo_emit containers_conf_sha256 "$(lo_sha "$ROOT/etc/containers/containers.conf")"
    lo_emit avahi_conf_sha256 "$(lo_sha "$ROOT/etc/avahi/avahi-daemon.conf")"
    lo_avahi_scan "$ROOT/etc/avahi/avahi-daemon.conf" || true
    lo_emit avahi_conf_active_hostname "$LO_AVAHI_ACTIVE"
    lo_emit avahi_conf_hal0_marker "$LO_AVAHI_MARKER"
    lo_emit avahi_hal0_services "$(lo_glob_names "$ROOT/etc/avahi/services" 'hal0.service' 'hal0-addon-*.service')"
    lo_emit apparmor_record "$(lo_state "$ROOT/etc/hal0/containers-apparmor-previous")"
}

# measure_setsid: whether this guest's setsid has -w/--wait (the uninstaller is run
# under `setsid -w`). yes|no; no when there is no setsid, it hangs or it says nothing.
measure_setsid() {
    local out="" re='(^|[[:space:],])(-w|--wait)($|[^[:alnum:]-])'
    out="$(timeout "$LO_TIMEOUT" setsid --help 2>&1)" || true
    if [[ "$out" =~ $re ]]; then emit setsid_wait yes; else emit setsid_wait no; fi
}

main() {
    local mode="${1:-}"
    case "$mode" in
        pre)
            measure_disk || true
            measure_rx || true
            measure_setsid || true
            measure_leftovers pre_ || true
            ;;
        leftovers)
            measure_leftovers "" || true
            ;;
        post)
            measure_disk || true
            measure_rx || true
            measure_slots || true
            measure_failed_units || true
            measure_logs || true
            measure_diagnostics || true
            measure_uid_record || true
            ;;
        probe)
            PY=""
            find_python || true
            probe_health || true
            probe_doctor || true
            probe_chat || true
            probe_memory || true
            probe_hermes || true
            ;;
        *)
            echo "usage: collect.sh pre|post|probe|leftovers" >&2
            ;;
    esac
    return 0
}

main "$@" || true
exit 0
