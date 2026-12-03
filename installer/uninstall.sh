#!/usr/bin/env bash
# hal0 uninstaller
#
# Usage:
#   sudo bash uninstall.sh             # conservative: stop+remove code/units/
#                                      #   venvs/binaries/containers; KEEP
#                                      #   /etc/hal0 + /var/lib/hal0 (models)
#   sudo bash uninstall.sh --purge     # clean slate: ALSO delete /etc/hal0,
#                                      #   /var/lib/hal0, the hal0 user+group,
#                                      #   podman images and the fastflowlm .deb
#   sudo bash uninstall.sh --force     # skip the --purge DELETE confirmation
#        bash uninstall.sh --dev       # remove dev-mode tree under $PWD/.hal0ai
#   HAL0_FORCE=1 sudo -E bash uninstall.sh # equivalent to --force
#        (the -E is required: plain `sudo` resets the environment on stock
#        distros — see the "Env overrides" note below — so a bare `sudo`
#        silently drops HAL0_FORCE/HAL0_PREFIX/HAL0_PATH_LINK)
#
# What the CONSERVATIVE default removes (system mode): the hal0-api /
# hal0-openwebui / hal0-slot@ / hal0-agent@ / hermes-gateway /
# hindsight-api units (+ drop-in dirs), every hal0 podman CONTAINER
# (openwebui, hal0-slot-*; ComfyUI runs as a slot), the FHS code tree + shared venv
# (/usr/lib/hal0), the install PREFIX (/opt/hal0), the per-agent venvs
# (/var/lib/hal0/venvs/*), the Hindsight engine venv, and the
# /usr/local/bin/{hal0,hal0-agent,hermes} shims. It deliberately KEEPS
# /etc/hal0 (config, including the agents' policy and override files under
# /etc/hal0/agents) and /var/lib/hal0 (models, registry, OpenWebUI state,
# and the agents' identity secret and data directories under
# /var/lib/hal0/agents) so a re-install reuses them. A bundled agent's own
# upstream packages (Pi's npm packages) stay installed with that state.
#
# Both a default run and --purge (system mode) also undo the two host-wide
# changes the installer made, only where hal0 demonstrably made them:
#   - Avahi: removes hal0.service and hal0-addon-*.service, and the host-name=
#     pin in avahi-daemon.conf when the installer's marker comment is directly
#     above it. It only REPORTS, and does not reset, the group and mode set on
#     /etc/avahi/services (the installer keeps no record of the old values).
#   - podman: restores containers.conf's apparmor_profile to what it was before
#     the installer set it to "unconfined", using the record the installer
#     keeps; with no record it changes nothing and says what it found.
#
# Both also stop everything that runs as the hal0 account BEFORE any unit file or
# code is deleted (#3544): every hal0 unit is stopped (Open WebUI and the bench
# first, then the API, then what the API can start again, and the slots last),
# hal0's user manager and login sessions are
# ended, then the script waits (up to about 30 seconds in all) for the account's
# processes to go; what is left gets TERM, then KILL, selected by uid only, so
# another account's process is never signalled. That is done only when the
# account looks like hal0's service account (a system uid with a nologin or
# false shell); an account named hal0 that looks like a person's is left alone.
#
# --purge ALSO removes: the bundled agents' upstream packages, /etc/hal0, /var/lib/hal0,
# the hal0 system user AND group, hal0's own podman IMAGES (ghcr.io/hal0ai/, and
# any other image, tagged or not, that a hal0 container ran), the engine drop-in files
# hal0 wrote under /etc/systemd/system/hindsight-api.service.d (the directory
# only if nothing else is in it), /var/log/hal0, /run/hal0, and the
# fastflowlm .deb — a true clean slate for fresh test installs.
#
# Every step is best-effort and continue-on-error: the uninstaller NEVER
# aborts mid-teardown on an already-gone target or a failing step. It
# tallies soft failures and reports them at the end (non-zero exit only
# if something could not be torn down).
#
# What --purge does NOT remove (documented, deliberate): host apt
# packages other than fastflowlm (libxrt-npu2, libxrt-utils-npu, ffmpeg, boost, podman
# itself) — these are general-purpose system libraries that other
# software may depend on, so removing them is out of scope. podman/
# docker themselves are left installed.
#
# Env overrides:
#   HAL0_FORCE          1 == --force (skip the --purge DELETE confirmation)
#   HAL0_PREFIX        installation root (default /opt/hal0; --dev defaults
#                      to $PWD/.hal0ai). When set, --dev path layout is used
#                      so the uninstall mirrors the matching install.sh run.
#   HAL0_PATH_LINK     PATH symlink to remove (default /usr/local/bin/hal0;
#                      ignored in --dev mode)
#
# IMPORTANT: these are read from the environment BEFORE this script re-execs
# itself under sudo (see the root check below). Stock distro sudoers use
# `Defaults env_reset`, so a plain `HAL0_FORCE=1 sudo bash uninstall.sh`
# loses HAL0_FORCE/HAL0_PREFIX/HAL0_PATH_LINK the moment sudo starts the
# child shell — the non-root invocation reads them fine, but the re-exec'd
# root process would see unset vars again unless we forward them explicitly
# (mirrors install.sh's `exec sudo -E VAR=... bash "$0" "$@"` at
# install.sh:242). Either pass `sudo -E` yourself, or just set the vars —
# this script forwards them across the re-exec either way.

# NOTE on shell options: we deliberately do NOT use `set -e` (errexit) here.
# An uninstaller's whole job is to tear down a possibly-partial install where
# many targets are legitimately already gone, services already stopped, or
# external tools (systemctl/podman/userdel/apt) return non-zero for benign
# reasons. Under `set -e` + a fatal ERR trap, the FIRST such non-zero aborted
# the entire teardown — this is the root cause of the "v0.4 uninstall threw
# lots of errors and left state behind" report: one early failure (e.g.
# `systemctl disable` of an absent unit, or `podman rm` of a running
# container) killed the run before it reached the data/user/image cleanup.
# Instead we keep `-u` (catch unset vars) and `pipefail`, make every
# destructive step best-effort, and tally soft failures for a final report.
set -uo pipefail
IFS=$'\n\t'

# ── Colour helpers ────────────────────────────────────────────────────────────
if [[ -t 1 ]]; then
    RED='\033[0;31m'; YELLOW='\033[1;33m'; GREEN='\033[0;32m'
    BOLD='\033[1m'; RESET='\033[0m'
else
    RED=''; YELLOW=''; GREEN=''; BOLD=''; RESET=''
fi

info()  { printf "${GREEN}✔${RESET}  %s\n" "$*"; }
warn()  { printf "${YELLOW}!${RESET}  %s\n" "$*" >&2; }
error() { printf "${RED}✗${RESET}  %s\n" "$*" >&2; }
step()  { printf "\n${BOLD}── %s${RESET}\n" "$*"; }
die()   { error "$*"; exit 1; }

# ── Soft-failure tally ────────────────────────────────────────────────────────
# Every teardown step that COULD fail records a soft failure instead of
# aborting. The count drives the final exit code so CI / scripted callers can
# still tell a fully-clean teardown from a partial one, without ever leaving
# state behind because of an early error.
SOFT_FAILURES=0
soft_fail() { warn "$*"; SOFT_FAILURES=$((SOFT_FAILURES + 1)); }

# rm_path <path> — best-effort recursive remove with a uniform log line.
# Reports "removed" / "not present" / soft-fails (never aborts).
rm_path() {
    local target="$1"
    if [[ -e "$target" || -L "$target" ]]; then
        if rm -rf "$target" 2>/dev/null; then
            info "Removed ${target}"
        else
            soft_fail "Could not remove ${target}"
        fi
    else
        info "${target} not present"
    fi
}

# ── Host-wide changes the installer made (#4008) ──────────────────────────────
# Two changes live on files that belong to the whole host, not to hal0. The rule
# for both is: undo only what hal0 demonstrably did, never guess. Both run in a
# default uninstall, not only under --purge (see the call site below).

