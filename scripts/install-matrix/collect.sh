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
#   HAL0_COLLECT_CHAT_TIMEOUT / _MEMORY_TIMEOUT / _HERMES_TIMEOUT  (300/600/900)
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
MEMORY_TIMEOUT="${HAL0_COLLECT_MEMORY_TIMEOUT:-600}"
HERMES_TIMEOUT="${HAL0_COLLECT_HERMES_TIMEOUT:-900}"
PROMPT="Reply with the single word ready."
RECALL_QUERY="install check code" # the memory probe's recall query, and the diag's
# The probe's start and end times, for the diag's journal window (root-only).
PROBE_TIMES_FILE="root/.hal0-matrix-probe-times"
H_HOME="" H_BASE="" H_KEY="" H_CKEY="" H_EKEY="" # set by hermes_resolve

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

# measure_failed_units [PREFIX]: the units systemd lists as failed. `pre` takes
# the list before the install as pre_failed_units, so a unit the template itself
# ships failed (postfix.service) is not counted against hal0.
measure_failed_units() {
    local out="" a b units=""
    out="$(systemctl --failed --no-legend --plain 2>/dev/null)" || out=""
    while read -r a b _; do
        [[ -n "$a" ]] || continue
        if [[ "$a" == "●" || "$a" == "*" ]]; then a="$b"; fi
        [[ -n "$a" ]] || continue
        units="${units:+$units,}$a"
    done <<<"$out"
    emit "${1:-}failed_units" "$units"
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

# probe_stamp start|end: the local time, to the second, in the root-only file the
# diag reads for its journal window. `start` begins the file, `end` adds to it.
probe_stamp() {
    local now
    now="$(date '+%Y-%m-%d %H:%M:%S' 2>/dev/null)" || return 0
    mkdir -p "$ROOT/root" 2>/dev/null || true
    case "$1" in
        start) (umask 077 && printf 'start=%s\n' "$now" >"$ROOT/$PROBE_TIMES_FILE") 2>/dev/null || true ;;
        end) (umask 077 && printf 'end=%s\n' "$now" >>"$ROOT/$PROBE_TIMES_FILE") 2>/dev/null || true ;;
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