# undo_avahi_changes — what install.sh left in Avahi's configuration.
#   - removes hal0.service and hal0-addon-*.service from the services directory
#     (both names are hal0's own; any other file there is left alone);
#   - removes the host-name= pin from avahi-daemon.conf, but only a host-name=
#     with the installer's marker comment directly above it (the same test
#     install.sh's sync_avahi_hostname uses to recognise its own pin). A
#     host-name= without the marker is the person's. If the installer replaced
#     an earlier value, that value is not restored (the installer warns of
#     this); the line says the name is back to the system default. When the file
#     holds nothing but [server], the marker and the pin, the installer created
#     it from nothing: it is removed rather than left with a bare [server];
#   - the group and mode install.sh set on the services directory are NOT reset:
#     install.sh keeps no record of what they were, so one line names the
#     directory and what hal0 set, and the person decides.
# Avahi is restarted once, best effort, when a file changed (a conf change needs
# a restart, as in install.sh). Paths: HAL0_AVAHI_CONF (install.sh's own seam),
# HAL0_AVAHI_SERVICES_DIR. A host without Avahi, or a second run, prints nothing.
undo_avahi_changes() {
    local conf="${HAL0_AVAHI_CONF:-/etc/avahi/avahi-daemon.conf}"
    local services_dir="${HAL0_AVAHI_SERVICES_DIR:-/etc/avahi/services}"
    # Must stay identical to the marker in install.sh's sync_avahi_hostname.
    local marker="# managed by hal0 install.sh — HAL0_HOSTNAME sync (#2060)"
    local changed=0 removed_files=0 service_file tmp rc

    if [[ -d "${services_dir}" ]]; then
        for service_file in "${services_dir}/hal0.service" "${services_dir}"/hal0-addon-*.service; do
            [[ -e "${service_file}" || -L "${service_file}" ]] || continue
            rm_path "${service_file}"
            if [[ ! -e "${service_file}" && ! -L "${service_file}" ]]; then
                changed=1
                removed_files=$((removed_files + 1))
            fi
        done
    fi

    # With no avahi-daemon.conf the installer creates one holding exactly
    # [server], the marker and the pin (install.sh's sync_avahi_hostname). A file
    # of just those three lines has nothing else in it: removing the pin would
    # leave a bare [server] header, so the file the installer created goes
    # instead. Any other content keeps the file (next branch).
    if [[ -f "${conf}" ]] && grep -qxF -- "${marker}" "${conf}" 2>/dev/null \
        && awk -v marker="${marker}" '
            NF {
                n++
                if (n == 1 && $0 != "[server]") bad = 1
                if (n == 2 && $0 != marker) bad = 1
                if (n == 3 && $0 !~ /^host-name=[^ \t]+$/) bad = 1
            }
            END { exit (n == 3 && !bad) ? 0 : 1 }
        ' "${conf}" 2>/dev/null; then
        if rm -f "${conf}" 2>/dev/null; then
            changed=1
            info "avahi: removed ${conf}, which the installer created only to hold its host-name pin; the announced name is back to the system default"
        else
            soft_fail "Could not remove ${conf}, which the installer created only to hold its host-name pin"
        fi
    elif [[ -f "${conf}" ]] && grep -qxF -- "${marker}" "${conf}" 2>/dev/null; then
        tmp="$(mktemp "${conf}.XXXXXX" 2>/dev/null)" || tmp=""
        if [[ -z "${tmp}" ]]; then
            soft_fail "Could not write next to ${conf} to remove hal0's host-name pin"
        else
            # Drop a marker line only when the very next line is an active
            # host-name= (a commented #host-name= is documentation); exit 3
            # when there is no such pair, so the file is not replaced.
            rc=0
            awk -v marker="${marker}" '
                pending {
                    pending = 0
                    if ($0 ~ /^[ \t]*host-name[ \t]*=/) { removed = 1; next }
                    print marker
                }
                $0 == marker { pending = 1; next }
                { print }
                END { if (pending) print marker; exit removed ? 0 : 3 }
            ' "${conf}" > "${tmp}" 2>/dev/null || rc=$?
            if [[ "${rc}" -ne 0 ]]; then
                rm -f "${tmp}"
            else
                chmod --reference="${conf}" "${tmp}" 2>/dev/null || chmod 0644 "${tmp}" 2>/dev/null || true
                if mv -f "${tmp}" "${conf}" 2>/dev/null; then
                    changed=1
                    info "avahi: removed the host-name pin hal0 added to ${conf}; the announced name is back to the system default (a host-name= it replaced earlier is not restored)"
                else
                    rm -f "${tmp}"
                    soft_fail "Could not update ${conf} to remove hal0's host-name pin"
                fi
            fi
        fi
    fi

    # Only worth saying in the run that removed hal0's files, so a re-run is quiet.
    if [[ "${removed_files}" -gt 0 && -d "${services_dir}" ]] \
        && [[ "$(stat -c '%G' "${services_dir}" 2>/dev/null)" == "hal0" ]]; then
        local dir_mode what fix
        dir_mode="$(stat -c '%a' "${services_dir}" 2>/dev/null)"
        what="group hal0"
        fix="chgrp root ${services_dir}"
        if [[ "${dir_mode}" =~ ^[0-7]+$ ]] && (( (8#${dir_mode} & 8#020) != 0 )); then
            what="group hal0 and group write access"
            fix="${fix} && chmod g-w ${services_dir}"
        fi
        if [[ "${PURGE:-0}" -eq 1 ]]; then
            info "avahi: ${services_dir} still has ${what}, which the installer set without recording the earlier values, hal0 left the directory as it is; if you confirm --purge, the hal0 group is removed, so give the directory back to root (the usual default is root:root, mode 0755): ${fix}"
        else
            info "avahi: ${services_dir} still has ${what}, which the installer set without recording the earlier values; hal0 left it as it is (the usual default is root:root, mode 0755; to restore it: ${fix})"
        fi
    fi

    if [[ "${changed}" -eq 1 ]]; then
        systemctl try-restart avahi-daemon.service 2>/dev/null || true
    fi
}

# undo_containers_apparmor — the apparmor_profile = "unconfined" that
# src/hal0/agents/containers_apparmor.py (run from the installer's preflight)
# may have written into containers.conf, where it applies to every podman
# container on the host. The logic is in the module, not here: it restores the
# previous state only when its install-time record exists and the file still
# holds the line it wrote, and with no record it changes nothing and says so.
# Run with the interpreter the installer uses for the module (the shared venv's
# python, -I -m hal0.agents.containers_apparmor) BEFORE ${LIB_DIR} and the
# record under ${ETC_DIR} are removed. A venv from before this change has no
# undo (and would run its podman fix on an unknown argument), so it is asked
# first. With no usable Python the same sentence the module prints is printed
# here instead. Path seams: HAL0_APPARMOR_CONF, HAL0_APPARMOR_RECORD.
undo_containers_apparmor() {
    local conf="${HAL0_APPARMOR_CONF:-/etc/containers/containers.conf}"
    local py="${LIB_DIR}/venv/bin/python" out="" rc=0 line
    if [[ -x "${py}" ]] \
        && timeout 60 "${py}" -I -c 'import sys; from hal0.agents import containers_apparmor as m; sys.exit(0 if hasattr(m, "undo_unconfined") else 1)' >/dev/null 2>&1; then
        out="$(timeout 60 "${py}" -I -m hal0.agents.containers_apparmor --undo 2>&1)" || rc=$?
        while IFS= read -r line; do
            [[ -n "${line}" ]] && info "${line}"
        done <<< "${out}"
        if [[ "${rc}" -eq 124 ]]; then
            soft_fail "Could not undo the apparmor_profile setting in ${conf}: the undo did not finish within 60 seconds, so the file was left as it is"
        elif [[ "${rc}" -ne 0 ]]; then
            soft_fail "Could not undo the apparmor_profile setting in ${conf} (see above)"
        fi
        return 0
    fi
    # No Python that can do it. Same test as the module's: the exact line, in
    # [containers] (spacing inside the header and CRLF line ends tolerated).
    if [[ -f "${conf}" ]] && awk '
        /^[ \t]*\[/ { in_containers = ($0 ~ /^[ \t]*\[[ \t]*containers[ \t]*\]/) }
        in_containers && $0 ~ /^[ \t]*apparmor_profile = "unconfined"[ \t\r]*$/ { found = 1 }
        END { exit found ? 0 : 1 }
    ' "${conf}" 2>/dev/null; then
        local record="${HAL0_APPARMOR_RECORD:-/etc/hal0/containers-apparmor-previous}"
        if [[ -e "${record}" || -L "${record}" ]]; then
            info "${conf} sets apparmor_profile = \"unconfined\" under [containers], which hal0 recorded setting at install, but the undo could not run because no Python that can do it is left, so hal0 left it as it is; delete that line from the file if you do not want it (the record of what was there before is ${record})."
        else
            # Must stay word for word the module's unmanaged_unconfined_note().
            info "${conf} sets apparmor_profile = \"unconfined\" under [containers], which hal0 may have set on an earlier install and which makes containers on this host run without AppArmor confinement; hal0 left it as it is, so delete that line from the file if you do not want it."
        fi
    fi
}

# ── hal0's own processes, containers and account (#3544) ──────────────────────
# The rule for everything below: only the hal0 account's processes are ever
# signalled (selected by uid, never by a name pattern), and only hal0's own
# containers, images and paths are removed. Each of these is a function so the
# order at the call sites (stop, wait, signal, delete, then userdel) is the
# only thing the main flow has to get right.

# hal0_uid — the numeric uid of the hal0 account; fails when there is none.
hal0_uid() {
    local uid
    uid="$(id -u hal0 2>/dev/null)" || return 1
    [[ "${uid}" =~ ^[0-9]+$ ]] || return 1
    printf '%s\n' "${uid}"
}

# hal0_service_account — succeeds only when the account named hal0 looks like
# the one install.sh creates (`useradd --system --shell /usr/sbin/nologin hal0`):
# a system uid (above 0 and below UID_MIN from login.defs, 1000 when that cannot
# be read) AND a shell of nologin or false. install.sh reuses ANY account already named hal0,
# so on a box where that name is a person's own account, ending its sessions or
# signalling its processes would be wrong. Then one warning is printed (once per
# run) and the caller skips. HAL0_LOGIN_DEFS is a test seam.
hal0_service_account() {
    local entry uid shell uid_min rc=0
    entry="$(getent passwd hal0 2>/dev/null)" || rc=$?
    # 127: getent is not installed. Nothing proves the account is a person's, but
    # nothing proves it is hal0's either, so it is left alone and the message
    # says the check could not be made.
    if [[ "${rc}" -eq 127 ]]; then
        if [[ "${HAL0_ACCOUNT_WARNED:-0}" -ne 1 ]]; then
            HAL0_ACCOUNT_WARNED=1
            warn "The account named hal0 could not be checked (getent is not available), so its login sessions and processes were left alone and the account was kept"
        fi
        return 1
    fi
    [[ "${rc}" -eq 0 ]] || entry=""
    uid="$(printf '%s\n' "${entry}" | awk -F: 'NR == 1 {print $3}')"
    shell="$(printf '%s\n' "${entry}" | awk -F: 'NR == 1 {print $7}')"
    uid_min="$(awk '$1 == "UID_MIN" {print $2; exit}' "${HAL0_LOGIN_DEFS:-/etc/login.defs}" 2>/dev/null || true)"
    [[ "${uid_min}" =~ ^[0-9]+$ ]] || uid_min=1000
    # uid 0 is below UID_MIN but is root: `loginctl terminate-user hal0` for a
    # root alias would end root's sessions (maybe the one running this), and
    # userdel would delete a name of root. Refused here, so every caller is covered.
    if [[ "${uid}" =~ ^[0-9]+$ ]] && (( 10#${uid} == 0 )); then
        if [[ "${HAL0_ACCOUNT_WARNED:-0}" -ne 1 ]]; then
            HAL0_ACCOUNT_WARNED=1
            warn "The account named hal0 has uid 0 (root's), so it is not hal0's service account: no login session was ended, no process signalled and the account was kept"
        fi
        return 1
    fi
    # 10# : a value with a leading zero is decimal, not octal, inside (( )).
    if [[ "${uid}" =~ ^[0-9]+$ ]] && (( 10#${uid} < 10#${uid_min} )); then
        case "${shell##*/}" in
            nologin|false) return 0 ;;
        esac
    fi
    if [[ "${HAL0_ACCOUNT_WARNED:-0}" -ne 1 ]]; then
        HAL0_ACCOUNT_WARNED=1
        warn "The account named hal0 (uid ${uid:-unknown}, shell ${shell:-none}) looks like a person's account, not hal0's service account (a uid below ${uid_min} with a nologin or false shell): its login sessions and processes were left alone and the account was kept"
    fi
    return 1
}

# hal0_pids <uid> — the processes whose real uid is <uid>, one per line.
hal0_pids() {
    pgrep -U "$1" 2>/dev/null || true
}

# wait_hal0_gone <uid> <seconds> — poll until no process of <uid> is left.
# Returns 1 when some are still there after <seconds>. HAL0_PROCESS_POLL_SECS
# is the poll interval (a test seam; the default is one second).
wait_hal0_gone() {
    local uid="$1" secs="$2" deadline
    deadline=$((SECONDS + secs))
    while [[ -n "$(hal0_pids "${uid}")" ]]; do
        (( SECONDS >= deadline )) && return 1
        sleep "${HAL0_PROCESS_POLL_SECS:-1}"
    done
    return 0
}

# stop_hal0_units — stop and disable every hal0 unit (system mode only).
# Static units the installer writes, plus two legacy units kept for
# old-install cleanup: hal0-caddy (pre-v0.3 auth/Caddy removal) and
# hal0-lemonade (pre lemonade-removal epic). The current installer writes
# neither, but an install that predates those changes still has the unit on
# disk, and a stale hal0-lemonade restart-loops with 203/EXEC once its
# placeholder binary is gone, so tear it down too. hal0.target (r5-sync-
# assessment §6.1): its own suffix is embedded so the bare-name-defaults-to-
# .service systemctl calls below still resolve it correctly. The bench timer
# and worker run as hal0 (and the worker restarts on failure); the honcho
# units are swept from the unit directory below, so they are stopped here
# first instead of being left running from a deleted file.
#
# ORDER matters: the slots (hal0-slot@*) are stopped AFTER hal0's own programs.
# A slot is started again by a program, not by systemd alone: the API's
# dispatcher loads a slot on a request, hindsight-api calls the API (which
# reloads the memory slot), and the bench worker restores slots when an
# exclusive run ends, also when it is stopped. A slot stopped early therefore
# comes back (Restart=always, its container running as hal0's uid) and then
# userdel fails (#3544). The API can also start the agents, the gateway,
# hal0-hs-decide, hindsight-api and Open WebUI again through hal0's systemctl
# wrapper, so it goes before them. So: timers (nothing new starts);
# hal0-openwebui (it has Wants=hal0-api.service and Restart=always, so while it
# is up a stopped API returns); the bench worker and bench; hal0-api; the
# agents; the gateway; the honcho units; hal0-hs-decide; hindsight-api (the
# agents and the memory engine are stopped before the slot list is made, so
# they cannot start a slot after it); only THEN the slots, whose list is built at that
# moment (the `list-units` output plus every instance a Quadlet file names,
# because an inactive autoload=false slot is unloaded and not listed); then the
# forward, the legacy proxies and hal0.target. A stop is sent to EVERY unit
# whatever `is-active` says: a unit waiting to restart (`activating`, Restart=
# pending) is not "active", and only the stop cancels the pending restart; a
# stop of a stopped or absent unit is harmless.
stop_hal0_units() {
    local UNIT quadlet
    local -a SLOTS AGENTS

    # Timers first, so nothing new starts; then Open WebUI and the bench, then
    # the API.
    stop_hal0_unit_list hal0-bench.timer hal0-honcho-sync.timer hal0-openwebui \
        hal0-bench-worker hal0-bench hal0-api

    # What the API could start again through hal0's systemctl wrapper is
    # stopped now that the API is down. Any other hal0-agent@ instances (besides
    # hermes, stopped with them) are found now too, so a box that bootstrapped
    # extra agents tears them all down.
    AGENTS=()
    while IFS= read -r UNIT; do
        [[ "${UNIT}" == "hal0-agent@hermes.service" ]] && continue
        AGENTS+=("${UNIT%.service}")
    done < <(systemctl list-units --type=service --all --plain --no-legend 2>/dev/null \
        | awk '{print $1}' | grep '^hal0-agent@' || true)
    # (the ${arr[@]+...} form keeps an empty array safe under set -u on bash < 4.4)
    stop_hal0_unit_list ${AGENTS[@]+"${AGENTS[@]}"} hal0-agent@hermes \
        hermes-gateway hal0-honcho-sync hal0-honcho hal0-hs-decide hindsight-api

    # The slot list is built NOW, with everything that starts a slot stopped (a
    # list made earlier misses a slot the bench worker's restore or the API
    # started in between). A slot with autoload=false has no [Install] section
    # and an inactive one is unloaded, so `list-units` does not show it: every
    # instance a Quadlet file names is stopped too.
    SLOTS=()
    while IFS= read -r UNIT; do
        SLOTS+=("${UNIT}")
    done < <({
        systemctl list-units --type=service --all --plain --no-legend 2>/dev/null \
            | awk '{print $1}' | grep '^hal0-slot@' | sed 's/\.service$//' || true
        for quadlet in "${HAL0_QUADLET_DIR:-/etc/containers/systemd}"/hal0-slot@*.container; do
            [[ -e "${quadlet}" ]] || continue
            quadlet="${quadlet##*/}"
            # A name with a newline would print as two unit names: skip it.
            [[ "${quadlet}" == hal0-slot@* && "${quadlet}" != *$'\n'* ]] || continue
            printf '%s\n' "${quadlet%.container}"
        done
    } | sort -u)
    stop_hal0_unit_list ${SLOTS[@]+"${SLOTS[@]}"} \
        hal0-podman-forward hal0-caddy hal0-lemonade hal0.target
}

# stop_hal0_unit_list <unit>... — stop, and disable when enabled, each unit in
# turn (see the comment above stop_hal0_units).
stop_hal0_unit_list() {
    local UNIT state out
    for UNIT in "$@"; do
        state="$(systemctl is-active "${UNIT}" 2>/dev/null || true)"
        state="${state%%[[:space:]]*}"
        if out="$(systemctl stop "${UNIT}" 2>&1)"; then
            case "${state}" in
                active|activating|deactivating|reloading) info "Stopped ${UNIT}${state:+ (was ${state})}" ;;
                *) info "${UNIT} not running" ;;
            esac
        else
            case "${state}" in
                active|activating|deactivating|reloading)
                    warn "Could not stop ${UNIT} (${state})${out:+: ${out}}" ;;
                *) info "${UNIT} not running" ;;
            esac
        fi
        if systemctl is-enabled "${UNIT}" &>/dev/null 2>&1; then
            if systemctl disable "${UNIT}"; then
                info "Disabled ${UNIT}"
            else
                warn "Could not disable ${UNIT}"
            fi
        fi
    done
}

# stop_hal0_user_manager — Hermes v0.22's `hermes gateway install --system
# --run-as-user hal0` turns systemd linger on for hal0 so its cron/kanban
# workers reach `systemd-run --user` (ADR-0034 decision 6). Turn it off with the
# gateway, then end hal0's user manager and sessions outright: disabling linger
# alone only stops the manager when no session holds it, and what hal0's
# workers started through it would otherwise outlive the teardown.
# `terminate-user` names the hal0 account only. Best-effort, like every step
# here; skipped when there is no hal0 account. HAL0_LINGER_FILE is a test seam.
stop_hal0_user_manager() {
    local linger="${HAL0_LINGER_FILE:-/var/lib/systemd/linger/hal0}"
    command -v loginctl &>/dev/null || return 0
    hal0_uid >/dev/null || return 0
    # Only hal0's own service account: never end a person's session.
    hal0_service_account || return 0
    if [[ -e "${linger}" ]]; then
        if loginctl disable-linger hal0; then
            info "Disabled systemd linger for hal0"
        else
            soft_fail "Could not disable systemd linger for hal0"
        fi
    fi
    if loginctl terminate-user hal0 &>/dev/null; then
        info "Ended hal0's user manager and sessions"
    fi
}

# settle_hal0_processes — after the units are stopped, wait for every process
# of the hal0 account to go; TERM what is left, then KILL what is left of that.
# Selected by uid only (pgrep/pkill -U), so another account's process is never
# touched, and never when hal0 maps to uid 0. The waits share one budget,
# HAL0_PROCESS_WAIT_SECS (default 15): all of it after the stop, two thirds
# after TERM, one third after KILL (30 seconds in all with the default).
# Skipped when there is no hal0 account. Runs before any unit file or code is
# removed, so a survivor is never left running from a deleted tree.
settle_hal0_processes() {
    local uid wait_secs term_secs kill_secs
    uid="$(hal0_uid)" || return 0
    # Only hal0's own service account (see hal0_service_account, which also
    # refuses uid 0): an account that merely carries the name belongs to a
    # person, whose processes stay.
    hal0_service_account || return 0
    # And `id` must agree that it is not root, whatever the passwd entry said.
    if [[ "${uid}" -eq 0 ]]; then
        warn "The hal0 account has uid 0 (root); not signalling any process"
        return 0
    fi
    wait_secs="${HAL0_PROCESS_WAIT_SECS:-15}"
    [[ "${wait_secs}" =~ ^[0-9]+$ ]] || wait_secs=15
    term_secs=$((wait_secs * 2 / 3))
    kill_secs=$((wait_secs / 3))

    if wait_hal0_gone "${uid}" "${wait_secs}"; then
        info "No process of the hal0 account is left"
        return 0
    fi
    info "Processes of hal0 (uid ${uid}) still run ${wait_secs}s after the stop ($(hal0_pids "${uid}" | tr '\n' ' ')): sending TERM"
    pkill -TERM -U "${uid}" 2>/dev/null || true
    if wait_hal0_gone "${uid}" "${term_secs}"; then
        info "The hal0 account's processes ended after TERM"
        return 0
    fi
    info "Processes of hal0 (uid ${uid}) still run ${term_secs}s after TERM ($(hal0_pids "${uid}" | tr '\n' ' ')): sending KILL"
    pkill -KILL -U "${uid}" 2>/dev/null || true
    if wait_hal0_gone "${uid}" "${kill_secs}"; then
        info "The hal0 account's processes ended after KILL"
        return 0
    fi
    soft_fail "Processes of hal0 (uid ${uid}) survived KILL: $(hal0_pids "${uid}" | tr '\n' ' ')"
}

# remove_hal0_account — userdel then groupdel (--purge, after the settle above).
# When userdel fails, say which processes still run as hal0 (pid and command),
# since that is what blocks it.
remove_hal0_account() {
    local out running user_gid="" gentry gid gid_min
    if id hal0 &>/dev/null 2>&1; then
        # install.sh reuses ANY account already named hal0: only hal0's own
        # service account is deleted, never a person's (user or group).
        if ! hal0_service_account; then
            warn "The hal0 account was not confirmed as hal0's service account, so it and its group were kept (--purge did not delete them)"
            return 0
        fi
        # Its primary gid, read before userdel takes the entry away.
        user_gid="$(getent passwd hal0 2>/dev/null | awk -F: 'NR == 1 {print $4}')"
        [[ "${user_gid}" =~ ^[0-9]+$ ]] || user_gid=""
        if out="$(userdel hal0 2>&1)"; then
            info "Removed system user hal0"
        else
            soft_fail "Could not remove hal0 user${out:+: ${out}}"
            running="$(ps -U hal0 -o pid=,comm= 2>/dev/null || true)"
            if [[ -n "${running}" ]]; then
                warn "Still running as hal0 (pid command), which blocks removing the user:"
                while IFS= read -r out; do
                    [[ -n "${out}" ]] && warn "  ${out}"
                done <<< "${running}"
            fi
        fi
    else
        info "System user hal0 not present"
    fi

    # userdel removes the user but NOT the matching primary group (which
    # install.sh creates separately via `groupadd --system hal0`). Remove
    # it explicitly, but only when it looks like that group: a system gid
    # (above 0 and below GID_MIN from login.defs, 1000 when that cannot be
    # read) and, when the hal0 account was there, its primary group. Any
    # other group of that name is a person's and stays. groupdel refuses if
    # the group is still the primary group of a remaining user, or if it's
    # gone; both are fine to ignore here.
    if gentry="$(getent group hal0 2>/dev/null)"; then
        gid="$(printf '%s\n' "${gentry}" | awk -F: 'NR == 1 {print $3}')"
        gid_min="$(awk '$1 == "GID_MIN" {print $2; exit}' "${HAL0_LOGIN_DEFS:-/etc/login.defs}" 2>/dev/null || true)"
        [[ "${gid_min}" =~ ^[0-9]+$ ]] || gid_min=1000
        # 10# : a value with a leading zero is decimal, not octal, inside (( )).
        if ! [[ "${gid}" =~ ^[0-9]+$ ]] || (( 10#${gid} == 0 || 10#${gid} >= 10#${gid_min} )) \
            || { [[ -n "${user_gid}" ]] && (( 10#${gid} != 10#${user_gid} )); }; then
            warn "The group named hal0 (gid ${gid:-unknown}) does not look like hal0's (a system gid above 0 and below ${gid_min}${user_gid:+ that is the primary group of the hal0 account, gid ${user_gid}}), so it was kept"
        elif groupdel hal0 2>/dev/null; then
            info "Removed system group hal0"
        else
            warn "Could not remove group hal0 (still in use or already gone)"
        fi
    else
        info "System group hal0 not present"
    fi
}

# Image ids of hal0's containers, as <runtime>:<id>, recorded BEFORE the units
# are stopped (record_hal0_container_images). The images those containers ran
# can end up untagged (an update re-tags the name to a newer image and the old
# one becomes <none>), and an untagged image has no repository name to match. A
# container hal0 named is the only proof such an image is hal0's, so --purge
# removes a dangling image only when it is on this list. It has to be recorded
# before the stop: a slot container is removed when its unit stops and Open WebUI
# runs with --rm, so afterwards there is nothing left to inspect.
HAL0_CONTAINER_IMAGE_IDS=()

# is_hal0_container <name> — hal0's container naming:
#   - hal0-openwebui                (OpenWebUI)
#   - hal0-slot-<token>             (every slot, ComfyUI's included:
#                                    slots/naming.py slot_container_name)
# A container that only has "comfyui" in its name is somebody else's.
is_hal0_container() {
    case "$1" in
        hal0-openwebui|hal0-slot-*) return 0 ;;
    esac
    return 1
}

# record_hal0_container_images — remember the image id of each of hal0's
# containers (running or not), per runtime. podman reports it in `ps`
# ({{.ImageID}}); docker's `ps` has no such field, so it is asked per container.
record_hal0_container_images() {
    local _rt _line _cname _iid
    for _rt in podman docker; do
        command -v "${_rt}" >/dev/null 2>&1 || continue
        if [[ "${_rt}" == "podman" ]]; then
            while IFS= read -r _line; do
                _cname="${_line%% *}"
                _iid="${_line#* }"
                [[ -n "${_cname}" && "${_line}" == *" "* ]] || continue
                is_hal0_container "${_cname}" || continue
                _iid="${_iid#sha256:}"
                if [[ "${_iid}" =~ ^[0-9a-f]{12,64}$ ]]; then
                    HAL0_CONTAINER_IMAGE_IDS+=("${_rt}:${_iid}")
                fi
            done < <("${_rt}" ps -a --format '{{.Names}} {{.ImageID}}' 2>/dev/null || true)
        else
            while IFS= read -r _cname; do
                [[ -n "${_cname}" ]] || continue
                is_hal0_container "${_cname}" || continue
                _iid="$("${_rt}" inspect --format '{{.Image}}' "${_cname}" 2>/dev/null || true)"
                _iid="${_iid#sha256:}"
                if [[ "${_iid}" =~ ^[0-9a-f]{12,64}$ ]]; then
                    HAL0_CONTAINER_IMAGE_IDS+=("${_rt}:${_iid}")
                fi
            done < <("${_rt}" ps -a --format '{{.Names}}' 2>/dev/null || true)
        fi
    done
}

# remove_hal0_containers — stop + remove every hal0-created container. The unit
# stops SHOULD have taken the slot/openwebui containers down (ExecStopPost=
# podman rm -f), but a half-installed box can have orphaned containers whose
# units never got the memo (names: see is_hal0_container). Check both podman
# (current) and docker (docker-era installs) on one pass. `rm -f` stops-then-
# removes; absent containers are skipped silently.
remove_hal0_containers() {
    local _rt _cname
    for _rt in podman docker; do
        command -v "${_rt}" >/dev/null 2>&1 || continue
        while IFS= read -r _cname; do
            [[ -n "${_cname}" ]] || continue
            is_hal0_container "${_cname}" || continue
            if "${_rt}" rm -f "${_cname}" &>/dev/null; then
                info "Removed ${_rt} container ${_cname}"
            else
                soft_fail "Could not remove ${_rt} container ${_cname}"
            fi
        done < <("${_rt}" ps -a --format '{{.Names}}' 2>/dev/null || true)
    done
}

# is_recorded_hal0_image <runtime> <id> — the image <id> ran one of hal0's
# containers recorded in this run (either id may be the short 12-character form
# or the full 64-character one).
is_recorded_hal0_image() {
    local _entry _full
    [[ "$2" =~ ^[0-9a-f]{12,64}$ ]] || return 1
    for _entry in ${HAL0_CONTAINER_IMAGE_IDS[@]+"${HAL0_CONTAINER_IMAGE_IDS[@]}"}; do
        [[ "${_entry%%:*}" == "$1" ]] || continue
        _full="${_entry#*:}"
        if [[ "${_full}" == "$2"* || "$2" == "${_full}"* ]]; then
            return 0
        fi
    done
    return 1
}

# remove_hal0_images <runtime> — remove hal0's tagged images. An image is hal0's
# when its repository is under ghcr.io/hal0ai/, which only hal0 publishes (the
# hal0-runner-<key> images of manifest.json and the hal0-toolbox-<name> images
# the providers pull), or when a hal0 container recorded in this run ran it.
# Images hal0 pulls from other projects (Open WebUI, ggml-org's llama.cpp, the
# halogen server) go only in that second case: a person can have their own copy
# of those, under the same name. Untagged <none>:<none> images are left to
# remove_dangling_hal0_images. Never `rmi -f`: a forced remove would also delete
# the containers that use the image, so an image still in use is reported and
# kept. A digest-pinned pull lists as repo:<none>, and `rmi repo:<none>` names
# nothing, so that one goes by image id.
remove_hal0_images() {
    local _rt="$1" _line _img _id _ref
    while IFS= read -r _line; do
        [[ -n "${_line}" && "${_line}" == *" "* ]] || continue
        _img="${_line% *}"
        _id="${_line##* }"
        _id="${_id#sha256:}"
        [[ "${_id}" =~ ^[0-9a-f]{12,64}$ ]] || continue
        [[ "${_img}" != "<none>:<none>" ]] || continue
        case "${_img}" in
            ghcr.io/hal0ai/*) ;;
            *) is_recorded_hal0_image "${_rt}" "${_id}" || continue ;;
        esac
        _ref="${_img}"
        [[ "${_img}" == *":<none>" ]] && _ref="${_id}"
        if "${_rt}" rmi "${_ref}" &>/dev/null; then
            info "Removed ${_rt} image ${_img} (id ${_id})"
        else
            warn "Left ${_rt} image ${_img} (id ${_id}): still in use or already gone"
        fi
    done < <("${_rt}" images --format '{{.Repository}}:{{.Tag}} {{.ID}}' 2>/dev/null || true)
}

# remove_dangling_hal0_images <runtime> — remove the untagged (dangling) images
# that a hal0 container recorded in this run ran, by id. No label marks hal0's
# images reliably (ggml-org's llama.cpp and the Open WebUI project carry their
# own org.opencontainers.image.source), so a dangling image nobody can tie to a
# hal0 container is another program's and stays. Never `rmi -f`: a forced remove
# also deletes the containers that use the image, so an image a container of
# someone else still uses is reported and left.
remove_dangling_hal0_images() {
    local _rt="$1" _id
    [[ "${#HAL0_CONTAINER_IMAGE_IDS[@]}" -gt 0 ]] || return 0
    while IFS= read -r _id; do
        _id="${_id#sha256:}"
        is_recorded_hal0_image "${_rt}" "${_id}" || continue
        if "${_rt}" rmi "${_id}" &>/dev/null; then
            info "Removed untagged ${_rt} image ${_id} (it ran a hal0 container)"
        else
            warn "Left untagged ${_rt} image ${_id}: still in use or could not be removed"
        fi
    done < <("${_rt}" images --filter dangling=true --format '{{.ID}}' 2>/dev/null || true)
}

# remove_hal0_leftovers — paths hal0 writes outside ${ETC_DIR} and ${VAR_DIR}
# (--purge, system mode; the processes are gone by now):
#   - the engine drop-in directory: only the files hal0 writes there
#     (extraction-model.conf and showcase-lanes.conf: src/hal0/memory/
#     extraction_env.py, installer/wrappers/hal0-systemctl; and the two
#     isolation drop-ins an interrupted `hal0 memory embedder switch` or
#     `migrate fold-in` leaves: zzzz-hal0-embedder-switch.conf, embedder_switch.py,
#     zzzz-hal0-memory-fold-in.conf, fold_in.py; and the fixed offline-gate
#     drop-in zzzz-hal0-offline-gate.conf, #4003, which every uninstall already
#     removed above). zz-h0-98-llm-global-cap.conf is
#     hand-maintained and stays. The directory goes only when nothing else is
#     in it, and a file that is not hal0's is named;
#   - /var/log/hal0 and /run/hal0, which the agent unit's LogsDirectory= and
#     RuntimeDirectory= and the installer's logs create.
# One daemon-reload when a drop-in file went. Test seams: HAL0_HINDSIGHT_DROPIN_DIR,
# HAL0_LOG_DIR, HAL0_RUN_DIR.
remove_hal0_leftovers() {
    local dropin_dir="${HAL0_HINDSIGHT_DROPIN_DIR:-${UNIT_DIR}/hindsight-api.service.d}"
    local log_dir="${HAL0_LOG_DIR:-/var/log/hal0}"
    local run_dir="${HAL0_RUN_DIR:-/run/hal0}"
    local name file removed=0
    if [[ -d "${dropin_dir}" ]]; then
        for name in extraction-model.conf showcase-lanes.conf \
            zzzz-hal0-embedder-switch.conf zzzz-hal0-memory-fold-in.conf \
            zzzz-hal0-offline-gate.conf; do
            file="${dropin_dir}/${name}"
            [[ -e "${file}" || -L "${file}" ]] || continue
            rm_path "${file}"
            if [[ ! -e "${file}" && ! -L "${file}" ]]; then
                removed=1
            fi
        done
        if rmdir "${dropin_dir}" 2>/dev/null; then
            info "Removed ${dropin_dir}"
        else
            for file in "${dropin_dir}"/*; do
                [[ -e "${file}" || -L "${file}" ]] || continue
                info "Kept ${file}: hal0 did not write it, so ${dropin_dir} stays"
            done
        fi
    fi
    rm_path "${log_dir}"
    rm_path "${run_dir}"
    if [[ "${removed}" -eq 1 ]]; then
        if systemctl daemon-reload 2>/dev/null; then
            info "systemctl daemon-reload done"
        else
            soft_fail "systemctl daemon-reload failed"
        fi
    fi
}

# ── Parse flags ───────────────────────────────────────────────────────────────
# Default is now CONSERVATIVE: keep /etc/hal0 + /var/lib/hal0 (models) so a
# re-install reuses them. --purge flips PURGE=1 to wipe config, data, the
# system user/group, and podman images for a true reset. There are no aliases:
# --keep-data and --clean-slate are gone (#2866), and an unknown flag is an
# error (exit 2) rather than a warning, so a removed spelling can never fall
# through to a run the operator did not ask for.
PURGE=0
DEV_MODE=0
HAL0_FORCE="${HAL0_FORCE:-0}"

for arg in "$@"; do
    case "$arg" in
        --purge)     PURGE=1 ;;
        --force)     HAL0_FORCE=1 ;;
        --dev)       DEV_MODE=1 ;;
        --help|-h)
            cat <<'EOF'
Usage: uninstall.sh [--purge] [--force] [--dev]

  (default)      Conservative teardown: stop services, remove code/units/
                 venvs/binaries and every hal0 podman container, but KEEP
                 /etc/hal0 (config, agent policy) and /var/lib/hal0 (models,
                 registry, OpenWebUI state, agent identity and data) so a
                 re-install reuses them. A bundled agent's own packages stay.
                 First stops the hal0 units (Open WebUI and the bench, the
                 API, the agents and the memory engine, and the slots last),
                 ends hal0's own login sessions and waits for the hal0 service account's processes to go
                 (TERM, then KILL, by uid only; an account named hal0 that
                 looks like a person's is left alone).
                 Also undoes what the installer changed on the host: the Avahi
                 service files and host-name pin, and the podman AppArmor
                 setting it added (the services directory's group and mode are
                 reported, not reset).
  --purge        Clean slate: everything the default removes, PLUS the
                 bundled agents' packages, /etc/hal0, /var/lib/hal0, the hal0
                 system user+group (kept when it looks like a person's), hal0's own podman images (ghcr.io/hal0ai/,
                 and any other image a hal0 container ran), the engine
                 drop-in files hal0 wrote, /var/log/hal0, /run/hal0, and the
                 fastflowlm .deb. Prompts for DELETE confirmation unless
                 --force / HAL0_FORCE=1.
  --force        Skip the --purge DELETE confirmation prompt.
  --dev          Remove the dev-mode tree under $PWD/.hal0ai (or $HAL0_PREFIX);
                 no systemd / system-user / PATH-symlink operations performed.
                 Required to undo `install.sh --dev` without clobbering a host
                 install. (--purge under --dev removes the whole dev tree.)

  HAL0_FORCE=1   env var is equivalent to --force
  HAL0_PREFIX    override install root (default /opt/hal0, or $PWD/.hal0ai
                 when --dev). Path layout always mirrors install.sh.

Every step is best-effort: the uninstaller never aborts mid-teardown on an
already-gone target. It reports any soft failures and exits non-zero only if
something could not be removed.
EOF
            exit 0
            ;;
        *) error "Unknown flag: $arg (see --help)"; exit 2 ;;
    esac
done

# ── Compute paths (mirrors install.sh:89-100) ─────────────────────────────────
if [[ "${DEV_MODE}" -eq 1 ]]; then
    PREFIX="${HAL0_PREFIX:-${PWD}/.hal0ai}"
    ETC_DIR="${PREFIX}/etc/hal0"
    VAR_DIR="${PREFIX}/var/lib/hal0"
    UNIT_DIR="${PREFIX}/etc/systemd/system"
    LIB_DIR="${PREFIX}/usr/lib/hal0"
    info "Dev mode — all paths under ${PREFIX}"
else
    PREFIX="${HAL0_PREFIX:-/opt/hal0}"
    ETC_DIR="/etc/hal0"
    VAR_DIR="/var/lib/hal0"
    UNIT_DIR="/etc/systemd/system"
    LIB_DIR="/usr/lib/hal0"
fi

# ── Root check (system mode only) ─────────────────────────────────────────────
if [[ "${DEV_MODE}" -eq 0 && "$(id -u)" -ne 0 ]]; then
    if command -v sudo &>/dev/null; then
        # -E (mirrors install.sh:242) PLUS explicit VAR=value forwarding: stock
        # sudoers `Defaults env_reset` strips HAL0_FORCE/HAL0_PREFIX/
        # HAL0_PATH_LINK from the re-exec'd root process even with -E if the
        # admin's sudoers doesn't env_keep them, so forward the values we
        # already read in THIS (non-root) shell explicitly rather than relying
        # on -E alone. Without this, `HAL0_FORCE=1 sudo bash uninstall.sh`
        # silently loses HAL0_FORCE (--purge then hits the interactive DELETE
        # prompt) and `HAL0_PREFIX=/custom bash uninstall.sh` re-execs to root
        # targeting the default /opt/hal0 instead of the custom prefix.
        exec sudo -E HAL0_FORCE="${HAL0_FORCE:-0}" HAL0_PREFIX="${HAL0_PREFIX:-}" \
            HAL0_PATH_LINK="${HAL0_PATH_LINK:-}" bash "$0" "$@"
    else
        die "Must run as root or have sudo available."
    fi
fi

# Intentionally NO fatal ERR trap. Earlier versions ran
#   trap 'error "Uninstall failed at line ${LINENO}."; exit 1' ERR
# under `set -e`, so the first benign non-zero (a missing unit, an
# already-stopped container) aborted the whole teardown and left state
# behind. Teardown steps below are all best-effort (see soft_fail/rm_path).

# ── Stop + disable units (system mode only) ───────────────────────────────────
if [[ "${DEV_MODE}" -eq 0 ]]; then
    step "Stopping services"

    # Stop every hal0 unit, end hal0's user manager, then wait for the hal0
    # account's processes to go (TERM, then KILL, only by uid): all of it
    # BEFORE a unit file or any code is removed below, so nothing is left
    # running from a deleted tree and the account can be removed (#3544). A
    # default run does the same: it deletes the same code.
    #
    # First note the image of each hal0 container: stopping a slot's unit removes
    # its container and Open WebUI runs with --rm, so afterwards there is nothing
    # to ask (the untagged images --purge removes are identified this way).
    record_hal0_container_images
    stop_hal0_units
    stop_hal0_user_manager
    settle_hal0_processes

    # Stop + remove every hal0-created container.
    remove_hal0_containers

    # Drop the DOCKER-USER podman0 ACCEPT rules added by hal0-podman-forward.
    # Best-effort: harmless if iptables is absent or the rules were never added.
    if command -v iptables >/dev/null 2>&1; then
        iptables -D DOCKER-USER -i podman0 -j ACCEPT 2>/dev/null || true
        iptables -D DOCKER-USER -o podman0 -j ACCEPT 2>/dev/null || true
    fi
else
    step "Skipping systemd / docker stop (dev mode)"
fi

# ── Host-wide changes (system mode only, #4008) ───────────────────────────────
# Undo the Avahi and containers.conf changes install.sh made on the host. A
# default run does this too: both files belong to the whole host, and nothing
# else would ever undo them. Order matters. The containers.conf undo needs the
# shared venv under ${LIB_DIR} and the record under ${ETC_DIR}, so it runs
# before "Removing code" and before --purge deletes ${ETC_DIR}. --dev never
# wrote either change (install.sh --dev never touches /etc/avahi or podman's
# configuration) and so undoes neither.
if [[ "${DEV_MODE}" -eq 0 ]]; then
    step "Undoing host-wide changes (Avahi, podman AppArmor setting)"
    undo_avahi_changes
    undo_containers_apparmor
fi

# ── Bundled agents (Phase 8, ADR-0004 §6) ─────────────────────────────────────
# Calls each agent's uninstall companion (dropped by installer/agents/<name>.sh
# during install), which removes the agent's upstream packages (npm/cargo).
#
# --purge only, and only once the purge is confirmed (#4009): it is called
# from the "Data directories" step, right before ${ETC_DIR} and ${VAR_DIR}
# are removed, because the companions live under ${VAR_DIR}/agents/<name>/.
#
# A default run does not touch an agent at all. The two agent directories are
# configuration and state, not code:
#   ${ETC_DIR}/agents  each agent's policy file (MCP servers, tool lists),
#                      the operator's hermes.override.env and the recorded
#                      terminal-tool decision;
#   ${VAR_DIR}/agents  identity.bin (every agent key derives from it),
#                      the dashboard session secret and each agent's data
#                      directory, which is also its default file workspace.
# An agent's packages have to stay with them: `hal0 agent install` returns
# early for an agent whose seed or data directory exists, so a re-install
# after a default run that had removed the packages would report the agent
# installed with nothing behind it.
uninstall_agents() {
    local AGENTS_ETC="${ETC_DIR}/agents"
    local AGENTS_VAR="${VAR_DIR}/agents"
    [[ -d "${AGENTS_ETC}" ]] || return 0
    step "Bundled agents"
    for AGENT_TOML in "${AGENTS_ETC}"/*.toml; do
        [[ -e "${AGENT_TOML}" ]] || continue
        local AGENT_NAME
        AGENT_NAME="$(basename "${AGENT_TOML}" .toml)"
        local COMPANION="${AGENTS_VAR}/${AGENT_NAME}/uninstall.sh"
        if [[ -x "${COMPANION}" ]]; then
            if bash "${COMPANION}"; then
                info "Ran uninstall companion for ${AGENT_NAME}"
            else
                warn "Companion uninstall for ${AGENT_NAME} returned non-zero (continuing)"
            fi
        else
            info "No uninstall companion for ${AGENT_NAME} (already removed?)"
        fi
    done
}

# ── Remove unit files ─────────────────────────────────────────────────────────
step "Removing systemd units"

# The hal0-caddy + hal0-lemonade entries are legacy: not written by the
# current installer, swept so old boxes come clean (pre-v0.3 auth/Caddy
# removal; pre lemonade-removal epic). hal0.target (§6.1) + the hal0-honcho
# units (§6.3, P2-memory cheap sweep — Honcho's runtime can provision
# hal0-honcho.service + its sync timer even though the installer never
# writes them itself) are swept the same way: no-op if never installed.
for UNIT_FILE in \
    "${UNIT_DIR}/hal0-api.service" \
    "${UNIT_DIR}/hal0-openwebui.service" \
    "${UNIT_DIR}/hal0-podman-forward.service" \
    "${UNIT_DIR}/hal0-caddy.service" \
    "${UNIT_DIR}/hal0-lemonade.service" \
    "${UNIT_DIR}/hindsight-api.service" \
    "${UNIT_DIR}/hal0-hs-decide.service" \
    "${UNIT_DIR}/hal0-slot@.service" \
    "${UNIT_DIR}/hal0-agent@.service" \
    "${UNIT_DIR}/hal0-agent-context@.service" \
    "${UNIT_DIR}/hermes-gateway.service" \
    "${UNIT_DIR}/hal0.target" \
    "${UNIT_DIR}/hal0-honcho.service" \
    "${UNIT_DIR}/hal0-honcho-sync.service" \
    "${UNIT_DIR}/hal0-honcho-sync.timer"
do
    rm_path "${UNIT_FILE}"
done

# #4003 (ADR-0067): the memory engine's fixed offline-gate drop-in goes on
# every uninstall, before the gate it runs (removed below, after the reload):
# a drop-in left behind would name a gate that is gone. hal0's other engine
# drop-ins stay unless --purge (remove_hal0_leftovers).
rm_path "${UNIT_DIR}/hindsight-api.service.d/zzzz-hal0-offline-gate.conf"

# Per-instance slot/agent drop-in dirs the orchestrator renders at runtime
# (hal0-slot@<name>.service.d/, hal0-agent@<name>.service.d/) plus the named
# drop-ins the installer ships. Glob-sweep so extra agents/slots come clean.
for DROPIN_DIR in \
    "${UNIT_DIR}"/hal0-slot@*.service.d \
    "${UNIT_DIR}"/hal0-agent@*.service.d \
    "${UNIT_DIR}/hermes-gateway.service.d"
do
    [[ -d "${DROPIN_DIR}" ]] && rm_path "${DROPIN_DIR}"
done

# Quadlet SOURCES (r5-sync-assessment §6.3, verified orphan): the per-slot
# Quadlet ``.container`` files hal0-api renders live under
# /etc/containers/systemd/, NOT ${UNIT_DIR} — the sweep above only ever
# touched UNIT_DIR, so a leftover hal0-slot@<token>.container survived every
# prior uninstall. podman's systemd generator re-derives
# hal0-slot@<token>.service from it on the very next daemon-reload (e.g. a
# reinstall, or just a reboot), resurrecting a "ghost" slot the operator
# thought was gone. Fixed absolute path (container.py's _QUADLET_DIR is not
# PREFIX-relative even under --dev), so gate on system mode like the other
# absolute-system-path sweeps in this script.
if [[ "${DEV_MODE}" -eq 0 ]]; then
    QUADLET_DIR="${HAL0_QUADLET_DIR:-/etc/containers/systemd}"
    for QUADLET_FILE in "${QUADLET_DIR}"/hal0-slot@*.container; do
        [[ -e "${QUADLET_FILE}" ]] && rm_path "${QUADLET_FILE}"
    done
    for QUADLET_DROPIN in "${QUADLET_DIR}"/hal0-slot@*.container.d; do
        [[ -d "${QUADLET_DROPIN}" ]] && rm_path "${QUADLET_DROPIN}"
    done
fi

# Stale enablement symlinks under multi-user.target.wants/ — `systemctl
# disable` above should have removed them, but a half-installed box can have
# a dangling symlink whose target unit was never written. Sweep defensively.
for WANTS_LINK in \
    "${UNIT_DIR}/multi-user.target.wants"/hal0-*.service \
    "${UNIT_DIR}/multi-user.target.wants"/hindsight-api.service \
    "${UNIT_DIR}/multi-user.target.wants"/hermes-gateway.service \
    "${UNIT_DIR}/multi-user.target.wants"/hal0.target \
    "${UNIT_DIR}/multi-user.target.wants"/hal0-honcho-sync.timer
do
    [[ -L "${WANTS_LINK}" ]] && rm_path "${WANTS_LINK}"
done

if [[ "${DEV_MODE}" -eq 0 ]]; then
    if systemctl daemon-reload 2>/dev/null; then
        info "systemctl daemon-reload done"
    else
        soft_fail "systemctl daemon-reload failed"
    fi
fi

# ── Remove code + venvs ───────────────────────────────────────────────────────
step "Removing code"

# /usr/lib/hal0 — FHS code tree (hal0-<version>/), the `current` symlink, the
# shared venv (venv/), and the Hermes hooks (hermes-hooks/). Removing the whole
# dir gets all of them in one shot (#495). The `[[ -L .../current ]]` test
# catches the editable→FHS layout where `current` is a symlink into a
# versioned dir even if LIB_DIR itself isn't a plain dir. The memory engine's
# start gate goes first, by name, after its drop-in and the reload above (#4003).
rm_path "${LIB_DIR}/bin/hal0-hs-start-gate"
# The tmpfiles file that makes the gate's runtime directory, then the directory.
rm_path "/etc/tmpfiles.d/hal0-hindsight.conf"
rm_path "/run/hal0-hindsight"
if [[ -d "${LIB_DIR}" || -L "${LIB_DIR}/current" ]]; then
    rm_path "${LIB_DIR}"
else
    info "${LIB_DIR} not present"
fi

# Sudoers grants (install.sh seams). Live in /etc/sudoers.d, outside the
# /etc/hal0 config sweep, so remove them explicitly (system mode only). The
# seam helpers + harness live under LIB_DIR (removed above); benchmark results
# under ${VAR_DIR}/benchmarks are data, kept unless --purge.
if [[ "${DEV_MODE}" -eq 0 ]]; then
    rm_path "/etc/sudoers.d/hal0-agentenv"
    rm_path "/etc/sudoers.d/hal0-benchctl"
    # P3-perms: hal0-systemctl (the seam that lets hal0-api, now User=hal0,
    # write per-slot units + daemon-reload/start/stop/restart them).
    rm_path "/etc/sudoers.d/hal0-systemctl"
    # The self-update seam (hal0 update's privileged half).
    rm_path "/etc/sudoers.d/hal0-update"
    # Retired grants an older install may still carry; the update path sweeps
    # the same set (updater.remove_retired_artifacts).
    rm_path "/etc/sudoers.d/hal0-comfyui"
    rm_path "/etc/sudoers.d/hal0-slotctl"
    # O12: hal0-podman-ro (read-only podman-introspection seam, install.sh's
    # PODMAN_RO_SUDOERS_DST) — installed since O12 landed but never swept
    # here (r5-sync-assessment §6.3): a root sudoers grant for a
    # re-creatable principal left behind on every uninstall.
    rm_path "/etc/sudoers.d/hal0-podman-ro"
    # runner-images v3 (D1(a)/D2): hal0-podman-rw (the podman WRITE seam,
    # install.sh's PODMAN_RW_SUDOERS_DST) — same shape as hal0-podman-ro
    # above, swept here from day one rather than repeating the O12 gap.
    rm_path "/etc/sudoers.d/hal0-podman-rw"
    # #2993: hal0-flmctl (FLM list/pull in the runner image).
    rm_path "/etc/sudoers.d/hal0-flmctl"
    # hal0.bench units (timer + scheduled session + run-queue worker). The
    # result store /var/lib/hal0-bench is data, kept unless --purge.
    systemctl disable --now hal0-bench.timer hal0-bench-worker.service >/dev/null 2>&1 || true
    rm_path "/etc/systemd/system/hal0-bench.timer"
    rm_path "/etc/systemd/system/hal0-bench.service"
    rm_path "/etc/systemd/system/hal0-bench-worker.service"
    # GPU device-permissions oneshot (#1953). Must be disabled as well as
    # removed: leaving it behind strands a hal0.target.wants symlink pointing
    # at a unit whose ExecStart is the deleted venv, and a later re-creation of
    # hal0.target would resurrect the orphan.
    systemctl disable --now hal0-gpu-perms.service >/dev/null 2>&1 || true
    rm_path "/etc/systemd/system/hal0-gpu-perms.service"
    rm_path "/etc/systemd/system/hal0.target.wants/hal0-gpu-perms.service"
fi

# The install PREFIX (default /opt/hal0). install.sh rsyncs the source
# tree + builds the venv here; before #508 the uninstaller only removed
# LIB_DIR and left this behind. In --dev mode PREFIX is handled by the
# dev-tree cleanup block lower down (it lives under $PWD/.hal0ai), so we
# only sweep it here for a system install.
if [[ "${DEV_MODE}" -eq 0 ]]; then
    rm_path "${PREFIX}"
fi

# Bundled agent-skills SHIP dir (/usr/share/hal0/skills, install.sh:1063).
# This is read-only source the hermes provision symlink-mirrors into
# /etc/hal0/agent-skills. It lives OUTSIDE /etc + /var, so neither the data
# sweep nor the code sweep above touches it — a leftover here re-seeds stale
# skills into the next install's mirror. Always removed (it's pure code).
if [[ "${DEV_MODE}" -eq 0 ]]; then
    rm_path "/usr/share/hal0/skills"
    # Drop the now-empty parent so /usr/share/hal0 doesn't linger.
    [[ -d /usr/share/hal0 ]] && rmdir /usr/share/hal0 2>/dev/null \
        && info "Removed /usr/share/hal0"
fi

# Per-agent + Hindsight venvs live UNDER ${VAR_DIR}, but they are pure
# executable code (toolchain-built), not user data. The conservative default
# keeps ${VAR_DIR} for the models/registry/OpenWebUI state — so we MUST remove
# the venvs explicitly here, otherwise a stale venv (wrong Python ABI after a
# distro upgrade, half-provisioned hermes) collides with the next install's
# `hal0 agent install hermes` / hindsight bootstrap. --purge wipes all of
# ${VAR_DIR} below anyway, so this is a no-op-then-redundant in that mode.
#   /var/lib/hal0/venvs/<agent>   — hermes (+ any other agent) managed venvs;
#       venvs/hermes is a symlink into the release tree after ADR-0032
#   /var/lib/hal0/hermes          — the Hermes release tree (mirror.git, every
#       release, current/previous); `rm -rf venvs` only drops the symlink
#   /var/lib/hal0/memory/hindsight/.venv — Hindsight engine venv (pg0/hf-cache
#       under that dir are engine STATE; keep them in conservative mode so the
#       memory banks survive a re-install, drop them under --purge with VAR_DIR)
rm_path "${VAR_DIR}/venvs"
rm_path "${VAR_DIR}/hermes"
# The pre-release-layout uv interpreter dir (root-owned on older installs).
rm_path "${VAR_DIR}/python"
rm_path "${VAR_DIR}/memory/hindsight/.venv"

# ── PATH symlinks / CLI shims (system mode only) ──────────────────────────────
if [[ "${DEV_MODE}" -eq 0 ]]; then
    HAL0_PATH_LINK="${HAL0_PATH_LINK:-/usr/local/bin/hal0}"
    BIN_DIR="$(dirname "${HAL0_PATH_LINK}")"
    # hal0 (main CLI), hal0-agent (agent shim), hermes (hermes_provision.py
    # installs /usr/local/bin/hermes as the hermes-agent CLI shim — never
    # removed before this fix, so it shadowed a fresh provision's shim).
    # hal0-hermes (r5-sync-assessment §6.3): install.sh's §7.4 root prelude
    # additionally symlinks /usr/local/bin/hal0-hermes -> hermes (the
    # back-compat alias) — it was never in this sweep, so it dangled after
    # `hermes` above was removed. NOTE (deliberate gap, out of scope here):
    # that same prelude, when it finds a FOREIGN pre-existing /usr/local/
    # bin/hermes, backs it up to hermes.pre-hal0 before overwriting — this
    # uninstaller does not restore that backup; a re-install collides with
    # it silently unless an operator restores it by hand.
    for SHIM in "${HAL0_PATH_LINK}" "${BIN_DIR}/hal0-agent" "${BIN_DIR}/hermes" "${BIN_DIR}/hal0-hermes"; do
        if [[ -L "${SHIM}" || -f "${SHIM}" ]]; then
            rm_path "${SHIM}"
        fi
    done
fi

# ── Data dirs ─────────────────────────────────────────────────────────────────
step "Data directories"

if [[ "${PURGE}" -eq 0 ]]; then
    # Conservative default — keep config + state so a re-install reuses them.
    warn "Keeping data dirs (conservative default — pass --purge to wipe):"
    warn "  ${ETC_DIR}      — config, agent policy (${ETC_DIR}/agents)"
    warn "  ${VAR_DIR}  — models, registry, openwebui state, memory banks, agent identity and data"
    warn "The bundled agents' own packages are left installed with them."
    warn "Re-run install.sh to restore services using this data."
else
    # --purge: confirmation unless forced
    if [[ "${HAL0_FORCE}" -ne 1 ]]; then
        # %b interprets backslash escapes in the substituted strings —
        # the BOLD/RED/RESET helpers are stored as literal `\033[...m`
        # sequences, so %s would print them verbatim instead of invoking
        # the terminal's SGR. Same gotcha bit the WARNING + the
        # "Type DELETE" prompt; both use %b.
        printf '\n%b%bWARNING:%b --purge will delete:\n' "${RED}" "${BOLD}" "${RESET}"
        printf '  %s      (config + slot definitions)\n' "${ETC_DIR}"
        printf '  %s  (models, registry, openwebui state, memory banks)\n\n' "${VAR_DIR}"
        printf 'Type %bDELETE%b to confirm, or Ctrl-C to cancel: ' "${BOLD}" "${RESET}"
        read -r CONFIRM
        if [[ "${CONFIRM}" != "DELETE" ]]; then
            warn "Aborted — data preserved (code/services already removed)."
            CONFIRM=""
            PURGE=0   # fall through to the conservative summary
        fi
    fi

    if [[ "${PURGE}" -eq 1 ]]; then
        # Confirmed. The companions run now, while their directories exist.
        uninstall_agents
        for DATA_DIR in "${ETC_DIR}" "${VAR_DIR}"; do
            rm_path "${DATA_DIR}"
        done
        # /var/lib/hal0-bench (r5-sync-assessment §6.3): the bench result
        # store two comments elsewhere in this file already claim is removed
        # under --purge ("kept unless --purge") — no code path actually did
        # it. System mode only; it's a fixed absolute path outside PREFIX,
        # like the sudoers grants above.
        if [[ "${DEV_MODE}" -eq 0 ]]; then
            rm_path "/var/lib/hal0-bench"
            # The engine drop-in files hal0 wrote, /var/log/hal0, /run/hal0 (#3544).
            remove_hal0_leftovers
        fi
    fi
fi

# ── First-run claim lockfile ──────────────────────────────────────────────────
# Always cleaned up — even in the conservative (default) mode — because
# the lockfile only has meaning during the first-run claim window, and a
# leftover OTP after an uninstall is a credential lying around with no
# semantics. Belt-and-braces even though the file lives under ${VAR_DIR}
# (which --purge rm -rf's above).
FIRST_RUN_LOCK="${VAR_DIR}/.first-run.lock"
if [[ -f "${FIRST_RUN_LOCK}" ]]; then
    rm_path "${FIRST_RUN_LOCK}"
fi

# ── Dev-mode tree cleanup ─────────────────────────────────────────────────────
# After removing the FHS-mirror subdirs, drop the now-empty PREFIX itself so
# `install.sh --dev` can be re-run cleanly. Only do this if PREFIX is otherwise
# empty (don't blow away unrelated user files that happened to share the dir).
if [[ "${DEV_MODE}" -eq 1 && -d "${PREFIX}" ]]; then
    # Remove obvious leftover dirs first. In conservative mode the dev tree's
    # var/ (models, memory) is kept; --purge removes it too.
    DEV_SUBDIRS=("${PREFIX}/usr" "${PREFIX}/.venv")
    [[ "${PURGE}" -eq 1 ]] && DEV_SUBDIRS+=("${PREFIX}/etc" "${PREFIX}/var")
    for D in "${DEV_SUBDIRS[@]}"; do
        [[ -d "${D}" ]] && rm_path "${D}"
    done
    if [[ -z "$(ls -A "${PREFIX}" 2>/dev/null)" ]]; then
        rmdir "${PREFIX}" 2>/dev/null && info "Removed empty ${PREFIX}"
    else
        warn "${PREFIX} not empty — leaving in place"
    fi
fi

# ── podman/docker images (--purge only) ───────────────────────────────────
# install.sh + the providers pull a stack of toolbox/serving images
# (open-webui, hal0-toolbox-{vulkan,rocm,flm,kokoro}, comfyui). These are
# large (multi-GB) and survive a code uninstall. The conservative default
# LEAVES them (a re-install reuses the pulled layers — faster, no
# re-download). --purge removes them for a true clean slate. Best-effort
# per image.
if [[ "${DEV_MODE}" -eq 0 && "${PURGE}" -eq 1 ]]; then
    step "Container images (--purge)"
    for _rt in podman docker; do
        command -v "${_rt}" >/dev/null 2>&1 || continue
        # hal0's tagged images: its own repository, or the image a hal0
        # container ran (see remove_hal0_images).
        remove_hal0_images "${_rt}"
        # Untagged images have no repository to match. Remove, by id, the ones
        # that a hal0 container ran (recorded before the units were stopped),
        # and no others.
        remove_dangling_hal0_images "${_rt}"
    done
fi

# ── System user + group (--purge only) ────────────────────────────────────
# The hal0 system user owns ${VAR_DIR} content. The conservative default keeps
# ${VAR_DIR}, so it MUST keep the user too (else the kept data is left orphaned
# with a numeric uid that a later user could reuse). --purge removes both.
if [[ "${DEV_MODE}" -eq 0 && "${PURGE}" -eq 1 ]]; then
    step "System user + group"
    # The hal0 processes were stopped, waited for and, if need be, signalled in
    # "Stopping services" above, before anything was deleted (#3544).
    remove_hal0_account
fi

# ── FLM .deb (--purge, apt hosts only) ────────────────────────────────────
# install.sh installs the `fastflowlm` .deb on Debian/Ubuntu hosts (NPU
# host probe + device sanity). Reverse it under --purge only — it's a hal0-
# specific package, but on a shared box a user may have grown to depend on it,
# so the conservative default leaves it. Guarded by `command -v apt-get`
# so non-apt hosts skip cleanly, and every step is fail-soft.
# NOTE: other host packages install.sh may touch (libxrt-npu2, libxrt-utils-npu, ffmpeg, boost,
# podman) are general-purpose system libraries and are deliberately NOT removed.
if [[ "${DEV_MODE}" -eq 0 && "${PURGE}" -eq 1 ]] && command -v apt-get &>/dev/null 2>&1; then
    step "FLM package (--purge)"

    if dpkg-query -W -f='${Status}' fastflowlm 2>/dev/null | grep -q "install ok installed"; then
        if apt-get remove -y fastflowlm &>/dev/null; then
            info "Removed fastflowlm package"
        else
            soft_fail "Could not remove fastflowlm package"
        fi
    else
        info "fastflowlm package not installed"
    fi

fi

# ── Done ──────────────────────────────────────────────────────────────────────
if [[ "${SOFT_FAILURES}" -gt 0 ]]; then
    printf '\n%s%shal0 uninstalled with %d soft failure(s).%s\n' \
        "${YELLOW}" "${BOLD}" "${SOFT_FAILURES}" "${RESET}"
    warn "Some targets could not be removed (see warnings above) — re-run to retry."
else
    printf '\n%s%shal0 uninstalled.%s\n' "${GREEN}" "${BOLD}" "${RESET}"
fi
if [[ "${PURGE}" -eq 0 && "${DEV_MODE}" -eq 0 ]]; then
    printf '  Config + data preserved in %s and %s.\n' "${ETC_DIR}" "${VAR_DIR}"
    printf '  Run %ssudo bash uninstall.sh --purge%s for a full clean slate.\n\n' \
        "${BOLD}" "${RESET}"
fi

# Non-zero exit when something could not be torn down, so CI / test loops can
# tell a clean teardown from a partial one — WITHOUT ever having aborted early.
[[ "${SOFT_FAILURES}" -eq 0 ]] || exit 1
exit 0