# `hal0 doctor` itself has no --json option (src/hal0/cli/doctor_commands.py:
# only `doctor verify` has one), so the probe asks `doctor verify --json`. Its
# output is {"verdict": ..., "diagnoses": [...]} and each row's severity is one of
# info, warn, fail, critical (src/hal0/diagnostics.py; a passing check is info).
# The counts: ok = info, warn = warn and fail (a fail is neither ok nor critical),
# critical = critical. A bare list of rows, as older builds printed, is read too.
probe_doctor() {
    local out="" rc=0 counts="" ok=-1 warn=-1 crit=-1
    if [[ -n "$HAL0_BIN" ]]; then
        out="$(timeout 120 "$HAL0_BIN" doctor verify --json 2>/dev/null)" || rc=$?
    else
        rc=-1
    fi
    if [[ -n "$PY" && -n "$out" ]]; then
        counts="$(printf '%s' "$out" | "$PY" -I -c '
import json, sys
try:
    rows = json.load(sys.stdin)
    if isinstance(rows, dict):
        rows = rows.get("diagnoses")
    sev = [r.get("severity") for r in rows if isinstance(r, dict)]
    print(sev.count("info") + sev.count("ok"), sev.count("warn") + sev.count("fail"), sev.count("critical"))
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

# Chat's response model and Hermes's served runtime are separate contracts.
# Hermes's top-level model ECHOES THE REQUEST (pinned api_server_runs.py,
# _served_runtime); only runtime.model describes the served turn. Even that can
# be a hal0 alias, which does not establish a physical responder. Never consult
# answer text, tool results or config. No parser means unknown, not a guess.
response_model() {
    [[ -n "$PY" ]] || return 0
    "$PY" -I -c '
import json, sys
try:
    obj = json.load(sys.stdin)
    if sys.argv[1] == "hermes":
        obj = obj.get("runtime") if isinstance(obj, dict) else None
    model = obj.get("model") if isinstance(obj, dict) else None
    if (isinstance(model, str) and 0 < len(model) <= 200
        and all(33 <= ord(c) <= 126 for c in model)
        and not model.startswith("hal0/")
        and model not in ("hermes-agent", "hermes", "agent", "brain", "memory")):
        print(model)
except Exception:
    pass
' "${1:-chat}" 2>/dev/null || true
}

probe_chat() {
    local ok=0 first=-1 model="" start line cpid
    local body
    body='{"model":"hal0/agent","stream":true,"messages":[{"role":"user","content":"'"$PROMPT"'"}]}'
    start="$(now_ns)"
    while IFS= read -r line; do
        if [[ "$line" =~ \"content\":\ *\"[^\"] ]]; then
            first="$(fmt_ms "$start" "$(now_ns)")"
            # Bind identity to the chunk carrying the first text, not an earlier
            # role-only frame (which can advertise an alias or another model).
            model="$(printf '%s' "${line#data: }" | response_model)"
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
    emit chat_model_source "${model:+response}"
}

# The engine's operation queue as the probe last read it, through hal0's own
# command (`hal0 memory ops list --json`, which asks /api/memory/banks and each
# bank's /operations the way recall does: no new credentials). Q_DEPTH counts the
# pending or running retain-type operations and Q_OLDEST is the age of the oldest,
# in seconds; Q_OWN is 1 when the probe's own write's operation is completed, 0
# when it is still queued and -1 when it is not in the list. -1 is unknown. A read
# that fails leaves the last good reading in place.
Q_DEPTH=-1 Q_OLDEST=-1 Q_OWN=-1
memory_queue_read() {
    local out="" parsed=""
    [[ -n "$HAL0_BIN" && -n "$PY" ]] || return 1
    out="$(timeout -k 2 30 "$HAL0_BIN" memory ops list --json 2>/dev/null)" || return 1
    parsed="$(printf '%s' "$out" | "$PY" -I -c '
import json, sys
from datetime import datetime, timezone
try:
    own = sys.argv[1] if len(sys.argv) > 1 else ""
    ops = json.load(sys.stdin)["operations"]
    live = ("pending", "processing", "claimed")
    now = datetime.now(timezone.utc)
    depth, oldest, mine = 0, -1, -1
    for op in ops:
        status = str(op.get("status")).lower()
        if own and op.get("id") == own:
            mine = 1 if status == "completed" else 0 if status in live else -1
        if status not in live or "retain" not in str(op.get("task_type")).lower():
            continue
        depth += 1
        try:
            when = datetime.fromisoformat(str(op.get("created_at")).replace("Z", "+00:00"))
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            oldest = max(oldest, int((now - when).total_seconds()), 0)
        except Exception:
            pass
    print(min(depth, 999999), min(oldest, 99999999), mine)
except Exception:
    pass
' "$1" 2>/dev/null)" || return 1
    if [[ "$parsed" =~ ^([0-9]+)\ (-1|[0-9]+)\ (-1|[01])$ ]]; then
        Q_DEPTH="${BASH_REMATCH[1]}"
        Q_OLDEST="${BASH_REMATCH[2]}"
        Q_OWN="${BASH_REMATCH[3]}"
        return 0
    fi
    return 1
}

# probe_memory: write one fact, then poll recall for it. While it polls it reads
# the engine's queue, because on a CPU-only box the write waits behind the
# retains the install queued (#4220). memory_read_state is one of
#   recalled                  the token came back
#   not_recalled_after_drain  no retain was left pending and the probe's own
#                             operation was seen done, one more recall still did
#                             not return the token: a real fail
#   queue_not_drained         the bound ran out with retains still pending (the
#                             depth and the oldest age say how far behind)
#   unknown                   no write, or the queue could not be read
# memory_read_ok stays 1 only for recalled.
probe_memory() {
    local wok=0 rok=0 tok code start out deadline_ns resp body opid="" state=unknown drained=0
    tok="hx$(od -An -N8 -tx1 /dev/urandom 2>/dev/null | tr -d ' \n')"
    [[ "$tok" == hx ]] && tok="hx$(now_ns)"
    Q_DEPTH=-1 Q_OLDEST=-1 Q_OWN=-1
    start="$(now_ns)"
    deadline_ns=$((start + MEMORY_TIMEOUT * 1000000000))
    resp="$(curl -s --max-time 60 -w '\n%{http_code}' \
        -H 'Content-Type: application/json' \
        -d '{"text":"The hal0 install check code is hal0check'"$tok"'."}' \
        "$API/api/memory/add" 2>/dev/null)" || resp=""
    code="${resp##*$'\n'}"
    body="${resp%$'\n'*}"
    if [[ "$body" =~ \"operation_id\":\ *\"([A-Za-z0-9_-]{1,100})\" ]]; then opid="${BASH_REMATCH[1]}"; fi
    if [[ "$code" =~ ^2[0-9][0-9]$ ]]; then
        wok=1
        while :; do
            out=""
            if [[ -n "$HAL0_BIN" ]]; then
                out="$(timeout -k 2 60 "$HAL0_BIN" memory recall "$RECALL_QUERY" --json 2>/dev/null)" || out=""
            fi
            if [[ "$out" == *"$tok"* ]]; then
                rok=1
                state=recalled
                break
            fi
            # a queue seen drained before this recall, and the token still absent
            if ((drained)); then
                state=not_recalled_after_drain
                break
            fi
            # Drained means no retain pending AND the probe's own operation seen
            # done (or, when no operation id came back, nothing to look for). The
            # list is paged and unordered and an empty one exits 0, so a depth of
            # 0 alone says nothing about this write.
            if memory_queue_read "$opid"; then
                if ((Q_DEPTH == 0)) && { [[ -z "$opid" ]] || ((Q_OWN == 1)); }; then drained=1; fi
            fi
            if ((!drained)) && (($(now_ns) >= deadline_ns)); then break; fi
            sleep "$POLL_SLEEP"
        done
        if [[ "$state" == unknown ]] && ((Q_DEPTH > 0)); then state=queue_not_drained; fi
    fi
    emit memory_write_ok "$wok"
    emit memory_read_ok "$rok"
    emit memory_read_state "$state"
    emit memory_queue_depth "$Q_DEPTH"
    emit memory_queue_oldest_s "$Q_OLDEST"
    emit memory_write_op_done "$Q_OWN"
    # These APIs acknowledge a retain and return retrieved facts, respectively;
    # neither identifies an LLM responder. Do not substitute the extraction config.
    emit memory_write_model ""
    emit memory_read_model ""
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

# hermes_resolve: sets H_HOME, H_BASE (http://host:port) and H_KEY (empty when
# no usable key), plus H_CKEY and H_EKEY, the raw config.yaml and .env values the
# key came from (the diag redacts both). Used by probe_hermes and by diag.
hermes_resolve() {
    local home key host port base cfg
    local chost="" cport="" ckey="" ekey=""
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
    ekey="$(dotenv_get "$home/.env" API_SERVER_KEY)"
    if usable_key "$ckey"; then
        key="$ckey"
    else
        usable_key "$ekey" && key="$ekey"
    fi
    H_HOME="$home"
    H_BASE="$base"
    H_KEY="$key"
    H_CKEY="$ckey"
    H_EKEY="$ekey"
    return 0
}

probe_hermes() {
    local ok=0 secs=-1 model="" key base start deadline_ns resp rid st
    hermes_resolve
    key="$H_KEY"
    base="$H_BASE"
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
                    model="$(printf '%s' "$resp" | response_model hermes)"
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
    emit hermes_model "$model"
    emit hermes_model_source "${model:+run_runtime}"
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

# ---------------------------------------------------------------------------
# diag: why a probe failed, read before the guest is torn down
# ---------------------------------------------------------------------------
# Not key=value: text in two sections, `### recall` and `### agent`, each cut at
# 300 lines and 64 KiB (the cut says so on a last line). Run by run-shape.sh after
# `probe` and `post`, before the uninstall, and never part of the verdict. Every
# command runs under its own `timeout` (HAL0_COLLECT_DIAG_TIMEOUT, default 8 s;
# the recall command itself gets twice that, the reply poll HAL0_COLLECT_DIAG_
# HERMES_WAIT, default 25 s), so the whole run stays inside run-shape.sh's 180 s
# deadline (HAL0_MATRIX_TIMEOUT_DIAG). The arithmetic at T = 8: 14 bounded commands
# (recall section: the recall command 2T, the API recall, auth status, the worker
# lines and the journal, 6T in all; agent section: status, two systemctl, journal,
# stat, find, the first reply request, 7T; the reply poll's last request, T) is
# 14 x 8 = 112 s, plus the reply poll's wait of 25 s and one 5 s sleep = 142 s,
# 38 s inside 180. At 12 s it was 199 s, past the deadline.
# Nothing here prints a key or a token: the
# Hermes key goes to curl on stdin as in probe_hermes, and every section is
# redacted before it is cut (diag_redact).
DIAG_TIMEOUT="${HAL0_COLLECT_DIAG_TIMEOUT:-8}"
DIAG_HERMES_WAIT="${HAL0_COLLECT_DIAG_HERMES_WAIT:-25}"
DIAG_MAX_LINES=300
DIAG_MAX_BYTES=65536
DIAG_READ_BYTES=1048576 # what one section may read before it is redacted and cut
DIAG_SECRETS=()         # exact values to blank out: the Hermes key as read from config.yaml and .env
DIAG_TMP=""             # scratch directory (root-only, under /root), removed at the end

# diag_redact: stdin to stdout with keys blanked as <redacted>: the exact values
# the probe resolved (DIAG_SECRETS), a Bearer credential, the value of anything
# named *key, *token, *secret or *password (env, YAML and JSON forms), and any
# run of 40 or more key characters (hal0 mints keys with token_urlsafe(32), 43).
diag_redact() {
    local LC_ALL=C text s
    text="$(head -c "$DIAG_READ_BYTES"; printf x)"
    text="${text%x}"
    for s in ${DIAG_SECRETS[@]+"${DIAG_SECRETS[@]}"}; do
        if [[ -n "$s" ]]; then text="${text//"$s"/<redacted>}"; fi
    done
    printf '%s' "$text" | sed -E \
        -e "s/(Bearer[[:space:]]+)[^[:space:]\"',]+/\\1<redacted>/Ig" \
        -e "s/([A-Za-z0-9_-]*(key|token|secret|password|passwd)[\"']?[[:space:]]*[=:][[:space:]]*[\"']?)[^[:space:]\"',}]+/\\1<redacted>/Ig" \
        -e "s/[A-Za-z0-9_-]{40,}/<redacted>/g"
}

# diag_section NAME: stdin is the section's text. Prints the header, then the
# text redacted and cut at DIAG_MAX_BYTES and DIAG_MAX_LINES, with a marker line
# when it was cut.
diag_section() {
    local LC_ALL=C text cut=""
    local -a lines=()
    printf '### %s\n' "$1"
    text="$(diag_redact | head -c $((DIAG_MAX_BYTES + 1)); printf x)"
    text="${text%x}"
    if ((${#text} > DIAG_MAX_BYTES)); then
        text="${text:0:DIAG_MAX_BYTES}"
        cut="[cut: more than ${DIAG_MAX_BYTES} bytes]"
    fi
    text="${text%$'\n'}"
    if [[ -n "$text" ]]; then
        mapfile -t -n $((DIAG_MAX_LINES + 1)) lines <<<"$text"
        if ((${#lines[@]} > DIAG_MAX_LINES)); then
            lines=("${lines[@]:0:DIAG_MAX_LINES}")
            cut="[cut: more than ${DIAG_MAX_LINES} lines]"
        fi
        printf '%s\n' "${lines[@]}"
    fi
    if [[ -n "$cut" ]]; then printf '%s\n' "$cut"; fi
    return 0
}

# end_nl: stdin to stdout, with a newline added when the last line lacks one.
end_nl() {
    sed -e "\$a\\"
}

# diag_cmd SECONDS ARGV...: one command with its own deadline, stdin closed,
# stdout and stderr together, and its exit status on the line after (124: it ran
# out of time; 127: there is no such command).
diag_cmd() {
    local secs="$1" rc=0 shown
    shift
    shown="$*"
    shown="${shown/#"$HAL0_BIN"/hal0}"
    printf '$ %s\n' "$shown"
    if timeout -k 2 "$secs" "$@" 2>&1 </dev/null | end_nl; then
        rc=0
    else
        rc="${PIPESTATUS[0]}"
    fi
    printf '(exit %s)\n' "$rc"
}

# diag_head FILE: the first 4096 bytes of a file, ended by a newline.
diag_head() {
    head -c 4096 "$1" 2>/dev/null | end_nl || true
}

# diag_probe_window: sets W_SINCE and W_UNTIL from the file the probe left: its
# start time, and its end time plus 60 s. Empty when the probe left no usable
# time (it did not run, or it was cut before its end: then there is no end).
W_SINCE="" W_UNTIL=""
diag_probe_window() {
    local f="$ROOT/$PROBE_TIMES_FILE" line start="" end=""
    local re='^[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}$'
    W_SINCE=""
    W_UNTIL=""
    [[ -r "$f" ]] || return 0
    while IFS= read -r line || [[ -n "$line" ]]; do
        case "$line" in
            start=*) start="${line#start=}" ;;
            end=*) end="${line#end=}" ;;
        esac
    done <"$f"
    [[ "$start" =~ $re ]] || return 0
    W_SINCE="$start"
    if [[ "$end" =~ $re ]]; then
        W_UNTIL="$(date -d "$end + 60 seconds" '+%Y-%m-%d %H:%M:%S' 2>/dev/null)" || W_UNTIL=""
    fi
    return 0
}

# diag_workers ARGV...: the engine's journal command, kept to the lines about its
# workers and the retain and extraction it does, the newest DIAG_WORKER_LINES.
DIAG_WORKER_LINES=150
DIAG_WORKER_PATTERN='WORKER_TASK|PENDING_BREAKDOWN|WORKER_STATS|retain|extract'
diag_workers() {
    local rc=0 err=/dev/null
    [[ -z "$DIAG_TMP" ]] || err="$DIAG_TMP/worker-err"
    printf '$ %s | grep -E %s | tail -n %s\n' "$*" "'$DIAG_WORKER_PATTERN'" "$DIAG_WORKER_LINES"
    # stderr goes apart so the filter cannot drop it; the status is the command's.
    if timeout -k 2 "$DIAG_TIMEOUT" "$@" 2>"$err" </dev/null |
        { grep -E "$DIAG_WORKER_PATTERN" || true; } | tail -n "$DIAG_WORKER_LINES" | end_nl; then
        rc=0
    else
        rc="${PIPESTATUS[0]}"
    fi
    printf '(exit %s)\n' "$rc"
    if ((rc != 0)) && [[ "$err" != /dev/null ]]; then
        head -n 1 "$err" 2>/dev/null | head -c 300 | end_nl || true
    fi
}

diag_recall() {
    local rc=0 code="" d="$DIAG_TMP"
    local -a jargs
    printf 'probe_recall_command: hal0 memory recall "%s" --json\n' "$RECALL_QUERY"
    if [[ -z "$HAL0_BIN" ]]; then
        printf 'hal0 not found: the recall command and auth status were not run\n'
    elif [[ -z "$d" ]]; then
        printf 'no scratch directory: the recall command was not run\n'
    else
        timeout -k 2 $((DIAG_TIMEOUT * 2)) "$HAL0_BIN" memory recall "$RECALL_QUERY" --json \
            >"$d/out" 2>"$d/err" </dev/null || rc=$?
        printf 'cli_exit=%s\n--- stdout\n' "$rc"
        head -c "$DIAG_MAX_BYTES" "$d/out" 2>/dev/null | end_nl || true
        printf -- '--- stderr\n'
        head -c "$DIAG_MAX_BYTES" "$d/err" 2>/dev/null | end_nl || true
    fi
    # The same query through the API, sent as probe_memory sends its write:
    # the same header and no credentials.
    if [[ -n "$d" ]]; then
        code="$(timeout -k 2 "$DIAG_TIMEOUT" curl -s -o "$d/api" -w '%{http_code}' --max-time "$DIAG_TIMEOUT" \
            -H 'Content-Type: application/json' \
            -d '{"query":"'"$RECALL_QUERY"'","max_tokens":4096}' \
            "$API/api/memory/recall" 2>/dev/null </dev/null)" || code=""
        printf 'api_recall_status=%s\n--- body (first 4096 bytes)\n' "${code:-none}"
        diag_head "$d/api"
    fi
    if [[ -n "$HAL0_BIN" ]]; then diag_cmd "$DIAG_TIMEOUT" "$HAL0_BIN" auth status; fi
    diag_probe_window
    if [[ -n "$W_SINCE" ]]; then
        # The engine's worker lines first, so the section's cap cuts the rest of
        # the window and not them: the newest DIAG_WORKER_LINES of them.
        jargs=(journalctl -u hindsight-api --since "$W_SINCE")
        if [[ -n "$W_UNTIL" ]]; then jargs+=(--until "$W_UNTIL"); fi
        jargs+=(-o short-iso --no-pager)
        diag_workers "${jargs[@]}"
        jargs=(journalctl -u hindsight-api -u hal0-api --since "$W_SINCE")
        if [[ -n "$W_UNTIL" ]]; then jargs+=(--until "$W_UNTIL"); fi
        jargs+=(-o short-iso --no-pager)
        diag_cmd "$DIAG_TIMEOUT" "${jargs[@]}"
    else
        printf 'probe times unknown: no journal window\n'
    fi
}

# diag_reply: one reply attempt exactly as probe_hermes makes it (the key on
# curl's stdin), with the HTTP status and the first 4 KiB of what came back.
diag_reply() {
    local d="$DIAG_TMP" code="" resp="" rid="" st="" deadline
    printf 'reply attempt as probe_hermes makes it: POST %s/v1/runs\n' "$H_BASE"
    if [[ -z "$H_KEY" ]]; then
        printf 'no usable key: no request made\n'
        return 0
    fi
    if [[ -z "$d" ]]; then
        printf 'no scratch directory: no request made\n'
        return 0
    fi
    code="$(printf 'Authorization: Bearer %s\n' "$H_KEY" | timeout -k 2 "$DIAG_TIMEOUT" curl -s \
        -o "$d/run" -w '%{http_code}' --max-time "$DIAG_TIMEOUT" -H @- \
        -H 'Content-Type: application/json' -d '{"input":"'"$PROMPT"'"}' \
        "$H_BASE/v1/runs" 2>/dev/null)" || code=""
    printf 'reply_status=%s\n--- body (first 4096 bytes)\n' "${code:-none}"
    diag_head "$d/run"
    resp="$(head -c 65536 "$d/run" 2>/dev/null)" || resp=""
    if [[ "$resp" =~ \"run_id\":\ *\"([A-Za-z0-9_.:-]+)\" ]]; then
        rid="${BASH_REMATCH[1]}"
        deadline=$((SECONDS + DIAG_HERMES_WAIT))
        while :; do
            code="$(printf 'Authorization: Bearer %s\n' "$H_KEY" | timeout -k 2 "$DIAG_TIMEOUT" curl -s \
                -o "$d/run" -w '%{http_code}' --max-time "$DIAG_TIMEOUT" -H @- \
                "$H_BASE/v1/runs/$rid" 2>/dev/null)" || code=""
            resp="$(head -c 65536 "$d/run" 2>/dev/null)" || resp=""
            st=""
            [[ "$resp" =~ \"status\":\ *\"([a-z_]+)\" ]] && st="${BASH_REMATCH[1]}"
            case "$st" in failed | cancelled | interrupted | completed) break ;; esac
            ((SECONDS >= deadline)) && break
            sleep "$POLL_SLEEP"
        done
        printf 'run_status=%s run_http=%s\n--- run body (first 4096 bytes)\n' "${st:-unknown}" "${code:-none}"
        diag_head "$d/run"
    fi
    return 0
}

diag_agent() {
    local ts="" home="$H_HOME"
    local re='^[A-Za-z0-9 :+.-]{1,60}$'
    if [[ -n "$HAL0_BIN" ]]; then
        diag_cmd "$DIAG_TIMEOUT" "$HAL0_BIN" agent status
    else
        printf 'hal0 not found: agent status was not run\n'
    fi
    diag_cmd "$DIAG_TIMEOUT" systemctl show hal0-agent@hermes -p ActiveState,SubState,NRestarts,ExecMainStatus,User,Group
    ts="$(timeout -k 2 "$DIAG_TIMEOUT" systemctl show hal0-agent@hermes -p ActiveEnterTimestamp --value 2>/dev/null </dev/null)" || ts=""
    if [[ "$ts" =~ $re ]]; then
        diag_cmd "$DIAG_TIMEOUT" journalctl -u hal0-agent@hermes --since "$ts" --no-pager -o short-iso
    else
        printf 'no ActiveEnterTimestamp: the last 200 journal lines instead\n'
        diag_cmd "$DIAG_TIMEOUT" journalctl -u hal0-agent@hermes -n 200 --no-pager -o short-iso
    fi
    # Who owns what the agent writes: the Hermes home the probe uses (its .env and
    # config.yaml) and the agent's own state under /var/lib/hal0 (hermes_layout.py,
    # the provision.json under state/agents), two levels deep and no more.
    diag_cmd "$DIAG_TIMEOUT" stat -c '%U:%G %a %n' "$home" "$home/.env" "$home/config.yaml" \
        "$ROOT/var/lib/hal0" "$ROOT/var/lib/hal0/state/agents/hermes" "$ROOT/var/lib/hal0/hermes" \
        "$ROOT/var/lib/hal0/venvs/hermes" "$ROOT/etc/hal0/agents" "$ROOT/etc/hal0/agents/hermes.env"
    diag_cmd "$DIAG_TIMEOUT" find "$ROOT/var/lib/hal0" -maxdepth 2 -exec stat -c '%U:%G %a %n' {} +
    diag_reply
}

diag_main() {
    local s
    [[ "$DIAG_TIMEOUT" =~ ^[1-9][0-9]{0,3}$ ]] || DIAG_TIMEOUT=8
    [[ "$DIAG_HERMES_WAIT" =~ ^[0-9]{1,4}$ ]] || DIAG_HERMES_WAIT=25
    hermes_resolve || true
    DIAG_SECRETS=()
    for s in "$H_KEY" "$H_CKEY" "$H_EKEY"; do
        if usable_key "$s"; then DIAG_SECRETS+=("$s"); fi
    done
    mkdir -p "$ROOT/root" 2>/dev/null || true
    DIAG_TMP="$(umask 077 && mktemp -d "$ROOT/root/.hal0-diag.XXXXXX" 2>/dev/null)" || DIAG_TMP=""
    diag_recall 2>&1 | diag_section recall || true
    diag_agent 2>&1 | diag_section agent || true
    if [[ -n "$DIAG_TMP" ]]; then rm -rf -- "$DIAG_TMP" 2>/dev/null || true; fi
    return 0
}

main() {
    local mode="${1:-}"
    case "$mode" in
        pre)
            measure_disk || true
            measure_rx || true
            measure_setsid || true
            measure_failed_units pre_ || true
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
            probe_stamp start || true
            probe_health || true
            probe_doctor || true
            probe_chat || true
            probe_memory || true
            probe_hermes || true
            probe_stamp end || true
            ;;
        diag)
            PY=""
            find_python || true
            diag_main || true
            ;;
        *)
            echo "usage: collect.sh pre|post|probe|leftovers|diag" >&2
            ;;
    esac
    return 0
}

main "$@" || true
exit 0
