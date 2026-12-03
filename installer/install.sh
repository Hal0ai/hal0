#!/usr/bin/env bash
# installer/install.sh
#
# Purpose: hal0's single user-facing install entry point — idempotent,
#          non-interactive by default. Provisions the system user,
#          filesystem layout, Python venv, dashboard UI, config, systemd
#          units, container slot seeds, hardware probe, curated models,
#          and starts the service.
# Expects: A systemd Linux on x86_64 (or `--dev` for a non-systemd,
#          non-FHS local checkout under $PWD/.hal0ai). Root for a real
#          install; any user for `--dev`. See `--help` (below) for flags
#          and the "Env overrides" table for every env var this script
#          reads.
# Provides: The installed hal0 system (see installer/README.md "What the
#          installer does" for the full 15-step breakdown) plus, for
#          other tooling in this tree: a tee'd install log at
#          $HAL0_INSTALL_LOG (installer/lib/logging.sh), a failure report
#          on any non-zero exit (installer/lib/failure-report.sh), and
#          an optional --summary-json=<path> machine-readable install
#          summary (schema hal0.install-summary.v1).
# Modder notes:
#   4,000+ lines by design — one script an operator can read top to bottom
#   while an install runs, no framework indirection. ui_step's 15-step
#   count is asserted against UI_STEP_TOTAL by
#   tests/installer/test_install_single_entry_point.py; keep them in
#   lockstep when adding/removing a step. Function/step names in this file
#   are read by teammates decomposing install.sh into standalone step
#   scripts — keep new blocks named after their `ui_step` title so that
#   extraction stays mechanical.
#
# Usage:
#   sudo bash install.sh             # standard install at /usr/lib/hal0
#   bash install.sh --dev            # local-only install under $PWD/.hal0ai
#   sudo bash install.sh --no-start  # set up everything but don't start units
#
# Env overrides:
#   HAL0_PREFIX        installation root (default /usr/lib/hal0)
#   HAL0_PORT          API port (default 8080)
#   HAL0_PYTHON        python interpreter (default python3)
#   HAL0_NO_PROBE=1    skip the hardware probe at the end
#   HAL0_RUNNER_IMAGE_<KEY>  override one runner's image ref
#                      (e.g. HAL0_RUNNER_IMAGE_STANDARD, HAL0_RUNNER_IMAGE_CPU)

set -euo pipefail
IFS=$'\n\t'

# A hardened root umask (0027/0077 from a CIS/STIG host, or a login shell
# that sets `umask 077`) leaks into everything this script creates — the
# venv, the FHS code tree, /etc/hal0, /var/lib/hal0 — leaving it 0700 and
# breaking the non-root `hal0` CLI (PermissionError reading /usr/lib/hal0,
# /etc/hal0/slots, /var/lib/hal0/{registry,models}). Chmod-patching one
# path at a time (as the /etc/hal0 fix below already does) doesn't scale;
# normalize to the conventional 022 for the whole install body instead.
# Restored at the very end of the script — this process's umask never
# escapes to the caller's shell anyway, but symmetry is cheap.
_HAL0_ORIG_UMASK="$(umask)"
umask 022

# Shared UI helpers — banner, step counter, spinner, boxed summary, plus
# info / warn / err / die. ui_step maintains CURRENT_STEP for the ERR
# trap below. Honors HAL0_PLAIN=1 and NO_COLOR=1 for non-fancy terms.
# shellcheck source=lib/ui.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib/ui.sh"

# Tee'd install log (installer/lib/logging.sh) — every line this script and
# every command it runs prints from here on also lands in HAL0_INSTALL_LOG,
# so a failed or partial install leaves forensic evidence on disk. Sourced
# and initialised immediately after ui.sh so even the banner below is
# captured. hal0_install_log_init degrades to HAL0_INSTALL_LOG="" (no log)
# on an unwritable /var/log AND /tmp rather than aborting the install.
# shellcheck source=lib/logging.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib/logging.sh"
hal0_install_log_init || warn "could not open an install log — continuing without one"

# Failure report (installer/lib/failure-report.sh) — the ERR trap below
# calls hal0_write_failure_report to leave a redacted, shareable
# hal0-install-report-<ts>-<random>.txt next to the install log on any abort.
# shellcheck source=lib/failure-report.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib/failure-report.sh"

# Backoff + non-retryable classification for container-image pulls
# (installer/lib/pull-retry.sh) — used by the OpenWebUI background pull
# below instead of a single bare `podman pull`.
# shellcheck source=lib/pull-retry.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib/pull-retry.sh"

# Distro / package-manager detection (distro_id / pkg_mgr / pkg_install_cmd /
# python_venv_hint). One place knows "what distro is this and how do I name an
# install command" so the apt-centric assumptions below degrade into honest,
# distro-correct messages on Fedora/Arch/openSUSE/Alpine instead of "apt not
# found". Sourced before preflight.sh, which re-sources it (guarded no-op).
# shellcheck source=lib/distro.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib/distro.sh"

# Re-runnable pre-flight checks (preflight_systemd / preflight_python /
# preflight_container_runtime / preflight_disk / preflight_ports / preflight_all).
# Sourcing only loads the functions — the installer dispatches the
# subset it cares about below. `hal0 doctor` shells the same file in
# executable mode to run preflight_all post-install.
# shellcheck source=lib/preflight.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib/preflight.sh"

# Pre-flight detection facts (the facts file a wizard reads) and the one place
# answers enter the install (hal0_collect_answers). Both come after
# preflight.sh because they call its detection helpers.
# shellcheck source=lib/facts.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib/facts.sh"
# shellcheck source=lib/answers.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib/answers.sh"

# Non-interactive apt for every apt-get call in this installer (FLM
# runtime libs, FLM .deb) — without this a debconf prompt can hang a
# tty install or fail a CI/non-tty run. Only meaningful on apt hosts;
# guarded so it isn't exported as dead state on Fedora/Arch/etc.
if command -v apt-get >/dev/null 2>&1; then
    export DEBIAN_FRONTEND=noninteractive
fi

# Poll `systemctl is-active` for up to `timeout` seconds. Returns 0 the
# moment the unit reports active, 1 on timeout. Use instead of a flat
# `sleep N; is-active` so slow first boots (OpenWebUI pulling images,
# slot container image pulls) don't get falsely flagged as failures.
wait_active() {
    local unit="$1"
    # `local` evaluates all RHS *before* any name binds, so a one-liner
    # `local timeout="${2:-15}" deadline=$((SECONDS+timeout))` would
    # reference an unset `timeout` under `set -u`. Split deliberately.
    local timeout="${2:-15}"
    local deadline=$((SECONDS+timeout))
    while (( SECONDS < deadline )); do
        systemctl is-active --quiet "${unit}" && return 0
        sleep 0.5
    done
    return 1
}

# Poll an HTTP URL until it answers 2xx, for up to `timeout` seconds. Returns
# 0 on the first success, 1 on timeout. `systemctl is-active` only says the
# process exists: after a restart hal0-api's graceful stop and Uvicorn's
# bind can leave the port closed for several seconds (#2804), so probes that
# talk HTTP must gate on this, not on wait_active.
wait_http_ready() {
    local url="$1"
    local timeout="${2:-30}"
    local deadline=$((SECONDS+timeout))
    while (( SECONDS < deadline )); do
        curl -fsS -m 3 -o /dev/null "${url}" >/dev/null 2>&1 && return 0
        sleep 0.5
    done
    return 1
}

# Print systemd's enablement state for `unit` (enabled, disabled, masked,
# masked-runtime, static, ...), or `not-found` when systemd doesn't know it
# (a fresh install). Callers MUST capture this BEFORE anything lays down or
# refreshes the unit file, or enables it, so a re-run can tell an operator's
# off switch from a first install (#2807).
unit_enable_state() {
    local state
    state="$(systemctl is-enabled "$1" 2>/dev/null || true)"
    printf '%s\n' "${state:-not-found}"
}

# True (0) when a captured state means the unit is turned off: disabled, or
# masked (persistently or for this boot). The installer must not enable it.
unit_state_off() {
    case "$1" in
        disabled | masked | masked-runtime) return 0 ;;
    esac
    return 1
}

# Report that `unit` (captured `state`) was left off, and how to turn it on.
# An optional third argument replaces `systemctl enable --now <unit>` as what
# to run after an unmask, for a unit whose file the mask leaves absent.
unit_left_off_note() {
    local unit="$1" state="$2"
    local turn_on="${3:-systemctl enable --now ${unit}}"
    # A runtime mask lives under /run; only `unmask --runtime` removes it.
    case "${state}" in
        masked) turn_on="systemctl unmask ${unit} && ${turn_on}" ;;
        masked-runtime) turn_on="systemctl unmask --runtime ${unit} && ${turn_on}" ;;
    esac
    info "${unit} is ${state}; left as is (run '${turn_on}' to turn it on)"
}

# Report the exit of `hermes_gateway_regen install|migrate`. Exit 3 means the
# gateway moved onto hermes-gateway.service and only the old suffixed unit
# file is left (GatewayCleanupError); any other non-zero exit warns `failed`.
gateway_install_note() {
    local rc="$1" failed="$2"
    case "${rc}" in
        0) ;;
        3) warn "hermes-gateway moved to hermes-gateway.service, but the old suffixed unit file could not be removed — re-run '${HAL0_BIN} agent install hermes' to remove it" ;;
        *) warn "${failed}" ;;
    esac
}

DEV_MODE=0
NO_START=0
# The release tree this script runs from (set before the flag loop: whether the
# setup screens are part of it decides how an unknown flag is treated).
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# ROCmFP4 + MTP note: the old `--rocmfp4` power pack (a host-side fork
# binary wired into the retired daemon runtime) is gone. FP4/MTP now
# ships as container profiles (`rocm` / `rocm-mtp` in
# installer/etc-hal0/profiles.toml) — the fork llama-server is baked
# into the rocm-7.2.4-rocmfp4-server toolbox image and selected per
# slot via `profile = "..."`.
# TLS posture: hal0-api binds 0.0.0.0:8080 directly. TLS termination,
# DNS, and any per-host certs are the responsibility of an upstream
# reverse proxy (Traefik, nginx, Cloudflare Tunnel) — hal0 does not ship
# an edge terminator.
# Pull destination for `hal0 model pull` and the dashboard's pull buttons.
# Empty → prompt on an interactive terminal, else default to <var-lib>/models.
# The chosen path is written to hal0.toml as [models].store (+ the deprecated
# pull_root) and also auto-included in [models].roots so it's scanned at startup.
MODELS_DIR="${HAL0_MODELS_DIR:-}"
# Set when --models-dir / HAL0_MODELS_DIR supplied the value: an EXPLICIT
# choice is never re-asked at the TTY prompt below.
MODELS_DIR_EXPLICIT=0
# Set by the --models-dir flag only; the answers document must not override it.
MODELS_DIR_FLAG_GIVEN=0
# Set to 1 below when an answers document (not a flag or the environment) chose
# MODELS_DIR: the folder is then created without following links.
MODELS_DIR_FROM_DOC=0
[[ -n "${MODELS_DIR}" ]] && MODELS_DIR_EXPLICIT=1
# --summary-json=PATH: write a machine-readable install summary (schema
# hal0.install-summary.v1) at PATH once the install finishes successfully.
# A failed install writes the failure report instead (see the ERR trap).
# Empty means "don't write one" (the default).
SUMMARY_JSON_PATH=""
# Component flags (--bare, --no-*) only export the env knobs the gates further
# down already honour. COMPONENT_FLAG_GIVEN=1 tells the interactive component
# picker that the operator already chose on the command line.
COMPONENT_FLAG_GIVEN=0
# The installer's own arguments, kept as given: the setup screens
# (hal0_run_wizard) get the flags they know after their `--`.
_HAL0_INSTALL_ARGS=("$@")
# --reconfigure: ask the setup questions again on an upgrade. Set by the flag
# only, never from the environment.
_HAL0_RECONFIGURE=0
# When this release tree has the setup screens, a flag the installer does not
# know stops the run before anything else happens: a mistyped flag must not
# silently mean the defaults. A tree without them keeps the old warn-and-ignore.
if hal0_wizard_present 2>/dev/null; then
    for arg in "$@"; do
        case "$arg" in
            --dev | --no-start | --models-dir=* | --summary-json=* | --answers=* | --no-owui \
                | --no-comfyui | --no-hermes | --no-pi | --no-agents | --no-memory \
                | --no-brain-model | --bare | --bare-inference | --help | -h | --reconfigure) ;;
            *)
                err "unknown flag: ${arg//[^[:print:]]/?} (run with --help for the list)"
                exit 1
                ;;
        esac
    done
fi
for arg in "$@"; do
    case "$arg" in
        --dev) DEV_MODE=1 ;;
        --reconfigure) _HAL0_RECONFIGURE=1 ;;
        --no-start) NO_START=1 ;;
        --models-dir=*) MODELS_DIR="${arg#--models-dir=}"; MODELS_DIR_FLAG_GIVEN=1 ;;
        --summary-json=*) SUMMARY_JSON_PATH="${arg#--summary-json=}" ;;
        --answers=*) HAL0_ANSWERS_FILE="${arg#--answers=}" ;;
        --no-owui) export HAL0_SKIP_OPENWEBUI=1; COMPONENT_FLAG_GIVEN=1 ;;
        --no-comfyui) export HAL0_IMAGE_MODELS=none; COMPONENT_FLAG_GIVEN=1 ;;
        --no-hermes) export HAL0_SKIP_HERMES=1; COMPONENT_FLAG_GIVEN=1 ;;
        --no-pi) export HAL0_SKIP_PI=1; COMPONENT_FLAG_GIVEN=1 ;;
        --no-agents)
            export HAL0_SKIP_HERMES=1 HAL0_SKIP_PI=1
            COMPONENT_FLAG_GIVEN=1
            ;;
        --no-memory) export HAL0_SKIP_HINDSIGHT=1; COMPONENT_FLAG_GIVEN=1 ;;
        --no-brain-model) export HAL0_SKIP_BRAIN_MODEL=1; COMPONENT_FLAG_GIVEN=1 ;;
        --bare|--bare-inference)
            export HAL0_SKIP_OPENWEBUI=1 HAL0_IMAGE_MODELS=none HAL0_SKIP_HERMES=1 \
                HAL0_SKIP_PI=1 HAL0_SKIP_HINDSIGHT=1 HAL0_SKIP_BRAIN_MODEL=1
            COMPONENT_FLAG_GIVEN=1
            ;;
        --help|-h)
            cat <<EOF
Usage: install.sh [--dev] [--no-start] [--models-dir=PATH] [--summary-json=PATH]
                  [--answers=PATH] [--reconfigure]
                  [--bare] [--no-owui] [--no-comfyui] [--no-hermes] [--no-pi]
                  [--no-agents] [--no-memory] [--no-brain-model]
  --dev               install under \$PWD/.hal0ai/, no systemd setup
  --no-start          set up everything but don't enable/start the API
  --models-dir=PATH   absolute path where HuggingFace pulls land
                      (default: /var/lib/hal0/models — or \$PWD/.hal0ai/var/lib/hal0/models
                      under --dev). Can also be set with HAL0_MODELS_DIR=PATH.
                      Omit it and the installer asks on an interactive terminal.
                      With the setup screens in this release, a piped
                      (\`curl … | bash\`) run shows them too when the terminal
                      can be opened; a headless run (HAL0_NONINTERACTIVE=1, or
                      no terminal) takes the default. Without the setup screens
                      a piped or headless run takes the default.
  --summary-json=PATH write a machine-readable install summary (versions,
                      ports, bind host, model pulled, per-step durations,
                      warning count) to PATH as JSON, atomically. See
                      docs/getting-started/install.mdx.
  --answers=PATH      read the install choices from a JSON answers document
                      instead of asking (HAL0_ANSWERS_FILE=PATH). The file is
                      checked in full first; a bad one stops the install
                      before anything changes. It never carries a key or a
                      token, and cannot turn on the Hermes terminal tool.
  --reconfigure       on an upgrade, ask the setup questions again instead of
                      reusing the answers saved by the last install.

Components (each flag skips one optional piece; env twin in parentheses):
  --no-owui           skip Open WebUI (HAL0_SKIP_OPENWEBUI=1)
  --no-comfyui        skip ComfyUI starter image models (HAL0_IMAGE_MODELS=none)
  --no-hermes         skip the Hermes agent (HAL0_SKIP_HERMES=1)
  --no-pi             skip the Pi agent (HAL0_SKIP_PI=1; Pi installs unattended
                      only with HAL0_INSTALL_PI=1)
  --no-agents         --no-hermes and --no-pi together
  --no-memory         skip Hindsight memory (HAL0_SKIP_HINDSIGHT=1)
  --no-brain-model    skip the brain model pull (HAL0_SKIP_BRAIN_MODEL=1)
  --bare              every component above off: inference only
  --bare-inference    synonym for --bare
Any component flag also suppresses the interactive component picker.

Interactive prompts (component checklist, models dir, HuggingFace token, Hermes
terminal tool) only run when stdin is a terminal. Set HAL0_NONINTERACTIVE=1 to
force the flag/env values everywhere.

HAL0_HERMES_TERMINAL=1 gives the bundled Hermes agent a terminal tool, letting
it run commands as the hal0 user (root-equivalent on this box). It is OFF by
default. An unattended install leaves it off unless HAL0_HERMES_TERMINAL=1 is
set in the environment, which is the explicit opt-in.

Turning the assistant off on the setup screens, on a box that already has it,
stops it; it stays installed and stays stopped, also across upgrades, until it
is turned on there again or started by hand (\`systemctl enable --now
hal0-agent@hermes\`, and \`hermes-gateway\` for the messaging bridge). A skip
flag or variable alone (--no-hermes, --no-agents, --bare, HAL0_SKIP_HERMES=1)
does not stop an installed assistant: only setup screens that a person
confirmed do.
EOF
            exit 0
            ;;
        *) warn "unknown flag: ${arg} (ignored)" ;;
    esac
done

# Banner first — before any info/warn so the brand greets the user
# rather than hiding behind a "Dev mode …" line.
ui_banner
[[ -n "${HAL0_INSTALL_LOG:-}" ]] && info "Install log: ${HAL0_INSTALL_LOG}"

HAL0_PORT="${HAL0_PORT:-8080}"
PY="${HAL0_PYTHON:-python3}"

# ==========================================================================
# SECURITY — LAN-ONLY BIND. READ BEFORE CHANGING.
# --------------------------------------------------------------------------
# hal0-api binds 0.0.0.0:8080, i.e. EVERY network interface. This is a
# deliberate zero-config choice so the dashboard is reachable from any
# device on the *local network* without setup. It is NOT hardened for the
# public internet: hal0 ships NO TLS, NO edge auth, NO rate limiting on
# this bind.
#
#   * SAFE:   a trusted LAN / VPN / private subnet behind a firewall.
#   * UNSAFE: exposing 0.0.0.0:8080 directly to the internet (port-forward,
#             cloud VM with a public IP, DMZ). Anyone who can reach the
#             port can drive the API.
#
# To expose hal0 externally, put a reverse proxy (Traefik / nginx /
# Cloudflare Tunnel) in FRONT of it for TLS + auth, and firewall :8080 off
# from the public interface. Do NOT flip this to a
# loopback-only bind: 127.0.0.1 breaks the zero-config LAN dashboard.
# ==========================================================================
API_BIND_HOST="0.0.0.0"

# Root-run chown/chmod/mkdir/write under ${VAR_DIR} goes through this (#2975).
# ${VAR_DIR} is hal0-owned and not sticky, so the hal0 account can swap any
# entry in it for a symlink, or rename another directory into its name,
# between a `[[ -L ]]` check and a pathname chmod/install -d. The helper walks
# from / by descriptor, opens the target O_NOFOLLOW, checks its owner on that
# descriptor and fchown/fchmods it there. `-I`: no cwd or env reaches the
# interpreter; the module imports only the stdlib, so it runs before the venv
# exists. See hal0.security.nofollow.main for the verbs.
nofollow() {
    "${PY}" -I "${REPO_ROOT}/src/hal0/security/nofollow.py" "$@"
}

# doc-path-helpers: begin
# Folders an answers document chose. The answers reader checked their TEXT only
# (installer/lib/answers_reader.py never looks at the disk); every rule about
# what is on disk there lives here, at the moment root creates or uses the
# folder, and creation goes through `nofollow` (no link is followed below a
# directory someone other than root could change).
#
# For a document's path, no component may be a symbolic link, wherever it sits
# and wherever it leads: `nofollow` follows a link that sits in a root-only
# folder, and the folders the link's TARGET runs through may belong to someone
# else (root's /data/models -> /var/lib/hal0/models hands the hal0 account the
# choice of where root creates). Every component is looked at with lstat.
#
# hal0_path_norm PATH: print PATH in normal form, by text alone (no filesystem
# call): repeated slashes collapsed, `.` components dropped, a trailing slash
# dropped. `..` is left as it is. Used to tell whether two spellings name the
# same folder (the setup screens hand back a folder without a trailing slash).
hal0_path_norm() {
    local p="${1:-}" two='//' one='/' dot='/./'
    while [[ "${p}" == *//* ]]; do p="${p//"${two}"/"${one}"}"; done
    while [[ "${p}" == */./* ]]; do p="${p//"${dot}"/"${one}"}"; done
    while [[ "${p}" == */. ]]; do p="${p%/.}"; done
    [[ -n "${p}" || "${1:-}" != /* ]] || p=/
    while [[ "${p}" == ?*/ ]]; do p="${p%/}"; done
    printf '%s' "${p}"
}

# _hal0_trusted_owner UID: "root" for these rules: uid 0, or the uid running
# the installer (a non-root --dev run), the set src/hal0/security/nofollow.py
# (_trusted_uids) follows links through. On a real install both are 0.
_hal0_trusted_owner() {
    [[ "${1:-}" == 0 || "${1:-}" == "$(id -u)" ]]
}

# _hal0_doc_entry PATH: look at PATH itself, never through a link (stat without
# -L is lstat). Sets _HAL0_ENTRY to missing, dir, link or other, and for an
# existing entry _HAL0_ENTRY_UID and _HAL0_ENTRY_PERM (octal permission bits).
# Returns 1 when PATH exists but cannot be inspected.
_HAL0_ENTRY="" _HAL0_ENTRY_UID="" _HAL0_ENTRY_PERM=""
_hal0_doc_entry() {
    local raw mode kind
    _HAL0_ENTRY=missing _HAL0_ENTRY_UID="" _HAL0_ENTRY_PERM=""
    [[ -e "${1}" || -L "${1}" ]] || return 0
    raw="$(stat -c '%f %u' -- "${1}" 2>/dev/null)" || return 1
    [[ "${raw}" =~ ^([0-9a-fA-F]{1,8})\ ([0-9]{1,10})$ ]] || return 1
    mode=$(( 16#${BASH_REMATCH[1]} ))
    _HAL0_ENTRY_UID="${BASH_REMATCH[2]}"
    _HAL0_ENTRY_PERM="$(printf '%o' $(( mode & 8#7777 )))"
    kind=$(( mode & 8#170000 ))
    if (( kind == 8#040000 )); then
        _HAL0_ENTRY="dir"
    elif (( kind == 8#120000 )); then
        _HAL0_ENTRY="link"
    else
        _HAL0_ENTRY="other"
    fi
}

# _hal0_root_only UID PERM: owned by root, no group-write and no other-write bit
# (a POSIX ACL that grants a write shows in the group bits, its mask).
_hal0_root_only() {
    _hal0_trusted_owner "${1}" && (( (8#${2} & 8#022) == 0 ))
}

# _hal0_doc_walk PATH STRICT: walk a document's PATH from / down, one component
# at a time. Every existing component, the last one included, must be a real
# directory; a symbolic link anywhere is refused (_HAL0_DOC_LINK=1). With
# STRICT=1, / and every existing ancestor of PATH (not PATH itself) must also be
# root-only. On success _HAL0_DOC_MISSING lists the missing components top-down,
# and _HAL0_DOC_LAST is "dir" (owner and mode in _HAL0_DOC_LAST_UID/_PERM) or
# "missing". On refusal it returns 1 with the reason in _HAL0_DOC_WHY.
_HAL0_DOC_WHY="" _HAL0_DOC_LINK=0 _HAL0_DOC_LAST="" _HAL0_DOC_LAST_UID="" _HAL0_DOC_LAST_PERM=""
_HAL0_DOC_MISSING=()
_hal0_doc_walk() {
    local path="${1:-}" strict="${2:-1}" cur="" part i
    local -a parts=() comps=()
    _HAL0_DOC_LINK=0 _HAL0_DOC_LAST=missing _HAL0_DOC_LAST_UID="" _HAL0_DOC_LAST_PERM=""
    _HAL0_DOC_MISSING=()
    _HAL0_DOC_WHY="it is not an absolute path"
    [[ "${path}" == /* ]] || return 1
    IFS=/ read -r -a parts <<<"${path}"
    for part in "${parts[@]+"${parts[@]}"}"; do
        [[ -n "${part}" ]] || continue
        if [[ "${part}" == "." || "${part}" == ".." ]]; then
            _HAL0_DOC_WHY="it has a '.' or '..' part"
            return 1
        fi
        comps+=("${part}")
    done
    _HAL0_DOC_WHY="it is the root folder"
    (( ${#comps[@]} > 0 )) || return 1
    if [[ "${strict}" == 1 ]]; then
        if ! _hal0_doc_entry / || [[ "${_HAL0_ENTRY}" != dir ]] \
            || ! _hal0_root_only "${_HAL0_ENTRY_UID}" "${_HAL0_ENTRY_PERM}"; then
            _HAL0_DOC_WHY="/ is not a folder only root can change"
            return 1
        fi
    fi
    for i in "${!comps[@]}"; do
        cur="${cur}/${comps[i]}"
        # Below a missing folder everything is missing too.
        if (( ${#_HAL0_DOC_MISSING[@]} > 0 )); then
            _HAL0_DOC_MISSING+=("${cur}")
            continue
        fi
        if ! _hal0_doc_entry "${cur}"; then
            _HAL0_DOC_WHY="${cur} cannot be inspected"
            return 1
        fi
        case "${_HAL0_ENTRY}" in
            missing)
                _HAL0_DOC_MISSING+=("${cur}")
                continue
                ;;
            link)
                _HAL0_DOC_LINK=1
                _HAL0_DOC_WHY="a link is on the path (${cur} is a symbolic link)"
                return 1
                ;;
            other)
                _HAL0_DOC_WHY="${cur} is not a folder"
                return 1
                ;;
        esac
        if (( i == ${#comps[@]} - 1 )); then
            _HAL0_DOC_LAST=dir
            _HAL0_DOC_LAST_UID="${_HAL0_ENTRY_UID}"
            _HAL0_DOC_LAST_PERM="${_HAL0_ENTRY_PERM}"
        elif [[ "${strict}" == 1 ]] && ! _hal0_trusted_owner "${_HAL0_ENTRY_UID}"; then
            _HAL0_DOC_WHY="${cur} is not owned by root"
            return 1
        elif [[ "${strict}" == 1 ]] && (( (8#${_HAL0_ENTRY_PERM} & 8#022) != 0 )); then
            _HAL0_DOC_WHY="${cur} can be changed by a group or by other users"
            return 1
        fi
    done
}

# hal0_doc_store_prepare PATH DEFAULT: make the model store PATH from a document
# safe to use, or fail with the reason in _HAL0_STORE_WHY (nothing created
# then). DEFAULT is the installer's own store, ${VAR_DIR}/models.
#   - No component of PATH may be a symbolic link (_hal0_doc_walk).
#   - Outside DEFAULT, every existing ancestor from / down must be root-only;
#     the missing components are made root:root 0755 in one
#     `nofollow dir --create --expect root` call.
#   - Inside DEFAULT (the hal0 account's own tree, which the step's `mkdir -p`
#     has made by now), the missing components below it are made the way the
#     default store itself ends up, hal0:hal0 2775, through `nofollow`, which
#     refuses a link planted below a folder root does not own alone.
#   - An existing PATH must be root-only or owned by the hal0 account: root's
#     later downloads write by name below it, where a folder others can write
#     (/var/tmp) would let anyone plant a link.
# Existing components are never re-moded.
_HAL0_STORE_WHY=""
hal0_doc_store_prepare() {
    local path="${1:-}" default="${2:-}" inside=0 hal0_uid
    local -a own=()
    while [[ "${default}" == */ && "${default}" != / ]]; do default="${default%/}"; done
    if [[ "${default}" == /?* && ( "${path}" == "${default}" || "${path}" == "${default}/"* ) ]]; then
        inside=1
    fi
    if ! _hal0_doc_walk "${path}" "$(( 1 - inside ))"; then
        _HAL0_STORE_WHY="${_HAL0_DOC_WHY}"
        return 1
    fi
    hal0_uid="$(id -u hal0 2>/dev/null)" || hal0_uid=""
    if [[ "${_HAL0_DOC_LAST}" == dir ]] \
        && ! _hal0_root_only "${_HAL0_DOC_LAST_UID}" "${_HAL0_DOC_LAST_PERM}" \
        && [[ -z "${hal0_uid}" || "${_HAL0_DOC_LAST_UID}" != "${hal0_uid}" ]]; then
        _HAL0_STORE_WHY="it already exists and is not a folder only root can change, nor one the hal0 account owns"
        return 1
    fi
    (( ${#_HAL0_DOC_MISSING[@]} > 0 )) || { _HAL0_STORE_WHY=""; return 0; }
    if (( inside )); then
        if [[ "${_HAL0_DOC_MISSING[0]}" != "${default}/"?* ]]; then
            _HAL0_STORE_WHY="the installer's own model store ${default} does not exist"
            return 1
        fi
        if [[ "${DEV_MODE:-0}" -eq 0 && -n "${hal0_uid}" ]]; then
            own=(--owner hal0:hal0 --mode 2775)
        else
            own=(--mode 0755)
        fi
        if ! nofollow dir --create "${own[@]}" --expect adopt "${_HAL0_DOC_MISSING[@]}"; then
            _HAL0_STORE_WHY="${_HAL0_DOC_MISSING[0]} could not be created safely"
            return 1
        fi
    elif ! nofollow dir --create --owner root:root --mode 0755 --expect root "${_HAL0_DOC_MISSING[@]}"; then
        _HAL0_STORE_WHY="${_HAL0_DOC_MISSING[0]} could not be created safely"
        return 1
    fi
    _HAL0_STORE_WHY=""
}

# hal0_store_is_operator_choice STORE: is the model store STORE, which came from
# an answers document, the operator's own choice, as if it had been given with
# --models-dir? The one place this is decided; both sinks (the model store's in
# "Filesystem layout", the NPU folder's below) ask it. Two reasons, and only
# these (operator decision, Decision comment on issue #4031, 2026-11-28: a
# folder in a person's own home may be chosen from the setup screens):
#   1. The person changed the folder on the setup screens in this very run, and
#      the wizard's chosen-folder file names exactly the text the reader
#      exported as the document's store (_HAL0_WIZARD_CHOSEN_STORE).
#   2. It is the store this box already uses: the one named in the saved
#      answers, a file only root writes, read only when it is root-owned 0600
#      in a folder only root can change (_HAL0_SAVED_STORE). A reinstall or
#      upgrade that reuses the saved answers never shows the folder screen
#      again, so it never earns reason 1.
# Both values are set only by hal0_run_wizard in this process (answers.sh
# unsets them when it is sourced), never taken from the environment, a document
# or hal0.toml (/etc/hal0 is the service account's after an install).
# Never for the installer's own store, ${VAR_DIR}/models, or a folder inside it
# (compared in normal form, hal0_path_norm): that tree is the hal0 account's,
# which can plant links in it, so a store there always takes the strict rule,
# which handles it (made through `nofollow`, owned as the service needs).
hal0_store_is_operator_choice() {
    local store="${1:-}" norm default
    while [[ "${store}" == */ && "${store}" != / ]]; do store="${store%/}"; done
    [[ "${store}" == /?* ]] || return 1
    norm="$(hal0_path_norm "${store}")"
    default="$(hal0_path_norm "${VAR_DIR:-/var/lib/hal0}/models")"
    [[ "${norm}" != "${default}" && "${norm}" != "${default}/"* ]] || return 1
    [[ -n "${_HAL0_WIZARD_CHOSEN_STORE:-}" && "${store}" == "${_HAL0_WIZARD_CHOSEN_STORE}" ]] && return 0
    [[ -n "${_HAL0_SAVED_STORE:-}" && "${store}" == "${_HAL0_SAVED_STORE}" ]] && return 0
    return 1
}

# hal0_doc_flm_prepare FLM STORE DEFAULT: create the NPU model folder FLM from a
# document, which must lie strictly inside the model store STORE (the reader
# required it; checked again here by text). It is created in two cases only:
#   - FLM is inside DEFAULT, the installer's own store (the hal0 account's
#     tree, where `nofollow` refuses a link planted later), or
#   - STORE is the operator's own choice (hal0_store_is_operator_choice).
# In every other case one warning and nothing is created: a document alone
# cannot have root make a folder anywhere else (finding C3 of the security
# review). Either way, right before creating anything, this walks FLM from /
# itself (it does not rely on the store's sink): no component may be a
# symbolic link. That holds in the operator's own store too, although the store
# itself may be reached through one (it is made as with --models-dir): the
# kernel follows a link's target through every folder on the way, and one of
# them may be the hal0 account's, so a link in front of the NPU folder could
# hand that account the choice of where root creates a folder it can write.
# Missing folders above FLM are made root:root 0755, FLM itself 1000:hal0 (else
# hal0:hal0) 2775, all through `nofollow`, never by path name. An existing FLM
# is left exactly as it is. Whenever the folder is refused or cannot be made,
# HAL0_FLM_MODELS_DIR is unset so no later root step reads it
# (hal0_answers_unset_doc_flm, finding C6). The NPU is optional: never fails.
hal0_doc_flm_prepare() {
    local flm="${1:-}" store="${2:-}" default="${3:-}" why
    while [[ "${store}" == */ && "${store}" != / ]]; do store="${store%/}"; done
    while [[ "${default}" == */ && "${default}" != / ]]; do default="${default%/}"; done
    if [[ "${store}" != /?* || "${flm}" != "${store}/"?* ]]; then
        warn "FLM model directory ${flm} from the answers document is not inside the model store ${store}; it was not created. To use a folder elsewhere, set HAL0_FLM_MODELS_DIR when running the installer"
        hal0_answers_unset_doc_flm
        return 0
    fi
    if ! [[ "${default}" == /?* && "${flm}" == "${default}/"?* ]] \
        && ! hal0_store_is_operator_choice "${store}"; then
        warn "FLM model directory ${flm} from the answers document was not created: it is not inside the installer's own model store ${default}, and the model store ${store} is not one you chose on the setup screens or one this box already uses. To use it, set HAL0_FLM_MODELS_DIR when running the installer"
        hal0_answers_unset_doc_flm
        return 0
    fi
    if ! _hal0_doc_walk "${flm}" 0; then
        if [[ "${_HAL0_DOC_LINK}" -eq 1 ]]; then
            why="${_HAL0_DOC_WHY}. To use a folder reached through a link, set HAL0_FLM_MODELS_DIR when running the installer"
        else
            why="${_HAL0_DOC_WHY}. To use another folder, set HAL0_FLM_MODELS_DIR when running the installer"
        fi
        warn "FLM model directory ${flm} from the answers document was not created: ${why}"
        hal0_answers_unset_doc_flm
        return 0
    fi
    if [[ "${_HAL0_DOC_LAST}" == dir ]]; then
        info "FLM model directory ${flm} already exists; leaving its owner and mode as they are"
        return 0
    fi
    # The last missing entry is FLM itself; the ones before it are its parents.
    if (( ${#_HAL0_DOC_MISSING[@]} > 1 )) \
        && ! nofollow dir --create --owner root:root --mode 0755 --expect root \
            "${_HAL0_DOC_MISSING[@]:0:${#_HAL0_DOC_MISSING[@]}-1}"; then
        warn "could not create ${flm} safely; 'hal0 doctor perms' reports why"
        hal0_answers_unset_doc_flm
        return 0
    fi
    if nofollow dir --create --owner 1000:hal0 --mode 2775 --expect adopt "${flm}" 2>/dev/null \
        || nofollow dir --create --owner hal0:hal0 --mode 2775 --expect adopt "${flm}"; then
        info "created FLM model directory ${flm}"
    else
        warn "could not create ${flm} safely; 'hal0 doctor perms' reports why"
        hal0_answers_unset_doc_flm
    fi
    return 0
}
# doc-path-helpers: end
if [[ "${DEV_MODE}" -eq 1 ]]; then
    # Dev: editable checkout, everything under one prefix. `hal0 update`
    # hard-refuses in this mode (the updater detects the editable install via
    # PEP 610 metadata) — run `git pull && pip install -e .` to update.
    PREFIX="${HAL0_PREFIX:-${PWD}/.hal0ai}"
    ETC_DIR="${PREFIX}/etc/hal0"
    VAR_DIR="${PREFIX}/var/lib/hal0"
    UNIT_DIR="${PREFIX}/etc/systemd/system"
    VENV_DIR="${PREFIX}/.venv"
    CURRENT_LINK=""
    info "Dev mode — all paths under ${PREFIX}"
else
    # Prod FHS (#495): code lives in a versioned dir with a `current`
    # symlink; the venv is shared at ${FHS_ROOT}/venv so it survives
    # `hal0 update`'s atomic symlink swaps (the updater re-pips `current`
    # into this venv on apply).
    HAL0_FHS_ROOT="${HAL0_PREFIX:-/usr/lib/hal0}"
    VERSION="$(grep -m1 '^version' "${REPO_ROOT}/pyproject.toml" 2>/dev/null | sed -E 's/.*"([^"]+)".*/\1/')"
    [[ -n "${VERSION}" ]] || VERSION="0.0.0"
    PREFIX="${HAL0_FHS_ROOT}/hal0-${VERSION}"
    CURRENT_LINK="${HAL0_FHS_ROOT}/current"
    ETC_DIR="/etc/hal0"
    VAR_DIR="/var/lib/hal0"
    UNIT_DIR="/etc/systemd/system"
    VENV_DIR="${HAL0_FHS_ROOT}/venv"
    info "FHS layout — code ${PREFIX}, current → ${CURRENT_LINK}, venv ${VENV_DIR}"
fi

# Failure report for exits that bypass the ERR trap below — die(), explicit
# `exit 1` (#2438). The ERR trap marks its own report as written, so one
# failed run leaves exactly one report. Installed before the verification
# gate so its die() is covered too. The same trap removes every mktemp'd
# scratch file or dir registered with hal0_tmp_track (lib/logging.sh), so
# an abort mid-download never leaves root's temp files in /tmp (#2407).
trap 'hal0_report_on_exit "$?"; hal0_tmp_cleanup' EXIT

# ── Release verification gate ──────────────────────────────────────────────
# Refuse to run as root against an UNVERIFIED release tree. The signed
# install path (`curl -fsSL https://hal0.dev/install.sh | sudo bash`) runs
# through bootstrap.sh, which sha256 + cosign-verifies the release tarball
# and exports HAL0_BOOTSTRAP_VERIFIED=1 before exec'ing us. A git checkout
# is trusted (you cloned it from your own remote) and --dev installs are
# local. Any other path — e.g. someone who downloaded a random tarball and
# ran `sudo bash install.sh` — would execute arbitrary code as root, so it
# must opt in explicitly with HAL0_INSTALL_SKIP_VERIFY=1.
if [[ "${DEV_MODE}" -eq 0 \
      && "${HAL0_BOOTSTRAP_VERIFIED:-0}" != "1" \
      && ! -d "${REPO_ROOT}/.git" ]]; then
    if [[ "${HAL0_INSTALL_SKIP_VERIFY:-0}" == "1" ]]; then
        warn "HAL0_INSTALL_SKIP_VERIFY=1 — installing from an UNVERIFIED source (no cosign check)"
    else
        die "Refusing to install from an unverified release tree.

  This tree did NOT come through the signed installer (no cosign
  verification, and it is not a git checkout). Installing it would run
  arbitrary code as root.

  Use the signed one-liner instead:
      curl -fsSL https://hal0.dev/install.sh | sudo bash

  Or, if you trust THIS source and accept the risk:
      HAL0_INSTALL_SKIP_VERIFY=1 sudo bash installer/install.sh"
    fi
fi

# Resolve pull destination: explicit flag / env wins, then the FHS default.
# On an interactive terminal the operator gets a chance to change it (see the
# "Operator input" block after the pre-flight gates — it must run AFTER the
# sudo re-exec, or the answer would be lost and the question asked twice).
# Always absolute — relative paths under sudo would land in /root or wherever
# the install was launched.
DEFAULT_MODELS_DIR="${VAR_DIR}/models"
if [[ -z "${MODELS_DIR}" ]]; then
    MODELS_DIR="${DEFAULT_MODELS_DIR}"
fi
if [[ "${MODELS_DIR}" != /* ]]; then
    die "--models-dir must be an absolute path (got: ${MODELS_DIR})"
fi

# ── HAL0_NPU_SETUP ───────────────────────────────────────────────────────────
# Decides whether the "NPU prerequisites (FastFlowLM)" step runs: auto (the
# default, also when unset or empty) installs the NPU software only on a box
# with an NPU device, on runs the step even with no device visible (an NPU that
# is passed through after the install), off skips it. Checked here, before the
# installer changes anything.
HAL0_NPU_SETUP="${HAL0_NPU_SETUP:-auto}"
case "${HAL0_NPU_SETUP}" in
    auto | on | off) ;;
    *) die "HAL0_NPU_SETUP must be auto, on or off (got: ${HAL0_NPU_SETUP})" ;;
esac

# Step total. Kept here so editors who add or remove a ui_step bump the
# visible counter in the same diff. Verify with:
#   grep -c '^ui_step ' installer/install.sh
# (it drifted to 13-vs-14 before v1.0 — tests/install/test_ui_step_total.py
# now asserts the two agree).
UI_STEP_TOTAL=15

# Recovery lines for a failure in the "Python environment" step. Names only
# interpreters this box has: the old fixed "HAL0_PYTHON=python3.12" pointed at
# a binary Ubuntu 26.04 does not ship (#3959).
python_env_recovery_hint() {
    local found="" c
    for c in python3.14 python3.13 python3.12; do
        command -v "${c}" >/dev/null 2>&1 && found="${found}${found:+, }${c}"
    done
    warn "Recovery: scroll up to the pip output for the real error."
    if [[ -n "${found}" ]]; then
        warn "         To use another interpreter, retry with HAL0_PYTHON=<name> sudo bash install.sh"
        warn "         (Python 3.12 or newer on this box: ${found})"
    else
        warn "         No python3.12 or newer is on PATH. Install one, then retry with"
        warn "         HAL0_PYTHON=<name> sudo bash install.sh"
    fi
}

# _hal0_report_path IS assigned below, inside this same single-quoted trap
# body — shellcheck's SC2154 is a known false positive for vars set-and-used
# inside a `trap '...'` string.
# shellcheck disable=SC2154
trap 'err "install failed at line ${LINENO} during: ${CURRENT_STEP:-pre-init}"
    case "${CURRENT_STEP}" in
        "Pre-flight checks")
            warn "Recovery: free space under ${VAR_DIR:-/var/lib/hal0} (need ≥20 GB),"
            warn "         or stop the process holding the port and rerun. hal0 own"
            warn "         units (hal0-api / hal0-openwebui) are exempted automatically,"
            warn "         so this is a foreign process on the port; find it with"
            warn "         ss -ltnp sport = :PORT . If it is actually a stuck"
            warn "         hal0-api / hal0-openwebui the exemption did not recognize, try"
            warn "         systemctl stop hal0-api hal0-openwebui and rerun. Set"
            warn "         HAL0_PORT=<other> to bind a different API port; OpenWebUI"
            warn "         :3001 is hardcoded in the systemd unit." ;;
        "Python environment")
            python_env_recovery_hint ;;
        "Service start")
            warn "Recovery: journalctl -u hal0-api -n 60" ;;
        "Hardware probe")
            warn "Recovery: rerun with HAL0_NO_PROBE=1 and file an issue with"
            warn "         /etc/hal0/hardware.json (if present) attached." ;;
    esac
    _HAL0_REPORT_WRITTEN=1
    _hal0_report_path="$(hal0_write_failure_report "${CURRENT_STEP:-pre-init}" 2>/dev/null || true)"
    [[ -n "${_hal0_report_path}" ]] && warn "Failure report saved: ${_hal0_report_path} — attach it to a bug report."
    exit 1' ERR

# ── Main Python: resolve or auto-install ────────────────────────────────────
# The block below ran in line in the pre-flight step before the step was split
# into detection, then checks that depend on the answers. It still runs once,
# in the second half. It is a function only so the file-origin branch of the
# first half can run it ahead of the answers seam (a person who passes an
# answers file has already chosen to let the installer install Python).
_hal0_resolve_main_python_or_die() {
    # With an answers file the installer must try to install a missing
    # interpreter before giving up, so the not-found guard comes after that try.
    if [[ "${1:-}" != "install-first" ]] && ! command -v "${PY}" >/dev/null 2>&1; then
        die "python interpreter '${PY}' not found — install with: $(python_venv_hint)"
    fi
    resolved_name="$(HAL0_PY_AUTOINSTALL=1 resolve_main_python)" || resolved_name=""
    if [[ -n "${resolved_name}" && "${resolved_name}" != *$'\n'* ]] && command -v "${resolved_name}" >/dev/null 2>&1; then
        resolved_py="${resolved_name}"
        info "using ${resolved_py} for the main hal0 venv (default ${PY} is below hal0's 3.12 floor)"
        PY="${resolved_py}"
        export HAL0_PYTHON="${PY}"
    elif ! command -v "${PY}" >/dev/null 2>&1; then
        die "python interpreter '${PY}' not found — install with: $(python_venv_hint)"
    else
        [[ -z "${resolved_name}" ]] || warn "the Python the installer just set up could not be used (unexpected answer from the interpreter lookup)"
        die "python '${PY}' is below hal0's floor (pyproject.toml requires-python >=3.12) and no compatible interpreter could be found or installed.
  install one manually, e.g.: $(pkg_install_cmd python3.12 python3.12-venv 2>/dev/null || echo 'install python3.12'), then re-run with HAL0_PYTHON=python3.12"
    fi
}

ui_step "Pre-flight checks" "~5-10s"

if [[ "${DEV_MODE}" -eq 0 && "$(id -u)" -ne 0 ]]; then
    if command -v sudo >/dev/null; then
        warn "Re-exec under sudo"
        exec sudo -E HAL0_PORT="${HAL0_PORT}" HAL0_PYTHON="${PY}" \
            HAL0_PREFIX="${HAL0_PREFIX:-}" HAL0_NO_PROBE="${HAL0_NO_PROBE:-}" \
            bash "$0" "$@"
    else
        die "must run as root (sudo bash install.sh)"
    fi
fi

info "system: $(uname -srm)"

# ── Upgrade floor ────────────────────────────────────────────────────────────
# A run over an existing install is an upgrade in place, so it is held to the
# same floor `hal0 update` enforces: manifest.json's `upgrade_from` (a PEP 440
# specifier, checked by updater._enforce_upgrade_floor). The converters for
# state older than the floor have been deleted, so a box below it must step
# through a release inside the window, or be reinstalled, before this one.
#
# The installed version is `current/VERSION`, the same identity
# updater.installed_version() reads. A nightly `X.Y.Z-nightly.<stamp>` is
# compared as `X.Y.Z.dev<stamp>` (updater.floor_comparable_version). The check
# runs under the existing install's venv, which carries `packaging` as a hard
# dependency; when no interpreter can evaluate it the check fails open, as the
# updater's does.
check_upgrade_floor() {
    [[ "${DEV_MODE}" -eq 0 ]] || return 0
    [[ -e "${CURRENT_LINK}" ]] || return 0
    local installed="" py="" verdict="" rc=0
    installed="$(tr -d '[:space:]' < "${CURRENT_LINK}/VERSION" 2>/dev/null || true)"
    if [[ -z "${installed}" ]]; then
        installed="$(basename "$(readlink -f "${CURRENT_LINK}")")"
        installed="${installed#hal0-}"
    fi
    [[ -n "${installed}" ]] || return 0
    for py in "${VENV_DIR}/bin/python" "${PY}"; do
        command -v "${py}" >/dev/null 2>&1 || continue
        rc=0
        verdict="$("${py}" -I - "${REPO_ROOT}/manifest.json" "${installed}" <<'PY' 2>/dev/null
import json
import re
import sys

from packaging.specifiers import SpecifierSet
from packaging.version import InvalidVersion, Version

with open(sys.argv[1], encoding="utf-8") as fh:
    spec = (json.load(fh).get("upgrade_from") or "").strip()
if not spec:
    sys.exit(0)
installed = sys.argv[2]
m = re.fullmatch(r"([0-9]+\.[0-9]+\.[0-9]+)-nightly\.([0-9]+)", installed)
if m:
    installed = f"{m.group(1)}.dev{m.group(2)}"
try:
    ok = SpecifierSet(spec).contains(Version(installed), prereleases=True)
except InvalidVersion:
    sys.exit(0)
if not ok:
    print(spec)
    sys.exit(3)
PY
)" || rc=$?
        case "${rc}" in
            0) return 0 ;;
            3)
                local floor="${verdict#>=}"
                floor="${floor%%,*}"
                die "hal0 ${installed} is installed, and this release (${VERSION}) upgrades only from ${verdict}.

  Upgrade to ${floor} first or reinstall. To step through ${floor} in place,
  run its installer, then re-run this one:
      curl -fsSL https://hal0.dev/install.sh | sudo env HAL0_RELEASES_URL=https://github.com/hal0ai/hal0/releases/download/v${floor}/stable.json bash
  To reinstall from scratch, run 'sudo bash installer/uninstall.sh --purge'
  first (it deletes /etc/hal0 and /var/lib/hal0, models included).
  See 'Upgrading from an older release' in docs/guides/update-and-rollback.mdx."
                ;;
        esac
    done
    warn "could not evaluate the upgrade floor against installed hal0 ${installed}; continuing"
}
check_upgrade_floor

# ── Bootstrap-prereq parity (#1098) ─────────────────────────────────────────
# bootstrap.sh (the curl|bash one-liner) hard-requires a Linux host plus
# curl/tar/sha256sum in its own preflight() before it ever fetches the
# release tarball (installer/bootstrap.sh). install.sh itself leans on all
# three later in this same run (preflight_network's curl probe, the
# rsync-fallback tar copy below, the FLM .deb sha256 check) — but a direct
# `sudo bash install.sh`, with no bootstrap in front, never checked for
# them up front. Run the same check bootstrap.sh does so a minimal host
# missing one of them fails here with an actionable message instead of a
# bare "command not found" deep in the install.
preflight_bootstrap_prereqs || die "missing base prereqs — see above (installer/bootstrap.sh's one-liner preflight requires the same tools)"

# Architecture is a hard requirement in every mode — all shipped binaries
# (FastFlowLM .deb, toolbox container images) are amd64-only.
preflight_arch || die "hal0 requires an x86_64 host (see the message above)"

# Single up-front connectivity probe (soft) so a network/proxy problem
# surfaces once with guidance instead of as N download failures later.
preflight_network

# Systemd is hard-required outside dev mode; preflight_systemd just
# reports presence, so we wrap it in the dev-mode skip and turn its
# non-zero return into a die().
if [[ "${DEV_MODE}" -eq 0 ]]; then
    preflight_systemd || die "systemd not found — hal0 v1 requires systemctl on PATH"
fi

# Detection only: is the default Python usable? The comment on
# _hal0_resolve_main_python_or_die (above this step) and the second half of this
# step cover what happens when it is not.
_main_python_usable=1
preflight_python || _main_python_usable=0

# ── Detection: GPU / NPU device visibility (capture only) ───────────────────
# Same call the gate used to make further down; its return code is only
# recorded here. The branches that act on it (hard stop, CPU-only consent, the
# /dev/kfd group repair) run in the second half of this step, after the answers
# seam. Skipped in dev mode, as the gate always was: nothing to detect, so 0.
gpu_rc=0
if [[ "${DEV_MODE}" -eq 0 ]]; then
    HAL0_GPU_GATE=1 preflight_gpu || gpu_rc=$?
fi

# ── Facts file ──────────────────────────────────────────────────────────────
# Everything above only read the machine. Write what it found to a JSON file a
# terminal wizard reads before it asks anything. It is an aid, not a
# requirement: an unattended install does not need it, so a failure to write it
# warns and the install goes on. In --dev mode the tree lives under a prefix
# and has no `current` link, so point the writer at the installer's own paths.
if [[ "${DEV_MODE}" -eq 1 ]]; then
    export HAL0_FACTS_VAR_DIR="${VAR_DIR}" HAL0_FACTS_FHS_ROOT="${PREFIX}"
    # A non-root dev run cannot write /run; keep the file under the prefix.
    HAL0_FACTS_FILE="${HAL0_FACTS_FILE:-${PREFIX}/run/hal0-install/facts.json}"
fi
hal0_facts_gather "${gpu_rc}"
_facts_path="${HAL0_FACTS_FILE:-/run/hal0-install/facts.json}"
if ! _facts_err="$(hal0_facts_write "${_facts_path}" 2>&1)"; then
    warn "could not write the facts file ${_facts_path}; continuing without it${_facts_err:+ (${_facts_err//$'\n'/ })}"
fi

# file-origin: begin (the one place the detection half installs anything)
# With the setup screens in this release tree, every run goes through them, and
# they need Python 3.12 or newer, the same floor as hal0 itself: when ${PY} is
# not usable, the interpreter is resolved now, before the seam, and installed
# when the box has none (said in one line first).
# Without them, only a person who passes an answers file has already chosen,
# and reading it needs a Python. The reader runs on 3.10 and newer, so a
# document is checked before anything changes whenever such an interpreter
# exists (hal0_answers_python: ${PY}, else a python3 on PATH). Only when none
# exists at all is one installed now, before the seam. A below-floor but 3.10+
# interpreter is replaced by the normal resolution after the seam.
if hal0_wizard_present; then
    if [[ "${_main_python_usable}" -eq 0 ]]; then
        if ! command -v python3.14 >/dev/null 2>&1 && ! command -v python3.13 >/dev/null 2>&1 \
            && ! command -v python3.12 >/dev/null 2>&1; then
            info "Installing Python, which hal0 needs before it can ask anything."
        fi
        _hal0_resolve_main_python_or_die install-first
        _main_python_usable=1
    fi
elif [[ "${_main_python_usable}" -eq 0 && -n "${HAL0_ANSWERS_FILE:-}" ]] \
    && ! hal0_answers_python >/dev/null; then
    info "Installing Python, which is needed to read your answers file."
    _hal0_resolve_main_python_or_die install-first
    _main_python_usable=1
fi
# file-origin: end

# ── Answers seam ────────────────────────────────────────────────────────────
# The one place answers enter the install. Everything below this line may
# change the host or depends on a choice.
# answers-seam: begin
# HAL0_FLM_MODELS_DIR as root's environment gave it, before a document can set
# it: the setup screens copy it into their document, and it then stays the
# environment's choice (see the answers-models-dir block).
_pre_seam_flm="${HAL0_FLM_MODELS_DIR:-}"
_seam_rc=0
hal0_collect_answers || _seam_rc=$?
if (( _seam_rc != 0 )); then
    # Without the setup screens a refused document stops the install through the
    # ERR trap, as before.
    # An interrupt (130) is no refused document; it is handled below.
    [[ "${_HAL0_WIZARD_CALLED:-0}" == "1" || "${_seam_rc}" == "130" ]] || false
    # The setup screens already said why. Quitting and an interrupt changed
    # nothing, so they leave no failure report; anything else may.
    case "${_seam_rc}" in
        10)
            info "Nothing was changed."
            _HAL0_REPORT_WRITTEN=1
            exit 10
            ;;
        130)
            _HAL0_REPORT_WRITTEN=1
            exit 130
            ;;
        *) exit 1 ;;
    esac
fi
# answers-seam: end

# answers-models-dir: begin
# MODELS_DIR was settled above, before the seam, so a document's model_store.path
# has to be applied here. Precedence: a --models-dir flag wins over the document
# (one warning); the document wins over an inherited HAL0_MODELS_DIR; then the
# default. HAL0_ANSWERS_EXPORTED says the document (not the environment) set it.
# The setup screens are handed --models-dir and read HAL0_MODELS_DIR and
# HAL0_FLM_MODELS_DIR, and write them into their document: a folder there that
# is the same folder as the flag or root's environment already chose (compared
# in normal form, hal0_path_norm: the screens drop a trailing slash) stays that
# choice, with today's rules, and is not the document's.
if [[ "${HAL0_ANSWERS_APPLIED:-0}" == "1" ]]; then
    for _answered in "${HAL0_ANSWERS_EXPORTED[@]+"${HAL0_ANSWERS_EXPORTED[@]}"}"; do
        if [[ "${_answered}" == "HAL0_MODELS_DIR" ]]; then
            if [[ "${HAL0_WIZARD_RAN:-0}" == "1" ]] \
                && (( MODELS_DIR_FLAG_GIVEN || MODELS_DIR_EXPLICIT )) \
                && [[ "$(hal0_path_norm "${HAL0_MODELS_DIR}")" == "$(hal0_path_norm "${MODELS_DIR}")" ]]; then
                :
            elif [[ "${MODELS_DIR_FLAG_GIVEN}" -eq 1 ]]; then
                warn "--models-dir was given, so the model folder in the answers document was ignored"
                export HAL0_MODELS_DIR="${MODELS_DIR}"
                # The saved copy would name the document's folder, not the one
                # this install uses, and a later run would take it for the
                # box's existing store. Keep none.
                HAL0_ANSWERS_SAVED=""
            else
                MODELS_DIR="${HAL0_MODELS_DIR}"
                MODELS_DIR_EXPLICIT=1
                MODELS_DIR_FROM_DOC=1
            fi
        fi
    done
    unset _answered
    if [[ "${HAL0_WIZARD_RAN:-0}" == "1" && -n "${_pre_seam_flm:-}" && -n "${HAL0_FLM_MODELS_DIR:-}" ]] \
        && [[ "$(hal0_path_norm "${HAL0_FLM_MODELS_DIR}")" == "$(hal0_path_norm "${_pre_seam_flm}")" ]]; then
        hal0_answers_forget HAL0_FLM_MODELS_DIR
    fi
fi
unset _pre_seam_flm
# answers-models-dir: end

# Persist bootstrap's digest-pinned cosign so the updater's signature
# gate works on the very first `hal0 update` (#2052). Soft: warns and
# continues when there is nothing to persist. Dev installs manage their
# own tools.
if [[ "${DEV_MODE}" -eq 0 ]]; then
    persist_bootstrap_cosign
fi

# Resolve or auto-install a usable Python (see _hal0_resolve_main_python_or_die).
# preflight_python returns 1 when python is missing OR the version is
# below hal0's floor (pyproject.toml requires-python >=3.12; it logs an
# `err`/`warn` itself). A below-floor interpreter is NOT survivable — pip
# install "${REPO_ROOT}" always fails on it — so unlike a merely-missing
# python (which just needs installing per the hint below), we actively try
# to resolve or auto-install a compatible interpreter (mirrors the
# Hindsight venv's resolve_hindsight_python) instead of limping ahead only
# to die minutes later, deep inside "pip install", on Debian 12 (python3
# 3.11) / Ubuntu 22.04 (python3 3.10) — every stock LTS whose system
# python3 predates 3.12.
if [[ "${_main_python_usable}" -eq 0 ]]; then
    _hal0_resolve_main_python_or_die
fi

# `python3 -m venv` capability is a hard requirement — the install always
# creates a venv. HAL0_VENV_REQUIRED=1 flips preflight_venv into
# install-the-venv-stdlib-or-fail mode (the common clean-Debian/Ubuntu
# "python3 present, python3-venv missing" case auto-installs via the
# detected package manager), mirroring preflight_container_runtime above.
HAL0_VENV_REQUIRED=1 preflight_venv \
    || die "python venv module missing and could not be installed — $(python_venv_hint), then re-run install.sh"

# Every inference slot runs in a container, so a container runtime is a hard
# requirement. HAL0_CONTAINER_REQUIRED=1 flips preflight_container_runtime into
# install-podman-or-fail mode (podman auto-installed via the detected package
# manager; hard-fail with the exact one-liner otherwise). Without this a fresh
# box finishes "successfully" but every slot sits in error "no container runtime
# found". `hal0 doctor` leaves the flag unset and stays soft/report-only.
HAL0_CONTAINER_REQUIRED=1 preflight_container_runtime \
    || die "no container runtime — install podman (see above), then re-run install.sh"

# ── GPU / NPU device gate (WS-B, #1104) ─────────────────────────────────────
# preflight_gpu detects GPU/NPU device visibility and, inside an LXC, whether
# the render node's gid maps to a real group. In `hal0 doctor` it is
# advisory-only; run here in GATE mode (HAL0_GPU_GATE=1) it returns a code we
# smart-block on, so a box with broken Proxmox passthrough never installs
# "successfully" and then silently runs every slot CPU-only:
#   HAL0_GPU_RC_BROKEN_GID → devices visible but the render gid maps to no group
#     inside this container (the #1 broken-install shape). HARD STOP with the
#     dev0 remedy preflight_gpu just printed; the operator fixes the host dev0
#     line and re-runs.
#   HAL0_GPU_RC_NO_KFD     → AMD GPU visible but /dev/kfd (the ROCm compute
#     node) missing. llama.cpp silently falls back to the runner image's Vulkan
#     backend, which emits invalid tokens for every model while every health
#     surface reads green (#1888). Same EXPLICIT CPU-only opt-in as below.
#   HAL0_GPU_RC_NO_DEVICE  → no GPU devices inside an LXC. Allow an EXPLICIT
#     CPU-only opt-in: HAL0_ALLOW_CPU_ONLY=1, or a y/N confirm on a real TTY;
#     otherwise stop with the passthrough remedy.
#   0 → GPU present + wired, or a genuine bare-metal CPU box: proceed silently.
# Every CPU-only opt-in is itself gated on there BEING a CPU runner image
# (_cpu_only_image_gate, #2126). The opt-in only picks device=cpu; until the
# `cpu` runner is wired to a real CPU toolbox, device=cpu still lands on the
# Vulkan GPU image, which SIGILLs at model load and crash-loops. Consenting to
# a CPU-only install is not consenting to a box that installs green and never
# serves a token.
# Skipped in dev mode (no system slots there). This block is self-contained so
# later install.sh edits merge around it cleanly.
_confirm_cpu_only() {
    # y/N confirm read from the controlling terminal, so it works even when
    # stdin is the piped install script (`curl … | bash`). Default No; any
    # read failure (no TTY) also means No.
    local reply=""
    printf '%s' "Continue with a CPU-only install anyway? [y/N] " >/dev/tty 2>/dev/null || return 1
    IFS= read -r reply </dev/tty 2>/dev/null || return 1
    [[ "${reply}" =~ ^[Yy]([Ee][Ss])?$ ]]
}

# The CPU-only image gate (_cpu_only_image_gate) and the honest CPU-only
# remedy text (_cpu_only_remedy_lines) both live in lib/preflight.sh next to
# the runner-image mirror they consult — sourced at the top of this file.

# ── Interactive-input gate (v1.0) ───────────────────────────────────────────
# The installer is the single user-facing entry point, so the two answers it
# genuinely needs from a human — where models live, and a HuggingFace read
# token — are asked HERE rather than in a post-install wizard.
#
# `_interactive` is the ONE predicate that decides whether anything is asked.
# It tests **stdin**, not /dev/tty, and that distinction is load-bearing:
#
#   sudo bash install.sh            stdin = the terminal      → interactive
#   curl -fsSL … | sudo bash        stdin = the script pipe   → NON-interactive
#   ssh host 'sudo bash install.sh' stdin = no tty at all     → NON-interactive
#
# bootstrap.sh documents that same contract (it forwards stdin so a downloaded
# `sudo bash install.sh` can prompt, while `curl | bash` "falls back to
# defaults"), and scripts/fresh-test-ct.sh drives the install over a
# tty-less ssh. Both therefore stay fully unattended, which is the
# requirement: an install that blocks on a prompt in CI is a broken install.
# HAL0_NONINTERACTIVE=1 forces the headless path even on a terminal.
#
# The GPU-gate confirm above deliberately keeps its own /dev/tty behaviour —
# it is a "your box is misconfigured, are you sure?" safety stop, not an
# input prompt, and it already defaults to the safe answer.
_interactive() {
    [[ "${HAL0_NONINTERACTIVE:-0}" != "1" ]] && [[ -t 0 ]] && [[ -r /dev/tty ]]
}

# Read one line from the controlling terminal, echoing `prompt` first and
# falling back to `default` on an empty answer or any read failure. Result
# lands in the caller-named variable (nameref) so the value never travels
# through a subshell — `$(...)` would swallow the prompt written to /dev/tty
# on some terminals and cannot be used with `read -s`.
#   _tty_read <outvar> <prompt> [default] [silent]
_tty_read() {
    local -n _out="$1"
    local prompt="$2" default="${3:-}" silent="${4:-0}" reply=""
    if [[ -n "${default}" && "${silent}" != "1" ]]; then
        printf '%s [%s]: ' "${prompt}" "${default}" >/dev/tty 2>/dev/null || { _out="${default}"; return 0; }
    else
        printf '%s: ' "${prompt}" >/dev/tty 2>/dev/null || { _out="${default}"; return 0; }
    fi
    if [[ "${silent}" == "1" ]]; then
        IFS= read -rs reply </dev/tty 2>/dev/null || reply=""
        printf '\n' >/dev/tty 2>/dev/null || true
    else
        IFS= read -r reply </dev/tty 2>/dev/null || reply=""
    fi
    _out="${reply:-${default}}"
}

if [[ "${DEV_MODE}" -eq 0 ]]; then
    # gpu_rc was captured by the detection half of this step, before the answers
    # seam; the branches below act on it, unchanged. After the setup screens the
    # CPU-only question is not asked again: they asked it, and their answer is
    # HAL0_ALLOW_CPU_ONLY (hardware.allow_cpu_only in their document).
    if (( gpu_rc == HAL0_GPU_RC_BROKEN_GID )); then
        err "GPU passthrough is broken: the render device is visible but its gid does not map to the render group in this container (no group, or the wrong one)."
        if [[ "$(hal0_lxc_kind)" == "container" ]]; then
            err "Every GPU slot would silently fall back to CPU. Apply the device group fix shown above where this container is started, then re-run install.sh."
        else
            err "Every GPU slot would silently fall back to CPU. Apply the dev0/gid fix shown above on the Proxmox host, then re-run install.sh."
        fi
        exit 1
    elif (( gpu_rc == HAL0_GPU_RC_NO_KFD )); then
        # AMD GPU with NO usable GPU lane at all. preflight_gpu only returns
        # this code once it has established BOTH that /dev/kfd is missing (no
        # ROCm lane) and that Vulkan is not an option either — because there
        # is no render node, or because this install's runner image is not
        # validated for the Vulkan lane, whose backend emits invalid tokens
        # for every model on the ade07ba lineage (#1888).
        #
        # A kfd-less box WITH a render node and a validated runner no longer
        # reaches here at all: that is a supported Vulkan-lane install and
        # preflight reports it as one (#1948). So the messages below can
        # honestly say "no GPU lane" — the derivation ladders agree, and will
        # write device=cpu for every seeded slot on exactly this box.
        if [[ "${HAL0_ALLOW_CPU_ONLY:-0}" == "1" ]]; then
            _cpu_only_image_gate || exit 1
            warn "No usable GPU lane on this box — proceeding CPU-only (HAL0_ALLOW_CPU_ONLY=1); slots will be created with device=cpu."
        elif [[ "${HAL0_WIZARD_RAN:-0}" != "1" && -r /dev/tty ]] && _confirm_cpu_only; then
            _cpu_only_image_gate || exit 1
            warn "Proceeding with a CPU-only install (confirmed at the prompt); slots will be created with device=cpu."
        else
            err "No usable GPU lane inside this container."
            err "  ROCm needs /dev/kfd, which is not present (remedy above)."
            err "  Vulkan needs a render node AND a runner image validated for that lane (#1888/#1948);"
            err "  this box has neither combination available."
            err "Forward /dev/kfd, or update to a runner whose Vulkan backend is validated, then re-run install.sh."
            _cpu_only_remedy_lines
            exit 1
        fi
    elif (( gpu_rc == HAL0_GPU_RC_KFD_GID )); then
        # #1953: /dev/kfd IS forwarded, its group is just wrong. We are root
        # here, so repair it in place rather than making the operator do it —
        # and rather than the old behaviour of sending them to re-forward a
        # device that is already present. The gid comes from the render node
        # (never from `getent group render`; see preflight_gpu for why).
        _kfd_path="${HAL0_GPU_KFD_PATH:-/dev/kfd}"
        _render_node="$(compgen -G '/dev/dri/renderD*' 2>/dev/null | head -1)"
        _render_gid="$(stat -c '%g' "${_render_node}" 2>/dev/null || true)"
        if [[ -n "${_render_gid}" ]] \
            && chgrp "${_render_gid}" "${_kfd_path}" 2>/dev/null \
            && chmod 0660 "${_kfd_path}" 2>/dev/null; then
            info "gpu: aligned ${_kfd_path} to gid ${_render_gid} (matches ${_render_node})"
        else
            # Unprivileged LXC: the node's ownership is host-mapped, so chgrp
            # is EPERM and the only real fix is on the host's dev entry.
            #
            # WARN, never block. Since the slot containers run rootful, they
            # open a root:root compute node perfectly well — a mismatched gid
            # costs hal0-user probes and diagnostics their GPU visibility, not
            # inference. Hard-stopping here would newly refuse installation on
            # every unprivileged LXC for a condition that no longer breaks
            # serving (the identity fix in #1953 is what changed this).
            warn "gpu: ${_kfd_path} has a different group (${_render_gid:-?} expected) and could not be changed from inside this container."
            warn "  GPU slots still work — they run rootful — but hal0-user probes and diagnostics cannot read the compute node."
            case "$(hal0_lxc_kind)" in
                lxc-unprivileged)
                    warn "  Unprivileged LXC: the node's ownership is host-mapped, so this can only be fixed on the Proxmox"
                    warn "  host: dev1: ${_kfd_path},gid=${_render_gid:-<render gid inside the container>}"
                    warn "  (the gid INSIDE the container), then: pct stop <CTID> && pct start <CTID>. See hal0 issue #1953."
                    ;;
                box)
                    warn "  Podman box: a box cannot change a host device's group. Fix the device group / udev rule for"
                    warn "  ${_kfd_path} on the HOST (so it is group-readable by gid ${_render_gid:-<render gid>}), then re-create the box."
                    ;;
                lxc-privileged)
                    # Privileged: chgrp should have worked. It didn't, so the
                    # cause is local (read-only /dev, a stale gid that no group
                    # owns, an LSM denial) — sending the operator to re-forward
                    # the device would fix nothing.
                    warn "  Privileged LXC: chgrp is normally permitted here, so this is a local condition rather than the"
                    warn "  host's dev entry — check that /dev is writable, that gid ${_render_gid:-?} exists, and that no"
                    warn "  LSM denial is logged. See hal0 issue #1953."
                    ;;
                container)
                    warn "  Container: the node's ownership comes from the machine that runs this container. If chgrp is"
                    warn "  refused, pass ${_kfd_path} into this container with group id ${_render_gid:-<render gid inside the container>}"
                    warn "  (the id INSIDE the container), then restart the container. See hal0 issue #1953."
                    ;;
                *)
                    warn "  Set the owning group of ${_kfd_path} to ${_render_gid:-<render node gid>} (matching the render"
                    warn "  node) so hal0-user probes can open it. See hal0 issue #1953."
                    ;;
            esac
        fi
    elif (( gpu_rc == HAL0_GPU_RC_NO_DEVICE )); then
        if [[ "${HAL0_ALLOW_CPU_ONLY:-0}" == "1" ]]; then
            _cpu_only_image_gate || exit 1
            warn "No GPU devices inside this container — proceeding CPU-only (HAL0_ALLOW_CPU_ONLY=1)."
        elif [[ "${HAL0_WIZARD_RAN:-0}" != "1" && -r /dev/tty ]] && _confirm_cpu_only; then
            _cpu_only_image_gate || exit 1
            warn "Proceeding with a CPU-only install (confirmed at the prompt)."
        else
            if [[ "$(hal0_lxc_kind)" == "container" ]]; then
                err "No GPU devices inside this container. Pass them in from the machine that runs this container (remedy above), then re-run install.sh."
            else
                err "No GPU devices inside this container. Forward them from the Proxmox host (remedy above), then re-run install.sh."
            fi
            _cpu_only_remedy_lines
            exit 1
        fi
    fi
fi

# ── Operator input: model store + HuggingFace token ─────────────────────────
# Asked once, here — after the sudo re-exec (so the answers survive) and
# before preflight_disk measures MODELS_DIR (so it measures the REAL choice).
# Both questions are pre-filled from the flag/env value, so hitting Enter is
# always the documented default and a headless run behaves exactly as before.
#
# The HF token is only GATHERED here; validation (`hf auth whoami`) and the
# 0600 persist still happen in the "Configuration" step below, which is the
# first point where the venv's `hf` console script exists.
HF_TOKEN_VAL="${HF_TOKEN:-${HUGGING_FACE_HUB_TOKEN:-}}"
# A token the person typed on the setup screens (hal0_run_wizard read it from
# the wizard's root-only token file) is what they chose in this run.
if [[ -n "${_HAL0_WIZARD_HF_TOKEN:-}" ]]; then
    HF_TOKEN_VAL="${_HAL0_WIZARD_HF_TOKEN}"
fi
unset _HAL0_WIZARD_HF_TOKEN
# Pre-declared because `_tty_read` writes through a nameref, which shellcheck
# cannot follow (SC2154) — and an unset target would trip `set -u` if the
# helper ever grew an early return.
_md_answer=""
_hf_answer=""
if [[ "${HAL0_ANSWERS_APPLIED:-0}" != "1" ]] && _interactive; then
    if [[ "${MODELS_DIR_EXPLICIT}" -eq 1 ]]; then
        info "model store fixed by --models-dir / HAL0_MODELS_DIR — not asking"
    else
        while true; do
            _tty_read _md_answer "Where should downloaded models live?" "${MODELS_DIR}"
            if [[ "${_md_answer}" == /* ]]; then
                MODELS_DIR="${_md_answer}"
                break
            fi
            warn "that must be an absolute path (starts with /) — models are pulled as root, so a relative path would land in an unpredictable directory"
        done
    fi
    # Token prompt: silent (never echoed, never logged). An existing env token
    # is offered as "keep" rather than redisplayed — printing a secret back at
    # the operator is exactly what the 0600 secrets file exists to avoid.
    if [[ -n "${HF_TOKEN_VAL}" ]]; then
        info "HuggingFace token: taken from the environment (HF_TOKEN / HUGGING_FACE_HUB_TOKEN)"
    else
        printf '\n' >/dev/tty 2>/dev/null || true
        info "A HuggingFace read token lets hal0 pull gated repos. Open models need none — leave it blank to skip."
        _tty_read _hf_answer "HuggingFace token (input hidden, Enter to skip)" "" 1
        HF_TOKEN_VAL="${_hf_answer}"
        unset _hf_answer
    fi
fi

if [[ "${MODELS_DIR}" != /* ]]; then
    die "model store must be an absolute path (got: ${MODELS_DIR})"
fi
info "Pull destination: ${MODELS_DIR}"

# The Hindsight memory engine (installed much later) builds its own venv.
# Resolve the interpreter for that venv NOW — a Python 3.11-3.14, auto-installed
# when the default python is out of range and the package manager can supply
# one — so a host with none learns it here, with a clear remedy, instead of
# minutes into the install; the memory engine is then skipped for this run.
# Sets HINDSIGHT_PY, consumed in the Hindsight block below.
# Skipped in dev mode and when HAL0_SKIP_HINDSIGHT=1.
HINDSIGHT_UNAVAILABLE_REASON=""
if [[ "${DEV_MODE}" -eq 0 && "${HAL0_SKIP_HINDSIGHT:-0}" -ne 1 ]]; then
    if ! HAL0_HINDSIGHT_AUTOINSTALL=1 resolve_hindsight_python; then
        # Not fatal: the rest of the install is useful without the memory
        # engine. Treat this run as HAL0_SKIP_HINDSIGHT=1.
        warn "Hindsight memory engine skipped for this run (no usable Python); fix the interpreter and re-run install.sh to add it"
        HINDSIGHT_UNAVAILABLE_REASON="no usable Python 3.11-3.14"
        HAL0_SKIP_HINDSIGHT=1
    fi
fi

# Disk + port-collision checks only matter for the live install — dev
# mode lays files under $PWD/.hal0ai and never binds 8080/3001. We
# aggregate both check results (so the operator sees *both* failures
# in one run instead of fixing disk → rerun → discover port) and then
# trip a bare `false` so the ERR trap fires with the contextual
# "Pre-flight checks" recovery hint above.
if [[ "${DEV_MODE}" -eq 0 ]]; then
    pf_rc=0
    preflight_writable "${PREFIX}" /usr/lib/hal0 "${ETC_DIR}" "${UNIT_DIR}" \
        "${VAR_DIR}" /usr/local/bin || pf_rc=$?
    preflight_disk 20 "${VAR_DIR}"            || pf_rc=$?
    # Model-store disk check (#1098): the probe above only measures
    # VAR_DIR's own mount (venv, container images, config, registry). Model
    # weights land at MODELS_DIR, which is frequently a *different* mount
    # (--models-dir=/data/models, a mounted NAS/NVMe) that the VAR_DIR probe
    # never touches — a box could sail through pre-flight with 20 GB free on
    # / while the actual model store is nearly full. Measure it too, but
    # non-fatal (warn only, per the Q4 posture in
    # docs/archive/handoffs/installer-setup-plan-2026-07-05.md): no model has been picked
    # yet at install time, so an undersized store shouldn't hard-block the
    # rest of the platform gate the way a genuinely full root disk should —
    # the pull gate re-validates before any download lands.
    preflight_disk "${HAL0_MODELS_DISK_MIN_GB:-20}" "${MODELS_DIR}" \
        || warn "model store ${MODELS_DIR} is low on free space — model pulls may fail until freed"
    # Container-runtime graphroot disk check: same cross-mount blind spot as
    # the model-store check above, but for image storage. The VAR_DIR probe
    # only measures VAR_DIR's own mount; multi-GB toolbox runners +
    # OpenWebUI + ComfyUI images land in the runtime's graphroot
    # (/var/lib/containers for podman, /var/lib/docker for docker), which is
    # frequently a separate mount when an operator relocates var-dir or
    # deliberately puts container storage on its own volume. Without this, a
    # box passes pre-flight with "20 GB free" and then image pulls fill the
    # container store and fail. Non-fatal (warn only) — same posture as the
    # model-store check.
    if command -v podman >/dev/null 2>&1; then
        HAL0_GRAPHROOT="$(podman info --format '{{.Store.GraphRoot}}' 2>/dev/null || echo /var/lib/containers)"
        preflight_disk "${HAL0_CONTAINER_DISK_MIN_GB:-20}" "${HAL0_GRAPHROOT}" \
            || warn "container image store ${HAL0_GRAPHROOT} is low on free space — image pulls may fail until freed"
    elif command -v docker >/dev/null 2>&1; then
        preflight_disk "${HAL0_CONTAINER_DISK_MIN_GB:-20}" /var/lib/docker \
            || warn "container image store /var/lib/docker is low on free space — image pulls may fail until freed"
    fi
    preflight_ports "${HAL0_PORT}" 3001       || pf_rc=$?
    if (( pf_rc != 0 )); then
        false
    fi
fi

# ── hal0 system user (early, #1098) ─────────────────────────────────────────
# A dedicated `hal0` system user/group runs the non-root hal0 services:
# hal0-agent@<id> (the Hermes runner), hermes-gateway, and the shared
# hindsight-api memory engine. It also owns the HF cache under
# ${VAR_DIR}/.cache so agent-side HuggingFace pulls work without
# escalating. Slot inference itself runs in podman containers supervised
# by hal0-slot@<name>.service — no daemon user needed there.
#
# Created here, immediately after pre-flight and BEFORE any filesystem
# mutation (was previously created much later, after directories/units/
# config were already written — docs/archive/handoffs/installer-setup-plan-2026-07-05.md
# Q1), so the render/video group membership below is settled before any
# later step that depends on group membership or on the user existing
# (the FLM cache / HF cache / STATE.md ownership work further down).
# Captured before the filesystem layout step flips CURRENT_LINK: an existing
# `current` link means this run upgrades a box that already has hal0.
IS_UPGRADE=0
[[ -n "${CURRENT_LINK}" && ( -e "${CURRENT_LINK}" || -L "${CURRENT_LINK}" ) ]] && IS_UPGRADE=1

# ── install-in-progress marker: create ──────────────────────────────────────
# From here on the install changes the host. This file exists exactly while an
# install is under way, so a re-run after an abort can tell an unfinished
# install from an upgrade (hal0_install_state in installer/lib/facts.sh reads
# it). No failure path removes it: not the ERR trap, die(), or any `exit`.
# Only the success path after the last step does. The state directory may not
# exist yet on a fresh box; the "Filesystem layout" step's mkdir -p copes with
# it already being there. Dev installs never create it.
#
# ${VAR_DIR} is hal0-owned and not sticky on an upgrade or re-run, so the hal0
# account can plant a symlink at the marker path. The root write therefore goes
# through `nofollow` (#2975): it replaces whatever sits there as a link, never
# writing through it. There is no pure-shell fallback: no shell test can tell a
# link to a non-regular file from a free name, and a usable Python is already
# required by this point. When `nofollow` cannot run, warn and go on without a
# marker. The marker is advisory: failure warns and the install goes on.
INSTALL_MARKER="${VAR_DIR}/.install-in-progress"
if [[ "${DEV_MODE}" -eq 0 ]]; then
    _marker_ok=0
    if "${PY}" -I -c '' >/dev/null 2>&1; then
        if { [[ -d "${VAR_DIR}" ]] \
                || nofollow dir --create --owner root:root --mode 0755 --expect root "${VAR_DIR}"; } \
            && nofollow write --owner root:root --mode 0644 "${INSTALL_MARKER}" </dev/null; then
            _marker_ok=1
        fi
    fi
    [[ "${_marker_ok}" -eq 1 ]] \
        || warn "could not write ${INSTALL_MARKER}; a re-run will not know this install was interrupted"
    unset _marker_ok
fi

ui_step "System user" "~1-2s"

if [[ "${DEV_MODE}" -eq 1 ]]; then
    # Dev installs never create system users or touch systemd.
    info "dev mode — skipping hal0 system user creation"
else
    # hal0 system user/group. System user (UID < 1000), no login shell,
    # home at ${VAR_DIR} so any stray `~`-relative writes from agent
    # processes land somewhere sane. ${VAR_DIR} itself doesn't need to
    # exist yet — useradd only records the home path (no -m flag).
    # Idempotent via `getent`.
    if ! getent group hal0 >/dev/null 2>&1; then
        groupadd --system hal0
        info "created group hal0"
    fi
    if ! getent passwd hal0 >/dev/null 2>&1; then
        useradd --system --gid hal0 --home-dir "${VAR_DIR}" \
            --shell /usr/sbin/nologin \
            --comment "hal0 service user" \
            hal0
        info "created user hal0 (system, no login)"
    fi

    # GPU device access (issue #420). Keeps hal0-user processes (agents,
    # diagnostics) able to read /dev/kfd + /dev/dri/renderD* when they
    # probe the GPU. Slot containers get their devices from podman
    # directly and don't depend on this. Idempotent; only adds groups
    # that actually exist on the host (a non-GPU box / CI runner simply
    # has neither).
    KFD_GROUPS=""
    for _g in render video; do
        if getent group "${_g}" >/dev/null 2>&1; then
            KFD_GROUPS="${KFD_GROUPS:+${KFD_GROUPS},}${_g}"
        fi
    done
    if [[ -n "${KFD_GROUPS}" ]]; then
        usermod -aG "${KFD_GROUPS}" hal0
        info "added hal0 to groups: ${KFD_GROUPS}"
    fi

    # Rootless-podman uid/gid ranges. `useradd --system` never allocates
    # /etc/subuid + /etc/subgid entries, so the hal0 user's rootless podman
    # ran in a single-uid namespace: any image layer carrying files owned by
    # a non-root uid died at unpack ("potentially insufficient UIDs or GIDs
    # available in user namespace", podman exit 125). Slot units pull as
    # root and never hit it — which is why the gap stayed invisible until
    # the dashboard's runner-image pull (runs as the hal0 service user) grew
    # a Pull button. Idempotent: skipped once BOTH files carry a hal0 range.
    # The start is placed after every range any user already claims so a
    # pre-existing allocation (e.g. an operator's own account) is never
    # overlapped.
    # HAL0_SUBUID_JUST_ALLOCATED gates the deferred `podman system migrate`
    # near "doctor perms --fix --force" below — VAR_DIR (hal0's $HOME) is
    # still root:root here (the P3-perms chown to hal0:hal0 2775 hasn't run
    # yet), so a migrate attempted from THIS block can't even create hal0's
    # rootless storage dir under $HOME and would always hit the warn() path,
    # fresh install or not.
    #
    # Nested user namespace (#3236): inside an unprivileged LXC/Incus
    # container the machine's own uid map is a slice ("0 100000 65536"), not
    # the full 32-bit identity range. A subuid range allocated here is
    # measured against ids the container does not own, so newuidmap fails
    # with EPERM and rootless podman as hal0 can never start. No range that
    # fits beside the container's own users exists, so skip the allocation
    # (and the deferred migrate) and say why. Slots and runner-image pulls
    # run rootful (sudo hal0-podman-rw) and are unaffected.
    # HAL0_UID_MAP_FILE is a test seam (unit tests cannot fake /proc).
    HAL0_SUBUID_JUST_ALLOCATED=0
    _uid_map_file="${HAL0_UID_MAP_FILE:-/proc/self/uid_map}"
    _uid_nested=0
    if [[ -r "${_uid_map_file}" ]]; then
        _uid_map_lines=0
        while read -r _um_in _um_out _um_len; do
            [[ -n "${_um_len:-}" ]] || continue
            _uid_map_lines=$(( _uid_map_lines + 1 ))
            [[ "${_um_in}" == "0" && "${_um_out}" == "0" && "${_um_len}" == "4294967295" ]] \
                || _uid_nested=1
        done < "${_uid_map_file}"
        (( _uid_map_lines == 1 )) || _uid_nested=1
    fi
    if (( _uid_nested )); then
        if ! grep -q '^hal0:' /etc/subuid 2>/dev/null \
            || ! grep -q '^hal0:' /etc/subgid 2>/dev/null; then
            info "nested user namespace: skipping rootless uid/gid range for hal0 — rootless podman as hal0 is unavailable; slots and image pulls use the rootful seam"
        fi
    elif ! grep -q '^hal0:' /etc/subuid 2>/dev/null \
        || ! grep -q '^hal0:' /etc/subgid 2>/dev/null; then
        SUB_START=100000
        SUB_COUNT=65536
        for _subfile in /etc/subuid /etc/subgid; do
            [[ -f "${_subfile}" ]] || continue
            while IFS=: read -r _sub_user _sub_first _sub_n; do
                [[ -n "${_sub_first:-}" && -n "${_sub_n:-}" ]] || continue
                _sub_end=$(( _sub_first + _sub_n ))
                (( _sub_end > SUB_START )) && SUB_START=${_sub_end}
            done < "${_subfile}"
        done
        if usermod --add-subuids "${SUB_START}-$(( SUB_START + SUB_COUNT - 1 ))" \
                --add-subgids "${SUB_START}-$(( SUB_START + SUB_COUNT - 1 ))" \
                hal0 2>/dev/null; then
            info "allocated rootless uid/gid range ${SUB_START}:${SUB_COUNT} for hal0"
        else
            # shadow-utils too old for --add-subuids: append the entries
            # directly — same format usermod writes.
            echo "hal0:${SUB_START}:${SUB_COUNT}" >> /etc/subuid
            echo "hal0:${SUB_START}:${SUB_COUNT}" >> /etc/subgid
            info "allocated rootless uid/gid range ${SUB_START}:${SUB_COUNT} for hal0 (direct append)"
        fi
        HAL0_SUBUID_JUST_ALLOCATED=1
    fi
fi

ui_step "Filesystem layout" "~2-5s"

# A model store an answers document chose: the reader checked its text only, so
# the rules about the disk are applied here (hal0_doc_store_prepare): no link
# anywhere on the path; outside the default store, every existing folder above
# it must be root's alone and it is checked before anything is written; an
# existing store must be root's alone or the hal0 account's; missing folders are
# made through `nofollow`. A store inside the default store is checked and made
# once the default store exists (the `mkdir -p` below makes it, as for the
# default). A refusal is FATAL: later root code (model pulls, `hal0 setup
# --storage-dir`) would otherwise use the store by name. A store from
# --models-dir, the environment or the default is made as before.
_models_mkdir=("${MODELS_DIR}")
_models_doc_inside=0
_models_doc_die="Choose a real folder (no symbolic link on its path) whose parents only root can change, or pass --models-dir=PATH on the command line to use this one, or one reached through a link, as your own choice"
# A store the operator chose on the setup screens in this run, or the one this
# box already uses (hal0_store_is_operator_choice), is made exactly as a
# --models-dir store is.
_models_doc_strict="${MODELS_DIR_FROM_DOC}"
if [[ "${_models_doc_strict}" -eq 1 ]] && hal0_store_is_operator_choice "${MODELS_DIR}"; then
    info "model store ${MODELS_DIR}: your own choice, made as one given with --models-dir"
    _models_doc_strict=0
fi
if [[ "${_models_doc_strict}" -eq 1 ]]; then
    if [[ "${MODELS_DIR}" == "${VAR_DIR}/models" || "${MODELS_DIR}" == "${VAR_DIR}/models/"* ]]; then
        _models_mkdir=("${VAR_DIR}/models")
        _models_doc_inside=1
    else
        _models_mkdir=()
        hal0_doc_store_prepare "${MODELS_DIR}" "${VAR_DIR}/models" \
            || die "model store ${MODELS_DIR} from the answers document cannot be used: ${_HAL0_STORE_WHY}. ${_models_doc_die}"
    fi
fi

mkdir -p \
    "${PREFIX}" \
    "${ETC_DIR}/slots" \
    "${_models_mkdir[@]+"${_models_mkdir[@]}"}" \
    "${VAR_DIR}/registry" \
    "${VAR_DIR}/slots" \
    "${VAR_DIR}/backups" \
    "${VAR_DIR}/openwebui" \
    "${VAR_DIR}/cache" \
    "${UNIT_DIR}"
if [[ "${_models_doc_inside}" -eq 1 ]]; then
    hal0_doc_store_prepare "${MODELS_DIR}" "${VAR_DIR}/models" \
        || die "model store ${MODELS_DIR} from the answers document cannot be used: ${_HAL0_STORE_WHY}. ${_models_doc_die}"
fi
unset _models_mkdir _models_doc_inside _models_doc_die _models_doc_strict
info "directories under ${PREFIX}, ${ETC_DIR}, ${VAR_DIR} (pulls → ${MODELS_DIR})"

# O13: the runtime state trees (slots/, registry/, models/, backups/) are born root:root
# from the mkdir above, but hal0-api runs User=hal0 and must create
# slots/<id>/state.json, write the registry, and write pulled model files
# there. Left root:root, every slot degrades to `error` on a fresh box, and
# default-store pulls fail with PermissionError (r5-sync-assessment §6.2).
# The `doctor perms --fix` backstop (Service start) also heals these via
# their OwnershipStore rows (src/hal0/install/perms.py), but chown here so
# they're born correct before the daemon's first touch. Prod-only + hal0-gated:
# the service user doesn't exist in dev mode. ${VAR_DIR}/models is the
# OwnershipStore row's FHS-default target — chowned explicitly (not
# ${MODELS_DIR}, which may point off-tree via --models-dir/HAL0_MODELS_DIR;
# an external store's ownership is out of scope here).
# Through the descriptor-based `nofollow` helper (#2975): ${VAR_DIR} is
# hal0-owned and not sticky, so the hal0 account can swap any of these for a
# link, or rename a root-owned directory such as secrets/ into one of these
# names, and a pathname chown/chmod would re-own whatever it found.
# `--expect adopt` takes only a directory hal0 already owns or an empty one
# root just made; anything else is left as is with a warning.
if [[ "${DEV_MODE}" -eq 0 ]] && getent passwd hal0 >/dev/null 2>&1; then
    for _state_dir in "${VAR_DIR}/slots" "${VAR_DIR}/registry" "${VAR_DIR}/models" \
        "${VAR_DIR}/backups"; do
        nofollow dir --owner hal0:hal0 --mode 2775 --expect adopt "${_state_dir}" \
            || warn "${_state_dir}: ownership left as is (see the message above)"
    done
    unset _state_dir
fi

# mDNS addon advertisements (#2059): services/mdns.py (hal0-api, User=hal0)
# writes /etc/avahi/services/hal0-addon-<id>.service via tmp+rename, which
# needs *directory* write — the distro ships the dir root:root 0755, so every
# dashboard advertise/withdraw died EACCES since the root-to-unprivileged
# switch. Group-write grant (root:hal0, g+w) mirrors the OwnershipStore row in
# src/hal0/install/perms.py (the `doctor perms --fix` backstop heals the same
# values); done here too so the dir is correct before the daemon's first
# touch. The chgrp of pre-existing hal0-addon-*.service files is the upgrade
# path: root-era installs wrote them as root, and handing them to the hal0
# group keeps the daemon's own advertisement surface consistently
# group-readable. avahi-daemon inotify-watches the dir — no reload needed.
# Guarded on avahi actually being present; idempotent on re-run.
if [[ "${DEV_MODE}" -eq 0 && -d /etc/avahi/services ]] \
    && getent group hal0 >/dev/null 2>&1; then
    chgrp hal0 /etc/avahi/services 2>/dev/null || true
    chmod g+w /etc/avahi/services 2>/dev/null || true
    chgrp hal0 /etc/avahi/services/hal0-addon-*.service 2>/dev/null || true
fi

# H13: the base dashboard announcement (services/mdns.py's docstring and the
# Services page caption both promised "the installer writes
# /etc/avahi/services/hal0.service when avahi is present" — nothing ever did,
# so ``base_advertised`` (GET /api/services/mdns) was permanently false and
# the caption was always the fallback "no base file" wording. Written here,
# root-owned, alongside the addon-dir permission grant above; avahi fills the
# %h host wildcard itself so this needs no hostname derivation. tmp+rename
# for atomicity; avahi-daemon inotify-watches the dir, no reload needed.
# A factored function (not inlined) so it can be extracted and driven in
# isolation the same way tests/installer/test_avahi_hostname.py already
# does for sync_avahi_hostname.
write_avahi_base_service() {
    local services_dir="${1:?services_dir required}" port="${2:?port required}"
    local tmp
    tmp="$(mktemp "${services_dir}/hal0.service.XXXXXX" 2>/dev/null)" || return 0
    cat > "${tmp}" <<EOF
<?xml version="1.0" standalone='no'?>
<!-- Written by the hal0 installer (base dashboard mDNS announcement) — do
     not edit by hand. Addon services are managed separately via the
     dashboard Services page / POST /api/services/mdns. -->
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group>
  <name replace-wildcards="yes">hal0 on %h</name>
  <service>
    <type>_http._tcp</type>
    <port>${port}</port>
    <txt-record>path=/</txt-record>
    <txt-record>name=hal0</txt-record>
  </service>
</service-group>
EOF
    chmod 0644 "${tmp}" 2>/dev/null || true
    mv -f "${tmp}" "${services_dir}/hal0.service" 2>/dev/null || rm -f "${tmp}"
}

if [[ "${DEV_MODE}" -eq 0 && -d /etc/avahi/services ]]; then
    write_avahi_base_service /etc/avahi/services "${HAL0_PORT}"
fi

# Production (FHS, #495) ships the source tree into the versioned dir
# ${PREFIX} (=${FHS_ROOT}/hal0-<version>) and points `current` at it, so
# `hal0 update` can atomically swap `current` to a new versioned tree.
# The shared venv at ${FHS_ROOT}/venv pip-installs hal0 (non-editable)
# from this tree; the updater re-pips the swapped-in tree on apply. Dev
# installs skip the copy: REPO_ROOT is the operator's git checkout and we
# want pip's editable link aimed there so source edits flow without a
# reinstall.
if [[ "${DEV_MODE}" -eq 0 && "${REPO_ROOT}" != "${PREFIX}" ]]; then
    if command -v rsync >/dev/null 2>&1; then
        ui_spinner_run "Copying source to ${PREFIX}" \
            rsync -a --delete \
                --exclude='.venv/' \
                --exclude='.git/' \
                --exclude='__pycache__/' \
                --exclude='*.pyc' \
                --exclude='node_modules/' \
                --exclude='.pytest_cache/' \
                --exclude='.ruff_cache/' \
                "${REPO_ROOT}/" "${PREFIX}/"
    else
        # rsync isn't strictly a prereq; tar-pipe falls back cleanly.
        (cd "${REPO_ROOT}" && tar --exclude='.venv' --exclude='.git' \
            --exclude='__pycache__' --exclude='*.pyc' \
            --exclude='node_modules' --exclude='.pytest_cache' \
            --exclude='.ruff_cache' -cf - .) \
            | (cd "${PREFIX}" && tar -xf -)
        info "copied source → ${PREFIX} (tar fallback)"
    fi
    REPO_ROOT="${PREFIX}"
fi

# Point the `current` symlink at this release's versioned tree (prod only).
# Atomic swap so a concurrent reader never sees a missing link: write a
# temp symlink then rename over the old one. This is the same target the
# updater swaps on `hal0 update`.
if [[ "${DEV_MODE}" -eq 0 && -n "${CURRENT_LINK}" ]]; then
    ln -sfn "${PREFIX}" "${CURRENT_LINK}.tmp.$$"
    mv -T "${CURRENT_LINK}.tmp.$$" "${CURRENT_LINK}"
    info "current → ${PREFIX}"
fi

# Seed hal0.toml's [models].store (single source of truth: pulls, scans,
# and slot container mounts all resolve through it) when the operator
# picked a non-default directory, so the API and CLI both read the same
# value from the canonical config without an extra dashboard step. The
# deprecated pull_root is written too so a downgrade still reads the same
# path. Idempotent: a previous run with the same value is a no-op; a
# different value overwrites (operator just re-ran the installer with a
# new path). Historically only pull_root was seeded and NOT added to the
# scan roots — models pulled to a custom dir were never registered and
# slots died with "gguf ... No such file or directory".
HAL0_TOML="${ETC_DIR}/hal0.toml"
if [[ "${MODELS_DIR}" != "/var/lib/hal0/models" ]]; then
    if ! grep -qE "^\\s*store\\s*=\\s*\"${MODELS_DIR//\//\\/}\"" "${HAL0_TOML}" 2>/dev/null; then
        # ONE locked read-modify-write for every case (existing [models] table,
        # table-less file, no file at all). This step runs BEFORE hal0-api is
        # restarted below, i.e. against a possibly-live daemon that may be
        # serving a settings PUT, so it takes the same `hal0.toml.lock` advisory
        # lock every in-process writer holds (hal0.config.locking / #1721) —
        # otherwise the installer and the API can erase each other's section.
        # Plain fcntl on purpose: this is system python3, which cannot import
        # hal0 (the venv does not exist yet at this point).
        mkdir -p "${ETC_DIR}"
        python3 -I - "${HAL0_TOML}" "${MODELS_DIR}" <<'PYEOF'
import fcntl, os, pathlib, re, stat, sys, tempfile
path = pathlib.Path(sys.argv[1])
new_root = sys.argv[2]

# Same lock file, same O_NOFOLLOW discipline as hal0.config.locking.file_lock:
# /etc/hal0 is service-writable under the ownership flip while this script runs
# as root, so following a symlink here would be a privilege hole.
lock_path = pathlib.Path(f"{path}.lock")
created = False
try:
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o664)
    created = True
except FileExistsError:
    fd = os.open(lock_path, os.O_RDWR | os.O_NOFOLLOW)
try:
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        raise SystemExit(f"lock path is not a regular file: {lock_path}")
    if created:
        # This script runs as root under `umask 022`, so the creation mode
        # would land 0644 root:root and the hal0 daemon — which opens the lock
        # O_RDWR — could then never take it, failing EVERY config write until a
        # doctor perms --fix. Set the mode explicitly and adopt the guarded
        # file's owner so the lock follows the service-user ownership flip.
        os.fchmod(fd, 0o664)
        src = path if path.exists() else path.parent
        try:
            st_src = src.stat()
            if (st_src.st_uid, st_src.st_gid) != (0, 0):
                os.fchown(fd, st_src.st_uid, st_src.st_gid)
        except OSError:
            pass
    fcntl.flock(fd, fcntl.LOCK_EX)

    # Read the TARGET through O_NOFOLLOW too, not just the lock file. This runs
    # as root while /etc/hal0 is writable by the hal0 service account, so a
    # symlinked hal0.toml would otherwise be followed: the read would slurp a
    # root-only file and the replace below would copy its contents into
    # /etc/hal0/hal0.toml, which the installer's later `doctor perms --fix`
    # step then hands to the hal0 account. Refuse the symlink instead.
    if path.is_symlink():
        raise SystemExit(f"refusing to write through a symlinked config: {path}")
    text = ""
    if path.exists():
        try:
            tfd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError as exc:
            raise SystemExit(f"refusing to read config {path}: {exc}") from None
        try:
            if not stat.S_ISREG(os.fstat(tfd).st_mode):
                raise SystemExit(f"config is not a regular file: {path}")
            with os.fdopen(tfd, "r", encoding="utf-8") as fh_target:
                tfd = -1
                text = fh_target.read()
        finally:
            if tfd >= 0:
                os.close(tfd)
    # Replace existing store/pull_root inside [models], else append before the
    # next [section]. The section body is "every following line that does not
    # START with '['" — NOT `[^\[]*`, which the old patcher used and which
    # stopped at the first '[' of a list value like roots = ["/x"], splicing
    # the table in half and corrupting the TOML.
    m = re.search(r"^\[models\][ \t]*\n(?:(?!\[).*\n?)*", text, flags=re.MULTILINE)
    if m:
        block = m.group(0)
        for key in ("store", "pull_root"):
            if re.search(rf"^\s*{key}\s*=", block, flags=re.MULTILINE):
                block = re.sub(rf"^\s*{key}\s*=.*$",
                               f'{key} = "{new_root}"',
                               block, count=1, flags=re.MULTILINE)
            else:
                block = block.rstrip() + f'\n{key} = "{new_root}"\n'
        if not block.endswith("\n"):
            block += "\n"
        text = text[:m.start()] + block + text[m.end():]
    else:
        text = text.rstrip() + f'\n\n[models]\nstore = "{new_root}"\npull_root = "{new_root}"\n'
        text = text.lstrip("\n")

    # Same-dir tempfile + fsync + os.replace, exactly like
    # hal0.config.loader.write_toml_atomic. The advisory lock binds only
    # COOPERATING writers; every API read path calls load_hal0_config()
    # unlocked, so a truncate-then-write here is observable by a live daemon as
    # an empty file (= silently all-defaults) or as half-written TOML that
    # fails to parse. The rename is atomic, so a reader sees either the old
    # file or the new one and never a torn one.
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as tmp:
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
        if path.exists():
            # Preserve the config's existing mode/ownership across the replace
            # (0600 root:root, or hal0-owned under the service-user flip).
            st = path.stat()
            os.chmod(tmp_name, stat.S_IMODE(st.st_mode))
            try:
                os.chown(tmp_name, st.st_uid, st.st_gid)
            except PermissionError:
                pass
        else:
            os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
        tmp_name = None
    finally:
        if tmp_name is not None and os.path.exists(tmp_name):
            os.unlink(tmp_name)
finally:
    os.close(fd)
PYEOF
        info "wrote [models].store (+pull_root) → ${HAL0_TOML}"
    fi
fi

ui_step "Python environment" "~30-90s"

# An existing venv is reused only while it still works with the interpreter
# this run selected (#3959). An OS release upgrade replaces the system python
# underneath it: bin/python then resolves to the new version while every
# package, pip included, still sits under the old lib/pythonX.Y, so the reused
# venv died at the first pip call. Same check the Hindsight venv has had.
# Echoes why the venv cannot be reused; empty means it can.
main_venv_stale_reason() {
    local want have
    want="$("${PY}" -I -c 'import sys;print("%d.%d"%sys.version_info[:2])' 2>/dev/null || true)"
    have="$("${VENV_DIR}/bin/python" -I -c 'import sys;print("%d.%d"%sys.version_info[:2])' 2>/dev/null || true)"
    if [[ -z "${have}" ]]; then
        echo "its interpreter no longer runs"
    elif [[ -n "${want}" && "${have}" != "${want}" ]]; then
        echo "it runs Python ${have} and this install uses Python ${want}"
    elif ! "${VENV_DIR}/bin/python" -I -c 'import pip' >/dev/null 2>&1; then
        echo "its packages were built for a Python that is gone (pip does not import on Python ${have})"
    fi
}

if [[ -d "${VENV_DIR}" ]]; then
    _venv_stale="$(main_venv_stale_reason)"
    if [[ -n "${_venv_stale}" ]]; then
        warn "rebuilding the venv at ${VENV_DIR}: ${_venv_stale}"
        "${PY}" -I -m venv --clear "${VENV_DIR}"
        info "rebuilt venv at ${VENV_DIR}"
    fi
else
    "${PY}" -I -m venv "${VENV_DIR}"
    info "created venv at ${VENV_DIR}"
fi
PIP="${VENV_DIR}/bin/pip"
HAL0_BIN="${VENV_DIR}/bin/hal0"
# The `hal0-agent` console script (pyproject [project.scripts]) is the
# stable entry point the `hal0-agent@.service` unit ExecStart's. pip
# installs it alongside `hal0` in the venv.
HAL0_AGENT_BIN="${VENV_DIR}/bin/hal0-agent"

# Refresh pip, then install hal0. Prod (FHS) installs NON-editable from the
# versioned tree so the venv owns its own copy of the code and `hal0 update`
# can re-pip a swapped-in tree (#495). Dev installs editable so the
# operator's source edits flow without a reinstall.
# ui_spinner_run drops the >/dev/null — the spinner shows the live tail
# of pip's output, and on failure replays the last 50 lines on stderr.
ui_spinner_run "Upgrading pip / setuptools / wheel" \
    "${PIP}" install --upgrade pip setuptools wheel
if [[ "${DEV_MODE}" -eq 1 ]]; then
    ui_spinner_run "Installing hal0 (editable) from ${REPO_ROOT}" \
        "${PIP}" install -e "${REPO_ROOT}"
else
    ui_spinner_run "Installing hal0 from ${REPO_ROOT}" \
        "${PIP}" install "${REPO_ROOT}"
    # Same-version --source git re-run: pip sees the version satisfied and
    # SKIPS, leaving OLD code in the venv (halo143 finding, 2026-07-19). The
    # refresh must gate on tree contents, not the version string — force the
    # hal0 code reinstall; deps were just resolved by the line above so
    # --no-deps keeps this fast and offline-safe.
    ui_spinner_run "Refreshing hal0 code in venv" \
        "${PIP}" install --force-reinstall --no-deps "${REPO_ROOT}"
fi

if [[ ! -x "${HAL0_BIN}" ]]; then
    die "hal0 binary not produced at ${HAL0_BIN} — check pip install output"
fi
info "hal0 cli: ${HAL0_BIN}"

# Symlink onto PATH so `hal0` works in any new shell. Skip in --dev (dev tree
# stays self-contained); /usr/local/bin is on default PATH for bash/zsh/fish
# and survives upgrades because it points at the venv shim, not a copy.
if [[ "${DEV_MODE}" -eq 0 ]]; then
    HAL0_PATH_LINK="${HAL0_PATH_LINK:-/usr/local/bin/hal0}"
    if ln -sfn "${HAL0_BIN}" "${HAL0_PATH_LINK}" 2>/dev/null; then
        info "linked ${HAL0_PATH_LINK} → ${HAL0_BIN}"
    else
        warn "could not link ${HAL0_PATH_LINK} (check permissions); add ${VENV_DIR}/bin to PATH manually"
    fi
    # Also link `hal0-agent` — the `hal0-agent@.service` unit ExecStart's
    # `/usr/local/bin/hal0-agent`, so without this symlink the agent units
    # fail with status=203/EXEC the moment an operator runs
    # `hal0 agent reprovision hermes`. Derive the link dir from HAL0_PATH_LINK
    # so a relocated `hal0` keeps `hal0-agent` beside it.
    HAL0_AGENT_LINK="$(dirname "${HAL0_PATH_LINK}")/hal0-agent"
    if [[ -x "${HAL0_AGENT_BIN}" ]]; then
        if ln -sfn "${HAL0_AGENT_BIN}" "${HAL0_AGENT_LINK}" 2>/dev/null; then
            info "linked ${HAL0_AGENT_LINK} → ${HAL0_AGENT_BIN}"
        else
            warn "could not link ${HAL0_AGENT_LINK} (check permissions); agent units need it on PATH"
        fi
    else
        warn "hal0-agent shim not found at ${HAL0_AGENT_BIN} — agent units will fail until it is linked"
    fi
fi

ui_step "Node.js toolchain" "~5-60s (skipped if Node is already present)"

UI_DIR="${REPO_ROOT}/ui"
UI_DIST="${UI_DIR}/dist"
_ui_has_build_inputs=0
[[ -f "${UI_DIR}/package.json" ]] && _ui_has_build_inputs=1
_ui_prebuilt_release=0
if [[ "${_ui_has_build_inputs}" -eq 0 && -s "${UI_DIST}/index.html" ]]; then
    _ui_prebuilt_release=1
fi

# Node/npm is a dependency only when this tree contains the dashboard npm
# project. Signed release trees intentionally ship a verified ui/dist without
# ui/package.json; provisioning Node there cannot rebuild anything and would be
# misleading work. Source/git installs retain the existing best-effort setup.
if [[ "${_ui_has_build_inputs}" -eq 0 ]]; then
    info "dashboard npm project not shipped — Node.js toolchain not required"
elif [[ "${DEV_MODE}" -eq 1 ]]; then
    info "dev mode — skipping Node.js auto-provisioning (install manually if exercising the dashboard build)"
elif HAL0_NODE_AUTOINSTALL=1 resolve_node; then
    info "node: $(node -v 2>/dev/null || echo present) (>= ${NODE_MIN_MAJOR} LTS)"
else
    warn "could not provision Node.js ${NODE_MIN_MAJOR}+ LTS — dashboard UI build will be skipped until Node is installed"
    warn "  install manually: https://nodejs.org/en/download (or your distro's nodejs/NodeSource package), then re-run install.sh"
fi

ui_step "Dashboard UI" "~60-180s (skipped when a prebuilt ui/dist ships)"

# Staleness gate for source trees (same class as the venv same-version trap):
# "dist exists" is NOT "dist is current". Stamp a local build with the ui/
# tree hash and skip only on an exact match; no git / no stamp → rebuild.
_ui_tree_hash=""
if [[ "${_ui_has_build_inputs}" -eq 1 ]] && command -v git >/dev/null 2>&1; then
    _ui_tree_hash="$(git -C "${REPO_ROOT}" rev-parse HEAD:ui 2>/dev/null || true)"
fi
_ui_dist_current=0
if [[ -f "${UI_DIST}/index.html" && -n "${_ui_tree_hash}" \
      && -f "${UI_DIST}/.hal0-build-stamp" \
      && "$(cat "${UI_DIST}/.hal0-build-stamp" 2>/dev/null)" == "${_ui_tree_hash}" ]]; then
    _ui_dist_current=1
fi

# A distribution-only tree has no source freshness signal or npm project by
# design. Its prebuilt bundle is part of the already-verified release artifact,
# so reuse a non-empty index explicitly and never attempt an impossible rebuild.
if [[ "${_ui_prebuilt_release}" -eq 1 ]]; then
    info "using release's prebuilt ui/dist — npm rebuild not required"
elif [[ "${_ui_has_build_inputs}" -eq 0 ]]; then
    warn "no valid prebuilt ui/dist/index.html; dashboard cannot rebuild without ui/package.json"
    warn "dashboard at :${HAL0_PORT}/ will return 404 until a complete release tree is installed"
elif [[ "${_ui_dist_current}" -eq 1 ]]; then
    info "ui/dist already built for this ui/ tree (${_ui_tree_hash:0:12}) — left alone"
elif command -v npm >/dev/null 2>&1; then
    # ui/package.json pins vite ^6.0.3 + @tailwindcss/vite ^4.2.2, both of
    # which need a modern Node; `command -v npm` alone doesn't catch a Node
    # older than that (Debian 11 / older-Ubuntu apt nodejs, a stale nvm
    # default) — it fails deep inside esbuild/oxide with a cryptic version
    # error instead of a clear message. Gate on the major version and take
    # the same soft-skip path as the npm-absent branch below rather than
    # attempting a build that's certain to fail.
    _ui_node_ver="" _ui_node_major=0
    if command -v node >/dev/null 2>&1; then
        _ui_node_ver="$(node -v 2>/dev/null || true)"
        [[ "${_ui_node_ver}" =~ ^v([0-9]+) ]] && _ui_node_major="${BASH_REMATCH[1]}"
    fi
    if (( _ui_node_major < 20 )); then
        warn "node ${_ui_node_ver:-not found} is too old to build the dashboard (need Node >=20 LTS) — skipping"
        warn "  install Node 20 LTS, then: cd ${UI_DIR} && npm install && npm run build"
    else
        # Two phases — install can dominate first-boot time, build is
        # steady. Wrap each so the user sees what npm is doing instead of
        # staring at a blank line for several minutes.
        #
        # Non-fatal: a registry flake, an OOM'd `vite build` on a small
        # LXC, or a peer-dep error here used to trip the ERR trap and abort
        # the WHOLE install — after the venv, hal0 wheel, config, and
        # (partially) systemd units were already written — even though the
        # API itself doesn't need the built UI (`_mount_dashboard`
        # degrades to "no dashboard" when dist is absent). Degrade to the
        # same soft warning as the npm-absent branch below instead.
        if ui_spinner_run "Installing dashboard npm packages" \
                bash -c "cd '${UI_DIR}' && npm install --no-audit --no-fund" \
            && ui_spinner_run "Building dashboard (npm run build)" \
                bash -c "cd '${UI_DIR}' && npm run build"; then
            [[ -n "${_ui_tree_hash}" ]] && printf '%s\n' "${_ui_tree_hash}" > "${UI_DIST}/.hal0-build-stamp"
            info "wrote ${UI_DIST}"
        else
            warn "dashboard build failed — the API still serves; the UI at :${HAL0_PORT}/ will 404 until you build it"
            warn "  scroll up for the real npm error; retry later: cd ${UI_DIR} && npm install && npm run build"
        fi
    fi
else
    warn "npm not found — dashboard at :${HAL0_PORT}/ will return 404 until you build the UI"
    warn "  install Node 20 LTS, then: cd ${UI_DIR} && npm install && npm run build"
fi

ui_step "Configuration" "~1-2s"

HAL0_TOML="${ETC_DIR}/hal0.toml"
if [[ ! -f "${HAL0_TOML}" ]]; then
    cat > "${HAL0_TOML}" <<TOML
# hal0 configuration — created by install.sh ($(date -uIseconds))
# Edit with: hal0 config edit
# Validate:  hal0 config validate

[meta]
# The venv interpreter, NOT "${PY}": hal0 is pip-installed into the venv
# only, so the base interpreter cannot import hal0.config.schema. Using
# "${PY}" here wrote an empty schema_version (the heredoc's status is
# cat's, so install.sh still exited 0) and left a /etc/hal0/hal0.toml that
# tomllib cannot parse — the API then silently fell back to defaults.
schema_version = $("${VENV_DIR}/bin/python" -I -c 'from hal0.config.schema import CURRENT_SCHEMA_VERSION; print(CURRENT_SCHEMA_VERSION)')

[slots]
port_range_start = 8081
port_range_end = 8099

[dispatcher]
prefetch_timeout_s = 8.0
prefetch_parallel_cap = 4

[telemetry]
enabled = false
TOML
    info "wrote ${HAL0_TOML}"
else
    info "${HAL0_TOML} exists — left alone"
fi
# Make the config world-readable. It's not a secret (no tokens, no
# passwords — those live in tokens.toml + auth.toml which stay 0600),
# and `hal0 config show` from a non-root shell needs to read it.
# Same goes for /etc/hal0 itself — without this an install run with
# a tightened root umask leaves /etc/hal0 at 0700 and every non-root
# CLI command 500s with PermissionError. Idempotent on re-runs.
chmod 0755 "${ETC_DIR}" 2>/dev/null || true
chmod 0644 "${HAL0_TOML}" 2>/dev/null || true

# Persist the channel this install was admitted from (bootstrap hand-off,
# #2083) so the first `hal0 update --check` - including the update-check
# smoke probe below - runs against it instead of the stable default (404
# until GA, #1530). Must run before the hal0-api (re)start: the daemon
# caches hal0.toml at startup.
persist_bootstrap_channel "${HAL0_TOML}"

# Pin the dashboard's built assets. Prod installs hal0 NON-editable, so the
# package's __file__ lives in the venv site-packages and the walk-up that
# finds ui/dist in a checkout no longer reaches it — point HAL0_UI_DIST at
# the `current` tree's ui/dist (follows atomic update swaps). Dev points at
# the editable checkout's build.
if [[ -n "${CURRENT_LINK}" ]]; then
    HAL0_UI_DIST_VAL="${CURRENT_LINK}/ui/dist"
else
    HAL0_UI_DIST_VAL="${UI_DIST}"
fi

API_ENV="${ETC_DIR}/api.env"
# Network coherence (WS-C): derive HAL0_BIND_HOST + HAL0_HOSTNAME +
# HAL0_ALLOWED_ORIGINS from ONE bind choice so the hal0-api unit, `hal0
# serve`, mDNS, and the API's Origin gate all agree. The unit's
# ExecStart no longer passes --host — it reads HAL0_BIND_HOST from this
# file, the same var `hal0 serve` honours (main.py). HAL0_ALLOWED_ORIGINS
# is seeded with the hostname + every LAN IP + localhost on the API port
# so whatever URL /api/config/urls advertises passes the WS gate (no 4403
# mismatch). All derivation lives in src/hal0/install/network.py (single
# source), invoked via the just-installed venv; a failure degrades to a
# bare bind var rather than aborting the install.
#
# BEGIN hal0-network-derive (#2382)
# A reverse-proxy URL lives in hal0.toml [network].public_url, not in the
# managed block below: the block is rewritten on every run, so a URL that
# only lived there was lost on the next re-run without HAL0_PUBLIC_URL. An
# install-time HAL0_PUBLIC_URL is persisted there once (never overwriting a
# set value). hal0-api adds the [network] origins to HAL0_ALLOWED_ORIGINS at
# runtime, so every re-run keeps them, and the derivation leaves a persisted
# URL out of the block so `hal0 network public-url clear` really revokes it.
if [[ -n "${HAL0_PUBLIC_URL:-}" ]]; then
    PUBLIC_URL_MSG="$(
        "${VENV_DIR}/bin/python" -I -c 'import sys; from hal0.install.network import persist_public_url_main; raise SystemExit(persist_public_url_main(sys.argv[1:]))' "${HAL0_TOML}" 2>/dev/null
    )" || PUBLIC_URL_MSG=""
    if [[ -n "${PUBLIC_URL_MSG}" ]]; then
        info "${PUBLIC_URL_MSG}"
    fi
fi
NETWORK_ENV_LINES="$(
    HAL0_BIND_HOST="${API_BIND_HOST}" \
    HAL0_PORT="${HAL0_PORT}" \
    HAL0_LAN_IPS="$(hostname -I 2>/dev/null || true)" \
    "${VENV_DIR}/bin/python" -I -c 'import sys; from hal0.install.network import main; raise SystemExit(main(sys.argv[1:]))' "${HAL0_TOML}" 2>/dev/null
)" || NETWORK_ENV_LINES="HAL0_BIND_HOST=${API_BIND_HOST}"
if [[ -z "${NETWORK_ENV_LINES}" ]]; then
    NETWORK_ENV_LINES="HAL0_BIND_HOST=${API_BIND_HOST}"
fi
# END hal0-network-derive

# The network block below is rewritten on EVERY run (not just when api.env is
# first created) — it used to be write-once (guarded by `[[ ! -f api.env ]]`),
# but the hal0-api unit's ExecStart was later changed to read HAL0_BIND_HOST
# from this file instead of a --host flag, and that unit IS rewritten every
# run. A box installed before that change (~v0.9.3) that later re-runs
# install.sh to repair/upgrade would never gain HAL0_BIND_HOST at all — the
# unit falls back to the CLI's 127.0.0.1 default, silently killing LAN/
# dashboard access with no error anywhere. Delimited markers let us refresh
# just this block on re-runs while leaving hand-edited lines elsewhere in the
# file (HF_TOKEN, toolbox image overrides, etc.) untouched.
NETWORK_BEGIN_MARKER="# BEGIN hal0-network"
NETWORK_END_MARKER="# END hal0-network"
NETWORK_BLOCK="$(cat <<NETBLOCK
${NETWORK_BEGIN_MARKER}
# Network shape — derived from one bind choice (WS-C). HAL0_BIND_HOST is
# read by BOTH this file's consumer (\`hal0 serve\`) and the hal0-api unit;
# HAL0_HOSTNAME feeds mDNS; HAL0_ALLOWED_ORIGINS gates browser Origins on
# REST calls and WebSocket upgrades. This block is rewritten on every install.sh run — it's the only
# way an existing install picks up a changed bind host / LAN IP set. Hand
# edits inside the markers will be overwritten on the next run; edit
# elsewhere in this file (or hal0.toml) to persist a change. To allow
# another browser origin, use \`hal0 network public-url set <url>\` or
# \`hal0 network origins add <origin>\` (hal0.toml [network]).
${NETWORK_ENV_LINES}
${NETWORK_END_MARKER}
NETBLOCK
)"

if [[ ! -f "${API_ENV}" ]]; then
    cat > "${API_ENV}" <<EOF
HAL0_PORT=${HAL0_PORT}
HAL0_LOG_LEVEL=info
HAL0_UI_DIST=${HAL0_UI_DIST_VAL}
${NETWORK_BLOCK}
# Memory subsystem (Hindsight engine + /mcp/memory + the Agent → Memory tab)
# is ENABLED by default via [memory].enabled=true in hal0.toml — no env var
# needed here (HAL0_MEMORY_ENABLED was removed; use 'hal0 memory enable' /
# 'hal0 memory disable' to toggle it, or hand-edit hal0.toml). Needs the
# shared hindsight-api daemon (installer/systemd/hindsight-api.service). If
# the daemon is unreachable, hal0 degrades to the in-memory pgvector
# provider (ADR-0023; the cognee engine was removed).
# HF_TOKEN — HuggingFace token for gated / large model pulls. Easiest path:
# set it in the dashboard (Settings -> Secrets -> HuggingFace token) for a live,
# no-restart update. If HF_TOKEN/HUGGING_FACE_HUB_TOKEN was present in the
# installer's own environment it was already gathered and persisted to a
# root-only secrets/ EnvironmentFile below. Uncommenting below also works and
# is no longer unsafe (api.env is 0600 since #1466), but the dashboard path
# applies the token live with no restart; prefer it.
# \`systemctl restart hal0-api\` either way.
# HF_TOKEN=
# HAL0_RUNNER_IMAGE_<KEY> (e.g. HAL0_RUNNER_IMAGE_STANDARD) — optional
# override for one runner's container image ref. Unset = use the image
# pinned in this release's manifest.json.
EOF
    # api.env is the EnvironmentFile that carries provider tokens, operator
    # secrets and (after a rotation) HAL0_ADMIN_KEY/HAL0_CLIENT_KEY. Owner-only
    # from the first byte — it was 0644 here and on the refresh branch below,
    # so every install and every re-run published live tokens to any local
    # account (#1466). Must match hal0.config.paths.API_ENV_MODE, which the
    # dashboard writer, the key rotation and the perms engine all read.
    chmod 0600 "${API_ENV}"
    info "wrote ${API_ENV} (0600)"
else
    # Idempotent refresh (see comment above NETWORK_BLOCK): strip any
    # existing marker-delimited block and append a fresh one, atomically.
    # Everything outside the markers survives untouched.
    API_ENV_TMP="$(mktemp "${API_ENV}.XXXXXX")"
    awk -v begin="${NETWORK_BEGIN_MARKER}" -v end="${NETWORK_END_MARKER}" '
        $0 == begin { skip = 1; next }
        $0 == end   { skip = 0; next }
        !skip       { print }
    ' "${API_ENV}" > "${API_ENV_TMP}"
    printf '%s\n' "${NETWORK_BLOCK}" >> "${API_ENV_TMP}"
    # 0600 on the tmp file so the mode lands with the rename. #1375 made this
    # refresh run on EVERY re-run over an existing api.env, so the old
    # `chmod 0644` here re-published every secret in the file on any upgrade
    # or repair — it undid the dashboard writer and the key rotation both.
    chmod 0600 "${API_ENV_TMP}"
    mv -f "${API_ENV_TMP}" "${API_ENV}"
    info "refreshed network vars in ${API_ENV} (0600)"
fi

# ── Client key ───────────────────────────────────────────────────────────────
# On-box companions (Open WebUI via hal0.openwebui.env_writer, the memory
# engine's LLM env) present HAL0_CLIENT_KEY to hal0's /v1, so they keep
# working once auth is enabled. Minted only when api.env has none — a re-run
# never replaces an existing key. A client key does NOT turn auth on
# (`[security].require_auth` decides that) and does not arm the LAN admin
# gate, which keys off HAL0_ADMIN_KEY alone (hal0.api.auth._lan_admin_gate).
# The admin key is deliberately NOT minted here: with that gate, one would
# admin-gate every fresh LAN install by default.
# The value never reaches stdout/stderr: both are tee'd into the 0644 install
# log. Nothing in this block echoes it; only the key NAME is logged.
_mint_api_env_key() {
    local name="$1" value
    grep -qE "^${name}=.+" "${API_ENV}" 2>/dev/null && return 1
    value="$("${VENV_DIR}/bin/python" -I -c \
        'from hal0.service_identity import generate_service_key; print(generate_service_key())' \
        2>/dev/null || true)"
    [[ -n "${value}" ]] || return 2
    # Terminate a last line that lacks a newline so the append starts clean.
    if [[ -s "${API_ENV}" && -n "$(tail -c1 "${API_ENV}")" ]]; then
        printf '\n' >> "${API_ENV}"
    fi
    printf '%s=%s\n' "${name}" "${value}" >> "${API_ENV}"
    chmod 0600 "${API_ENV}"
    return 0
}
_mint_rc=0
_mint_api_env_key HAL0_CLIENT_KEY || _mint_rc=$?
case "${_mint_rc}" in
    0) info "generated HAL0_CLIENT_KEY in ${API_ENV}" ;;
    2) warn "could not generate HAL0_CLIENT_KEY — run 'hal0 auth rotate client' after the install" ;;
esac
unset _mint_rc

# ── avahi mDNS host-name sync (#2060) ───────────────────────────────────────
# The HAL0_HOSTNAME choice (env / answer-file network.hostname) already
# reaches api.env, the mDNS URL building (services/mdns.py) and the WS
# origin allowlist above — but avahi announces the MACHINE hostname from
# /etc/hostname, so `HAL0_HOSTNAME=jarvis` produced jarvis.local URLs that
# never resolved on the LAN (it only worked on boxes literally named hal0).
# Close the last hop: when the resolved hostname differs from the machine's,
# pin avahi's announced name with host-name= under [server] in
# avahi-daemon.conf. Scoped to mDNS only — the box itself is NOT renamed
# (no hostnamectl). The managed line is tagged with a marker comment so a
# re-run with a new HAL0_HOSTNAME updates it and a run without an override
# withdraws it again; every other line in the conf survives untouched.
# Exception: while an override is in effect an operator's own active
# host-name= under [server] must be replaced (two host-name lines would be
# invalid conf) — that clobber is warned about, and a later no-override run
# withdraws only the managed pair, so the operator's earlier value is not
# restored. Behavior wrinkle, documented in
# docs/reference/env-vars.mdx: a renamed box stops answering to the
# hal0.local alias — avahi has no clean CNAME publishing — while the alias
# stays in HAL0_ALLOWED_ORIGINS, which is harmless.
sync_avahi_hostname() {
    local conf="${HAL0_AVAHI_CONF:-/etc/avahi/avahi-daemon.conf}"
    local marker="# managed by hal0 install.sh — HAL0_HOSTNAME sync (#2060)"
    local wanted="${1%.local}" machine
    machine="$(hostname 2>/dev/null || true)"
    # No avahi on the box → nothing to announce through (fail-soft, the
    # same posture as services/mdns.py).
    if [[ ! -f "${conf}" ]] && ! command -v avahi-daemon >/dev/null 2>&1; then
        return 0
    fi
    # Only a single-label name is mDNS-announceable — a dotted override is
    # a reverse-proxy FQDN, not avahi's business — and the machine's own
    # name means "no override in effect".
    if [[ "${wanted}" == *.* || "${wanted}" == "${machine%%.*}" ]]; then
        wanted=""
    fi
    local tmp src
    if [[ -n "${wanted}" ]]; then
        # Pinning replaces any active host-name= under [server] — two lines
        # would be invalid conf. When that line is the operator's own (not
        # our marker-managed one), say so out loud: a later no-override run
        # withdraws only the managed pair, so their value is not restored.
        if [[ -f "${conf}" ]] && awk -v marker="${marker}" '
            /^\[/ { section = $0 }
            section == "[server]" && /^[ \t]*host-name[ \t]*=/ && prev != marker { found = 1 }
            { prev = $0 }
            END { exit found ? 0 : 1 }
        ' "${conf}" 2>/dev/null; then
            warn "avahi: replacing an existing host-name= in ${conf} with ${wanted} (HAL0_HOSTNAME override); the previous value will not be restored by a later no-override re-run"
        fi
        tmp="$(mktemp "${conf}.XXXXXX" 2>/dev/null)" || return 0
        src="${conf}"
        [[ -f "${src}" ]] || src=/dev/null
        # Drop any prior marker + active host-name under [server], then
        # re-insert the managed pair right after the [server] header
        # (creating the section when the conf lacks one or is absent).
        # Commented #host-name= examples are documentation — left alone.
        awk -v host="${wanted}" -v marker="${marker}" '
            $0 == marker { next }
            /^\[/ { section = $0 }
            section == "[server]" && /^[ \t]*host-name[ \t]*=/ { next }
            { print }
            $0 == "[server]" && !managed { print marker; print "host-name=" host; managed = 1 }
            END { if (!managed) { print "[server]"; print marker; print "host-name=" host } }
        ' "${src}" > "${tmp}" || { rm -f "${tmp}"; return 0; }
    else
        # No override in effect: withdraw a previously-managed host-name
        # (the marker + the line after it). An operator's own host-name=
        # or a box we never touched is left completely alone.
        [[ -f "${conf}" ]] || return 0
        grep -qxF "${marker}" "${conf}" || return 0
        tmp="$(mktemp "${conf}.XXXXXX" 2>/dev/null)" || return 0
        awk -v marker="${marker}" '
            $0 == marker { drop = 1; next }
            drop && /^[ \t]*host-name[ \t]*=/ { drop = 0; next }
            { drop = 0; print }
        ' "${conf}" > "${tmp}" || { rm -f "${tmp}"; return 0; }
    fi
    if [[ -f "${conf}" ]] && cmp -s "${tmp}" "${conf}"; then
        rm -f "${tmp}"  # already converged — idempotent re-run, no bounce
        return 0
    fi
    # Fail-soft to the end: an unwritable conf (immutable flag, RO mount —
    # mktemp in the same dir can still have succeeded) must degrade to a
    # no-op, not abort the install under set -e.
    chmod 0644 "${tmp}" 2>/dev/null || true
    mv -f "${tmp}" "${conf}" 2>/dev/null || {
        rm -f "${tmp}"
        warn "avahi: could not update ${conf}; skipping hostname announcement sync"
        return 0
    }
    if [[ -n "${wanted}" ]]; then
        info "avahi: announcing ${wanted}.local (host-name= in ${conf})"
    else
        info "avahi: reverting to the machine hostname announcement"
    fi
    # A conf change needs a daemon restart — reload/SIGHUP only re-reads
    # /etc/avahi/services, not avahi-daemon.conf. try-restart is a no-op
    # when avahi-daemon isn't running, and a missing systemd is tolerated.
    systemctl try-restart avahi-daemon.service 2>/dev/null || true
}

# The resolved hostname is whatever HAL0_HOSTNAME line the derivation above
# just wrote into api.env (empty when the derivation degraded to the bare
# bind fallback — the sync then treats it as "no override"). Prod only:
# --dev never elevates and must not touch /etc/avahi.
if [[ "${DEV_MODE}" -eq 0 ]]; then
    HAL0_MDNS_NAME="$(printf '%s\n' "${NETWORK_ENV_LINES}" | sed -n 's/^HAL0_HOSTNAME=//p' | head -n1)"
    sync_avahi_hostname "${HAL0_MDNS_NAME}"
fi

# ── HF_TOKEN validate + persist (WS-D, #1106) ───────────────────────────────
# HF_TOKEN_VAL was GATHERED in the "Operator input" block near the top: the
# env (HF_TOKEN, falling back to HUGGING_FACE_HUB_TOKEN — the same precedence
# the in-process apply path and the /api/install/* + /api/models pull routes
# use, #1094) pre-fills a TTY prompt, and a headless
# `HF_TOKEN=hf_xxx sudo -E bash install.sh` run supplies it directly. Empty is
# a clean, silent skip — public model pulls need no token.
#
# Only validation + persistence happen here, because this is the first point
# where the venv's `hf` console script exists to validate against.
SECRETS_DIR="${VAR_DIR}/secrets"
HF_SECRETS_ENV="${SECRETS_DIR}/hal0-api.env"
if [[ -n "${HF_TOKEN_VAL}" ]]; then
    # Optional `hf whoami` validation — warns on a bad/expired token but
    # NEVER hard-fails the install (acceptance criterion). Guarded on the
    # venv's `hf` console script (shipped by the huggingface-hub dependency,
    # already installed by the "Python environment" step above) existing.
    HF_CLI="${VENV_DIR}/bin/hf"
    if [[ -x "${HF_CLI}" ]]; then
        if HF_TOKEN="${HF_TOKEN_VAL}" "${HF_CLI}" auth whoami >/dev/null 2>&1; then
            info "HuggingFace token validated (hf auth whoami)"
        else
            warn "hf auth whoami could not validate the HuggingFace token — continuing anyway (gated/large model pulls may fail until it's fixed)"
        fi
    fi

    # Persist: root:root 0600, under secrets/ — NOT api.env (0644). Re-running
    # install.sh with HF_TOKEN set rewrites this file (an explicit env var is
    # an explicit rotate signal); with no token set, any existing file here is
    # left untouched — never deleted just because the env var was omitted on
    # a later run.
    # -o/-g dropped from this `install -d`: in --dev this runs as an ordinary
    # user (dev mode never elevates), so `install -o root -g root` would fail
    # under `set -euo pipefail` and abort the install whenever HF_TOKEN /
    # HUGGING_FACE_HUB_TOKEN is exported — the prod-only twin at the
    # "hal0 system user" follow-up below stays root:root because it sits in
    # the DEV_MODE=0 branch. Tolerant chown mirrors the HF_SECRETS_TMP idiom
    # a few lines down: best-effort in --dev, real in a root prod install.
    # Descriptor-based (#2975): ${VAR_DIR} is hal0-owned, so secrets/ can be
    # swapped for a link or a hal0-owned tree; `install -d` and mktemp/mv by
    # pathname would re-mode its target and drop the token wherever it points.
    # `nofollow dir` births secrets/ 0700 (owner root:root only when root, so
    # --dev still works) and refuses one root does not own; `nofollow write`
    # writes the 0600 root:root file atomically (random O_EXCL temp file,
    # fchown/fchmod, rename) inside that directory only. The HF step never
    # fails the install: a refusal is a warning.
    if nofollow dir --create --owner root:root --mode 0700 --expect root "${SECRETS_DIR}" \
        && nofollow write --owner root:root --mode 0600 --require-trusted-dir "${HF_SECRETS_ENV}" <<EOF
# HuggingFace token for gated / large model pulls — gathered at install time
# from HF_TOKEN / HUGGING_FACE_HUB_TOKEN. Root-only (0600); loaded by
# hal0-api.service as an EnvironmentFile (see the "Systemd units" step).
# Rotate by re-running install.sh with a new HF_TOKEN in env, or:
#   sudo install -m 0600 -o root -g root /dev/stdin ${HF_SECRETS_ENV} <<<"HF_TOKEN=..."
#   sudo systemctl restart hal0-api
HF_TOKEN=${HF_TOKEN_VAL}
EOF
    then
        info "wrote ${HF_SECRETS_ENV} (0600 root:root — not ${API_ENV})"
    else
        warn "HuggingFace token NOT written to ${HF_SECRETS_ENV} (see the message above; restore a root-owned ${SECRETS_DIR} and re-run)"
    fi
else
    info "no HuggingFace token supplied — skipping (open-model pulls need none)"
    info "  add one later in the dashboard's Settings -> Secrets tab, or re-run install.sh with HF_TOKEN=hf_… in the environment"
fi

UPSTREAMS_TOML="${ETC_DIR}/upstreams.toml"
if [[ ! -f "${UPSTREAMS_TOML}" ]]; then
    cat > "${UPSTREAMS_TOML}" <<EOF
# External LLM upstreams — populated via the WebUI Providers tab,
# 'hal0 config edit' here, or directly with the API.
EOF
    info "wrote ${UPSTREAMS_TOML}"
fi

# TLS termination is upstream's job — hal0 no longer ships an edge
# proxy. The API binds 0.0.0.0:8080 directly and any TLS / certs are
# handled by Traefik / nginx / Cloudflare Tunnel in front of it.
# OpenWebUI prewire env. Rendered via the just-installed venv so the
# defaults live in exactly one place (src/hal0/openwebui/env_writer.py).
# In dev mode we point HAL0_HOME at the prefix so the file lands under
# the dev tree alongside the rest of the config.
HAL0_HOME_FOR_OWUI=""
if [[ "${DEV_MODE}" -eq 1 ]]; then
    HAL0_HOME_FOR_OWUI="${PREFIX}"
fi
# Two knobs reach the prewire (#1515). Both were previously unreachable: the
# only documented path was a `overrides=` parameter no caller ever passed, and
# the HAL0_AUTH_ENABLED flag threaded here was dead — env_writer stopped
# reading it in the auth-removal sweep, so the comment promising it "flips
# OpenWebUI prewire defaults to single-sign-on" had been false for releases.
#
#   HAL0_BIND_HOST                  the box's one bind choice (same value that
#                                   seeds api.env above), rendered into
#                                   HAL0_OWUI_BIND_HOST for the unit's
#                                   `podman run -p`. The chat UI now follows
#                                   the operator off the LAN instead of
#                                   publishing on 0.0.0.0 regardless.
#   HAL0_OWUI_TRUSTED_EMAIL_HEADER  pass-through from the installer's own env
#                                   for operators fronting hal0 with a proxy
#                                   that injects a trusted email header.
#
# This call is also no longer a clobber (#1514): main() merges, so an operator
# who hand-edited openwebui.env keeps every value across repair and upgrade
# runs while still receiving newly shipped defaults.
if HAL0_HOME="${HAL0_HOME_FOR_OWUI}" \
    HAL0_BIND_HOST="${API_BIND_HOST}" \
    HAL0_OWUI_TRUSTED_EMAIL_HEADER="${HAL0_OWUI_TRUSTED_EMAIL_HEADER:-}" \
    "${VENV_DIR}/bin/python" -I -c \
    'from hal0.openwebui.env_writer import main; main()'; then
    info "wrote ${ETC_DIR}/openwebui.env (bind ${API_BIND_HOST}:3001)"
else
    warn "failed to write openwebui.env — OpenWebUI may not start"
fi

ui_step "Systemd units" "~2-5s"

# ── hal0-api journal read (#2435) ─────────────────────────────────────────────
# /api/logs and the MCP logs_tail tool run journalctl inside hal0-api
# (User=hal0); without journal read they return no lines. The grant is
# SupplementaryGroups= on THIS unit's process tree (its children inherit it)
# — deliberately not `usermod -aG systemd-journal hal0`, which would also
# hand it to hal0-agent@.service. The agent shares the hal0 uid (ADR-0002),
# so this scopes the grant; it is not an isolation boundary. /api/logs
# restricts itself to hal0's own units (src/hal0/api/routes/logs.py).
# A host without the group gets no directive: systemd refuses to start a unit
# whose SupplementaryGroups= does not resolve (216/GROUP).
if ! getent group systemd-journal >/dev/null 2>&1; then
    warn "no systemd-journal group on this host — hal0-api cannot read the journal; /api/logs will return no lines"
fi

# WorkingDirectory follows `current` in prod so a `hal0 update` symlink swap
# moves it to the new tree without rewriting the unit; dev uses the checkout.
API_WORKDIR="${CURRENT_LINK:-${PREFIX}}"
API_UNIT="${UNIT_DIR}/hal0-api.service"
# The unit body lives in ONE template (installer/systemd/hal0-api.service.in),
# rendered here and by `hal0 update` (updater.refresh_api_unit) through the same
# stdlib-only renderer, so a fresh install and an upgraded box get the same
# bytes (#3160). The systemd-journal decision is made inside the renderer.
API_UNIT_TMPL="${REPO_ROOT}/installer/systemd/hal0-api.service.in"
[[ -f "${API_UNIT_TMPL}" ]] || die "${API_UNIT_TMPL} not found — incomplete release tree"
"${PY}" -I "${REPO_ROOT}/src/hal0/install/api_unit.py" render \
    --template "${API_UNIT_TMPL}" \
    --bin "${HAL0_BIN}" \
    --workdir "${API_WORKDIR}" \
    --api-env "${API_ENV}" \
    --etc-dir "${ETC_DIR}" \
    --hf-secrets-env "${HF_SECRETS_ENV}" \
    > "${API_UNIT}.tmp" || die "failed to render ${API_UNIT}"
mv -f "${API_UNIT}.tmp" "${API_UNIT}"
info "wrote ${API_UNIT}"

# P3-perms: hal0-api now ships User=hal0 directly (no drop-in needed — the
# unit above IS the hardened posture). Clean up the OLD drop-in dir a
# pre-P3-perms hardened-perms attempt may have left behind, so upgrading such
# a box doesn't carry stale (and now meaningless) unit fragments.
API_DROPIN_DST_DIR="${UNIT_DIR}/hal0-api.service.d"
rm -f "${API_DROPIN_DST_DIR}/20-run-as-hal0.conf" 2>/dev/null || true
rmdir "${API_DROPIN_DST_DIR}" 2>/dev/null || true

# hal0.target (r5-sync-assessment §6.1, launch-blocker #1): every rendered
# per-slot Quadlet declares `[Install] WantedBy=hal0.target`
# (src/hal0/providers/container.py) but nothing ever shipped the target
# itself — slots silently stayed down after every reboot. Ship + enable it
# unconditionally (System mode only; harmless idempotent re-write on
# upgrade) so multi-user.target pulls it in, which in turn starts every
# enabled hal0-slot@ unit.
TARGET_UNIT_SRC="${REPO_ROOT}/installer/systemd/hal0.target"
TARGET_UNIT_DST="${UNIT_DIR}/hal0.target"
if [[ -f "${TARGET_UNIT_SRC}" ]]; then
    cp "${TARGET_UNIT_SRC}" "${TARGET_UNIT_DST}"
    info "wrote ${TARGET_UNIT_DST}"
else
    warn "${TARGET_UNIT_SRC} not found — hal0.target not installed; slots will not autostart after reboot"
fi

# GPU device permissions (#1953). /dev/kfd is recreated every boot, so the
# install/update-time converge is undone by the next reboot unless the host's
# LXC `dev` entry carries gid=. This oneshot re-derives the target gid FROM THE
# RENDER NODE and re-applies it before hal0.target — deliberately a service
# rather than a tmpfiles.d/udev rule, both of which would have to name a gid,
# and a baked gid is not portable across hosts (see preflight_gpu).
GPU_PERMS_UNIT_SRC="${REPO_ROOT}/installer/systemd/hal0-gpu-perms.service"
GPU_PERMS_UNIT_DST="${UNIT_DIR}/hal0-gpu-perms.service"
if [[ -f "${GPU_PERMS_UNIT_SRC}" ]]; then
    install -m 0644 "${GPU_PERMS_UNIT_SRC}" "${GPU_PERMS_UNIT_DST}"
    # A non-default HAL0_PREFIX moves the venv, and the shipped unit hardcodes
    # the FHS path — without this rewrite ExecStart points at a nonexistent
    # interpreter and the unit dies 203/EXEC, so the compute node is never
    # converged after a reboot. Same treatment the bench units get; done in
    # Python, not sed, so a prefix containing sed metacharacters is safe.
    if [[ "${VENV_DIR}" != "/usr/lib/hal0/venv" ]]; then
        "${PY}" -I - "${GPU_PERMS_UNIT_DST}" "${VENV_DIR}" <<'PYEOF'
import sys
from pathlib import Path

dst, venv = Path(sys.argv[1]), sys.argv[2]
dst.write_text(
    dst.read_text(encoding="utf-8").replace("/usr/lib/hal0/venv", venv),
    encoding="utf-8",
)
PYEOF
    fi
    info "wrote ${GPU_PERMS_UNIT_DST}"
    if [[ "${DEV_MODE}" -eq 0 ]]; then
        # WantedBy=hal0.target. Enabling is safe on a non-AMD box: the unit
        # carries ConditionPathExists=/dev/kfd and the module no-ops without
        # amdgpu bound.
        systemctl enable hal0-gpu-perms.service >/dev/null 2>&1 \
            || warn "could not enable hal0-gpu-perms.service"
    fi
else
    warn "${GPU_PERMS_UNIT_SRC} not found — /dev/kfd group will not be re-applied after a reboot"
fi

OPENWEBUI_UNIT_SRC="${REPO_ROOT}/packaging/systemd/hal0-openwebui.service"
OPENWEBUI_UNIT_DST="${UNIT_DIR}/hal0-openwebui.service"
# pin per release (#79) — single source of truth for the OpenWebUI image
# pulled by the background job below and referenced by the systemd unit.
# Bump the sha256 digest here on each hal0 release; update the matching
# digest in packaging/systemd/hal0-openwebui.service at the same time.
# IMPORTANT: this MUST be the multi-arch *manifest list* (index) digest, NOT a
# per-arch sub-manifest — a sub-manifest digest pins one architecture on every
# host (the prior arm64 pin died on amd64 with "exec ... Exec format error").
# Verify with: podman manifest inspect <ref> (mediaType ...manifest.list...).
OPENWEBUI_IMAGE="ghcr.io/open-webui/open-webui@sha256:e0dc5a8bf5c71cadf339d1e7b9408b357da75fb2854f82cad57a1609fadf2a22"
if [[ -f "${OPENWEBUI_UNIT_SRC}" ]]; then
    cp "${OPENWEBUI_UNIT_SRC}" "${OPENWEBUI_UNIT_DST}"
    info "wrote ${OPENWEBUI_UNIT_DST}"
else
    warn "${OPENWEBUI_UNIT_SRC} not found — OpenWebUI unit not installed"
fi

# podman<->Docker FORWARD reconciliation unit. Only meaningful when Docker is
# co-installed with podman: Docker flips the iptables FORWARD policy to DROP and
# clobbers the implicit ACCEPT podman relies on, which makes podman-published
# ports (OpenWebUI :3001) unreachable off-host. Laid down and enabled
# unconditionally: docker.service pulls it in, so it never runs on a docker-free
# box and takes effect by itself if Docker is installed later (#3211).
PODMAN_FWD_UNIT_SRC="${REPO_ROOT}/packaging/systemd/hal0-podman-forward.service"
PODMAN_FWD_UNIT_DST="${UNIT_DIR}/hal0-podman-forward.service"
if [[ -f "${PODMAN_FWD_UNIT_SRC}" ]]; then
    cp "${PODMAN_FWD_UNIT_SRC}" "${PODMAN_FWD_UNIT_DST}"
    info "wrote ${PODMAN_FWD_UNIT_DST}"
fi

# hal0-agent@ template + hermes drop-in (v0.3 PR-5). The template is the
# generic per-agent runner; the drop-in pins hermes-specific env.
# Lay them down whether or not bootstrap has been run — the shim's
# `cmd_serve` bails cleanly when the venv isn't there yet, and the
# `systemctl enable --now` for the hermes instance is gated on the
# venv existing (see "Service start" block below).
AGENT_UNIT_SRC="${REPO_ROOT}/installer/systemd/hal0-agent@.service"
AGENT_UNIT_DST="${UNIT_DIR}/hal0-agent@.service"
if [[ -f "${AGENT_UNIT_SRC}" ]]; then
    cp "${AGENT_UNIT_SRC}" "${AGENT_UNIT_DST}"
    info "wrote ${AGENT_UNIT_DST}"

    # The context-render oneshot the hermes drop-in pulls in (Wants=/After=):
    # render-context runs as hal0 here, not in the agent unit (ADR-0065).
    AGENT_CONTEXT_UNIT_SRC="${REPO_ROOT}/installer/systemd/hal0-agent-context@.service"
    if [[ -f "${AGENT_CONTEXT_UNIT_SRC}" ]]; then
        cp "${AGENT_CONTEXT_UNIT_SRC}" "${UNIT_DIR}/hal0-agent-context@.service"
        info "wrote ${UNIT_DIR}/hal0-agent-context@.service"
    fi

    AGENT_DROPIN_SRC="${REPO_ROOT}/installer/systemd/hal0-agent@hermes.service.d/10-hal0.conf"
    AGENT_DROPIN_DST_DIR="${UNIT_DIR}/hal0-agent@hermes.service.d"
    if [[ -f "${AGENT_DROPIN_SRC}" ]]; then
        mkdir -p "${AGENT_DROPIN_DST_DIR}"
        cp "${AGENT_DROPIN_SRC}" "${AGENT_DROPIN_DST_DIR}/10-hal0.conf"
        info "wrote ${AGENT_DROPIN_DST_DIR}/10-hal0.conf"
    fi

    # #2391: hal0 used to ship this drop-in as override.conf, the name
    # `systemctl edit` hands to the operator. Remove a legacy override.conf
    # ONLY when its sha256 matches a version hal0 shipped (git history of
    # installer/systemd/hal0-agent@hermes.service.d/override.conf); an edited
    # or foreign file is operator-owned: warn, leave it alone.
    LEGACY_OVERRIDE="${AGENT_DROPIN_DST_DIR}/override.conf"
    if [[ -f "${LEGACY_OVERRIDE}" ]]; then
        LEGACY_SHA="$(sha256sum "${LEGACY_OVERRIDE}" | cut -d' ' -f1)"
        case "${LEGACY_SHA}" in
            9ef07ea4885c836d70198e7b47fb1a12a64c7ba2a4031b1d47ad8fa2b70c3671 | \
            da503fa16d7ed88f89756737c496701d00f3e1c931083cae2a56d568b438562b | \
            a536d3603a13472e6e52cb6c46370af4c877871775ef65c4d89474e0d1ab04f3 | \
            23256e90ff9d5786edb5453b0ca6fafbca9e6389672e0af1dba8098fe0d86aa3 | \
            1918aecb9677f0f878cb9719eb52d86ce850f291a52c6c5e245a3c7fefed7da9 | \
            46368b5a42316337affc43723de6def6ff31ee446e2952645c481fc9d97e32af | \
            c31b0aab66af9f51e3fbb6ce7373c829f74f8a806c989bf31e21c53378a12842)
                rm -f "${LEGACY_OVERRIDE}"
                info "removed legacy ${LEGACY_OVERRIDE} (hal0-shipped; replaced by 10-hal0.conf)"
                ;;
            *)
                # Warns once per installer run (not once per file lifetime); the
                # installer is idempotent, so a re-run repeats the warning until
                # the operator trims or removes the file.
                # An operator-edited override.conf is the stock file plus their
                # edits (`systemctl edit` opens the existing content), so it
                # usually re-declares hal0-owned directives that now ALSO come
                # from 10-hal0.conf: list directives (EnvironmentFile=) load twice
                # and stale values in the operator copy beat hal0's. Name them.
                # Best-effort and never fatal: every probe sits in an `if`.
                LEGACY_DUPES=""
                while IFS= read -r dline || [[ -n "${dline}" ]]; do
                    case "${dline}" in "" | \#* | \[*) continue ;; esac
                    dkey="${dline%%=*}"
                    if [[ "${dkey}" == "Environment" ]]; then
                        dval="${dline#*=}"
                        dval="${dval#\"}"
                        dkey="Environment=${dval%%=*}"
                        dpat="^[[:space:]]*Environment=[\"']?${dval%%=*}="
                    else
                        dpat="^[[:space:]]*${dkey}="
                    fi
                    # 10-hal0.conf may set a key on several lines; name it once.
                    case ", ${LEGACY_DUPES}, " in *", ${dkey}, "*) continue ;; esac
                    if grep -Eq "${dpat}" "${LEGACY_OVERRIDE}" 2>/dev/null; then
                        LEGACY_DUPES="${LEGACY_DUPES:+${LEGACY_DUPES}, }${dkey}"
                    fi
                done 2>/dev/null <"${AGENT_DROPIN_DST_DIR}/10-hal0.conf" || true
                warn "${LEGACY_OVERRIDE} is not a hal0-shipped file: leaving it in place. It is operator-owned and now layers over 10-hal0.conf."
                # render-context left the agent unit for hal0-agent-context@
                # (ADR-0065); an old copy's ExecStartPre still runs it inside the
                # agent unit, a second time on each start.
                if grep -Eq '^[[:space:]]*ExecStartPre=.*render-context' "${LEGACY_OVERRIDE}" 2>/dev/null; then
                    warn "${LEGACY_OVERRIDE} still runs render-context as an ExecStartPre=; hal0 now runs it in hal0-agent-context@hermes.service. Remove that line (edit with: systemctl edit --drop-in=local hal0-agent@hermes)."
                fi
                if [[ -n "${LEGACY_DUPES}" ]]; then
                    warn "${LEGACY_OVERRIDE} re-declares or resets hal0-owned directives: ${LEGACY_DUPES}. Duplicated EnvironmentFile=/Wants= lines load twice, an empty reset line (for example EnvironmentFile=) clears hal0's, and stale values in your copy override hal0's. Trim it to your own lines (edit with: systemctl edit --drop-in=local hal0-agent@hermes)."
                fi
                ;;
        esac
    fi

    # Session-start hook: inject-system-state.sh is no longer copied here. The
    # Hermes config runs it from the release tree
    # (current/installer/agents/hermes/hooks, hermes_provision.STATE_HOOK) under
    # hooks.pre_llm_call, so `hal0 update` refreshes it with the code (#3853).
    # Remove the copy older installs wrote to hermes-hooks/.
    if [[ "${DEV_MODE}" -eq 1 ]]; then
        LIB_DIR="${PREFIX}/usr/lib/hal0"
    else
        LIB_DIR="/usr/lib/hal0"
    fi
    if [[ -f "${LIB_DIR}/hermes-hooks/inject-system-state.sh" ]]; then
        rm -f "${LIB_DIR}/hermes-hooks/inject-system-state.sh"
        rmdir "${LIB_DIR}/hermes-hooks" 2>/dev/null || true
        info "removed legacy ${LIB_DIR}/hermes-hooks/inject-system-state.sh"
    fi

    # run-as-hal0 guard: the hermes wrapper sources this at the absolute path
    # ${LIB_DIR}/guards/run-as-hal0.sh and re-execs as the hal0 service user
    # when launched as root, preventing the root-clobber regression (#843).
    GUARD_SRC="${REPO_ROOT}/installer/lib/run-as-hal0.sh"
    if [[ -f "${GUARD_SRC}" ]]; then
        install -d "${LIB_DIR}/guards"
        install -m 0755 "${GUARD_SRC}" "${LIB_DIR}/guards/run-as-hal0.sh"
        info "wrote ${LIB_DIR}/guards/run-as-hal0.sh"
    else
        warn "${GUARD_SRC} not found — run-as-hal0 guard not installed"
    fi

    # Privileged seam #2 (D hardened-perms): hal0-agentenv writes the per-agent
    # .env files that the hardened model pins root:root — the secrets vault
    # (/var/lib/hal0/secrets/agents/<agent>.env) and the driver env
    # (/etc/hal0/agents/<agent>.env). When hal0-api runs unprivileged it cannot
    # write those root-owned dirs, so the hermes provisioner delegates the two
    # writes here. Inert under the default root install (the provisioner branches
    # on euid). Lands at the absolute /usr/lib/hal0/bin path the provider's
    # _HAL0_AGENTENV default hardcodes (dev mode shadows it under PREFIX).
    AGENTENV_SRC="${REPO_ROOT}/installer/wrappers/hal0-agentenv"
    if [[ -f "${AGENTENV_SRC}" ]]; then
        install -d "${LIB_DIR}/bin"
        install -m 0755 "${AGENTENV_SRC}" "${LIB_DIR}/bin/hal0-agentenv"
        info "wrote ${LIB_DIR}/bin/hal0-agentenv"
    else
        warn "${AGENTENV_SRC} not found — agent-env seam helper not installed"
    fi

    # sudoers grant for the agent-env seam. Real installs only; visudo-validate
    # before activating so a malformed drop-in can never wedge sudo for the box.
    if [[ "${DEV_MODE}" -eq 0 ]]; then
        AGENTENV_SUDOERS_SRC="${REPO_ROOT}/packaging/sudoers/hal0-agentenv"
        AGENTENV_SUDOERS_DST="/etc/sudoers.d/hal0-agentenv"
        if [[ -f "${AGENTENV_SUDOERS_SRC}" ]]; then
            if visudo -cf "${AGENTENV_SUDOERS_SRC}" >/dev/null 2>&1; then
                install -m 0440 "${AGENTENV_SUDOERS_SRC}" "${AGENTENV_SUDOERS_DST}"
                info "wrote ${AGENTENV_SUDOERS_DST}"
            else
                warn "${AGENTENV_SUDOERS_SRC} failed visudo check — agent-env sudoers grant not installed"
            fi
        else
            warn "${AGENTENV_SUDOERS_SRC} not found — agent-env sudoers grant not installed"
        fi
    fi

    # Privileged seam #3 (D hardened-perms): hal0-benchctl runs one benchmark
    # container per call. Benchmarking is a rootful container op (needs /dev/kfd
    # + the images in root's podman store), but the agent runs unprivileged, so
    # it delegates exactly that here. Phase 2 of the bench overhaul: the Python
    # runner (hal0.bench.harness) composes the full `podman run … llama-bench`
    # argv; the seam re-validates every element structurally and execs it — no
    # shell, no arbitrary args. Lands at the absolute /usr/lib/hal0/bin path the
    # seam's callers hardcode.
    BENCHCTL_SRC="${REPO_ROOT}/installer/wrappers/hal0-benchctl"
    if [[ -f "${BENCHCTL_SRC}" ]]; then
        install -d "${LIB_DIR}/bin"
        install -m 0755 "${BENCHCTL_SRC}" "${LIB_DIR}/bin/hal0-benchctl"
        info "wrote ${LIB_DIR}/bin/hal0-benchctl"
    else
        warn "${BENCHCTL_SRC} not found — benchmark seam helper not installed"
    fi

    # Bench support files. The shell harness (config.sh / run_benchmarks.sh /
    # generate_results_json.py / profile-matrix.sh) retired in Phase 2 of the
    # bench overhaul — the Python runner (hal0.bench.harness) composes and runs
    # the containers itself through the hal0-benchctl exec seam. What remains
    # here is the server-level A/B harness (Tier B: chat/reuse/embed/rerank —
    # hits hal0-api + slot ports as the hal0 user, no sudo needed).
    BENCH_SRC="${REPO_ROOT}/installer/bench"
    if [[ -d "${BENCH_SRC}" ]]; then
        install -d "${LIB_DIR}/bench"
        install -m 0755 "${BENCH_SRC}/server_ab.py"             "${LIB_DIR}/bench/server_ab.py"
        install -m 0644 "${BENCH_SRC}/README.md"                "${LIB_DIR}/bench/README.md"
        install -d "${VAR_DIR}/benchmarks" "${VAR_DIR}/benchmarks/runs" "${VAR_DIR}/benchmarks/logs" "${VAR_DIR}/benchmarks/server-ab"
        # P3-perms: benchmarks/ (+ runs/, logs/, server-ab/) is now a declared
        # OwnershipStore row (hal0:hal0 2775) — the `doctor perms --fix`
        # backstop before "Service start" applies it; no explicit chown needed.
        info "wrote ${LIB_DIR}/bench + ${VAR_DIR}/benchmarks"

        # hal0.bench v2 (design 2026-07-05): suite seeds + politeness window are
        # OPERATOR-OWNED under etc — install only if absent (never clobber
        # operator edits; the shipped copies in installer/bench/ are the seeds).
        install -d "${ETC_DIR}/bench/suites"
        for toml in "${BENCH_SRC}/suites"/*.toml; do
            [[ -f "${toml}" ]] || continue
            dst="${ETC_DIR}/bench/suites/$(basename "${toml}")"
            [[ -f "${dst}" ]] || install -m 0644 "${toml}" "${dst}"
        done
        if [[ -f "${BENCH_SRC}/window.toml" && ! -f "${ETC_DIR}/bench/window.toml" ]]; then
            install -m 0644 "${BENCH_SRC}/window.toml" "${ETC_DIR}/bench/window.toml"
        fi
        # Result store (append-only records.jsonl + derived bench.db + artifacts).
        # Prefix-relative under --dev so a dev install never touches the host
        # (matches every other path in this block; HAL0_BENCH_STATE points the
        # engine at it).
        if [[ "${DEV_MODE}" -eq 1 ]]; then
            BENCH_STATE_DIR="${PREFIX}/var/lib/hal0-bench"
        else
            BENCH_STATE_DIR="/var/lib/hal0-bench"
        fi
        install -d "${BENCH_STATE_DIR}" "${BENCH_STATE_DIR}/artifacts"
        chown -R hal0:hal0 "${BENCH_STATE_DIR}" 2>/dev/null || true
        # Units: weekly scheduled session (timer→oneshot) + the run-queue worker
        # (long-running, inert until Started from the dashboard). The shipped
        # units hardcode the default FHS venv and the engine defaults its
        # state root to /var/lib/hal0-bench; on a non-default prefix
        # (HAL0_PREFIX override or --dev), rewrite ExecStart and inject
        # Environment=HAL0_BENCH_STATE so the units actually run the prefix's
        # binary against the prefix's state dir. Rewritten in python (not
        # sed) so a prefix containing sed metacharacters can't corrupt the
        # substitution.
        # Capture the operator's on/off choice BEFORE the unit files are
        # (re)written (#2807): a re-run must not re-enable what was disabled.
        # A persistently masked unit is `${UNIT_DIR}/<unit> -> /dev/null`;
        # copying over it would replace the symlink and silently unmask it
        # (GNU install) or fail with "invalid target" and abort the whole
        # installer under `set -e` (uutils install), so a masked unit's file
        # is left alone. Dev installs write a private UNIT_DIR and never
        # enable anything, so the system-wide state doesn't apply there.
        declare -A _bench_state=()
        _bench_write=()
        for _bench_unit in hal0-bench.service hal0-bench.timer hal0-bench-worker.service; do
            if [[ "${DEV_MODE}" -eq 0 ]]; then
                _bench_state[${_bench_unit}]="$(unit_enable_state "${_bench_unit}")"
            else
                _bench_state[${_bench_unit}]="not-found"
            fi
            if [[ "${_bench_state[${_bench_unit}]}" == "masked" ]]; then
                info "${_bench_unit} is masked; unit file left as is (run 'systemctl unmask ${_bench_unit}' and re-run the installer to refresh it)"
                continue
            fi
            install -m 0644 "${REPO_ROOT}/installer/systemd/${_bench_unit}" "${UNIT_DIR}/${_bench_unit}"
            _bench_write+=("${_bench_unit}")
        done
        if [[ ${#_bench_write[@]} -gt 0 && ( "${VENV_DIR}" != "/usr/lib/hal0/venv" || "${BENCH_STATE_DIR}" != "/var/lib/hal0-bench" ) ]]; then
            "${PY}" -I - "${UNIT_DIR}" "${VENV_DIR}" "${BENCH_STATE_DIR}" "${_bench_write[@]}" <<'PYEOF'
import sys
from pathlib import Path

unit_dir, venv, state = sys.argv[1], sys.argv[2], sys.argv[3]
# Only the units copied above: a masked unit's /dev/null symlink is never
# written through.
for name in sys.argv[4:]:
    p = Path(unit_dir) / name
    text = p.read_text(encoding="utf-8").replace("/usr/lib/hal0/venv", venv)
    if name.endswith(".service") and state != "/var/lib/hal0-bench":
        text = text.replace(
            "[Service]", f"[Service]\nEnvironment=HAL0_BENCH_STATE={state}", 1
        )
    p.write_text(text, encoding="utf-8")
PYEOF
        fi
        if [[ "${DEV_MODE}" -eq 0 ]]; then
            systemctl daemon-reload 2>/dev/null || true
            for _bench_unit in hal0-bench-worker.service hal0-bench.timer; do
                if unit_state_off "${_bench_state[${_bench_unit}]}"; then
                    unit_left_off_note "${_bench_unit}" "${_bench_state[${_bench_unit}]}"
                elif [[ "${_bench_unit}" == "hal0-bench.timer" && "${_bench_state[${_bench_unit}]}" == "not-found" ]]; then
                    # A fresh install does not schedule the weekly benchmark
                    # (#3988): its exclusive window stops loaded slots for up
                    # to four hours. The worker above stays on, so a run can be
                    # started from the dashboard; a re-run keeps an enabled timer.
                    info "hal0-bench.timer is not turned on: the weekly benchmark stops loaded slots for up to four hours. Start a run from the dashboard's Benchmarks page, or schedule it weekly with 'systemctl enable --now hal0-bench.timer'"
                else
                    systemctl enable --now "${_bench_unit}" >/dev/null 2>&1 || true
                fi
            done
        fi
        info "wrote ${ETC_DIR}/bench + ${BENCH_STATE_DIR} + bench units"
    else
        warn "${BENCH_SRC} not found — benchmark harness not installed"
    fi

    # sudoers grant for the benchmark seam. Real installs only; visudo-validate
    # before activating so a malformed drop-in can never wedge sudo for the box.
    if [[ "${DEV_MODE}" -eq 0 ]]; then
        BENCHCTL_SUDOERS_SRC="${REPO_ROOT}/packaging/sudoers/hal0-benchctl"
        BENCHCTL_SUDOERS_DST="/etc/sudoers.d/hal0-benchctl"
        if [[ -f "${BENCHCTL_SUDOERS_SRC}" ]]; then
            if visudo -cf "${BENCHCTL_SUDOERS_SRC}" >/dev/null 2>&1; then
                install -m 0440 "${BENCHCTL_SUDOERS_SRC}" "${BENCHCTL_SUDOERS_DST}"
                info "wrote ${BENCHCTL_SUDOERS_DST}"
            else
                warn "${BENCHCTL_SUDOERS_SRC} failed visudo check — benchmark sudoers grant not installed"
            fi
        else
            warn "${BENCHCTL_SUDOERS_SRC} not found — benchmark sudoers grant not installed"
        fi
    fi

    # Privileged seam #4 (P3-perms): hal0-systemctl covers the genuinely-root
    # ops the now-unprivileged hal0-api (User=hal0 above) still needs — writing
    # per-slot systemd units, daemon-reload, and start/stop/restart of a slot
    # unit (+ restarting hal0-api itself on self-update). Narrow + validated
    # (no shell, no wildcards, literal slot-id regex) — see the wrapper source.
    #
    # #1465: this seam is LOAD-BEARING — without it every slot start, unit write
    # and daemon-reload fails, and (pre-fix) a warn here still produced a green
    # success box and a green `hal0 doctor`. A real install now dies instead of
    # shipping a box that cannot run a single slot. Dev installs keep warning:
    # they run non-root, have no sudoers to write, and the seam is a passthrough.
    SYSTEMCTL_SRC="${REPO_ROOT}/installer/wrappers/hal0-systemctl"
    if [[ -f "${SYSTEMCTL_SRC}" ]]; then
        install -d "${LIB_DIR}/bin"
        install -m 0755 "${SYSTEMCTL_SRC}" "${LIB_DIR}/bin/hal0-systemctl"
        info "wrote ${LIB_DIR}/bin/hal0-systemctl"
    elif [[ "${DEV_MODE}" -eq 0 ]]; then
        die "${SYSTEMCTL_SRC} not found — the slot-lifecycle seam cannot be installed; hal0 would be unable to start any slot"
    else
        warn "${SYSTEMCTL_SRC} not found — systemctl seam helper not installed"
    fi

    # sudoers grant for the systemctl seam. Real installs only; visudo-validate
    # before activating so a malformed drop-in can never wedge sudo for the box.
    if [[ "${DEV_MODE}" -eq 0 ]]; then
        command -v visudo >/dev/null 2>&1 \
            || die "visudo not found — hal0 requires the 'sudo' package (every privileged op routes through a sudo seam); install it and re-run"
        SYSTEMCTL_SUDOERS_SRC="${REPO_ROOT}/packaging/sudoers/hal0-systemctl"
        SYSTEMCTL_SUDOERS_DST="/etc/sudoers.d/hal0-systemctl"
        if [[ -f "${SYSTEMCTL_SUDOERS_SRC}" ]]; then
            if visudo -cf "${SYSTEMCTL_SUDOERS_SRC}" >/dev/null 2>&1; then
                install -m 0440 "${SYSTEMCTL_SUDOERS_SRC}" "${SYSTEMCTL_SUDOERS_DST}"
                info "wrote ${SYSTEMCTL_SUDOERS_DST}"
            else
                die "${SYSTEMCTL_SUDOERS_SRC} failed visudo check — refusing to continue; without this grant every slot start, unit write and daemon-reload fails"
            fi
        else
            die "${SYSTEMCTL_SUDOERS_SRC} not found — refusing to continue; without this grant every slot start, unit write and daemon-reload fails"
        fi
    fi

    # Privileged seam #6 (#1464): hal0-update covers the genuinely-root
    # self-update ops. /usr/lib/hal0 is root:root 0755 and never
    # service-writable (src/hal0/install/perms.py), so the unprivileged
    # hal0-api cannot stage a release, swap the `current` symlink, or re-pip
    # the venv — self-update was structurally impossible on the shipped
    # posture. Same narrow shape as hal0-systemctl: validated argv, no shell,
    # no wildcards; `stage` verifies the release cosign-side AS ROOT so the
    # grant can never be used to pip-install an unverified tree.
    UPDATE_SRC="${REPO_ROOT}/installer/wrappers/hal0-update"
    if [[ -f "${UPDATE_SRC}" ]]; then
        install -d "${LIB_DIR}/bin"
        install -m 0755 "${UPDATE_SRC}" "${LIB_DIR}/bin/hal0-update"
        info "wrote ${LIB_DIR}/bin/hal0-update"
    elif [[ "${DEV_MODE}" -eq 0 ]]; then
        die "${UPDATE_SRC} not found — the self-update seam cannot be installed; this box could never take an update"
    else
        warn "${UPDATE_SRC} not found — self-update seam helper not installed"
    fi

    if [[ "${DEV_MODE}" -eq 0 ]]; then
        UPDATE_SUDOERS_SRC="${REPO_ROOT}/packaging/sudoers/hal0-update"
        UPDATE_SUDOERS_DST="/etc/sudoers.d/hal0-update"
        if [[ -f "${UPDATE_SUDOERS_SRC}" ]]; then
            if visudo -cf "${UPDATE_SUDOERS_SRC}" >/dev/null 2>&1; then
                install -m 0440 "${UPDATE_SUDOERS_SRC}" "${UPDATE_SUDOERS_DST}"
                info "wrote ${UPDATE_SUDOERS_DST}"
            else
                die "${UPDATE_SUDOERS_SRC} failed visudo check — refusing to continue; without this grant this box could never take an update"
            fi
        else
            die "${UPDATE_SUDOERS_SRC} not found — refusing to continue; without this grant this box could never take an update"
        fi
    fi

    # Privileged seam #5 (O12, extended in #1889): hal0-podman-ro covers
    # READ-ONLY podman introspection — the local repo set, per-image presence,
    # and a running slot container's image + argv — against ROOT's podman
    # store, the store slots actually populate via Quadlet, NOT hal0-api's own
    # rootless store. Narrow + hardcoded (no shell, no wildcards, no
    # operator-supplied podman flags or --format); the three verbs that take
    # an argument validate it root-side against a closed regex before exec.
    # See the wrapper source for the full argument doctrine.
    PODMAN_RO_SRC="${REPO_ROOT}/installer/wrappers/hal0-podman-ro"
    if [[ -f "${PODMAN_RO_SRC}" ]]; then
        install -d "${LIB_DIR}/bin"
        install -m 0755 "${PODMAN_RO_SRC}" "${LIB_DIR}/bin/hal0-podman-ro"
        info "wrote ${LIB_DIR}/bin/hal0-podman-ro"
    else
        warn "${PODMAN_RO_SRC} not found — podman introspection seam helper not installed"
    fi

    # sudoers grant for the podman introspection seam. Real installs only;
    # visudo-validate before activating so a malformed drop-in can never wedge
    # sudo for the box.
    if [[ "${DEV_MODE}" -eq 0 ]]; then
        PODMAN_RO_SUDOERS_SRC="${REPO_ROOT}/packaging/sudoers/hal0-podman-ro"
        PODMAN_RO_SUDOERS_DST="/etc/sudoers.d/hal0-podman-ro"
        if [[ -f "${PODMAN_RO_SUDOERS_SRC}" ]]; then
            if visudo -cf "${PODMAN_RO_SUDOERS_SRC}" >/dev/null 2>&1; then
                install -m 0440 "${PODMAN_RO_SUDOERS_SRC}" "${PODMAN_RO_SUDOERS_DST}"
                info "wrote ${PODMAN_RO_SUDOERS_DST}"
            else
                warn "${PODMAN_RO_SUDOERS_SRC} failed visudo check — podman introspection sudoers grant not installed"
            fi
        else
            warn "${PODMAN_RO_SUDOERS_SRC} not found — podman introspection sudoers grant not installed"
        fi
    fi

    # Privileged seam #7 (runner-images v3, D1(a)/D2): hal0-podman-rw covers
    # the FIRST write surface into ROOT's podman store — image-pull (the
    # manifest gate materializing a verified recipe) and image-rm (evicting a
    # stale/failed image) — against the SAME rootful store hal0-podman-ro
    # reports on and slots actually launch from, NOT hal0-api's own rootless
    # store. Separate and independently revocable from the read-only seam
    # above: narrow + hardcoded (no shell, no wildcards, no operator-supplied
    # podman flags), and `image-rm` never passes `-f`. Both argument-taking
    # verbs validate their image ref root-side against the same closed regex
    # hal0-podman-ro uses before podman is ever invoked. See the wrapper
    # source for the full argument doctrine.
    PODMAN_RW_SRC="${REPO_ROOT}/installer/wrappers/hal0-podman-rw"
    if [[ -f "${PODMAN_RW_SRC}" ]]; then
        install -d "${LIB_DIR}/bin"
        install -m 0755 "${PODMAN_RW_SRC}" "${LIB_DIR}/bin/hal0-podman-rw"
        info "wrote ${LIB_DIR}/bin/hal0-podman-rw"
    else
        warn "${PODMAN_RW_SRC} not found — podman write seam helper not installed"
    fi

    # sudoers grant for the podman write seam. Real installs only;
    # visudo-validate before activating so a malformed drop-in can never wedge
    # sudo for the box.
    if [[ "${DEV_MODE}" -eq 0 ]]; then
        PODMAN_RW_SUDOERS_SRC="${REPO_ROOT}/packaging/sudoers/hal0-podman-rw"
        PODMAN_RW_SUDOERS_DST="/etc/sudoers.d/hal0-podman-rw"
        if [[ -f "${PODMAN_RW_SUDOERS_SRC}" ]]; then
            if visudo -cf "${PODMAN_RW_SUDOERS_SRC}" >/dev/null 2>&1; then
                install -m 0440 "${PODMAN_RW_SUDOERS_SRC}" "${PODMAN_RW_SUDOERS_DST}"
                info "wrote ${PODMAN_RW_SUDOERS_DST}"
            else
                warn "${PODMAN_RW_SUDOERS_SRC} failed visudo check — podman write sudoers grant not installed"
            fi
        else
            warn "${PODMAN_RW_SUDOERS_SRC} not found — podman write sudoers grant not installed"
        fi
    fi

    # Privileged seam #8 (#2993): hal0-flmctl runs `flm list` / `flm pull`
    # inside the pinned flm runner image, in ROOT's podman store, with the FLM
    # store mounted exactly where the NPU slot mounts it, so the host
    # FastFlowLM .deb no longer decides which weights land in the store. Every
    # podman flag is a literal in the wrapper; its operands (slot token, image
    # ref, store dir, model tag) are validated root-side.
    FLMCTL_SRC="${REPO_ROOT}/installer/wrappers/hal0-flmctl"
    if [[ -f "${FLMCTL_SRC}" ]]; then
        install -d "${LIB_DIR}/bin"
        install -m 0755 "${FLMCTL_SRC}" "${LIB_DIR}/bin/hal0-flmctl"
        info "wrote ${LIB_DIR}/bin/hal0-flmctl"
    else
        warn "${FLMCTL_SRC} not found — FLM CLI seam helper not installed"
    fi

    if [[ "${DEV_MODE}" -eq 0 ]]; then
        FLMCTL_SUDOERS_SRC="${REPO_ROOT}/packaging/sudoers/hal0-flmctl"
        FLMCTL_SUDOERS_DST="/etc/sudoers.d/hal0-flmctl"
        if [[ -f "${FLMCTL_SUDOERS_SRC}" ]]; then
            if visudo -cf "${FLMCTL_SUDOERS_SRC}" >/dev/null 2>&1; then
                install -m 0440 "${FLMCTL_SUDOERS_SRC}" "${FLMCTL_SUDOERS_DST}"
                info "wrote ${FLMCTL_SUDOERS_DST}"
            else
                warn "${FLMCTL_SUDOERS_SRC} failed visudo check — FLM CLI sudoers grant not installed"
            fi
        else
            warn "${FLMCTL_SUDOERS_SRC} not found — FLM CLI sudoers grant not installed"
        fi
    fi
else
    warn "${AGENT_UNIT_SRC} not found — hal0-agent@ template not installed"
fi

if [[ "${DEV_MODE}" -eq 0 ]]; then
    systemctl daemon-reload
    info "systemctl daemon-reload"

    # #1465: post-install assertion. Everything above installs the seams
    # best-effort *per file*; this proves the result end-to-end — wrapper
    # present + root:root 0755, sudoers drop-in present + root 0440, and
    # `sudo -n <seam> <probe>` actually working AS the hal0 user. Without it a
    # box whose grant silently failed to install still printed a success box
    # and still reported green from every `hal0 doctor` surface, while every
    # slot start and every update failed undiagnosably.
    preflight_seams "${LIB_DIR}/bin" /etc/sudoers.d \
        || die "privileged seam verification failed (see above) — fix the grants and re-run 'sudo bash install.sh'"
fi

# AppArmor preflight for podman on unconfined LXC (RATIFIED 2026-07-18,
# halo150 R4). A privileged LXC with `apparmor.profile: unconfined` cannot load
# podman's default AppArmor profile, so `podman run` dies with exit 243
# ("install profile containers-default apparmor") and NO slot ever starts. The
# convergent fix writes `[containers] apparmor_profile="unconfined"` to
# /etc/containers/containers.conf and retries — detected from the podman SMOKE
# FAILURE (not OS/LXC sniffing), idempotent, unit-tested against recorded fakes
# (see src/hal0/agents/containers_apparmor.py).
#
# The same module carries a SECOND, independent remediation (#3234): on an
# UNPRIVILEGED LXC (a nested AppArmor policy namespace, `.ns_level` > 0) the
# guest's own `flags=(unconfined)` profiles for podman/crun/buildah/runc/
# rootlesskit/slirp4netns deny every podman `socket()`, which the containers.conf
# fix cannot help. It disables those profiles, retries once, and rolls them back
# if the retry still fails. The denial reproduced on a Proxmox VE host running
# the 7.0 kernel and not on a 6.8 kernel, so it is detected from the smoke
# failure and the namespace level, never from the OS or kernel version. This
# re-check exits non-zero (3) when that remediation ran but did not resolve it.
#
# #1563: this used to be the ONLY place this fix ran — long after
# `preflight_container_runtime` (line ~338, required mode) had already
# hard-`die()`d on the exact same failure, making this dead code on the
# platform shape it exists for. `_container_runtime_gate` in
# installer/lib/preflight.sh now runs the same remediation (as a bare script,
# since the venv/hal0 package don't exist yet at that earlier point) and
# retries before failing, so this block is reached only once podman already
# works. It stays as a defensive, idempotent no-op re-check via the FHS venv
# — e.g. if `install.sh` is ever invoked with the early gate skipped/patched
# out, or a future non-install caller reaches this point with a still-broken
# profile.
if [[ "${DEV_MODE}" -eq 0 && "${NO_START}" -eq 0 ]] && command -v podman >/dev/null 2>&1 \
    && [[ -x "${VENV_DIR}/bin/python" ]]; then
    if "${VENV_DIR}/bin/python" -I -m hal0.agents.containers_apparmor; then
        :
    else
        warn "podman apparmor preflight could not resolve the profile-load failure — slots may not start; see the detail above"
    fi
fi

# Kick off a background pull of the OpenWebUI image so the unit start
# below isn't blocked by a multi-hundred-MB download on first install.
# The unit also has ExecStartPre=podman pull (idempotent), so a missed
# background pull never breaks correctness — only first-boot latency.
if [[ "${DEV_MODE}" -eq 0 && "${NO_START}" -eq 0 ]] && command -v podman >/dev/null 2>&1; then
    # Background the actual pull (with retry/backoff — lib/pull-retry.sh —
    # so a single transient registry blip doesn't waste the warm-cache
    # attempt entirely), but spin briefly so the user sees we kicked it
    # off. The hal0-openwebui unit also has ExecStartPre=podman pull
    # (idempotent), so missing this background pull only costs first-boot
    # latency, not correctness.
    # The disowned pull can outlive the install, so it drops the install
    # log fd (#2407) and its stdout/stderr (the tee pipes) on the way out.
    (
        if [[ -n "${HAL0_INSTALL_LOG_FD:-}" ]]; then
            exec {HAL0_INSTALL_LOG_FD}>&-
        fi
        hal0_pull_with_retry podman "${OPENWEBUI_IMAGE}" || true
    ) >/dev/null 2>&1 &
    disown
    ui_spinner_run "Pulling ${OPENWEBUI_IMAGE} in background" sleep 3
fi

ui_step "Container slot seeds" "~1-2s"

# ── Container slot seeds (A10) ────────────────────────────────────────────
# Pre-populate /etc/hal0/slots/{flm,tts,rerank,memory,img,agent,brain,…}.toml
# if absent (the loop below is the single source of truth). Idempotent: never
# overwrite an operator-edited file. Each slot is seeded unconditionally so
# the dashboard can show its tile on any hal0 install; each gates on its own
# runtime validation at load time. runtime=container + profile=<X> routes
# to ContainerProvider (podman).
#
# Single source of truth: seeds are COPIED from the repo tree
# (installer/etc-hal0/slots/<name>.toml — same files the schema tests
# validate), never duplicated inline. Present in every install flow:
# the release tarball ships the whole installer/ dir (release.yml
# `cp -a installer "${STAGE}/"`), git checkouts carry it, and the prod
# rsync to ${PREFIX} (which REPO_ROOT is re-pointed at) has no exclude
# that touches installer/.
#
# ORDERING IS LOAD-BEARING (v1.0). This loop MUST run BEFORE the first-run
# scaffold pass below. It used to run after it (v0.9.8 install.sh:1249 ran
# `hal0 setup --auto` at :1249 and reached this loop only at :1487), and the
# two then fought: the scaffold wrote a generic model-less `agent`/`brain`
# toml — `_build_slot_cfg`, which in v0.9.8 also stamped `enabled = false` —
# and this loop's `[[ -f ]]` guard then said "exists — left alone" and
# silently discarded the CURATED seeds: agent.toml never got its curated
# profile, and brain.toml kept the scaffold's derived one. The seeds
# themselves no longer pin a `[model].default` at all: the brain's is stamped
# by the installer only once the bytes land (installer/etc-hal0/slots/
# brain.toml, "WHO SETS [model].default"), so a missing default is no longer
# part of what this ordering protects.
#
# Seeding first inverts it correctly with no special case —
# `build_auto_selections` already skips any slot whose config exists
# (`existing_slots`, setup_command.py), so the scaffold pass sees the
# curated files and leaves them alone, while still scaffolding the slots
# that have NO static seed (e.g. `vision`).
# slot_name_exists — "does a slot with this NAME already exist, in ANY keying
# layout?". The obvious `[[ -f "${ETC_DIR}/slots/<name>.toml" ]]` test is only
# correct on a NAME-keyed box. After `hal0 slot migrate-id-keying` the same slot
# lives at `<id>.toml` carrying `name = "<name>"`, so the filename test misses it
# and the seed loop below re-seeds all ten curated names as name-keyed
# DUPLICATES of slots that already exist (#1421/#1422). That chains: duplicate
# `GET /api/slots` rows, and then `migrate_slot_id_keying` — which walks
# `sorted(glob("*.toml"))`, skips `<id>.toml` as already-migrated, and later
# reaches the stale `<name>.toml` — rewrites the LIVE `<id>.toml` from the seed
# content. A configured slot silently reverts to a seed.
#
# Cheap, layout-agnostic answer: filename first, then the `name =` field of
# every slot TOML in the directory.
slot_name_exists() {
    local want="$1" dir="${ETC_DIR}/slots" f
    [[ -f "${dir}/${want}.toml" ]] && return 0
    [[ -d "${dir}" ]] || return 1
    for f in "${dir}"/*.toml; do
        [[ -f "${f}" ]] || continue
        if grep -qE "^[[:space:]]*name[[:space:]]*=[[:space:]]*[\"']${want}[\"'][[:space:]]*\$" "${f}"; then
            return 0
        fi
    done
    return 1
}

# slot_seed_tombstoned — mirrors hal0.install.static_seeds.read_seed_tombstones:
# `hal0 slot delete <name>` on a STATIC_SEED_SLOTS member writes its name into
# ${ETC_DIR}/slots/.seed-tombstones (one name per line, SlotManager.delete →
# add_seed_tombstone). #1631's contract is that this file records a
# deliberate operator DELETION and seeding must honour it instead of
# resurrecting the slot. Only the Python boot-time closer
# (hal0.install.static_seeds.seed_static_slots) checked it — this bash loop
# gated on slot_name_exists alone, so `sudo bash install.sh` (the documented
# repair/upgrade-in-place path, updater.py / privileged.py) silently undid a
# deliberate deletion on every re-run. #1650.
slot_seed_tombstoned() {
    local want="$1" f="${ETC_DIR}/slots/.seed-tombstones"
    [[ -f "${f}" ]] || return 1
    grep -qxF "${want}" "${f}"
}

SEEDED_NEW_SLOTS=()
SEEDED_EXISTING_SLOTS=0
for seed_slot in flm tts rerank memory img agent brain qwen3tts coder embed; do
    SLOT_TOML="${ETC_DIR}/slots/${seed_slot}.toml"
    SLOT_SRC="${REPO_ROOT}/installer/etc-hal0/slots/${seed_slot}.toml"
    if slot_seed_tombstoned "${seed_slot}"; then
        info "${seed_slot} slot: deliberately deleted (tombstoned) — left alone"
        SEEDED_EXISTING_SLOTS=$((SEEDED_EXISTING_SLOTS + 1))
    elif slot_name_exists "${seed_slot}"; then
        info "${seed_slot} slot: already present — left alone"
        SEEDED_EXISTING_SLOTS=$((SEEDED_EXISTING_SLOTS + 1))
    else
        [[ -f "${SLOT_SRC}" ]] \
            || die "installer bundle incomplete: ${SLOT_SRC} missing (installer/etc-hal0/ should ship with every release tree)"
        mkdir -p "${ETC_DIR}/slots"
        cp "${SLOT_SRC}" "${SLOT_TOML}"
        chmod 0644 "${SLOT_TOML}"
        info "seeded ${seed_slot} slot → ${SLOT_TOML}"
        SEEDED_NEW_SLOTS+=("${seed_slot}")
    fi
done

# ── Seed device derivation (#2023) ───────────────────────────────────────
# The loop above copies VERBATIM on purpose (curated profiles/ports must land
# byte-for-byte), but every llama.cpp seed ships device = "gpu-rocm" — the
# reference platform. On a box without /dev/kfd the load-time gate
# (_gpu.require_kfd_for_gpu_slot) refuses that device by name, so a fresh
# kfd-less install shipped ZERO loadable LLM slots and the autoload:true
# brain anchor sat in state=error from t=0 — while the preflight above
# printed "LLM slots will use the Vulkan lane". Route the freshly copied
# seeds through the SAME derivation `hal0 setup --auto` uses
# (hal0.install.profile_derive.derive_device): usable kfd keeps gpu-rocm
# (operator ruling — ROCm stays the default where the compute node works),
# a render-node box with a Vulkan-capable runner image derives gpu-vulkan,
# a no-GPU box derives cpu. Non-llama seeds (flm/tts/img/qwen3tts) have
# their own device logic and stay verbatim; slots that already existed (or
# are tombstoned) never entered SEEDED_NEW_SLOTS and are never touched.
# Must run BEFORE `hal0 setup --auto` below: setup treats an existing slot
# file as operator intent and will never relabel it. Fail-soft: a failed
# derivation keeps the shipped labels (the load-time refusal is loud and
# names its remedy) and never fails the install.
if (( ${#SEEDED_NEW_SLOTS[@]} > 0 )); then
    if ! "${VENV_DIR}/bin/python" -I -m hal0.install.static_seeds \
            --slots-dir "${ETC_DIR}/slots" "${SEEDED_NEW_SLOTS[@]}"; then
        warn "seed device derivation failed — freshly seeded slots keep their shipped device labels;"
        warn "  on a box without /dev/kfd fix per slot with: hal0 slot edit <slot> --hardware vulkan (or cpu)"
    fi
fi

# EXPECTED, NOT A BUG: the loop above closes gaps, so upgrading a box that
# predates a curated slot ADDS it (for example `memory`, added after the
# original seed set). A parallel boot-time closer does the same thing —
# hal0.install.static_seeds.seed_static_slots, wired into hal0-api startup — so
# the slot also appears after a plain service restart with no installer run.
# Called out explicitly here so an upgrade test does not misreport a new tile on
# the dashboard as a regression.
if (( SEEDED_EXISTING_SLOTS > 0 )) && (( ${#SEEDED_NEW_SLOTS[@]} > 0 )); then
    info "note: ${#SEEDED_NEW_SLOTS[@]} curated slot(s) added to this existing install: $(IFS=' '; printf '%s' "${SEEDED_NEW_SLOTS[*]}")"
    info "      that is intentional gap-closing (this release ships slots your install predates),"
    info "      not a stray slot — each stays inert until you bind a model to it."
fi

ui_step "Hardware probe" "~10-30s"

if [[ "${HAL0_SKIP_SETUP:-0}" == "1" || "${HAL0_NO_PROBE:-0}" == "1" ]]; then
    info "Skipping first-run seeding (HAL0_SKIP_SETUP/HAL0_NO_PROBE set)."
else
    info "First-run seeding (sentinel + wiring + the capability slots the curated seeds above don't cover; no model picks, no downloads)"
    # `hal0 setup` is an INTERNAL entry point (hidden from `hal0 --help`) that
    # this installer drives — there is no user-facing first-run wizard in v1.0.
    #
    # --auto: non-interactive first-run seeding. It scaffolds the capability +
    # NPU slot STRUCTURE (chat/embed/rerank/stt/tts/vision, device+profile+port)
    # with NO model picks — every slot's model is left unset for the operator to
    # choose later in the dashboard. Pick-free: slots yes, models no. It skips
    # every slot the curated seed loop above already wrote (see the ordering
    # note there). --no-pull keeps the path download-free regardless (redundant
    # with modelless scaffolds, but belt-and-suspenders). --no-extensions:
    # OpenWebUI + Hermes are installed by the dedicated stages below, not here.
    # (Pass --no-slots to seed truly zero slots instead.)
    # Build argv as an array so --storage-dir and its value stay TWO separate
    # tokens. The old `${MODELS_DIR:+--storage-dir "${MODELS_DIR}"}` collapsed
    # into a single arg ("--storage-dir /mnt/ai-models") that typer rejected
    # with "No such option", silently skipping --auto seeding on --models-dir
    # installs.
    _setup_args=(--auto --no-pull --no-extensions)
    [[ -n "${MODELS_DIR}" ]] && _setup_args+=(--storage-dir "${MODELS_DIR}")
    "${HAL0_BIN}" setup "${_setup_args[@]}" \
        || warn "first-run seeding failed — slots can still be created from the dashboard; see the output above"
fi

# ── Components: interactive checklist ──
# A fresh interactive install asks which optional components to lay down. Every
# answer only exports the same env knobs the --no-* flags set (and the gates
# further down already honour); there is no separate gate logic downstream
# except the Pi gate. Never shown on --dev, --no-start, an upgrade, a non-TTY,
# HAL0_NONINTERACTIVE=1, or when any component flag was given.
#
# Rows whose prerequisite is missing are passed greyed with a reason and count
# as off. COMPONENT_STATES (id -> selected | skipped | unavailable:<reason>) is
# filled from the effective environment on EVERY run, gated or not, so the
# install summary has a record on headless runs too.
declare -A COMPONENT_STATES=()
declare -A _cp_unavail=()
# HAL0_SKIP_SETUP=1 skips the brain pull and the starter image models whatever
# the rows say, so those two rows are unavailable, not a tickable false promise.
_cp_setup_reason=""
[[ "${HAL0_SKIP_SETUP:-0}" == "1" ]] && _cp_setup_reason="HAL0_SKIP_SETUP=1"
if [[ "${DEV_MODE}" -eq 0 && "${NO_START}" -eq 0 && "${IS_UPGRADE}" -eq 0 \
      && "${COMPONENT_FLAG_GIVEN}" -eq 0 ]] && _interactive; then
    _cp_owui_reason=""
    if ! { command -v podman >/dev/null 2>&1 && podman info >/dev/null 2>&1; }; then
        _cp_owui_reason="needs podman"
    fi
    _cp_img_reason=""
    _cp_img_plan="$("${VENV_DIR}/bin/python" -I -m hal0.install.image_models --plan 2>/dev/null || true)"
    if [[ -z "${_cp_img_plan}" ]]; then
        _cp_img_reason="image models cannot be planned on this box"
    elif [[ "${_cp_img_plan%%$'\t'*}" == "none" ]]; then
        _cp_img_reason="${_cp_img_plan#none}"
        _cp_img_reason="${_cp_img_reason#$'\t'}"
        _cp_img_reason="${_cp_img_reason%%$'\n'*}"
        [[ -n "${_cp_img_reason}" ]] || _cp_img_reason="image models cannot be planned on this box"
    fi
    [[ -n "${_cp_setup_reason}" ]] && _cp_img_reason="${_cp_setup_reason}"
    _cp_pi_reason=""
    # pi already on the box needs no npm; only a fresh install does.
    if ! command -v pi >/dev/null 2>&1 && ! command -v npm >/dev/null 2>&1; then
        _cp_pi_reason="needs npm (Node.js)"
    fi

    # Row defaults follow knobs already set in the environment, so the operator
    # is never shown "on" for something that will not install.
    _cp_d_owui=on; [[ "${HAL0_SKIP_OPENWEBUI:-0}" == 1 ]] && _cp_d_owui=off
    _cp_d_img=on; [[ "${HAL0_IMAGE_MODELS:-}" == none || "${HAL0_IMAGE_MODELS:-}" == 0 ]] && _cp_d_img=off
    _cp_d_hermes=on; [[ "${HAL0_SKIP_HERMES:-0}" == 1 ]] && _cp_d_hermes=off
    _cp_d_pi=off; [[ "${HAL0_INSTALL_PI:-0}" == 1 && "${HAL0_SKIP_PI:-0}" != 1 ]] && _cp_d_pi=on
    _cp_d_hind=on; [[ "${HAL0_SKIP_HINDSIGHT:-0}" == 1 ]] && _cp_d_hind=off
    _cp_d_brain=on; [[ "${HAL0_SKIP_BRAIN_MODEL:-0}" == 1 ]] && _cp_d_brain=off
    _cp_rows=(
        "openwebui"$'\t'"Open WebUI"$'\t'"chat UI, podman container"$'\t'"${_cp_d_owui}"$'\t'"${_cp_owui_reason}"
        "comfyui"$'\t'"ComfyUI"$'\t'"image/video generation, starter models"$'\t'"${_cp_d_img}"$'\t'"${_cp_img_reason}"
        "hermes"$'\t'"Hermes agent"$'\t'"venv + config + gateway; brings the Operator Board and MCP wiring"$'\t'"${_cp_d_hermes}"$'\t'
        "pi"$'\t'"Pi agent"$'\t'"terminal coding agent (CLI/TUI)"$'\t'"${_cp_d_pi}"$'\t'"${_cp_pi_reason}"
        "hindsight"$'\t'"Hindsight memory"$'\t'"hindsight-api unit, Memory tab, Hermes memory bank"$'\t'"${_cp_d_hind}"$'\t'"${HINDSIGHT_UNAVAILABLE_REASON}"
        "brain"$'\t'"Brain model"$'\t'"~1-3 GB pull; steward chat and tools"$'\t'"${_cp_d_brain}"$'\t'"${_cp_setup_reason}"
    )
    declare -A _cp_res=()
    ui_component_picker _cp_rows _cp_res
    # The answer on screen wins over a knob already in the environment: a row
    # ticked on clears the skip knob that would otherwise still skip it.
    if [[ "${_cp_res[openwebui]:-on}" == "on" ]]; then unset HAL0_SKIP_OPENWEBUI; else export HAL0_SKIP_OPENWEBUI=1; fi
    if [[ "${_cp_res[comfyui]:-on}" == "on" ]]; then
        [[ "${HAL0_IMAGE_MODELS:-}" == none || "${HAL0_IMAGE_MODELS:-}" == 0 ]] && unset HAL0_IMAGE_MODELS
    else
        export HAL0_IMAGE_MODELS=none
    fi
    if [[ "${_cp_res[hermes]:-on}" == "on" ]]; then unset HAL0_SKIP_HERMES; else export HAL0_SKIP_HERMES=1; fi
    if [[ "${_cp_res[pi]:-off}" == "on" ]]; then
        unset HAL0_SKIP_PI
        export HAL0_INSTALL_PI=1
    else
        export HAL0_SKIP_PI=1
    fi
    if [[ "${_cp_res[hindsight]:-on}" == "on" ]]; then unset HAL0_SKIP_HINDSIGHT; else export HAL0_SKIP_HINDSIGHT=1; fi
    if [[ "${_cp_res[brain]:-on}" == "on" ]]; then unset HAL0_SKIP_BRAIN_MODEL; else export HAL0_SKIP_BRAIN_MODEL=1; fi
    info "Components: openwebui ${_cp_res[openwebui]:-on}, comfyui ${_cp_res[comfyui]:-on}, hermes ${_cp_res[hermes]:-on}, pi ${_cp_res[pi]:-off}, hindsight ${_cp_res[hindsight]:-on}, brain ${_cp_res[brain]:-on}"
    _cp_reasons=(
        "openwebui=${_cp_owui_reason}" "comfyui=${_cp_img_reason}"
        "pi=${_cp_pi_reason}" "hindsight=${HINDSIGHT_UNAVAILABLE_REASON}"
        "brain=${_cp_setup_reason}"
    )
    for _cp_kv in "${_cp_reasons[@]}"; do
        [[ "${_cp_res[${_cp_kv%%=*}]:-}" == "unavailable" ]] && _cp_unavail["${_cp_kv%%=*}"]="${_cp_kv#*=}"
    done
    unset _cp_d_owui _cp_d_img _cp_d_hermes _cp_d_pi _cp_d_hind _cp_d_brain
    unset _cp_owui_reason _cp_img_reason _cp_img_plan _cp_pi_reason _cp_rows _cp_res _cp_reasons _cp_kv
fi
_cp_state() {  # _cp_state ID SKIPPED(0|1): unavailable beats skipped beats selected
    if [[ -n "${_cp_unavail[$1]:-}" ]]; then
        COMPONENT_STATES["$1"]="unavailable:${_cp_unavail[$1]}"
    elif [[ "$2" == "1" ]]; then
        COMPONENT_STATES["$1"]="skipped"
    else
        COMPONENT_STATES["$1"]="selected"
    fi
}
# A box that cannot run Hindsight is "unavailable", not merely skipped, even on
# a headless run where the picker never computed the reason.
[[ -n "${HINDSIGHT_UNAVAILABLE_REASON}" ]] && _cp_unavail[hindsight]="${HINDSIGHT_UNAVAILABLE_REASON}"
# Likewise HAL0_SKIP_SETUP=1 on a headless run.
if [[ -n "${_cp_setup_reason}" ]]; then
    _cp_unavail[brain]="${_cp_setup_reason}"
    _cp_unavail[comfyui]="${_cp_setup_reason}"
fi
_cp_state openwebui "$([[ "${HAL0_SKIP_OPENWEBUI:-0}" == 1 ]] && echo 1 || echo 0)"
_cp_state comfyui "$([[ "${HAL0_IMAGE_MODELS:-}" == none || "${HAL0_IMAGE_MODELS:-}" == 0 ]] && echo 1 || echo 0)"
_cp_state hermes "$([[ "${HAL0_SKIP_HERMES:-0}" == 1 ]] && echo 1 || echo 0)"
# pi already on the box counts as selected: it is not left out, whatever the knobs say.
_cp_state pi "$({ command -v pi >/dev/null 2>&1 || [[ "${HAL0_INSTALL_PI:-0}" == 1 && "${HAL0_SKIP_PI:-0}" != 1 ]]; } && echo 0 || echo 1)"
_cp_state hindsight "$([[ "${HAL0_SKIP_HINDSIGHT:-0}" == 1 ]] && echo 1 || echo 0)"
_cp_state brain "$([[ "${HAL0_SKIP_BRAIN_MODEL:-0}" == 1 ]] && echo 1 || echo 0)"
unset -f _cp_state
unset _cp_unavail _cp_setup_reason

# ── Hermes terminal tool: explicit opt-in, DEFAULTS OFF ─────────────────────
# The bundled agent can be given a terminal tool. Its only viable backend on
# this box is `local`, which runs commands as the hal0 service user — and that
# user is root-equivalent here (rootful podman + the hal0-systemctl /
# hal0-agentenv sudo wrappers). The agent also reads untrusted content (web
# pages, stored memories, MCP output), so this is asked out loud instead of
# being switched on silently.
#
# Non-interactive / piped / CI installs never reach this prompt and therefore
# default OFF. HAL0_HERMES_TERMINAL=1 in the environment is the unattended
# opt-in; the value is exported so `hal0 agent install hermes` (and the
# privilege-dropped provisioning under it) sees the same answer.
#
# Not asked on an upgrade (the hermes venv already exists): that box already
# has a recorded answer, and the provisioner preserves it. Re-asking would let
# a distracted Enter silently disable a working agent.
#
# Also not asked when this run will not provision Hermes at all (--dev,
# --no-start — the provisioning block lives inside the service-start branch —
# or HAL0_SKIP_HERMES=1): the answer lives only in this shell's environment, so
# asking for consent we would then drop on the floor is worse than not asking —
# the operator answers again on the deferred `hal0 agent install hermes
# --terminal-tool`.
_ht_answer=""
if [[ -z "${HAL0_HERMES_TERMINAL:-}" ]] \
   && [[ "${DEV_MODE}" -eq 0 ]] \
   && [[ "${NO_START}" -eq 0 ]] \
   && [[ "${HAL0_SKIP_HERMES:-0}" -ne 1 ]] \
   && [[ ! -x /var/lib/hal0/venvs/hermes/bin/hermes ]] \
   && _interactive; then
    printf '\n' >/dev/tty 2>/dev/null || true
    info "Hermes can be given a terminal tool. If you enable it, the agent will be able to run"
    info "commands as the hal0 user on this box — that user is root-equivalent here, so this"
    info "effectively gives the agent full control of the machine, including anything it is"
    info "talked into running by a web page or a stored memory. There is no sandboxed option:"
    info "the bundled host-management skills (hal0-service-management, hal0-bench, hal0-tune)"
    info "need the real host, so a container would break them by design."
    info "Leave it off unless you want that; you can turn it on later with"
    info "  hal0 agent install hermes --terminal-tool"
    _tty_read _ht_answer "Enable Hermes' terminal tool (run commands as a root-equivalent user)? [y/N]" "N"
    if [[ "${_ht_answer}" =~ ^[Yy]([Ee][Ss])?$ ]]; then
        export HAL0_HERMES_TERMINAL=1
        warn "Hermes terminal tool ENABLED at your request — the agent can run root-equivalent commands."
    else
        export HAL0_HERMES_TERMINAL=0
        info "Hermes terminal tool disabled (default)."
    fi
    unset _ht_answer
elif [[ -n "${HAL0_HERMES_TERMINAL:-}" ]]; then
    export HAL0_HERMES_TERMINAL
    info "Hermes terminal tool: taken from the environment (HAL0_HERMES_TERMINAL=${HAL0_HERMES_TERMINAL})"
fi
# ── hal0 brain model (v1.0) ─────────────────────────────────────────────────
# The brain is the platform steward: the dashboard's sidebar chat targets the
# virtual model `hal0/brain`, so unlike every other slot it must WORK out of
# the box rather than ship as a grey model-less tile. Pull its weights here.
#
# The `enabled` sweep immediately above is a PREREQUISITE, not a neighbour:
# binding a model into a slot that still carries a stale `enabled = false` is
# undone by the next sweep, whether that is the one in this script or the one
# hal0-api runs at every boot (#2131).
#
# Fail-soft by construction (ruling: never hard-fail an install over an
# optional model pull) — no network, no disk, an unsupported device or a
# missing venv all end in a warning and a model-less brain slot, exactly like
# the absent-HF_TOKEN posture above. The heredoc mirrors the three updater
# migrations below: bare invocation, `|| warn`, never `set -e`-fatal.
#
# HAL0_SKIP_BRAIN_MODEL=1 skips it entirely; HAL0_BRAIN_MODEL=<curated-id>
# forces a specific variant instead of the default (lfm2.5-2.6b — 2.87 GB,
# plain GGUF, every runner class; hal0-brain-sft-f16 is the override).
#
# The AGENT anchor offer below shares this step (no extra ui_step banner, so
# UI_STEP_TOTAL is unchanged) because it is the second half of one story: the
# brain pull makes the steward work out of the box (chat AND native tool
# calls); the agent pull adds the bigger fallback tool-caller.
ui_step "Steward + agent models" "~1-5 min (model download; size varies)"

if [[ "${DEV_MODE}" -eq 1 ]]; then
    info "dev mode — skipping the brain model pull (no system writes)"
elif [[ "${HAL0_SKIP_BRAIN_MODEL:-0}" == "1" || "${HAL0_SKIP_SETUP:-0}" == "1" ]]; then
    info "Skipping the brain model pull (HAL0_SKIP_BRAIN_MODEL/HAL0_SKIP_SETUP set). Pull one later with 'hal0 model pull <id>' or from the dashboard."
else
    HF_TOKEN="${HF_TOKEN_VAL}" HAL0_BRAIN_MODEL="${HAL0_BRAIN_MODEL:-}" \
        "${VENV_DIR}/bin/python" -I -m hal0.install.brain_model \
        || warn "brain model pull did not complete — the brain slot stays model-less and the install continues; retry later with 'hal0 model pull <id>' or from the dashboard"
fi

# ── agent anchor model — OPT-IN, size disclosed, default SKIP ───────────────
# The brain models are NATIVE
# tool-callers — the steward executes its own calls on the brain slot
# (installer/etc-hal0/slots/brain.toml, verified live on the SFT quants and
# the MiniCPM5 base). The `[brain_chat] tool_model` reroute, code default
# "hal0/agent" (src/hal0/config/schema.py), remains as the FALLBACK: it
# catches artefact rounds and covers older runner images or off-dialect
# models. agent.toml still ships model-less on purpose (#1369: model-presence
# is the activation signal), so on a fresh box that fallback has no live
# target — and a bound agent model is also simply a much bigger tool-caller
# than the ~1B brain.
#
# That is what this offer provides — and the shape of the offer is the whole
# point. Unlike the brain pull (unconditional, ~1-3 GB) the anchor is ~18.5 GB,
# so:
#
#   * it is ASKED, never assumed, and the exact GB figure is printed first;
#   * the default answer is NO (bare Enter skips);
#   * it sits behind `_interactive`, so `curl | bash`, a tty-less ssh install
#     and HAL0_NONINTERACTIVE=1 all skip WITHOUT BLOCKING — a prompt that can
#     hang CI is a broken install;
#   * declining, skipping, or failing all leave the slot model-less, print
#     what that costs, and let the install SUCCEED (ruling 7).
#
# The size string comes from `python -m hal0.install.agent_model --plan`, which
# reads it off the curated row. Bash never hardcodes a GB number, so the figure
# the operator consents to is the figure that gets downloaded.
#
# HAL0_PULL_AGENT_MODEL=1 opts in unattended (automation that wants the bytes);
# =0 forces the skip even on a terminal. HAL0_AGENT_MODEL=<curated-id> forces a
# specific rung of the ladder instead of the hardware-derived pick.
_agent_plan=""
_agent_id=""
_agent_desc=""
_agent_answer=""
_agent_wanted=0

if [[ "${DEV_MODE}" -eq 1 ]]; then
    :  # dev mode writes nothing to the system store — no offer, no notice
elif [[ "${HAL0_SKIP_SETUP:-0}" == "1" || "${HAL0_PULL_AGENT_MODEL:-}" == "0" ]]; then
    info "Skipping the agent model (HAL0_SKIP_SETUP/HAL0_PULL_AGENT_MODEL=0 set)."
    info "The brain steward chats and calls tools on its own; an agent model is the optional bigger tool-caller behind the [brain_chat] tool_model fallback (default hal0/agent)."
else
    # `|| true`: a plan that cannot be computed is simply no offer. Never fatal.
    _agent_plan="$(HAL0_AGENT_MODEL="${HAL0_AGENT_MODEL:-}" \
        "${VENV_DIR}/bin/python" -I -m hal0.install.agent_model --plan 2>/dev/null || true)"
    _agent_plan="${_agent_plan%%$'\n'*}"
    if [[ -z "${_agent_plan}" || "${_agent_plan}" != *$'\t'* ]]; then
        # Floor comes from the curated ladder itself (`--floor` reads the
        # smallest rung's vram_gb_min — catalogue only, no hardware probe), so
        # this notice can't drift from `_smallest_rung_gb()` the way a bash
        # literal would. `|| true` + regex guard: a broken venv still prints
        # a sane fallback instead of aborting under `set -euo pipefail`.
        _agent_floor="$("${VENV_DIR}/bin/python" -I -m hal0.install.agent_model --floor 2>/dev/null || true)"
        [[ "${_agent_floor}" =~ ^[0-9]+$ ]] || _agent_floor=15
        info "No agent model fits this box (a ROCm/Vulkan device and ~${_agent_floor} GB of pool are the floor) — not offering one."
    else
        _agent_id="${_agent_plan%%$'\t'*}"
        _agent_desc="${_agent_plan#*$'\t'}"
        if [[ "${HAL0_PULL_AGENT_MODEL:-}" == "1" ]]; then
            info "Agent model opt-in via HAL0_PULL_AGENT_MODEL=1: ${_agent_desc}"
            _agent_wanted=1
        elif _interactive; then
            printf '\n' >/dev/tty 2>/dev/null || true
            info "The brain steward chats and calls tools on its own. An agent model adds a bigger tool-caller and gives the [brain_chat] tool_model fallback (default hal0/agent) a live target."
            info "Optional download: ${_agent_desc}"
            _tty_read _agent_answer "Download the agent model now? [y/N]" "n"
            case "${_agent_answer}" in
                [Yy]|[Yy][Ee][Ss]) _agent_wanted=1 ;;
                *) _agent_wanted=0 ;;
            esac
            unset _agent_answer
        else
            info "Non-interactive install — not pulling the ${_agent_desc%% —*} agent model (set HAL0_PULL_AGENT_MODEL=1 to opt in)."
        fi
    fi

    if [[ "${_agent_wanted}" -eq 1 ]]; then
        if HF_TOKEN="${HF_TOKEN_VAL}" HAL0_AGENT_MODEL="${_agent_id}" \
            "${VENV_DIR}/bin/python" -I -m hal0.install.agent_model; then
            :
        else
            warn "agent model pull did not complete — the agent slot stays model-less and the install continues"
            _agent_wanted=0
        fi
    fi
    if [[ "${_agent_wanted}" -ne 1 ]]; then
        info "The brain steward keeps chatting and calling tools on its own; the [brain_chat] tool_model fallback (default hal0/agent) just has no live target until an agent model is bound."
        info "Bind one from the dashboard, or 'hal0 model pull <id> && hal0 slot load agent --model <id>', whenever you like."
    fi
fi

# ── starter image models — OPT-IN, RAM-aware, default SKIP ──────────────────
# Image generation works the moment a catalog model is on disk and selected, but
# the models are large, so — like the agent anchor above — this is ASKED, never
# assumed:
#
#   * the menu is the catalog models the API can render, with the one that suits
#     this box's memory marked [recommended]; any of them can be picked instead;
#   * the default answer is NONE (bare Enter skips);
#   * it sits behind `_interactive`, so `curl | bash`, a tty-less ssh install and
#     HAL0_NONINTERACTIVE=1 all skip WITHOUT BLOCKING;
#   * a failed download warns and the install continues.
#
# Every menu line, size included, comes from
# `python -m hal0.install.image_models --plan`, and every answer is validated by
# `--resolve`: bash never hardcodes a figure or parses the grammar itself.
#
# HAL0_IMAGE_MODELS opts in unattended: `recommended`, or catalog ids / menu
# numbers separated by commas or spaces. `none` or `0` forces the skip even on a
# terminal. --no-start skips the step: it starts the img slot. The first model
# that lands becomes the image-generation model, and
# Open WebUI's environment is re-rendered for it (a running Open WebUI restarts;
# a skipped or stopped one stays down).
_img_plan=""
_img_answer=""
_img_ids=""
_img_rc=0
_img_n=0
_img_list=()

if [[ "${DEV_MODE}" -eq 1 ]]; then
    :  # dev mode writes nothing to the system store — no offer, no notice
elif [[ "${HAL0_SKIP_SETUP:-0}" == "1" || "${HAL0_IMAGE_MODELS:-}" == "none" || "${HAL0_IMAGE_MODELS:-}" == "0" ]]; then
    info "Skipping the starter image models (HAL0_SKIP_SETUP/HAL0_IMAGE_MODELS set to skip). Install one later with 'hal0 comfyui models install <id>' or from the dashboard."
elif [[ "${NO_START}" -eq 1 ]]; then
    # The step starts the img slot (and pulls ComfyUI's runtime) once a model lands,
    # which --no-start promises not to do: skip the whole step, not just the start.
    info "Skipping the starter image models (--no-start). Install one later with 'hal0 comfyui models install <id>' or from the dashboard."
else
    # `|| true`: a plan that cannot be computed is simply no offer. Never fatal.
    _img_plan="$("${VENV_DIR}/bin/python" -I -m hal0.install.image_models --plan 2>/dev/null || true)"
    if [[ -z "${_img_plan}" ]]; then
        info "Starter image models are not offered (the plan could not be computed on this box)."
    elif [[ "${_img_plan}" == none$'\t'* ]]; then
        info "Starter image models are not offered: ${_img_plan#none$'\t'}"
    elif [[ -n "${HAL0_IMAGE_MODELS:-}" ]]; then
        info "Image models via HAL0_IMAGE_MODELS=${HAL0_IMAGE_MODELS}"
        if ! _img_ids="$("${VENV_DIR}/bin/python" -I -m hal0.install.image_models --resolve "${HAL0_IMAGE_MODELS}")"; then
            warn "HAL0_IMAGE_MODELS=${HAL0_IMAGE_MODELS} did not resolve to any image model (see above) — none downloaded"
            _img_ids=""
        fi
    elif _interactive; then
        printf '\n' >/dev/tty 2>/dev/null || true
        info "Optional: download a starter image model so the img slot can generate images. The recommended pick suits this box's memory."
        while IFS=$'\t' read -r _img_id _img_desc _img_rec; do
            _img_n=$((_img_n + 1))
            if [[ "${_img_rec}" == "1" ]]; then
                info "  ${_img_n}) ${_img_id}: ${_img_desc} [recommended]"
            else
                info "  ${_img_n}) ${_img_id}: ${_img_desc}"
            fi
        done <<< "${_img_plan}"
        while :; do
            _tty_read _img_answer "Image models to download (numbers, 'recommended', or Enter to skip)" ""
            if [[ -z "${_img_answer}" ]]; then
                break
            fi
            # --resolve exits 2 for an answer it cannot resolve (ask again) and 1 for
            # an internal failure (asking again would not help: skip the step).
            _img_rc=0
            _img_ids="$("${VENV_DIR}/bin/python" -I -m hal0.install.image_models --resolve "${_img_answer}")" || _img_rc=$?
            if [[ "${_img_rc}" -eq 0 ]]; then
                break
            elif [[ "${_img_rc}" -eq 2 ]]; then
                warn "Not a valid choice (see above) — try again, or press Enter to skip."
            else
                warn "The image model step failed (see above) — skipping it; install a model later with 'hal0 comfyui models install <id>' or from the dashboard"
                _img_ids=""
                break
            fi
        done
    else
        info "Non-interactive install — no image model downloaded (set HAL0_IMAGE_MODELS=recommended to opt in)."
    fi

    if [[ -n "${_img_ids}" ]]; then
        read -r -a _img_list <<< "${_img_ids}"
        if HF_TOKEN="${HF_TOKEN_VAL}" "${VENV_DIR}/bin/python" -I -m hal0.install.image_models "${_img_list[@]}"; then
            :
        else
            warn "an image model download did not complete — the install continues; retry later with 'hal0 comfyui models install <id>' or from the dashboard"
        fi
    fi
fi

# ── NPU prerequisites (FastFlowLM) ─────────────────────────────────────────
# The npu container slot runs FLM inside the hal0-toolbox-flm image, but a
# HOST FLM install is still required for the device-sanity probe
# (`flm validate`) and model cache management. Three pieces:
#
#   1. libxrt-npu2 — the AMDXDNA NPU runtime the host `flm` binary
#      dlopen()s at start. Best-effort from the host's configured apt
#      sources (hal0 no longer adds a third-party apt source for it);
#      missing libxrt only degrades the host probe — the container image
#      bundles its own runtime.
#
#   2. FLM transitive runtime libs (libboost-program-options for CLI
#      parsing, libedit for the interactive prompt; FLM dropped ffmpeg and
#      fftw in 1.0). NOT hand-installed — the per-distro .deb (3.) declares the
#      exact versions for its release, and `apt-get install ./deb` pulls them
#      from the host's repos. (Hardcoding the ffmpeg6 SONAMEs was the old bug:
#      they don't exist on ffmpeg7/8 hosts like Ubuntu 25.10+/26.04.)
#
#   3. FastFlowLM .deb — pinned URL + SHA-256, fetched from upstream
#      releases. Verified BEFORE dpkg install; fail-soft if unreachable
#      (NPU-less hal0 still ships — FLM trio gates on `flm validate`).
#
# The step runs only when the NPU device node is present, or with HAL0_NPU_SETUP=on.
#
# Refs: ADR-0009 (FLM trio NPU packing).
ui_step "NPU prerequisites (FastFlowLM)" "~10-60s (apt hosts only)"

# Pinned FLM .deb — bump in lockstep with ADR-0009 and the flm runner
# image tag in manifest.json (both 1.0.14). NOTE (since 0.9.43):
# FLM rejects a CLI flag passed twice, so FLMProvider.container_spec must
# never repeat a mode flag (--asr/--embed) the model already implies.
FLM_DEB_VERSION="1.0.14"
# Upstream ships a SEPARATE .deb per distro, each built against that release's
# boost/libedit ABI: ubuntu24.04 (boost1.83), ubuntu25.10 + ubuntu26.04
# (boost1.90), and debian13. Pick the artefact matching THIS host so
# `apt-get install ./deb` resolves the .deb's boost/libedit/libxrt deps from the
# host's own repos — no hardcoded SONAME list, and newer Ubuntu is first-class.
# Since 1.0 FLM no longer links ffmpeg or fftw, and the 1.0.14 .deb needs
# libxrt2 >= 2.25.0 on ubuntu24.04/debian13 (the lemonade-team PPA below ships it).
# (Older installers pinned ONLY the ubuntu24.04 build and then had to SKIP host
# FastFlowLM on every ffmpeg>=7 distro — even though the matching build existed.)
# SHA-256 pinned per artefact, verified on download 2026-11-27; if upstream
# rebuilds under the same tag these drift — bump in lockstep with FLM_DEB_VERSION.
_flm_sha_for_suffix() {
    case "$1" in
        ubuntu24.04) echo "74762659f67ab622279512a8be7deb320325f03a389dec0b84aff787493f6592" ;;
        ubuntu25.10) echo "12990ea4a34e49cc85119ad3377d88a29a0ad2f6d126495b3e65b6e112639345" ;;
        ubuntu26.04) echo "169c249adb43cda0a520f9231eb55f79ca85cc130fb07c0816436d279a3a0624" ;;
        debian13)    echo "4dacc5edf41dcca18bdec0b73b8b8f4788cece20b4b49a9b7f49a6f4073eb951" ;;
    esac
}
# Resolve host distro -> .deb suffix. For Ubuntu, pick the HIGHEST shipped build
# whose version is <= the host's (sort -V), so a future 26.10/27.04 still uses
# the ffmpeg-newest ubuntu26.04 artefact rather than falling back to ffmpeg6.
# Empty suffix => no upstream build for this host (handled as an honest skip).
FLM_DEB_SUFFIX=""
case "$(distro_id)" in
    ubuntu)
        # `|| true`: _os_release_field returns 1 on a missing field, which would
        # abort under `set -e`; an empty version just falls through to no match.
        _flm_host_ver="$(_os_release_field VERSION_ID 2>/dev/null || true)"
        for _cand in 24.04 25.10 26.04; do
            if [[ "$(printf '%s\n%s\n' "${_cand}" "${_flm_host_ver:-0}" | sort -V | head -1)" == "${_cand}" ]]; then
                FLM_DEB_SUFFIX="ubuntu${_cand}"
            fi
        done
        ;;
    debian) FLM_DEB_SUFFIX="debian13" ;;
esac
FLM_DEB_SHA256="$(_flm_sha_for_suffix "${FLM_DEB_SUFFIX}")"
FLM_DEB_URL="https://github.com/ROCm/FastFlowLM/releases/download/v${FLM_DEB_VERSION}/fastflowlm_${FLM_DEB_VERSION}_${FLM_DEB_SUFFIX}_amd64.deb"

# Has this box an NPU? The same device node, with the same test override, that
# preflight_gpu (installer/lib/preflight.sh) looks for. In an LXC container or a
# box the node exists only when it was passed through, which is the test wanted.
# This comes before the dev-mode and no-apt branches: a box with no NPU is told
# that, not about Debian packages it does not need.
_npu_node="${HAL0_NPU_ACCEL_NODE:-/dev/accel/accel0}"
if [[ "${HAL0_NPU_SETUP:-auto}" == "off" ]]; then
    info "HAL0_NPU_SETUP=off — NPU software not installed; unset it and re-run the installer to install it later"
elif [[ "${HAL0_NPU_SETUP:-auto}" == "auto" && ! -e "${_npu_node}" ]]; then
    info "no NPU device (${_npu_node}), so the NPU software is not installed. If this box has an NPU, load its driver (amdxdna) or pass the device into this container, then re-run the installer; or set HAL0_NPU_SETUP=on."
elif [[ "${DEV_MODE}" -eq 1 ]]; then
    # Dev installs don't touch the host's apt or third-party package
    # sources — devs install once manually (see installer/README.md).
    # We still log what *would* have happened so the dev knows the gap
    # exists for production installs.
    info "dev mode — skipping NPU prereqs (libxrt-npu2 + per-distro FastFlowLM .deb v${FLM_DEB_VERSION} + its boost/libedit deps)"
    info "          install manually if exercising NPU paths: see installer/README.md"
elif ! command -v apt-get >/dev/null 2>&1; then
    # Non-Debian host (Fedora, Arch/CachyOS, openSUSE…). FastFlowLM upstream
    # ships Debian/Ubuntu .debs + a Windows .msi — there is no dnf/pacman/
    # zypper artefact and the libxrt-npu2 runtime is Debian-packaged too — so
    # the NPU prereqs genuinely can't be auto-installed here. This is an
    # upstream packaging limit, not a hal0 one: GPU (Vulkan/ROCm) and CPU
    # paths are fully supported on this distro; only the NPU/FLM trio waits
    # on a manual FastFlowLM install. Surface it honestly and keep going.
    warn "$(distro_pretty): skipping NPU prereqs — FastFlowLM ships Debian/Ubuntu .debs only (no dnf/pacman/zypper artefact upstream)"
    warn "  GPU (Vulkan/ROCm) + CPU paths work normally; NPU/FLM slots stay disabled until you install"
    warn "  FastFlowLM ${FLM_DEB_VERSION} manually (see installer/README.md). 'flm validate' gates the NPU trio."
else
    # -o DPkg::Lock::Timeout=120 on every apt-get call in this step (and the
    # hermes-prereqs.sh toolchain install later): this step and hermes
    # provisioning both run well after boot, when unattended-upgrades
    # commonly still holds the dpkg/apt-get lock (#1584) — poll for it up to
    # 2 minutes instead of dying on the first hit like the earlier
    # preflight apt phase, which wins the race by running right at start.
    ui_spinner_run "apt-get update (refresh package index)" \
        apt-get -o DPkg::Lock::Timeout=120 update -qq

    # FLM host-support gate. Upstream now ships a per-distro .deb (ubuntu24.04 /
    # ubuntu25.10 / ubuntu26.04 / debian13), each pinned against that release's
    # boost/libedit ABI — so the host probe works on every listed distro. The
    # resolution above set FLM_DEB_SUFFIX iff a matching build exists; when it
    # didn't, skip host-FLM with ONE honest line. The npu CONTAINER slot bundles
    # its own runtime, so NPU inference is unaffected — only the host `flm
    # validate` probe is disabled.
    if [[ -n "${FLM_DEB_SUFFIX}" ]]; then
        FLM_HOST_LIBS_OK=1
    else
        FLM_HOST_LIBS_OK=0
        warn "$(distro_pretty): no matching upstream FastFlowLM .deb (builds: ubuntu 24.04/25.10/26.04, debian 13)"
        warn "  skipping host FLM .deb. The npu container slot bundles its own runtime, so NPU inference is unaffected"
        warn "  (only the host 'flm validate' probe is disabled). Install FastFlowLM manually if upstream ships a build for this host."
    fi

    # The FastFlowLM .deb hard-depends on libxrt2 + libxrt-npu2 (AMDXDNA NPU
    # runtime), which ship from the lemonade-team PPA — NOT Ubuntu's own repos.
    # Without the PPA a fresh box hits `fastflowlm : Depends: libxrt-npu2 but it
    # is not installable` and skips FLM entirely. Add the PPA (Ubuntu only — it
    # builds for `noble`; the FLM container bundles its own runtime so this is
    # only for the host `flm validate` probe) before the libxrt install.
    # Best-effort + idempotent: a failure here just disables host NPU probing;
    # GPU/CPU hal0 is unaffected.
    if [[ "$(distro_id)" == "ubuntu" ]] \
        && ! apt-cache policy libxrt-npu2 2>/dev/null | grep -q lemonade-team; then
        if command -v add-apt-repository >/dev/null 2>&1 \
            || apt-get -o DPkg::Lock::Timeout=120 install -y software-properties-common >/dev/null 2>&1; then
            if add-apt-repository -y ppa:lemonade-team/stable >/dev/null 2>&1; then
                apt-get -o DPkg::Lock::Timeout=120 update -qq >/dev/null 2>&1 || true
                info "added lemonade-team PPA (libxrt-npu2 / AMDXDNA NPU runtime)"
            else
                warn "could not add lemonade-team PPA — host NPU libs (libxrt-npu2) may be unavailable"
            fi
        fi
    fi

    # libxrt-npu2 — best-effort. Resolved from the lemonade-team PPA added above
    # (or a pre-existing vendor repo on upgraded boxes). The FLM container image
    # bundles its own runtime, so a miss here only disables the HOST `flm
    # validate` probe, not the npu slot itself.
    if apt-get -o DPkg::Lock::Timeout=120 install -y libxrt-npu2 >/dev/null 2>&1; then
        info "libxrt-npu2 installed (AMDXDNA NPU runtime for the host flm probe)"
    else
        warn "libxrt-npu2 not available from configured apt sources — host 'flm validate' may fail"
        warn "  the npu container slot bundles its own XRT runtime and is unaffected"
    fi

    # libxrt-utils-npu — best-effort. Ships `xrt-smi`, which the operator needs
    # for `xrt-smi configure --pmode turbo` (ADR-0057) and which hal0 reads the
    # NPU power mode from (Slots -> NPU -> Engines). Same PPA as libxrt-npu2.
    if apt-get -o DPkg::Lock::Timeout=120 install -y libxrt-utils-npu >/dev/null 2>&1; then
        info "libxrt-utils-npu installed (xrt-smi, for the NPU power mode)"
    else
        warn "libxrt-utils-npu not available — hal0 cannot read the NPU power mode (no xrt-smi)"
    fi

    # NB: the FLM runtime libs are NOT pre-installed by hand anymore —
    # `apt-get install ./fastflowlm_*.deb` (below) pulls the exact versions
    # THIS .deb declares from the host's repos. That's why the build must match
    # the host distro: each distro's boost and libedit SONAMEs differ.

    # 3. FLM .deb. Fail-soft: if upstream is unreachable or the SHA-256
    #    doesn't match, warn + skip. NPU paths gate on `flm validate`
    #    succeeding later — GPU-only hal0 still ships fine.
    # 0 when the host-FLM gate above found no upstream .deb for this distro —
    # skip download+install entirely (no noisy exit).
    NEED_FLM_INSTALL="${FLM_HOST_LIBS_OK}"
    if command -v dpkg-query >/dev/null 2>&1 && \
       dpkg-query -W -f='${Version}\n' fastflowlm 2>/dev/null | grep -qx "${FLM_DEB_VERSION}"; then
        info "fastflowlm ${FLM_DEB_VERSION} already installed — skipping download"
        NEED_FLM_INSTALL=0
    fi

    # The .deb lands in a fresh mktemp dir, never a fixed /tmp name (#2407):
    # root downloads, hashes, then apt-installs this file, so a guessable
    # path let a local user plant a symlink (clobber any file via curl -o)
    # or pre-own the file and swap it between the SHA-256 check and apt.
    # mktemp -d makes it root-owned 0700; it is widened to 0755 (still not
    # writable by anyone else) only so apt's unprivileged _apt user can read
    # the public, hash-pinned .deb without a sandbox warning. The EXIT trap
    # removes it if the install aborts before one of the rm's below.
    FLM_DEB_DIR=""
    FLM_DEB_TMP=""
    if [[ "${NEED_FLM_INSTALL}" -eq 1 ]]; then
        if FLM_DEB_DIR="$(mktemp -d /tmp/hal0-flm-XXXXXX 2>/dev/null)"; then
            hal0_tmp_track "${FLM_DEB_DIR}"
            chmod 0755 "${FLM_DEB_DIR}" 2>/dev/null || true
            FLM_DEB_TMP="${FLM_DEB_DIR}/fastflowlm_${FLM_DEB_VERSION}.deb"
        else
            FLM_DEB_DIR=""
            warn "could not create a temp dir for the FastFlowLM .deb — skipping FLM install"
            NEED_FLM_INSTALL=0
        fi
    fi

    if [[ "${NEED_FLM_INSTALL}" -eq 1 ]]; then
        # `curl -fsSL` — fail on HTTP error, silent, follow redirects.
        # Download to /tmp so a re-run doesn't keep a stale copy in the
        # install tree. Each outcome below (bad hash, failed
        # download, apt success or failure) removes the whole temp dir, and
        # the EXIT trap (hal0_tmp_cleanup) covers an abort mid-step.
        if curl -fsSL -o "${FLM_DEB_TMP}" "${FLM_DEB_URL}"; then
            # SHA-256 verify BEFORE dpkg installs it. An all-zeroes
            # placeholder pin means the digest was never looked up;
            # HAL0_SKIP_FLM_SHA=1 bypasses the check for that case only.
            # Operators who set the env explicitly accept the trust trade.
            ACTUAL_SHA="$(sha256sum "${FLM_DEB_TMP}" | awk '{print $1}')"
            if [[ "${FLM_DEB_SHA256}" == "0000000000000000000000000000000000000000000000000000000000000000" ]]; then
                warn "FLM_DEB_SHA256 is the placeholder — pin the real checksum in _flm_sha_for_suffix before release"
                warn "  observed: ${ACTUAL_SHA}"
                if [[ "${HAL0_SKIP_FLM_SHA:-0}" != "1" ]]; then
                    warn "  skipping FLM install (set HAL0_SKIP_FLM_SHA=1 to accept the placeholder)"
                    hal0_tmp_remove "${FLM_DEB_DIR}"
                    NEED_FLM_INSTALL=0
                fi
            elif [[ "${ACTUAL_SHA}" != "${FLM_DEB_SHA256}" ]]; then
                warn "FLM .deb SHA-256 mismatch — refusing to install"
                warn "  expected: ${FLM_DEB_SHA256}"
                warn "  observed: ${ACTUAL_SHA}"
                hal0_tmp_remove "${FLM_DEB_DIR}"
                NEED_FLM_INSTALL=0
            fi
        else
            warn "FLM .deb download failed (${FLM_DEB_URL})"
            warn "  NPU paths will be unavailable until you install FastFlowLM ${FLM_DEB_VERSION} manually"
            hal0_tmp_remove "${FLM_DEB_DIR}"
            NEED_FLM_INSTALL=0
        fi
    fi

    if [[ "${NEED_FLM_INSTALL}" -eq 1 ]]; then
        # `apt-get install -y /path/to.deb` pulls transitive deps from
        # apt (cleaner than `dpkg -i` + manual `apt-get -f install`).
        if ui_spinner_run "Installing FastFlowLM ${FLM_DEB_VERSION}" \
            apt-get -o DPkg::Lock::Timeout=120 install -y "${FLM_DEB_TMP}"; then
            hal0_tmp_remove "${FLM_DEB_DIR}"
            # Smoke-test the binary. `flm validate` returns 0 when the
            # NPU runtime is reachable AND the binary is wired up — it's
            # the upstream-recommended health check. Soft on failure:
            # missing NPU hardware (e.g., installing on a non-Strix-Halo
            # host) is a perfectly valid configuration.
            if command -v flm >/dev/null 2>&1; then
                # In a podman box root is not in the device group, so the
                # probe must run as the service user that actually opens the NPU.
                _flm_probe=(flm validate)
                if [[ "$(hal0_lxc_kind)" == "box" ]]; then
                    _flm_probe=(hal0_run_without_log_fd runuser -u hal0 -- flm validate)
                fi
                if "${_flm_probe[@]}" >/dev/null 2>&1; then
                    info "flm validate ok — NPU runtime reachable"
                else
                    warn "flm validate failed — NPU hardware may be absent or libxrt-npu2 mismatched"
                    warn "  GPU paths still work; NPU slots will stay disabled until 'flm validate' passes"
                fi
            else
                warn "flm not on PATH after .deb install — check /var/log/apt/term.log"
            fi
        else
            warn "FastFlowLM ${FLM_DEB_VERSION} install failed — NPU paths will be unavailable"
            hal0_tmp_remove "${FLM_DEB_DIR}"
        fi
    fi
fi

# ── config-convergence migrations ─────────────────────────────────────────────
# Every step below is an upgrade migration over /etc/hal0 or the host. None of
# them is required for hal0 to start, and any of them can meet a file that an
# older hal0 wrote and today's validators reject.
#
# This file runs under `set -euo pipefail` (:17), so a bare heredoc aborts the
# WHOLE install on any raise — before start_or_restart_api is ever reached.
# hal0_migration_step contains that: report the failure, keep going, let the
# service start (`if ! cmd` also suppresses `set -e` for the call itself).
# Updater.commit() wraps the same calls in try/except-and-warn. Every migration
# heredoc in this file goes through it; a stdin-fed python invocation may appear
# exactly once in the whole script, inside the helper body
# (tests/installer/test_migration_step_containment.py enforces that).
hal0_migration_step() {
    # $1 = human label for the warning; python source arrives on stdin.
    local label="$1"
    if "${VENV_DIR}/bin/python" -I -; then
        return 0
    fi
    warn "${label}: migration step failed — continuing with the install"
    warn "  this is non-fatal; hal0-api still starts. Re-run 'sudo bash install.sh'"
    warn "  after fixing the reported problem, or check 'journalctl -u hal0-api'."
    return 0
}

# ── retired system artefacts ──────────────────────────────────────────────────
# Root-owned files older releases installed and nothing replaces: the
# hal0-slotctl wrapper, its sudoers grant, the retired ComfyUI restart grant,
# and the pre-quadlet static hal0-slot@.service template, which shadows the
# quadlet generator's units.
# updater.remove_retired_artifacts is the one sweep; activate_release also runs
# it on every `hal0 update`, so an update-only box converges the same way.
if [[ "${DEV_MODE}" -eq 1 ]]; then
    info "dev mode — skipping retired-artefact sweep (no system writes)"
else
    hal0_migration_step "retired-artefact sweep" <<'PYEOF'
from hal0.updater.updater import remove_retired_artifacts

for path in remove_retired_artifacts():
    print(f"  removed retired {path}")
PYEOF
fi

# ── post-activation migrations (schema + mtp/vulkan/image-pin/extra-args) ─────
# One shared sequence with Updater.commit()'s self-update path (GH #1475):
# the one-shot runner-system conversion (hal0.config.migrations.runner_system,
# which runs FIRST and is fatal on failure after restoring its backup),
# hal0.toml schema migrations, stale mtp=true slot-override clearing (a
# force-on pointing at a model with no MTP heads crashes llama-server at load),
# retired device="gpu-vulkan" slot relabeling (#1924 — llama.cpp-backed GPU
# slots left over from before #1923 retired the Vulkan LLM lane refuse to load
# under the /dev/kfd preflight guard; relabeled to gpu-rocm/cpu, AMD hosts only,
# non-llama runtimes like Kokoro/ComfyUI left untouched), defaults.extra_args
# sanitizing, --reasoning-format none stripping (#2545), and component
# convergence (runner-image catalogue sync, the
# memory engine). Every pass after the schema migration is independently
# best-effort — a single pass failing never aborts the others — so a box
# upgraded by re-running install.sh ends in the same on-disk state as one
# upgraded by `hal0 update`.
if [[ "${DEV_MODE}" -eq 1 ]]; then
    info "dev mode — skipping post-activation migrations (no system writes)"
else
    info "running post-activation migrations (schema + mtp/vulkan-slot/image-pin/extra-args + memory-engine)"
    # Export so the heredoc's python child sees them: the memory-engine pass
    # honors the skip hatch and the interpreter override.
    export HAL0_SKIP_HINDSIGHT="${HAL0_SKIP_HINDSIGHT:-}"
    export HAL0_HINDSIGHT_PYTHON="${HAL0_HINDSIGHT_PYTHON:-}"
    hal0_migration_step "post-activation migrations" <<'PYEOF'
from hal0.updater.updater import run_post_activation_migrations

source, target = run_post_activation_migrations(converge_podman_forward=False)
if target != source:
    print(f"  hal0.toml schema migrated {source} -> {target}")
else:
    print(f"  hal0.toml schema already at {target}")
print("  stale-MTP / vulkan-slot / runner-image / extra-args / reasoning-format cleanup passes ran (see log for any per-item detail)")
PYEOF
fi

# ── hal0-api service start / restart ──────────────────────────────────────────
# Deliberately NOT the same policy as the slot units below. A slot is a running
# inference workload: bouncing it costs a model reload, so new argv is allowed
# to apply on its next start. hal0-api is the thing we just replaced, and it
# imports its code once at startup — leaving it running means the install did
# not take effect at all.
#
# ``systemctl enable --now`` alone is NOT enough for that: ``--now`` starts a
# stopped unit but is a no-op on an active one. So an upgrade over a live box
# swapped the venv and ``current`` symlink, printed its success banner, exited
# 0, and left the OLD process serving. Observed on halo 2026-07-27: ``hal0
# --version`` said 1.0.0a2 while ``/api/health`` said 1.0.0 for 15 minutes,
# until a manual restart. Enable for boot either way; restart only when
# something is already running.
start_or_restart_api() {
    systemctl enable hal0-api >/dev/null 2>&1 || true
    if systemctl is-active --quiet hal0-api 2>/dev/null; then
        info "hal0-api is already running — restarting onto the newly installed code"
        systemctl restart hal0-api
    else
        systemctl enable --now hal0-api
    fi
}

# ── slot-unit re-render ───────────────────────────────────────────────────────
# Slot units bake the launch argv at load time; without this, systemctl
# restarts and reboots keep running PRE-update flags until an operator does a
# hal0-level slot restart. Rewrite existing units through the just-installed
# code + one daemon-reload — running services are NOT bounced; new argv
# applies on each slot's next start.
if [[ "${DEV_MODE}" -eq 1 ]]; then
    info "dev mode — skipping slot-unit re-render (no system writes)"
else
    hal0_migration_step "slot-unit re-render" <<'PYEOF'
from hal0.updater.updater import rerender_slot_units
n = rerender_slot_units()
if n:
    print(f"  re-rendered {n} slot unit(s) through the new code (services not restarted)")
else:
    print("  all slot units already match the new code")
PYEOF
fi

# ── hal0 system user: device/dir-dependent follow-up (#1098) ───────────────
# The user/group + render/video membership themselves are created MUCH
# earlier now (see "── hal0 system user (early, #1098) ──" right after
# pre-flight, before any filesystem mutation). What's left here needs
# directories that only exist from this point on (VAR_DIR's tree, created
# in "Filesystem layout" above) — the hal0 user's HF cache, the FLM (NPU)
# cache, and the shared STATE.md.
if [[ "${DEV_MODE}" -eq 1 ]]; then
    : # dev mode never created the hal0 user above; nothing to follow up.
else
    # FLM (NPU) model cache. The npu slot bind-mounts this dir into the FLM
    # container, which runs as uid 1000 — NOT the host hal0 uid (a system
    # uid < 1000). If the dir is missing at container start podman fails
    # with exit 125 (statfs ... no such file or directory); if it's owned
    # hal0:hal0 only, the container gets Permission denied creating model
    # subdirs on `flm pull`. uid 1000 + hal0 group + setgid 2775 satisfies
    # both writers (container via owner, host flm probe/pull via group).
    # Honours HAL0_FLM_MODELS_DIR / [models].flm_store relocations; created
    # whenever an XDNA NPU node is present (harmless otherwise).
    if [[ -e /dev/accel/accel0 ]]; then
        # flm hardcodes $HOME/.config/flm/models. hal0-api (User=hal0) swaps
        # that path for a symlink to a relocated [models].flm_store before each
        # pull, which needs write on .config/flm, so hal0 must own it (#2446).
        # hal0 owns VAR_DIR (and on an upgrade the old hal0-api is still
        # running), so root never mkdirs or chowns through a path hal0 could
        # swap: hal0 creates its own dirs, and root only chowns a parent that
        # is still root-owned, which hal0 cannot rename or replace. The
        # resolved store gets 1000:hal0 2775 from the `doctor perms --fix`
        # backstop below, through no-follow fds.
        for _flm_parent in "${VAR_DIR}/.config" "${VAR_DIR}/.config/flm"; do
            if [[ ! -L "${_flm_parent}" && -d "${_flm_parent}" && "$(stat -c %u "${_flm_parent}")" == 0 ]]; then
                chown -h hal0:hal0 "${_flm_parent}"
            fi
        done
        if hal0_run_without_log_fd runuser -u hal0 -- mkdir -p "${VAR_DIR}/.config/flm/models"; then
            info "FLM model cache: ${VAR_DIR}/.config/flm/models (store ownership via doctor perms below)"
        else
            warn "could not create ${VAR_DIR}/.config/flm/models as hal0 — 'hal0 doctor perms' reports why"
        fi
        if [[ -n "${HAL0_FLM_MODELS_DIR:-}" ]]; then
            # The value is NOT always a trusted path: it comes from root's
            # environment OR from an answers document (data), and the hal0
            # account may control part of the path. So nothing here names the
            # path to chown, chmod or mkdir: `nofollow` acts on a descriptor and
            # never follows a link at the last component (or below an untrusted
            # directory). A document's folder must be inside the model store and
            # is only ever created, never re-owned (hal0_doc_flm_prepare).
            _flm_from_doc=0
            for _answered in "${HAL0_ANSWERS_EXPORTED[@]+"${HAL0_ANSWERS_EXPORTED[@]}"}"; do
                [[ "${_answered}" == "HAL0_FLM_MODELS_DIR" ]] && _flm_from_doc=1
            done
            if [[ "${_flm_from_doc}" -eq 1 ]]; then
                hal0_doc_flm_prepare "${HAL0_FLM_MODELS_DIR}" "${MODELS_DIR}" "${VAR_DIR}/models"
            elif [[ -e "${HAL0_FLM_MODELS_DIR}" || -L "${HAL0_FLM_MODELS_DIR}" ]]; then
                # `adopt`: only a directory hal0 already owns (or an empty
                # one root just made). `any` would re-own whatever was
                # renamed into this name by an account that owns its parent.
                nofollow dir --owner 1000:hal0 --mode 2775 --expect adopt "${HAL0_FLM_MODELS_DIR}" 2>/dev/null \
                    || nofollow dir --owner hal0:hal0 --mode 2775 --expect adopt "${HAL0_FLM_MODELS_DIR}" \
                    || warn "could not set the owner and mode of ${HAL0_FLM_MODELS_DIR}; 'hal0 doctor perms' reports why"
            else
                # Missing parents first, top-down, root-owned. `nofollow dir`
                # makes only the last component, and re-modes what it opens, so
                # it is called only for components that do not exist yet.
                _flm_walk=""
                _flm_ok=1
                IFS=/ read -r -a _flm_parts <<<"${HAL0_FLM_MODELS_DIR%/*}"
                for _flm_part in "${_flm_parts[@]+"${_flm_parts[@]}"}"; do
                    [[ -n "${_flm_part}" ]] || continue
                    _flm_walk="${_flm_walk}/${_flm_part}"
                    if [[ ! -e "${_flm_walk}" && ! -L "${_flm_walk}" ]]; then
                        nofollow dir --create --owner root:root --mode 0755 --expect root "${_flm_walk}" || _flm_ok=0
                    fi
                done
                if [[ "${_flm_ok}" -eq 1 ]] \
                    && { nofollow dir --create --owner 1000:hal0 --mode 2775 --expect adopt "${HAL0_FLM_MODELS_DIR}" 2>/dev/null \
                        || nofollow dir --create --owner hal0:hal0 --mode 2775 --expect adopt "${HAL0_FLM_MODELS_DIR}"; }; then
                    info "created FLM model directory ${HAL0_FLM_MODELS_DIR}"
                else
                    warn "could not create ${HAL0_FLM_MODELS_DIR} safely; 'hal0 doctor perms' reports why"
                fi
            fi
            unset _flm_from_doc _flm_walk _flm_ok _flm_parts _flm_part _answered
        fi
    else
        # No NPU on this box: a document's NPU folder is skipped, so no later
        # root step (`doctor perms --fix` reads the variable) may act on it.
        for _answered in "${HAL0_ANSWERS_EXPORTED[@]+"${HAL0_ANSWERS_EXPORTED[@]}"}"; do
            if [[ "${_answered}" == "HAL0_FLM_MODELS_DIR" ]]; then
                hal0_answers_unset_doc_flm
                break
            fi
        done
        unset _answered
    fi

    # HuggingFace hub cache (#275 bug 4). The hal0 user's HOME is
    # ${VAR_DIR} (per useradd above), so HF's default cache lands at
    # ${VAR_DIR}/.cache/huggingface/hub. Pre-create the leaf dir + give
    # hal0 ownership of the cache tree (NOT the whole VAR_DIR — slot
    # state.json + registry are written by hal0-api, which runs as root)
    # so hal0-user processes (agents) can download HF assets without a
    # PermissionError on first use.
    mkdir -p "${VAR_DIR}/.cache/huggingface/hub"
    chown -R hal0:hal0 "${VAR_DIR}/.cache"

    # Shared STATE.md (#766). The hermes agent runs as hal0 and its
    # render-context (re)writes ${VAR_DIR}/STATE.md — the live snapshot the
    # Claude session-start hook cats — via a tmp+rename that needs *directory*
    # write on ${VAR_DIR}.
    #
    # P3-perms: ${VAR_DIR} itself (owner hal0, setgid 2775) and STATE.md are
    # now declared rows in src/hal0/install/perms.py's OwnershipStore — the
    # explicit chgrp/chmod/chown dance this comment used to describe (kept
    # ${VAR_DIR}'s OWNER at root because hal0-api used to write slot
    # state.json/registry AS ROOT) is redundant now that hal0-api runs
    # User=hal0 (below) and the `doctor perms --fix` backstop (before "Service
    # start") applies the table before the daemon's first start. Just create
    # the file; ownership lands via the table.
    touch "${VAR_DIR}/STATE.md"

    # Seed the agent config + secret dirs (root-owned; the agent driver reads
    # agents/, and systemd reads the secrets/ EnvironmentFile as root). The hermes
    # provisioner also creates these, but seeding them here keeps them present
    # before provisioning.
    #
    # NOTE: the former HAL0_USER!=root "hardened-perms flip" — which chowned the
    # whole /etc/hal0 + /var/lib/hal0 tree to an unprivileged service user so a
    # dropped hal0-api could rewrite config — was removed. hal0-api runs as root,
    # so it writes config/state, applies updates, and restarts services directly.
    mkdir -p "${ETC_DIR}/agents"
    # secrets/ + secrets/agents are born 0700 root:root, matching BOTH the
    # ownership table (hal0.install.perms) and the hal0-agentenv seam's
    # descriptor-based 0700. A plain `mkdir -p` here births them 0755 under the
    # installer's umask, which the `doctor perms --fix` backstop then had to
    # tighten on every run — cosmetic drift the audit reported as a defect
    # (#1896). Explicit mode = born correct, nothing to reconcile.
    # Through the descriptor-based `nofollow` helper (#2975): ${VAR_DIR} is
    # hal0-owned, and `install -d -o root -m 0700` by pathname on a swapped-in
    # link or tree re-owns and re-modes its target. Either directory must be
    # root's already (or be made here); anything else stops the install.
    nofollow dir --create --owner root:root --mode 0700 --expect root \
        "${VAR_DIR}/secrets" "${VAR_DIR}/secrets/agents" \
        || die "${VAR_DIR}/secrets is not a root-owned directory; refusing to re-own it"

fi

# ── Bundle picker manifests (ADR-0010 / PR-17) ────────────────────────────
# Ship the five first-run bundle manifests (hal0-Lite / hal0-Default /
# hal0-Pro / hal0-Max + LMX-Omni-52B-Halo) into the runtime collections
# directory. The bundle picker UI on first dashboard load reads from
# /var/lib/hal0/models/collections/omni/ — without this copy, the API
# falls back to the in-tree dev manifests, which only exist on a source
# checkout, not in a packaged install.
#
# Idempotent: re-running install.sh overwrites each manifest. Manifests
# are tiny (a few KB) and the copy is fast, so we don't bother with
# content hashing.
ui_step "Bundle picker manifests" "~1s"

BUNDLES_SRC="${REPO_ROOT}/installer/manifests/omni"
BUNDLES_DST="${VAR_DIR}/models/collections/omni"

if [[ -d "${BUNDLES_SRC}" ]]; then
    mkdir -p "${BUNDLES_DST}"
    if cp -f "${BUNDLES_SRC}"/*.json "${BUNDLES_DST}/" 2>/dev/null; then
        # P3-perms: no chown needed — these manifests are READ-ONLY content
        # (the bundle picker only reads them); root:root 0644 is world-readable,
        # same posture as /etc/hal0/agents/ + secrets/ staying root:root
        # elsewhere in the table (read-only surfaces don't need service
        # ownership).
        info "installed bundle manifests → ${BUNDLES_DST}"
    else
        warn "failed to copy bundle manifests from ${BUNDLES_SRC}"
    fi
else
    warn "bundle manifest source ${BUNDLES_SRC} not found; picker will fall back to in-tree defaults"
fi

# ── Bundled agent skills (drop-in skill library) ──────────────────────────
# Ship hal0's own agent skills to /usr/share/hal0/skills (read-only source).
# The hermes provision's context_link phase (_mirror_bundled_skills) symlinks
# each one into /etc/hal0/agent-skills, which the rendered config.yaml lists in
# skills.external_dirs — so a fresh agent comes up with the bundled skills
# already loaded. Also create a writable drop-in dir at /var/lib/hal0/skills
# (also on external_dirs): new skills install just by dropping a folder in, and
# editing is a plain file edit. This must run BEFORE the hermes provision in
# "Service start" so the mirror finds the shipped source. Idempotent.
ui_step "Bundled agent skills" "~2-5s"

SKILLS_SRC="${REPO_ROOT}/installer/agent-skills"
SKILLS_SHIP="/usr/share/hal0/skills"
SKILLS_DROPIN="${VAR_DIR}/skills"
AGENT_SKILLS_MIRROR="${ETC_DIR}/agent-skills"

if [[ "${DEV_MODE}" -eq 0 ]]; then
    mkdir -p "${SKILLS_SHIP}" "${AGENT_SKILLS_MIRROR}" "${SKILLS_DROPIN}"
    if [[ -d "${SKILLS_SRC}" ]] && compgen -G "${SKILLS_SRC}/*" >/dev/null; then
        cp -rf "${SKILLS_SRC}"/* "${SKILLS_SHIP}/"
        info "shipped $(find "${SKILLS_SRC}" -mindepth 1 -maxdepth 1 -type d | wc -l) hal0 skill(s) → ${SKILLS_SHIP}"
        # cp -rf never removes a skill an older release shipped and this one
        # dropped; prune the explicit retired list (hal0.agents.bundled_skills),
        # never an operator's own skill.
        "${VENV_DIR}/bin/python" -I -m hal0.agents.bundled_skills \
            --ship-root "${SKILLS_SHIP}" --mirror-root "${AGENT_SKILLS_MIRROR}" \
            --shipped-from "${SKILLS_SRC}" \
            || warn "could not prune retired bundled skills — they stay until the next install"
    else
        info "no bundled skills at ${SKILLS_SRC} — drop-in dirs still created"
    fi
    # Writable drop-in (agent runs as hal0): add/edit skills at runtime here.
    # P3-perms: skills/ is a declared OwnershipStore row (hal0:hal0 2775) —
    # the `doctor perms --fix` backstop before "Service start" applies it.
    info "skill drop-in: ${SKILLS_DROPIN} (drop a folder here to add a skill; editable)"
else
    info "dev mode — skipping system skill install (/usr/share/hal0/skills)"
fi

ui_step "Service start" "~30-90s"

# P3-perms migration backstop: hal0-api ships User=hal0 (above), so /etc/hal0
# + /var/lib/hal0 must already be hal0-owned (2775/setgid) BEFORE the unit's
# first start, or the daemon can't read/write its own config on boot. The
# config-seed steps earlier in this script mostly write as root (see the
# per-block P3-perms notes above); this one-shot `doctor perms --fix --force`
# (root-gated, atomic w/ rollback — src/hal0/install/perms.py) reconciles the
# WHOLE declared table against disk right before the daemon needs it, both on
# a fresh install and on an upgrade of a pre-P3-perms box. Non-fatal: don't
# let a hiccup here abort an otherwise-good install — `hal0 doctor perms`
# surfaces any residual drift afterward.
if [[ "${DEV_MODE}" -eq 0 ]]; then
    if "${HAL0_BIN}" doctor perms --fix --force; then
        info "ownership table applied (P3-perms) — /etc/hal0 + /var/lib/hal0 are hal0-owned"
    else
        warn "'${HAL0_BIN} doctor perms --fix' reported drift/errors — re-run 'sudo ${HAL0_BIN} doctor perms --fix' after install"
    fi
fi

# Rootless-podman storage migrate (issue #2119), deferred to HERE — not the
# "System user" step that allocated the subuid/subgid range above. VAR_DIR
# only just became hal0:hal0 2775 in the doctor-perms step immediately
# above; run this any earlier and hal0 can't even create its rootless
# storage dir under $HOME yet (still root:root at that point), so the
# migrate would fail on every install — fresh or upgrade — for a reason
# that has nothing to do with the subuid mapping it's meant to validate.
# An EXISTING install already initialized hal0's podman storage under the
# old single-uid mapping; without this one-time migrate the next rootless
# operation fails with "user namespace changed". A fresh install has no
# storage yet and migrate is a cheap no-op. Gated on a fresh allocation
# just having happened (HAL0_SUBUID_JUST_ALLOCATED) so a re-run of
# install.sh against an already-converged box doesn't redo it every time.
if [[ "${DEV_MODE}" -eq 0 && "${HAL0_SUBUID_JUST_ALLOCATED:-0}" -eq 1 ]] \
    && command -v podman >/dev/null 2>&1; then
    # hal0_run_without_log_fd: the hal0 child (and any pause process podman
    # leaves behind) must not inherit the root log's write fd (#2407).
    hal0_run_without_log_fd runuser -u hal0 -- podman system migrate >/dev/null 2>&1 \
        || warn "podman system migrate (as hal0) failed — run it once as the hal0 user before the first dashboard image pull"
fi

# ── Post-install smoke probes (#2066) ──────────────────────────────────────
# Two blind spots the v1.0 RC cycle proved expensive:
#   1. Structured output — a plain chat probe passes while every json_object
#      consumer is broken (extraction silently dead since the :0820 lineage).
#   2. The updater — #2052 shipped through three RCs because nothing ever
#      dry-ran `hal0 update --check`; the breakage only surfaced at the NEXT
#      release.
# Both probes are fail-soft like the rest of the verify step: warn loudly and
# repeat the failure inside the summary box (via SMOKE_FAILED), never abort a
# finished install. Defined at top level so tests/installer/
# test_install_smoke_probes.py can extract and drive them through fakes.
SMOKE_FAILED=()

smoke_structured_output() {
    # Probe shape is load-bearing (live-verified on ct151, rc.9 validation):
    #   * via the GATEWAY (:${HAL0_PORT}/v1), never direct-to-slot — a
    #     direct-to-slot 200 masks gateway-path failures (rc.7's #2020);
    #   * kwarg-ABSENT body — model + messages + response_format ONLY.
    #     Extra kwargs (temperature, max_tokens, …) mask template-branch
    #     differences between slot backends.
    # hal0/agent is the canonical chat alias (normalize/resolver.py):
    # it routes to the agent anchor, so
    # the probe works on any box with at least one loaded model.
    #
    # Returns 0 pass, 1 fail, 2 skipped, 3 timed out (curl exit 28: the model
    # is slow or busy, e.g. CPU-only, so the probe proved nothing either way;
    # advisory, never a Verify FAILED — #2952). SMOKE_STRUCTURED_NOTE carries the
    # reason for a skip, or for a failure decided without sending the
    # request: first-run seeding binds no model by design, so a fresh box has
    # nothing to answer with; a bound but cold slot would be loaded by the
    # request itself (the resolver returns needs_load and the route loads
    # it), which the verify step must not do to a large model; and a slot in
    # error is a failure, but sending the request would only retry its load.
    SMOKE_STRUCTURED_NOTE=""
    local body resp
    body='{"model":"hal0/agent","messages":[{"role":"user","content":"Reply with only a JSON object of the form {\"ok\": true}."}],"response_format":{"type":"json_object"}}'
    # KB-1 auth: same key discovery as the hindsight EnvironmentFile above —
    # a fresh open-LAN box has no api.env and needs no header.
    local -a auth=()
    local key
    if [[ -f /etc/hal0/api.env ]]; then
        key="$(grep -oP '(?<=^HAL0_CLIENT_KEY=).*' /etc/hal0/api.env 2>/dev/null | head -1 || true)"
        [[ -n "${key}" ]] && auth=(-H "Authorization: Bearer ${key}")
    fi
    # Which slot hal0/agent would land on, read from /api/slots without
    # touching it. Mirrors resolve_chain: agent with a
    # bound model, else the first model-bound llm slot. Bound means the
    # configured model (model_default), which is what the resolver reads; a
    # row's model_id is the runtime snapshot and outlives a cleared binding.
    #
    # Fails closed: the probe runs only when the target is in the
    # dispatchable set (slots/state.py DISPATCHABLE_STATES: ready, serving,
    # idle), where SlotManager.load is a no-op. Any other state, including
    # one this list does not know, skips as cold; an unreadable slot list
    # skips too. API reachability is the earlier verify steps' job.
    local slots_json target _ _slot _state
    # `${auth[@]+"${auth[@]}"}` expands the (possibly empty) array under
    # `set -u` on bash < 4.4; shellcheck reads the quoted element as a string
    # whose quotes would be lost (SC2090), which does not apply to arrays.
    # shellcheck disable=SC2090
    if ! slots_json="$(curl -fsS -m 30 "http://127.0.0.1:${HAL0_PORT}/api/slots" \
        ${auth[@]+"${auth[@]}"} 2>/dev/null)"; then
        SMOKE_STRUCTURED_NOTE="could not read the slot list (GET /api/slots failed)"
        return 2
    fi
    target="$(printf '%s' "${slots_json}" | "${PY}" -I -c 'import json, sys
try:
    slots = json.load(sys.stdin)
    bound = [
        s for s in slots
        if s.get("kind") == "local"
        and str(s.get("type") or "").lower() == "llm"
        and s.get("model_default")
    ]
except Exception:
    print("unreadable")
    sys.exit(0)
if not bound:
    print("unbound")
    sys.exit(0)
by_name = {str(s.get("name") or "").lower(): s for s in bound}
slot = by_name.get("agent") or bound[0]
state = str(slot.get("status") or slot.get("state") or "unknown").split()[0]
if state == "error":
    verdict = "error"
elif state in ("ready", "serving", "idle"):
    verdict = "loaded"
else:
    verdict = "cold"
print(verdict + " " + str(slot.get("name")).split()[0] + " " + state)' 2>/dev/null || true)"
    case "${target}" in
        loaded\ *)
            ;;
        unbound)
            SMOKE_STRUCTURED_NOTE="no model bound yet"
            return 2
            ;;
        cold\ *)
            read -r _ _slot _state <<<"${target}"
            SMOKE_STRUCTURED_NOTE="slot '${_slot}' is not loaded (${_state}); the probe would load it"
            return 2
            ;;
        error\ *)
            read -r _ _slot _state <<<"${target}"
            SMOKE_STRUCTURED_NOTE="slot '${_slot}' is in error — check 'hal0 slot status ${_slot}' and 'journalctl -u hal0-slot@${_slot} -n 40'"
            return 1
            ;;
        *)
            SMOKE_STRUCTURED_NOTE="could not read the slot list (GET /api/slots did not return a slot list)"
            return 2
            ;;
    esac
    local _curl_rc=0
    # shellcheck disable=SC2090
    resp="$(curl -fsS -m 120 -X POST "http://127.0.0.1:${HAL0_PORT}/v1/chat/completions" \
        -H 'Content-Type: application/json' ${auth[@]+"${auth[@]}"} \
        -d "${body}" 2>/dev/null)" || _curl_rc=$?
    if [[ "${_curl_rc}" -eq 28 ]]; then
        return 3
    elif [[ "${_curl_rc}" -ne 0 ]]; then
        return 1
    fi
    # The assertion: the CONTENT of the reply parses as JSON — an HTTP 200
    # carrying prose ("Paris") is exactly the failure this probe exists for.
    printf '%s' "${resp}" | "${PY}" -I -c 'import json, sys
try:
    reply = json.load(sys.stdin)
    json.loads(reply["choices"][0]["message"]["content"])
except Exception:
    sys.exit(1)' 2>/dev/null
}

smoke_update_check() {
    # Dry-run the updater end to end (manifest fetch + cosign path via the
    # daemon's /api/updates/check); --check applies nothing. A clean exit is
    # the whole assertion — a #2052-class gap surfaces HERE, not at the next
    # release.
    "${HAL0_BIN}" update --check >/dev/null 2>&1
}

smoke_memory_engine_version() {
    # The engine's /version must report exactly the pinned api_version — the
    # install/upgrade paths were BOTH blind to a stale engine venv before the
    # engine-upgrade pass existed, and this probe is what keeps them honest
    # (a staleness signal only; behavior gates on /version `features`, never
    # the version string). Fail-soft like the rest, skipped when the engine
    # was skipped or never installed.
    # Return status:
    #   0 passed
    #   1 failed (unreachable, or not the pinned version)
    #   2 skipped: memory was turned off for this run (HAL0_SKIP_HINDSIGHT=1
    #     from --no-memory, --minimal, the environment or the picker)
    #   3 not installed: memory was wanted but there is no unit file, so the
    #     engine install did not complete (this includes the no-usable-Python
    #     case, where HINDSIGHT_UNAVAILABLE_REASON is set)
    # Callers must not read 2 or 3 as a pass. When the reason is set but a unit
    # file exists, a healthy engine from an earlier install survives: probe it.
    [[ "${HAL0_SKIP_HINDSIGHT:-0}" -eq 1 && -z "${HINDSIGHT_UNAVAILABLE_REASON:-}" ]] && return 2
    # Overridable unit path so the probe is drivable through fakes in
    # tests/installer/test_install_smoke_probes.py.
    [[ -f "${HINDSIGHT_UNIT_DST:-/etc/systemd/system/hindsight-api.service}" ]] || return 3
    local resp
    resp="$(curl -fsS -m 10 "http://127.0.0.1:9177/version" 2>/dev/null)" || return 1
    printf '%s' "${resp}" | "${PY}" -I -c 'import json, sys
try:
    sys.exit(0 if json.load(sys.stdin).get("api_version") == sys.argv[1] else 1)
except Exception:
    sys.exit(1)' "${HINDSIGHT_PIN}" 2>/dev/null
}

run_post_install_smoke() {
    local _so_rc=0
    smoke_structured_output || _so_rc=$?
    if [[ "${_so_rc}" -eq 0 ]]; then
        info "structured-output probe ok (gateway /v1, json_object)"
    elif [[ "${_so_rc}" -eq 2 && "${SMOKE_STRUCTURED_NOTE}" == "no model bound yet" ]]; then
        info "structured-output probe skipped — no model bound yet (bind one from the dashboard, then re-run the installer to repeat this probe)"
    elif [[ "${_so_rc}" -eq 2 && "${SMOKE_STRUCTURED_NOTE}" == "could not read the slot list"* ]]; then
        info "structured-output probe skipped — ${SMOKE_STRUCTURED_NOTE}"
    elif [[ "${_so_rc}" -eq 3 ]]; then
        # #2952: advisory only — not added to SMOKE_FAILED, so the summary box
        # shows no "Verify FAILED" for a slow (CPU-only) or busy model.
        warn "structured-output probe timed out after 120s (model slow or busy) — not a verified failure; re-run the installer once the model is loaded to repeat this probe, or check 'hal0 status' and 'journalctl -u hal0-api -n 40'"
    elif [[ "${_so_rc}" -eq 2 ]]; then
        info "structured-output probe skipped — ${SMOKE_STRUCTURED_NOTE}, which the installer will not do (load it, then re-run the installer to repeat this probe)"
    else
        SMOKE_FAILED+=("structured-output")
        if [[ -n "${SMOKE_STRUCTURED_NOTE}" ]]; then
            warn "structured-output probe FAILED — ${SMOKE_STRUCTURED_NOTE}"
        else
            warn "structured-output probe FAILED — a json_object request via the gateway (:${HAL0_PORT}/v1) did not return parseable JSON"
        fi
        warn "  extraction/structured-output consumers are likely broken even if plain chat works — check 'hal0 status' for a loaded model, then 'journalctl -u hal0-api -n 40'"
        # #2131: on an upgraded box the commonest cause is a brain slot the
        # seeding pass downloaded a model for but never bound — the gateway
        # then has nothing to answer with, and a bare probe failure reads like
        # a runner bug. `--check-binding` prints the exact fix, and prints
        # NOTHING when the slot is bound (or when the venv/daemon can't be
        # reached), so a fresh-install failure reads exactly as before.
        # `${VENV_DIR:-}` + the -x test, not a bare expansion: this block runs
        # under `set -euo pipefail`, where an unbound VENV_DIR would abort the
        # install from inside a diagnostic.
        _brain_hint=""
        if [[ -n "${VENV_DIR:-}" && -x "${VENV_DIR}/bin/python" ]]; then
            _brain_hint="$("${VENV_DIR}/bin/python" -I -m hal0.install.brain_model --check-binding 2>/dev/null || true)"
        fi
        if [[ -n "${_brain_hint}" ]]; then
            warn "  ${_brain_hint}"
        fi
    fi
    if smoke_update_check; then
        info "update-check probe ok ('hal0 update --check' exits cleanly)"
    else
        SMOKE_FAILED+=("update-check")
        warn "'${HAL0_BIN} update --check' FAILED — the update path is broken and the next release will not install"
        warn "  re-run '${HAL0_BIN} update --check' to see why (daemon reachability / manifest fetch / cosign verify)"
    fi
    local _me_rc=0
    smoke_memory_engine_version || _me_rc=$?
    if [[ "${_me_rc}" -eq 0 ]]; then
        info "memory-engine version probe ok (hindsight-api ${HINDSIGHT_PIN} on :9177)"
    elif [[ "${_me_rc}" -eq 2 ]]; then
        info "memory-engine check skipped — memory was turned off for this run"
    elif [[ "${_me_rc}" -eq 3 ]]; then
        SMOKE_FAILED+=("memory-engine-version")
        if [[ -n "${HINDSIGHT_UNAVAILABLE_REASON:-}" ]]; then
            warn "memory-engine check FAILED — the memory engine is not installed (${HINDSIGHT_UNAVAILABLE_REASON})"
        else
            warn "memory-engine check FAILED — the memory engine is not installed (its install did not complete)"
        fi
        warn "  set HAL0_HINDSIGHT_PYTHON=/path/to/python3.X (3.11-3.14) and re-run the installer, or set HAL0_SKIP_HINDSIGHT=1 to leave memory out; see the warnings above for the cause"
    else
        SMOKE_FAILED+=("memory-engine-version")
        warn "memory-engine version probe FAILED — :9177/version does not report the pinned ${HINDSIGHT_PIN}"
        warn "  the engine is unreachable or stale; check 'journalctl -u hindsight-api -n 40' and the post-activation migrations output above"
    fi
}

if [[ "${DEV_MODE}" -eq 1 || "${NO_START}" -eq 1 ]]; then
    warn "not starting services automatically (dev / --no-start)."
    warn "  start manually: ${HAL0_BIN} serve --host ${API_BIND_HOST} --port ${HAL0_PORT}"
else
    # Keep root's runtime directory pinned (#1814). podman stores every
    # container's network namespace as a bind mount under /run/user/0/netns.
    # That tmpfs belongs to user-runtime-dir@0.service, which logind STOPS —
    # unmounting the tmpfs — as soon as root's last login session ends. One root
    # SSH login/logout cycle therefore strands the netns of every container that
    # was running at the time, and the next stop/restart of any of them fails
    # teardown with "netavark: open container netns: ... No such file or
    # directory" (exit 125). netavark then leaves that container's DNAT rule
    # behind, and because nftables is first-match, the dead rule permanently
    # shadows the live one: the slot's published port black-holes while the
    # container inside is perfectly healthy, and neither `podman rm -f` nor
    # `podman network reload` clears it.
    #
    # `loginctl enable-linger root` keeps user-runtime-dir@0 up for the life of
    # the boot, independent of sessions, so the netns survives. Measured on a
    # live box (podman 5.7.0): before linger, a container's SandboxKey is valid
    # in the session that created it and dangling in the next one, and removing
    # it leaks the rule; after linger, the SandboxKey survives the session cycle
    # and removal is clean. Idempotent, reversible with `disable-linger`, and a
    # no-op on boxes that already lingered. Repair for boxes that already
    # accumulated leaks: `hal0 doctor ports --fix`.
    #
    # This runs BEFORE anything below starts a long-lived container (#3968).
    # Enabling linger from a run with no root login session (`pct exec`,
    # cloud-init, a CI runner) makes logind mount a fresh /run/user/0 over the
    # plain directory podman had been using, which strands the netns of every
    # container already running — the same leak, caused by the installer.
    if command -v loginctl >/dev/null 2>&1; then
        if [[ -e /var/lib/systemd/linger/root ]]; then
            info "root linger already enabled (container netns survive login cycles)"
        elif loginctl enable-linger root >/dev/null 2>&1; then
            # enable-linger returns before user-runtime-dir@0 has mounted the
            # tmpfs. Wait for it, so no container below starts on the bare
            # directory the mount is about to cover.
            for _ in 1 2 3 4 5 6 7 8 9 10; do
                mountpoint -q /run/user/0 2>/dev/null && break
                sleep 1
            done
            if mountpoint -q /run/user/0 2>/dev/null; then
                info "root linger enabled — keeps /run/user/0/netns alive for podman (#1814)"
            else
                warn "root linger enabled, but /run/user/0 is not mounted yet; if 'hal0 doctor all' reports a stranded netns, restart that container"
            fi
            # A re-run on a box whose linger was off: containers already up
            # were started on the directory the mount just covered, and nothing
            # here can move their netns. Name them so the operator restarts them.
            _pre_linger="$(podman ps --format '{{.Names}}' 2>/dev/null | tr '\n' ' ' || true)"
            if [[ -n "${_pre_linger// /}" ]]; then
                warn "these containers were running before root linger was enabled and must be restarted once: ${_pre_linger}"
                warn "  until then their next stop leaks a port rule; check with '${HAL0_BIN} doctor all' (Container netns)"
            fi
        else
            warn "could not enable root linger; container netns may be destroyed on root logout"
            warn "  run: loginctl enable-linger root   (see 'hal0 doctor ports')"
        fi
    fi

    start_or_restart_api
    if wait_active hal0-api 15; then
        info "hal0-api is running"
        # #2804: active != listening. Hold the HTTP probes below (memory graph
        # check, structured-output smoke) until /api/health answers. Bounded and
        # fail-soft: a slow start warns, it never aborts the install.
        if ! wait_http_ready "http://127.0.0.1:${HAL0_PORT}/api/health" 60; then
            warn "hal0-api is active but /api/health did not answer within 60s; later probes may report false failures"
        fi
    else
        warn "hal0-api failed to start; check 'journalctl -u hal0-api -n 40'"
    fi

    # hal0.target (§6.1 above): enable so multi-user.target pulls it in at
    # boot; `--now` also starts it right away, which pulls in whichever
    # hal0-slot@ units are ALREADY enabled (WantedBy=hal0.target) on this
    # box — harmless no-op on a fresh install with no slots yet.
    if [[ -f "${TARGET_UNIT_DST}" ]]; then
        if systemctl enable --now hal0.target; then
            info "hal0.target enabled — slots will autostart after reboot"
        else
            warn "'systemctl enable --now hal0.target' failed; slots will not autostart after reboot — check 'systemctl status hal0.target'"
        fi
    fi

    # ── Memory engine (Hindsight) ─────────────────────────────────────────────
    # Stand up the local hindsight-api daemon (the shared memory brain) and seed
    # the global shared bank + the hermes private bank. The unit ships in
    # installer/systemd/ but was never installed before, so a fresh box had
    # [memory].enabled=true (hal0.toml default) pointing at a dead engine. The daemon
    # runs in its own venv at ${VAR_DIR}/memory/hindsight/.venv (pinned to the
    # version CT105 runs) with an embedded postgres + local BGE/MiniLM models;
    # its extraction/reflection LLM is hal0/memory on :8080 (used lazily — the
    # unit sets HINDSIGHT_API_SKIP_LLM_VERIFICATION so it binds without a loaded
    # model). Escape hatch: HAL0_SKIP_HINDSIGHT=1.
    #
    # This block only CREATES the venv (fresh install). UPGRADING an existing
    # venv to the pin is the engine-upgrade migration pass
    # (hal0.memory.engine_upgrade, run by run_post_activation_migrations from
    # the migration step earlier in this script and by `hal0 update`), so on a
    # re-run the engine may already have been stopped/started once above —
    # every step below is idempotent against that.
    #
    # HINDSIGHT_PIN must match hal0.memory.engine_upgrade.HINDSIGHT_API_PIN —
    # tests/installer/test_hindsight_pin_lockstep.py enforces it. Kept as a
    # shell literal (not read from the venv) so the fresh-install branch works
    # even when the python side is broken.
    HINDSIGHT_PIN="1.2.3"
    # Space-separated pip requirements installed beside the pin; must match
    # hal0.memory.engine_upgrade.ENGINE_DEP_CONSTRAINTS. Empty at 1.2.3: the
    # engine handles dateparser 1.5 itself and requires it, so the
    # "dateparser<1.5" that 1.2.0 needed (#3533) would make the install
    # unsatisfiable.
    HINDSIGHT_DEP_CONSTRAINTS=""
    HS_DIR="${VAR_DIR}/memory/hindsight"
    HINDSIGHT_UNIT_SRC="${REPO_ROOT}/installer/systemd/hindsight-api.service"
    if [[ "${HAL0_SKIP_HINDSIGHT:-0}" -ne 1 && -f "${HINDSIGHT_UNIT_SRC}" ]]; then
        info "setting up Hindsight memory engine (venv + daemon) — this can take a few minutes…"
        mkdir -p "${HS_DIR}/hf-cache" "${HS_DIR}/.cache"
        if [[ ! -x "${HS_DIR}/.venv/bin/hindsight-api" ]]; then
            # Interpreter decision was made up front by
            # resolve_hindsight_python (preflight): HINDSIGHT_PY is a Python
            # 3.11-3.14. Default to ${PY} if the resolver didn't run.
            hs_py="${HINDSIGHT_PY:-${PY}}"
            "${hs_py}" -I -m venv "${HS_DIR}/.venv"
            hs_pip="${HS_DIR}/.venv/bin/pip"
            "${hs_pip}" install --upgrade pip wheel -q 2>/dev/null || true

            # pip exit codes lie (#2021) and the /health poll below only fires
            # after the unit starts, so prove the install here: the package
            # must install AND import in the venv it was installed into.
            # Failure is not fatal for the whole installer: warn, drop the
            # half-built venv so the next run retries cleanly, and let the
            # `-x hindsight-api` guard below skip the unit/health steps.
            hs_pyver="$("${HS_DIR}/.venv/bin/python" -I -c 'import sys;print("%d.%d"%sys.version_info[:2])' 2>/dev/null || echo '?')"
            # HINDSIGHT_DEP_CONSTRAINTS is empty or a space-separated list of
            # extra requirement specifiers, so it must split into words; quoted,
            # an empty value would reach pip as one empty argument.
            # shellcheck disable=SC2086
            if ! "${hs_pip}" install "hindsight-api==${HINDSIGHT_PIN}" ${HINDSIGHT_DEP_CONSTRAINTS} -q; then
                warn "hindsight-api==${HINDSIGHT_PIN} failed to install on Python ${hs_pyver} — memory engine will be unavailable"
                warn "  set HAL0_HINDSIGHT_PYTHON=/path/to/python3.X (3.11-3.14) and re-run, or set HAL0_SKIP_HINDSIGHT=1"
                rm -rf "${HS_DIR}/.venv"
            elif ! "${HS_DIR}/.venv/bin/python" -I -c 'import hindsight_api' 2>/dev/null; then
                warn "hindsight-api==${HINDSIGHT_PIN} installed but 'import hindsight_api' fails on Python ${hs_pyver} — memory engine will be unavailable"
                warn "  set HAL0_HINDSIGHT_PYTHON=/path/to/python3.X (3.11-3.14) and re-run, or set HAL0_SKIP_HINDSIGHT=1"
                rm -rf "${HS_DIR}/.venv"
            fi
        else
            # Existing venv: upgrading it was the engine-upgrade migration
            # pass's job (see the block comment above) — just report where it
            # landed so a failed pass is visible right here, not only in the
            # migration-step output further up.
            hs_have="$("${HS_DIR}/.venv/bin/python" -I -c 'import importlib.metadata as m; print(m.version("hindsight-api"))' 2>/dev/null || echo '?')"
            if [[ "${hs_have}" == "${HINDSIGHT_PIN}" ]]; then
                info "hindsight-api ${hs_have} already at pin — venv up to date"
            else
                warn "hindsight-api venv present at ${hs_have} (pinned ${HINDSIGHT_PIN}) — the engine-upgrade pass did not converge; see the post-activation migrations output above and re-run after fixing"
            fi
        fi
        # The unit runs as hal0 with HOME=${HS_DIR}; hand it the whole tree.
        chown -R hal0:hal0 "${VAR_DIR}/memory" 2>/dev/null || true
        if [[ -x "${HS_DIR}/.venv/bin/hindsight-api" ]]; then
            # Remember whether the shipped unit differs from the installed one:
            # `enable --now` below only STARTS a stopped unit, it never bounces
            # a running one, so on an upgrade an already-active hindsight-api
            # would keep its old Environment= (e.g. the #1834 extraction
            # limits) until a reboot. Restart it after the reload when the
            # unit changed.
            hs_unit_changed=1
            if cmp -s "${HINDSIGHT_UNIT_SRC}" /etc/systemd/system/hindsight-api.service 2>/dev/null; then
                hs_unit_changed=0
            fi
            # Only an engine that was ALREADY running needs the bounce; on a
            # first install `enable --now` starts it from the new unit, and a
            # restart on top would interrupt its first boot (pg0 init).
            hs_was_active=0
            systemctl is-active --quiet hindsight-api 2>/dev/null && hs_was_active=1
            install -m644 "${HINDSIGHT_UNIT_SRC}" /etc/systemd/system/hindsight-api.service
            # The unit ships HINDSIGHT_API_LLM_API_KEY=hal0-local-noauth — fine
            # while the box has no keys, but once KB-1 auth is on, every
            # extraction/reflect call to /v1 401s and retains fail silently
            # (#1543's engine-side sibling). Hand the engine a real client-tier
            # key via the unit's EnvironmentFile whenever one exists;
            # `hal0 auth rotate` keeps the file fresh afterward.
            # `|| true` on every grep: on an auth-off box these patterns match
            # nothing and grep's exit 1 would abort the whole install under
            # the script's set -e/pipefail (bit a live fresh-install test).
            hs_key=""
            if [[ -f /etc/hal0/api.env ]]; then
                hs_key="$(grep -oP '(?<=^HAL0_CLIENT_KEY=).*' /etc/hal0/api.env 2>/dev/null | head -1 || true)"
                if [[ -z "${hs_key}" ]]; then
                    hs_key="$(grep -oP '(?<=^HAL0_ADMIN_KEY=).*' /etc/hal0/api.env 2>/dev/null | head -1 || true)"
                fi
            fi
            if [[ -n "${hs_key}" ]]; then
                ( umask 027 && printf 'HINDSIGHT_API_LLM_API_KEY=%s\n' "${hs_key}" \
                    > /etc/hal0/hindsight-llm.env )
                chown root:hal0 /etc/hal0/hindsight-llm.env 2>/dev/null || true
            fi
            # #3518 (ADR-0058 decision 3): a new install builds its store with
            # the configured embedder ([memory.models]). The base unit names
            # none, so before the engine's FIRST start hal0 writes its managed
            # drop-in and the embedder record, starts the engine on them, and
            # moves it to the engine default only when that start fails and a
            # start on the default then works. It acts only on a box with no
            # memory store; on any other box (an upgrade, a re-run, a store
            # whose disk is missing) it changes nothing. All of it is
            # hal0.memory.first_start; exit 3 = fell back to the default,
            # 5 = the engine starts on neither embedder, 6 = the model host
            # is unreachable, anything else = the step itself failed.
            hs_first_rc=0
            "${VENV_DIR}/bin/python" -I -m hal0.memory.first_start || hs_first_rc=$?
            case "${hs_first_rc}" in
                0) ;;
                3)
                    warn "the memory engine could not start on the configured embedder; it runs on the engine default instead (see the line above)"
                    warn "  check 'journalctl -u hindsight-api -n 40' for the cause; '${HAL0_BIN} doctor all' shows the recorded embedder"
                    ;;
                5)
                    warn "the memory engine did not start (see the line above); it stays on the configured embedder and keeps retrying"
                    warn "  its first start downloads the embedding and the reranker model; check 'journalctl -u hindsight-api -n 40' and '${HAL0_BIN} doctor all'"
                    ;;
                6)
                    warn "the memory engine could not download its models; it keeps retrying and will start on the configured embedder when the model host is reachable"
                    warn "  check 'journalctl -u hindsight-api -n 40' and '${HAL0_BIN} doctor all'"
                    ;;
                *)
                    warn "the memory engine's embedder could not be set up before its first start (see the line above)"
                    warn "  check 'journalctl -u hindsight-api -n 40' and '${HAL0_BIN} doctor all'"
                    ;;
            esac
            systemctl daemon-reload
            # A unit that reached its start limit (a first start that kept
            # failing above) is refused by `enable --now`, and this file runs
            # under `set -e`: clear the failed state first, and treat a start
            # that still fails like the not-yet-healthy engine below (warn).
            systemctl reset-failed hindsight-api 2>/dev/null || true
            systemctl enable --now hindsight-api \
                || warn "could not enable and start the memory engine; check 'journalctl -u hindsight-api -n 40' and '${HAL0_BIN} doctor all'"
            if [[ "${hs_unit_changed}" -eq 1 && "${hs_was_active}" -eq 1 ]]; then
                info "hindsight-api unit changed — restarting the running engine so it reads the new unit"
                systemctl restart hindsight-api || warn "hindsight-api restart failed; restart it by hand to apply the new unit"
            fi
            # First boot: embedded pg0 init + local embed/rerank model load can
            # take ~30-60s. Skip-LLM-verification means it binds without a model.
            hs_up=0
            for _ in $(seq 1 40); do
                if curl -fsS "http://127.0.0.1:9177/health" >/dev/null 2>&1; then hs_up=1; break; fi
                sleep 3
            done
            if [[ "${hs_up}" -eq 1 ]]; then
                info "hindsight-api is running (memory engine on 127.0.0.1:9177)"
                # Seed the default banks (#3557, ADR-0058 decision 7). The
                # banks come from hal0 itself, never from this script: `hal0
                # memory bank seed` reads the layout record that the
                # post-activation pass above wrote and [memory], so a new
                # store gets hal0:shared and hal0:private (or the banks
                # [memory] bank and private_bank name) and an older store its
                # platform bank alone. It talks to the engine directly, so it
                # does not wait for hal0-api to pick the engine up, and its
                # guard never reconfigures a bank that holds anything: a re-run
                # seeds only a bank that is missing, or empty with no retain
                # mission. The installer's own paths are passed so a --dev
                # prefix is honoured. A failure only warns: hal0-api seeds the
                # same banks once it has the engine. Its exit code tells a
                # seed (0) from nothing to seed (3) and a deferred seed (4).
                seed_rc=0
                HAL0_HOME="${HAL0_HOME_FOR_OWUI}" "${HAL0_BIN}" memory bank seed \
                    --config "${HAL0_TOML}" --state-dir "${VAR_DIR}/state" || seed_rc=$?
                case "${seed_rc}" in
                    0) info "seeded the memory banks this box's layout names" ;;
                    3) info "memory banks already set up; nothing to seed" ;;
                    4) info "memory bank seeding deferred while an embedder switch runs; hal0-api seeds them after it" ;;
                    *) warn "memory bank seeding incomplete — hal0-api seeds them once it has the engine" ;;
                esac
                # #2353: say up front when the extraction slot cannot finish one
                # extraction inside [memory.graph].llm_timeout_s, instead of the
                # operator finding out from an empty bank once the retries run
                # out. One bounded probe (<= 512 prompt + 32 decode tokens, 30 s)
                # when the slot's metrics have no reading. A warning, never a
                # failure: a fresh box usually has no model loaded yet, which
                # the check reports as "could not measure".
                info "checking the memory extraction slot's throughput…"
                "${HAL0_BIN}" memory graph check \
                    || warn "could not check the extraction slot's throughput; run '${HAL0_BIN} memory graph check' once the agent slot has a model loaded"
            else
                warn "hindsight-api not healthy yet: on its first start the engine downloads its embedding and reranker models"
                warn "  check 'journalctl -u hindsight-api -n 40' and '${HAL0_BIN} doctor all'; hal0-api seeds the memory banks once the engine is up"
            fi
        fi
    elif [[ "${HAL0_SKIP_HINDSIGHT:-0}" -ne 1 ]]; then
        # Memory was wanted but the unit this installer ships is not in the
        # tree. Say so here: the closing memory-engine check points back at
        # "the warnings above", and without this line there are none (#4007).
        warn "memory engine not set up on this run — installer/systemd/hindsight-api.service is missing from this install tree; re-download the installer, or set HAL0_SKIP_HINDSIGHT=1 to leave memory out"
    fi

    # Escape hatch: HAL0_SKIP_OPENWEBUI=1 for operators who don't want the
    # bundled chat UI — same "skip now, install later" contract as
    # HAL0_SKIP_HERMES above. `hal0 app install openwebui` (issue #1102 / Q9)
    # runs the identical enable+guard logic below, so skipping here is
    # lossless.
    if [[ -f "${OPENWEBUI_UNIT_DST}" ]]; then
        if [[ "${HAL0_SKIP_OPENWEBUI:-0}" -eq 1 ]]; then
            info "skipping OpenWebUI (HAL0_SKIP_OPENWEBUI=1) — run '${HAL0_BIN} app install openwebui' later"
        # OpenWebUI runs as a podman container (ExecStart=podman run …) — the
        # same runtime as the slots, so the preflight that installed podman
        # already satisfies it. Without a usable runtime the unit would
        # restart-loop with status=203/EXEC, so guard the enable anyway — the
        # dashboard/API are unaffected and the built-in chat works without it.
        elif command -v podman >/dev/null 2>&1 && podman info >/dev/null 2>&1; then
            systemctl enable --now hal0-openwebui
            # OpenWebUI can take a moment to come up while it pulls the
            # image / initialises its sqlite db. Don't fail the installer
            # on a slow first boot; just surface the status.
            if wait_active hal0-openwebui 30; then
                info "hal0-openwebui is running (chat at :3001)"
            else
                warn "hal0-openwebui not yet active; check 'journalctl -u hal0-openwebui -n 40'"
            fi
        else
            # A prior install on a box that has since lost its runtime (or an
            # upgrade where openwebui was enabled) may have left the unit
            # restart-looping with 203/EXEC. Actively quiesce it so the
            # status reflects reality (inactive, not failed/looping).
            systemctl disable --now hal0-openwebui >/dev/null 2>&1 || true
            systemctl reset-failed hal0-openwebui >/dev/null 2>&1 || true
            info "hal0-openwebui not started — no usable container runtime"
            info "  install podman, then: systemctl enable --now hal0-openwebui  (chat at :3001)"
        fi
    fi

    # podman<->Docker FORWARD reconciliation. Only needed when Docker is
    # co-installed alongside podman: Docker sets iptables FORWARD policy to DROP
    # and rewrites the chain on every start, which drops external traffic to
    # podman-published ports (OpenWebUI :3001) — reachable from the host but not
    # from a reverse proxy / LAN client. The hal0-podman-forward unit adds an
    # ACCEPT for the podman0 bridge to DOCKER-USER on each Docker start.
    #
    # Enabled with or without Docker (#3211): its only install target is
    # docker.service, so on a podman-only box it stays inert until Docker shows
    # up. reenable also clears the multi-user.target link older releases made.
    # restart, not --now: --now is a no-op on a unit an older release left
    # active, and the run here covers a Docker that is already up. --no-block so
    # a pending Docker start job cannot hold the install. A masked unit fails
    # reenable and stays masked: that is the operator's opt-out.
    if [[ -f "${PODMAN_FWD_UNIT_DST}" ]]; then
        if systemctl reenable hal0-podman-forward >/dev/null 2>&1 \
            && systemctl restart --no-block hal0-podman-forward >/dev/null 2>&1; then
            info "hal0-podman-forward enabled (keeps podman ports reachable alongside Docker)"
        else
            warn "hal0-podman-forward did not enable; check 'journalctl -u hal0-podman-forward'"
        fi
    fi

    # hal0-agent@hermes — provision Hermes end-to-end on a FRESH install so the
    # box comes up with a fully-configured agent (config.yaml + MCP wiring +
    # personas + skills + install artifacts) WITHOUT a manual bootstrap step.
    # `hal0 agent install hermes` runs the toolchain (python·venv·pip·pipx)
    # then the full bootstrap pipeline in the foreground, chowns the
    # provisioned trees to the hal0 runtime user, and enables the unit. It is
    # multi-minute (pip-installs hermes-agent), so it streams into the install
    # log. Escape hatch: HAL0_SKIP_HERMES=1 for operators who don't want the
    # bundled agent. On UPGRADE installs the venv already exists, so the
    # provision is skipped and the block below just (re)enables the unit.
    # hal0-api is already up at this point (enabled + wait_active above), which
    # the bootstrap preflight requires.
    #
    # §7.4 privilege drop: `agent install hermes` runs here as root, but the CLI
    # itself drops the BOOTSTRAP step to the hal0 user (cli/_provision_hermes) —
    # a root-only prelude installs the /usr/local/bin wrapper + ensures the
    # setgid hal0-owned skeleton, then it re-execs `agent reprovision hermes` as
    # hal0 so config.yaml / personas / provision.json are all born
    # hal0:hal0. Root:root artifacts (seed TOML, driver env, gateway drop-in) go
    # through the hal0-agentenv / hal0-systemctl sudo seams. The remaining root
    # orchestration here (toolchain prereqs, unit enable, gateway install) stays
    # as root. The setgid /var/lib/hal0 + /etc/hal0 skeleton is also applied by
    # `doctor perms --fix` above, before this block.

    # §7.4 root prelude — /usr/local/bin/hermes (+ the hal0-hermes back-compat
    # symlink) is genuinely root-only install infra. Lay it down HERE, in the
    # installer's root context, BEFORE `agent install hermes` runs, so that once
    # that call drops to the unprivileged hal0 user (§7.4) the provisioner finds
    # the wrapper already present and skips it (hermes_provision._copy_wrapper is
    # euid-aware). Installing it in the prelude keeps the sudo seam from ever
    # needing to widen to /usr/local/bin. Capture safety (mirrors _copy_wrapper):
    # a pre-existing FOREIGN hermes (no HAL0_AGENT_ID marker) is backed up to
    # .pre-hal0 before overwrite. Real installs only — dev installs run non-root
    # and the provisioner's euid branch handles the skip.
    if [[ "${DEV_MODE}" -eq 0 && -f "${AGENT_UNIT_DST}" ]]; then
        HERMES_WRAPPER_SRC="${REPO_ROOT}/installer/wrappers/hermes"
        if [[ -f "${HERMES_WRAPPER_SRC}" ]]; then
            if [[ -e /usr/local/bin/hermes ]] && ! grep -q "HAL0_AGENT_ID" /usr/local/bin/hermes 2>/dev/null; then
                cp -p /usr/local/bin/hermes /usr/local/bin/hermes.pre-hal0 2>/dev/null || true
            fi
            install -m 0755 -o root -g root "${HERMES_WRAPPER_SRC}" /usr/local/bin/hermes
            ln -sfn /usr/local/bin/hermes /usr/local/bin/hal0-hermes
            info "wrote /usr/local/bin/hermes (+ hal0-hermes symlink) — §7.4 root prelude"
        else
            warn "${HERMES_WRAPPER_SRC} not found — hermes wrapper not pre-installed"
        fi
    fi

    # hermes-gateway's on/off state, captured BEFORE anything below can
    # enable it (#2807). On the repair path (unit present, venv missing)
    # `hal0 agent install hermes` runs its own gateway install, which ends in
    # `systemctl enable --now hermes-gateway.service`
    # (src/hal0/cli/agent_commands.py, _install_hermes_gateway), and the
    # gateway block further down lays the unit down from hal0's template
    # (#2943). Both consult
    # this one capture. `_gateway_was_active` records a unit that is disabled
    # but running, so the installer doesn't stop it.
    _gateway_state="$(unit_enable_state hermes-gateway.service)"
    _gateway_was_active=0
    systemctl is-active --quiet hermes-gateway.service 2>/dev/null && _gateway_was_active=1
    # A box a 1.6.0 nightly installed has no hermes-gateway.service, only
    # upstream's suffixed unit (#2943), and a move killed half way leaves a
    # disabled, stopped hermes-gateway.service beside the enabled suffixed
    # unit (#2950). Either way the suffixed unit's on/off state is the
    # operator's choice, which the template install carries over. The `state`
    # verb applies the same ownership rule as the move
    # (hermes_gateway_regen.canonical_owns_state), so ask it whenever the
    # canonical unit might not own the state: not there, or neither on,
    # masked nor running.
    if [[ -x "${VENV_DIR}/bin/python" && "${_gateway_was_active}" -eq 0 ]] \
        && [[ "${_gateway_state}" != enabled* && "${_gateway_state}" != masked* ]]; then
        _eff="$("${VENV_DIR}/bin/python" -I -m hal0.agents.hermes_gateway_regen state 2>/dev/null || true)"
        if [[ -n "${_eff}" && "${_eff%% *}" != "not-found" && "${_eff%% *}" != "unknown" ]]; then
            _gateway_state="${_eff%% *}"
            [[ "${_eff##* }" == "1" ]] && _gateway_was_active=1
        fi
    fi
    # The record that THIS installer stopped the assistant from the setup
    # screens (root-only, one line per unit it disabled: `agent`, `gateway`),
    # read here, before the provisioning and enable blocks below can change
    # anything. A lift ends the stop: a confirmed run of the setup screens with
    # the assistant ON (HAL0_HERMES_STOP=0), or the person enabling the agent
    # unit by hand since (it reads enabled now, which this run has not caused).
    # A stop signal in this same run wins over both: it stops again below.
    # Strict read: known words only, a link is never followed, and anything
    # else makes the record "damaged": still present, nothing in it trusted.
    _hermes_record="$(hal0_hermes_stop_record_path)"
    _hermes_rec="none"
    _hermes_rec_gateway=0
    _hermes_rec_gateway_runtime=0
    if hal0_hermes_stop_record_present; then
        _hermes_rec="damaged"
        if [[ -f "${_hermes_record}" && ! -L "${_hermes_record}" ]]; then
            _hermes_rec="ok"
            _hermes_rec_lines=0
            while IFS= read -r _hermes_rec_line || [[ -n "${_hermes_rec_line}" ]]; do
                _hermes_rec_lines=$((_hermes_rec_lines + 1))
                case "${_hermes_rec_line}" in
                    agent) ;;
                    gateway) _hermes_rec_gateway=1 ;;
                    gateway-runtime) _hermes_rec_gateway=1; _hermes_rec_gateway_runtime=1 ;;
                    *) _hermes_rec="damaged" ;;
                esac
            done < "${_hermes_record}" 2>/dev/null || _hermes_rec="damaged"
            [[ "${_hermes_rec_lines}" -ge 1 && "${_hermes_rec_lines}" -le 8 ]] || _hermes_rec="damaged"
        fi
        [[ "${_hermes_rec}" == "ok" ]] || { _hermes_rec_gateway=0; _hermes_rec_gateway_runtime=0; }
    fi
    _hermes_agent_state="$(unit_enable_state hal0-agent@hermes.service)"
    # Held: the stop stays. A stop signal in this run always holds it; otherwise
    # it holds while it is in force (facts.sh: a record, not a gateway-only
    # leftover of a lift, and the agent unit not enabled by hand) and this run
    # was not confirmed ON on the setup screens. A record that is not held is
    # lifted. The same function answers the facts the screens read.
    _hermes_held=0
    _hermes_lift=0
    if [[ "${_hermes_rec}" != "none" ]]; then
        if [[ "${HAL0_HERMES_STOP:-}" == "1" ]] \
            || { [[ "${HAL0_HERMES_STOP:-}" != "0" ]] && hal0_hermes_stop_in_force "${_hermes_agent_state}"; }; then
            _hermes_held=1
        else
            _hermes_lift=1
            # A gateway this installer disabled is read as "on", not as the
            # person's own off switch (for one that was only on for this boot,
            # as on for this boot). One the person masked since, or that is
            # enabled already, stays as it is: nothing is ever unmasked.
            if [[ "${_hermes_rec_gateway}" -eq 1 ]]; then
                case "${_gateway_state}" in
                    masked* | enabled*) ;;
                    *)
                        _gateway_state="enabled"
                        [[ "${_hermes_rec_gateway_runtime}" -eq 1 ]] && _gateway_state="enabled-runtime"
                        ;;
                esac
            fi
        fi
    fi
    _hermes_install_args=()
    unit_state_off "${_gateway_state}" && _hermes_install_args+=(--no-gateway)

    # Taken before the provisioning block below: a box that already has Hermes
    # never runs `agent install hermes`, so the terminal-tool answer needs its own
    # way in (the apply block after it).
    _hermes_was_provisioned=0
    [[ -x "/var/lib/hal0/venvs/hermes/bin/hermes" ]] && _hermes_was_provisioned=1

    if [[ -f "${AGENT_UNIT_DST}" && ! -x "/var/lib/hal0/venvs/hermes/bin/hermes" ]]; then
        if [[ "${HAL0_SKIP_HERMES:-0}" -eq 1 ]]; then
            info "skipping hermes provisioning (HAL0_SKIP_HERMES=1) — run '${HAL0_BIN} agent install hermes' later"
        # `agent install hermes` enables and starts the agent: while the stop
        # from the setup screens holds, this run does not provision either.
        elif [[ "${_hermes_held:-0}" -eq 1 ]]; then
            info "the assistant (Hermes) was stopped from the setup screens; it is not reinstalled until it is turned on again there, or with '${HAL0_BIN} agent install hermes' by hand"
        # `hal0 agent install hermes` checks the pinned hermes-agent commit
        # out of a git mirror under /var/lib/hal0/hermes (ADR-0032), so it
        # needs a working `git`. The
        # general preflight (above, ~L346) doesn't cover git, so a stock
        # minimal image without it sailed through every earlier check only to
        # have this step die deep inside the build with a missing `git`
        # (#1726). Gate here as a FAST, install.sh-local defense-in-depth
        # check: HAL0_GIT_REQUIRED=1 auto-installs it via the detected
        # package manager before we even shell out to the CLI. The
        # AUTHORITATIVE fix lives in installer/agents/hermes-prereqs.sh (also
        # updated for #1726) — that script is the shared choke point for
        # BOTH this inline call and the standalone/deferred `hal0 agent
        # install hermes` an operator runs manually later, so it's the one
        # place that must not miss git regardless of entry point (#1727
        # review). Consistent with the #1584 graceful-degradation precedent,
        # a git install failure here does NOT abort the overall install — it
        # fails this provisioning step loudly, with a git-specific
        # remediation line, exactly like any other Hermes provisioning
        # failure below.
        elif ! HAL0_GIT_REQUIRED=1 preflight_git; then
            warn "hermes provisioning skipped — git is required (the Hermes release builder checks hermes-agent out of a git mirror) and could not be installed"
            warn "  install git manually ($(pkg_install_cmd git 2>/dev/null || echo 'via your distro package manager')), then run '${HAL0_BIN} agent install hermes'"
        else
            info "provisioning Hermes agent (toolchain + bootstrap) — this can take a few minutes…"
            if "${HAL0_BIN}" agent install hermes "${_hermes_install_args[@]}"; then
                info "hermes provisioned — config.yaml + MCP servers + skills wired"
            else
                warn "hermes provisioning failed — run '${HAL0_BIN} agent install hermes' manually"
                warn "  diagnose with '${HAL0_BIN} agent log hermes' / '${HAL0_BIN} agent status hermes'"
            fi
        fi
    fi

    # A box that already has Hermes keeps its recorded terminal-tool decision
    # unless this run was given an explicit answer (HAL0_HERMES_TERMINAL: the
    # prompt, the setup screens or the environment). The provisioning above only
    # runs on a box without Hermes, so here the answer is applied by
    # `hal0 agent reprovision hermes`: its root prelude records the answer, it
    # re-renders config.yaml from it, and it restarts the agent and gateway.
    # Without an answer nothing runs and the recorded decision stays.
    # An OFF answer is applied also when this run skips the assistant
    # (HAL0_SKIP_HERMES=1): the setup screens export both variables when the
    # assistant is turned off, and an agent installed earlier must not keep a
    # root-equivalent tool the person turned off. An ON answer is not applied
    # when the assistant is skipped.
    if [[ "${_hermes_was_provisioned}" -eq 1 && -f "${AGENT_UNIT_DST}" ]]; then
        _ht_value="${HAL0_HERMES_TERMINAL:-}"
        _ht_value="${_ht_value,,}"
        _ht_value="${_ht_value//[[:space:]]/}"
        if [[ "${HAL0_SKIP_HERMES:-0}" -eq 1 ]]; then
            case "${_ht_value}" in
                0|false|no|off|n) ;;
                *) _ht_value="" ;;
            esac
        fi
        case "${_ht_value}" in
            1|true|yes|on|y|0|false|no|off|n)
                info "applying the Hermes terminal-tool answer to the installed agent (hal0 agent reprovision hermes)…"
                if "${HAL0_BIN}" agent reprovision hermes; then
                    info "Hermes terminal tool: applied (HAL0_HERMES_TERMINAL=${_ht_value})"
                else
                    warn "applying the Hermes terminal-tool answer failed — the terminal tool's state on this box may not match what was chosen"
                    warn "  turn it off with 'hal0 agent install hermes --no-terminal-tool'; diagnose with '${HAL0_BIN} agent log hermes'"
                fi
                ;;
        esac
        unset _ht_value
    fi

    # An installed assistant that a confirmed run of the setup screens turned
    # off is stopped and disabled, not removed: its venv, its data and its
    # settings stay, and a later run with the assistant on enables it again
    # through the block below. HAL0_HERMES_STOP is 1 only when the answers
    # reader printed it for origin wizard with the screens-shown marker and the
    # assistant off (installer/lib/answers.sh unsets an inherited one and
    # refuses it for any other origin), so a skip flag, HAL0_SKIP_HERMES=1, a
    # file document, a saved document or a headless run never gets here. This
    # step does not run at all under --dev or --no-start (the service-start
    # branch it lives in is skipped). It disables exactly the units the block
    # below would enable: the agent unit, and the gateway unit when its state
    # was enabled; a masked or disabled gateway, and one started by hand, are
    # left as they are. Linger for hal0, the dashboard proxy, containers, the
    # venv and /var/lib/hal0 are not touched.
    _hermes_stop_signal=0
    if [[ "${HAL0_HERMES_STOP:-}" == "1" && "${_hermes_was_provisioned}" -eq 1 && -f "${AGENT_UNIT_DST}" ]]; then
        _hermes_stop_signal=1
        _hermes_stop_failed=0
        _hermes_stop_did=0
        _hermes_stop_gateway=0
        systemctl is-active --quiet hal0-agent@hermes.service 2>/dev/null && _hermes_stop_did=1
        [[ "${_hermes_agent_state:-}" == enabled* ]] && _hermes_stop_did=1
        # Enabled for this boot only: a plain disable would leave it enabled.
        _hermes_agent_runtime=()
        [[ "${_hermes_agent_state:-}" == "enabled-runtime" ]] && _hermes_agent_runtime=(--runtime)
        systemctl disable ${_hermes_agent_runtime[@]+"${_hermes_agent_runtime[@]}"} --now hal0-agent@hermes.service || _hermes_stop_failed=1
        # Every gateway unit that is really enabled or running, whichever name
        # it has: the canonical hermes-gateway.service and hal0's hashed
        # hermes-gateway-<hash>.service (named by the module's read-only
        # `units` verb). Each is disabled and stopped where it stands. This
        # step never calls `migrate`: that enables and starts the canonical
        # unit when the hashed one was enabled, and turns linger on, which a
        # "stop" must not do. The move onto the canonical name is left to the
        # lift (`hermes_gateway_regen install` does it). A masked unit is never
        # touched or unmasked; a disabled unit that runs (started by hand,
        # "will be stopped" was confirmed) is stopped, and not named in the
        # record.
        _gw_units=(hermes-gateway.service)
        if [[ -x "${VENV_DIR}/bin/python" ]]; then
            while IFS= read -r _gw_name; do
                if [[ "${_gw_name}" =~ ^hermes-gateway-[0-9a-f]{8}\.service$ ]]; then
                    _gw_units+=("${_gw_name}")
                fi
            done < <("${VENV_DIR}/bin/python" -I -m hal0.agents.hermes_gateway_regen units 2>/dev/null || true)
        fi
        _hermes_stop_gateway_word="gateway"
        for _gw_unit in "${_gw_units[@]}"; do
            _gw_now="$(unit_enable_state "${_gw_unit}")"
            _gw_act=0
            systemctl is-active --quiet "${_gw_unit}" 2>/dev/null && _gw_act=1
            case "${_gw_now}" in
                masked*) ;;
                enabled-runtime)
                    systemctl disable --runtime --now "${_gw_unit}" || _hermes_stop_failed=1
                    _hermes_stop_gateway=1
                    _hermes_stop_gateway_word="gateway-runtime"
                    ;;
                enabled*)
                    systemctl disable --now "${_gw_unit}" || _hermes_stop_failed=1
                    _hermes_stop_gateway=1
                    _hermes_stop_gateway_word="gateway"
                    ;;
                *)
                    if [[ "${_gw_act}" -eq 1 ]]; then
                        systemctl disable --now "${_gw_unit}" || _hermes_stop_failed=1
                        _hermes_stop_did=1
                    fi
                    ;;
            esac
        done
        [[ "${_hermes_stop_gateway}" -eq 1 ]] && _hermes_stop_did=1
        # Stopped means: afterwards no gateway unit of either name is enabled or
        # active, and neither is the agent. The effective gateway is asked too
        # (`state`), for a hashed unit the `units` verb did not name. What is
        # still on is named in the warning.
        _hermes_stop_left=()
        for _gw_unit in "${_gw_units[@]}"; do
            _gw_now="$(unit_enable_state "${_gw_unit}")"
            if systemctl is-active --quiet "${_gw_unit}" 2>/dev/null || [[ "${_gw_now}" == enabled* ]]; then
                _hermes_stop_failed=1
                _hermes_stop_left+=("${_gw_unit}")
            fi
        done
        if [[ -x "${VENV_DIR}/bin/python" ]]; then
            _gw_eff="$("${VENV_DIR}/bin/python" -I -m hal0.agents.hermes_gateway_regen state 2>/dev/null || true)"
            case "${_gw_eff%% *}" in enabled*) _hermes_stop_failed=1 ;; esac
            [[ -n "${_gw_eff}" && "${_gw_eff##* }" == "1" ]] && _hermes_stop_failed=1
        fi
        if systemctl is-active --quiet hal0-agent@hermes.service 2>/dev/null \
            || [[ "$(unit_enable_state hal0-agent@hermes.service)" == enabled* ]]; then
            _hermes_stop_failed=1
            _hermes_stop_left+=(hal0-agent@hermes.service)
        fi
        if [[ "${_hermes_stop_failed}" -eq 0 ]]; then
            COMPONENT_STATES["hermes"]="stopped"
            # The record keeps what an earlier stop named: it is never reduced.
            # A damaged one is left as it is (and already warned about).
            if [[ "${_hermes_rec:-none}" == "damaged" ]]; then
                warn "${_hermes_record} is not a record this installer wrote — leaving it as it is; it still holds the assistant stopped"
            else
                _hermes_rec_text="agent"$'\n'
                # `gateway-runtime`: the gateway was on for this boot only, and a
                # lift turns it on for this boot only again.
                if [[ "${_hermes_stop_gateway}" -eq 1 ]]; then
                    _hermes_rec_text+="${_hermes_stop_gateway_word}"$'\n'
                elif [[ "${_hermes_rec_gateway_runtime:-0}" -eq 1 ]]; then
                    _hermes_rec_text+="gateway-runtime"$'\n'
                elif [[ "${_hermes_rec_gateway:-0}" -eq 1 ]]; then
                    _hermes_rec_text+="gateway"$'\n'
                fi
                if nofollow dir --create --owner root:root --mode 0755 --expect root "${_hermes_record%/*}" \
                    && printf '%s' "${_hermes_rec_text}" \
                        | nofollow write --owner root:root --mode 0644 --require-trusted-dir "${_hermes_record}"; then
                    :
                else
                    warn "could not write ${_hermes_record} — a later run without the setup screens may start the assistant again"
                fi
            fi
            if [[ "${_hermes_stop_did}" -eq 1 ]]; then
                info "the assistant (Hermes) was stopped and disabled; it stays installed and stays stopped across upgrades and unattended runs until it is turned on again on the setup screens or with 'systemctl enable --now hal0-agent@hermes'"
            else
                info "the assistant (Hermes) was already stopped and stays stopped; it stays installed, and stays stopped across upgrades and unattended runs until it is turned on again on the setup screens or with 'systemctl enable --now hal0-agent@hermes'"
            fi
        else
            COMPONENT_STATES["hermes"]="stop-failed"
            # Name what is still on, the hashed unit too, and put every unit
            # that may still be on in the command to run by hand.
            _gw_left_text="the gateway named by 'hermes_gateway_regen state'"
            if [[ "${#_hermes_stop_left[@]}" -gt 0 ]]; then
                _gw_left_text="${_hermes_stop_left[*]}"
            fi
            warn "the assistant (Hermes) may still be running — stopping it failed (still on: ${_gw_left_text}); run 'systemctl disable --now hal0-agent@hermes.service ${_gw_units[*]}' by hand (component state: stop-failed)"
        fi
        unset _hermes_stop_failed _hermes_stop_did _hermes_stop_gateway _hermes_stop_gateway_word _hermes_stop_left _hermes_agent_runtime
        unset _gw_now _gw_act _gw_eff _gw_name _gw_unit _gw_units _gw_left_text _hermes_rec_text
    elif [[ "${_hermes_held:-0}" -eq 1 && -f "${AGENT_UNIT_DST}" ]]; then
        # Stopped from the setup screens earlier and nobody has turned it on
        # since: this run (an upgrade, headless, --answers, saved answers) does
        # not enable or start it, nor install or enable its gateway, and (see
        # the provisioning block above) does not reinstall it when its venv is
        # gone. The hold does not depend on the venv.
        _hermes_stop_signal=1
        COMPONENT_STATES["hermes"]="stopped"
        if [[ "${_hermes_rec}" == "damaged" ]]; then
            warn "${_hermes_record} is not a record this installer wrote — treating the assistant as stopped from the setup screens; nothing in it is used"
        fi
        if [[ "${_hermes_was_provisioned}" -eq 1 ]]; then
            info "the assistant (Hermes) was stopped from the setup screens and stays stopped; start it again with 'systemctl enable --now hal0-agent@hermes' or turn it on on the setup screens"
        fi
    fi

    # Enable the unit + gateway for both fresh (just-provisioned) and upgrade
    # installs. `hal0 agent install hermes` already enables the agent unit, so
    # the enable here is idempotent; it also covers the upgrade path where no
    # provision ran, plus the system-scope gateway (which the provision does
    # not install).
    if [[ -f "${AGENT_UNIT_DST}" && -x "/var/lib/hal0/venvs/hermes/bin/hermes" && "${_hermes_stop_signal}" -ne 1 ]]; then
        # Non-fatal: a hermes start hiccup must NOT abort an otherwise-good
        # install (hal0-api + chat are already up). Under `set -e` a failed
        # `enable --now` (e.g. the unit tripped StartLimitBurst) would fire the
        # ERR trap; `|| warn` downgrades it to the wait_active warning below.
        systemctl enable --now hal0-agent@hermes.service \
            || warn "hal0-agent@hermes enable returned non-zero — continuing (check 'journalctl -u hal0-agent@hermes -n 40')"
        if wait_active hal0-agent@hermes.service 20; then
            info "hal0-agent@hermes is running (its dashboard and chat listen on 127.0.0.1:9119)"
        else
            warn "hal0-agent@hermes not yet active; check 'journalctl -u hal0-agent@hermes -n 40'"
        fi
        # Gateway (Telegram/Discord) also runs as a SYSTEM service under
        # the hal0 user, same posture as the dashboard above. The bootstrap
        # provisioner has already written the secrets drop-in
        # (/etc/systemd/system/hermes-gateway.service.d/10-hal0-secrets.conf),
        # so the first start already has the platform tokens.
        #
        # The unit comes from hal0's own template (#2943), rendered as root
        # from fixed paths by hal0's venv: `python -m
        # hal0.agents.hermes_gateway_regen install`. Root never runs Hermes.
        # Under the v0.22.4 pin, upstream's `hermes gateway install --system`
        # run as root resolves its default home from root's ACCOUNT home
        # (/root/.hermes), so with HOME=/var/lib/hal0 it named the unit
        # hermes-gateway-<hash>.service, baked the release it ran from into
        # ExecStart (pruned at the next activation), skipped hal0's drop-ins
        # and left a stray /root/.hermes. The template also moves a gateway
        # off such a hashed unit, keeping its on/off state, and turns linger
        # on for hal0. It never enables or starts the canonical unit; the
        # off switch and the enable below decide that.
        GATEWAY_UNIT_DST="${UNIT_DIR}/hermes-gateway.service"
        info "installing system-scope hermes gateway (User=hal0)"
        #
        # Off switch (#2807, using the capture above the provisioning block):
        #   - masked: the unit file is a /dev/null symlink. Never write through
        #     a mask, so nothing is written at all.
        #   - masked-runtime: a /run mask, which systemd only reports while
        #     there is no /etc file. Nothing is written either: an /etc file
        #     would shadow the mask (#3024).
        #   - disabled: refresh the unit file and leave it off (the disable
        #     below).
        if [[ "${_gateway_state}" == masked* ]]; then
            # Nothing is written through a persistent mask (the /etc unit path
            # is a /dev/null symlink), nor next to a runtime one: a /run mask
            # only holds while there is no /etc file, so writing one would
            # shadow it and turn the gateway back on (#3024). A suffixed
            # gateway still running beside either mask is moved off: `migrate`
            # keeps the mask and stops and removes the suffixed unit, so the
            # mask means off (#2950).
            _gw_rc=0
            "${VENV_DIR}/bin/python" -I -m hal0.agents.hermes_gateway_regen migrate || _gw_rc=$?
            gateway_install_note "${_gw_rc}" \
                "suffixed hermes-gateway unit not moved off — re-run '${HAL0_BIN} agent install hermes'"
            # The mask leaves no gateway unit file to enable: after the
            # unmask, `hal0 agent install hermes` lays it down and turns it
            # on (#3025).
            unit_left_off_note hermes-gateway.service "${_gateway_state}" \
                "${HAL0_BIN} agent install hermes"
        else
            _gw_rc=0
            "${VENV_DIR}/bin/python" -I -m hal0.agents.hermes_gateway_regen install || _gw_rc=$?
            gateway_install_note "${_gw_rc}" \
                "hermes-gateway unit not installed — Telegram/Discord bridge unavailable; continuing"
            # ADR-0032 decision 12: the unit must name only stable paths under
            # /var/lib/hal0/hermes/current/. The template already does; the
            # normaliser stays as the backstop for a unit left from an earlier
            # run. A unit that still names a release is left disabled.
            if ! "${VENV_DIR}/bin/python" -I -m hal0.agents.hermes_gateway_unit; then
                warn "hermes-gateway unit still names a release path — leaving the gateway disabled; re-run '${HAL0_BIN} agent install hermes'"
                if ! unit_state_off "${_gateway_state}"; then
                    systemctl disable --now hermes-gateway.service >/dev/null 2>&1 || true
                fi
                _gateway_state="disabled"
            fi
        fi
        if unit_state_off "${_gateway_state}"; then
            if [[ "${_gateway_state}" != masked* ]]; then
                systemctl daemon-reload
                # Belt and braces for a generator that enables or starts it
                # anyway. A gateway that was disabled but running (started by
                # hand) keeps running: plain `disable`. Otherwise `--now` also
                # stops anything this run started.
                if [[ "${_gateway_was_active}" -eq 1 ]]; then
                    systemctl disable hermes-gateway.service >/dev/null 2>&1 || true
                else
                    systemctl disable --now hermes-gateway.service >/dev/null 2>&1 || true
                fi
                unit_left_off_note hermes-gateway.service "${_gateway_state}"
            fi
        elif [[ -f "${GATEWAY_UNIT_DST}" ]]; then
            # Only enable/start if hermes actually laid down the unit. If the
            # install genuinely failed the file is absent; `systemctl enable`
            # would otherwise emit a scary "Unit file … does not exist" error
            # and trip the ERR trap. Skip honestly with a warning instead.
            systemctl daemon-reload
            # enabled-runtime lasts until the next boot; keep it that way.
            _gw_runtime=()
            [[ "${_gateway_state}" == "enabled-runtime" ]] && _gw_runtime=(--runtime)
            systemctl enable ${_gw_runtime[@]+"${_gw_runtime[@]}"} --now hermes-gateway.service \
                || warn "hermes-gateway enable returned non-zero — continuing (check 'journalctl -u hermes-gateway -n 40')"
            if wait_active hermes-gateway.service 20; then
                info "hermes-gateway is running (Telegram/Discord)"
            else
                warn "hermes-gateway not yet active; check 'journalctl -u hermes-gateway -n 40'"
            fi
        else
            warn "hermes-gateway unit not installed (${GATEWAY_UNIT_DST} missing) — Telegram/Discord bridge unavailable"
            warn "  retry with 'sudo ${HAL0_BIN} agent install hermes'"
        fi
    elif [[ -f "${AGENT_UNIT_DST}" ]]; then
        # No venv after the provision block: it was skipped (HAL0_SKIP_HERMES=1)
        # or failed. The warnings above already explain; this is the summary line.
        # (Not after a stop: the stop step above already said what it did.)
        if [[ "${_hermes_stop_signal}" -ne 1 ]]; then
            info "hal0-agent@hermes not enabled — provision with '${HAL0_BIN} agent install hermes'"
        fi
    fi

    # The lift is complete once the block above has run (agent enabled and
    # started, a gateway the record named enabled again): the record goes. The
    # record is root's, in a root-only folder; `rm -f` on a link removes the link.
    # The record goes only when everything it names is back: a gateway it names
    # that does not read enabled now (the install or the enable failed) stays
    # named, alone, so the next run still enables it instead of reading it as
    # the person's own off switch. A gateway-only record is not a stop: the
    # next run lifts again (facts.sh hal0_hermes_stop_in_force).
    if [[ "${_hermes_lift:-0}" -eq 1 && -f "${AGENT_UNIT_DST}" && -x "/var/lib/hal0/venvs/hermes/bin/hermes" ]]; then
        _hermes_rec_keep=""
        if [[ "${_hermes_rec}" == "ok" && "${_hermes_rec_gateway}" -eq 1 ]]; then
            case "$(unit_enable_state hermes-gateway.service)" in
                enabled* | masked*) ;;
                *)
                    _hermes_rec_keep="gateway"
                    [[ "${_hermes_rec_gateway_runtime}" -eq 1 ]] && _hermes_rec_keep="gateway-runtime"
                    ;;
            esac
        fi
        if [[ -n "${_hermes_rec_keep}" ]]; then
            if nofollow dir --create --owner root:root --mode 0755 --expect root "${_hermes_record%/*}" \
                && printf '%s\n' "${_hermes_rec_keep}" \
                    | nofollow write --owner root:root --mode 0644 --require-trusted-dir "${_hermes_record}"; then
                warn "the assistant (Hermes) was turned on again, but its gateway is not enabled yet: ${_hermes_record} keeps the gateway; the next run enables it again (or run 'systemctl enable --now hermes-gateway')"
            else
                warn "could not rewrite ${_hermes_record} — the gateway is not enabled; run 'systemctl enable --now hermes-gateway' by hand"
            fi
        elif rm -f "${_hermes_record}"; then
            info "the assistant (Hermes) was turned on again: the stop from the setup screens is lifted"
        else
            warn "could not remove ${_hermes_record} — the assistant is running; remove the file by hand so a later run does not hold it stopped"
        fi
        unset _hermes_rec_keep
    fi

    # ── Optional: pi coding agent (cli-kind bundled agent; spec 2026-08-31) ──
    # pi is a terminal coding tool (CLI/TUI), not a daemon — it has no systemd
    # unit and coexists with Hermes (single-pick only applies between
    # daemon-kind agents). Unlike Hermes it rides the thin API-driven install
    # path (`hal0 agent install pi` → POST /api/agents/install), so it must
    # run AFTER hal0-api is up (start_or_restart_api + wait_active above),
    # not merely after the Hermes block. Skipped on --dev / --no-start (no
    # daemon listening). There is no prompt here: the component checklist (or
    # HAL0_INSTALL_PI=1) is the opt-in, and HAL0_SKIP_PI=1 the opt-out.
    if [[ "${DEV_MODE}" -eq 0 && "${NO_START}" -eq 0 ]] \
       && ! command -v pi >/dev/null 2>&1; then
        if [[ "${HAL0_SKIP_PI:-0}" != 1 && "${HAL0_INSTALL_PI:-0}" == 1 ]]; then
            "${HAL0_BIN}" agent install pi || warn "pi install failed — retry later with: sudo ${HAL0_BIN} agent install pi"
        else
            info "pi (terminal coding agent) not installed. Add it later with: sudo ${HAL0_BIN} agent install pi"
        fi
    fi

    # Last verify action before the summary (#2066): everything the probes
    # depend on — hal0-api, slots, the steward/agent model pulls — is as up
    # as this install will get it. Fail-soft by construction (see the probe
    # definitions above the Service start branch).
    run_post_install_smoke

fi

# Real LAN IPv4 addresses — filtered to skip container / virtual bridge
# interfaces (podman/cni/docker/veth/flannel/virbr/...). Without this filter,
# `hostname -I` leaks noise like the podman 10.88.0.1 gateway into the "Reach
# hal0 at" list and can even pick it as the primary HOST. Falls back to
# `hostname -I` (then localhost) when iproute2 is unavailable.
lan_ipv4s() {
    if command -v ip >/dev/null 2>&1; then
        ip -o -4 addr show scope global 2>/dev/null | awk '
            $2 ~ /^(lo|podman|cni|docker|veth|br-|flannel|kube|virbr|tailscale)/ { next }
            { sub(/\/.*/, "", $4); print $4 }'
    else
        hostname -I 2>/dev/null | tr ' ' '\n'
    fi
}

HOST="$(lan_ipv4s | head -1)"
[[ -z "${HOST}" ]] && HOST="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
[[ -z "${HOST}" ]] && HOST=localhost

# ── Reachability discovery ─────────────────────────────────────────────────
# Build a list of "label\turl" pairs covering every interface the user
# might browse from. Always-tab-separated so the renderer can split.
# Failures are silent: a missing tailscale binary just means no
# Tailscale entry; nothing in this block can fail the installer.
REACH_LINES=()

DASHBOARD_URL="http://${HOST}:${HAL0_PORT}/"
# Real LAN IPv4s (container/bridge interfaces filtered out — see lan_ipv4s).
for ip in $(lan_ipv4s); do
    REACH_LINES+=("LAN"$'\t'"http://${ip}:${HAL0_PORT}/")
done
# Tailscale — show whichever tailnet IPs are present. Never fatal.
if command -v tailscale >/dev/null 2>&1; then
    for ts in $(tailscale ip -4 2>/dev/null) $(tailscale ip -6 2>/dev/null); do
        # Bracket IPv6 for URL grammar.
        if [[ "$ts" == *:* ]]; then
            REACH_LINES+=("Tailscale"$'\t'"http://[${ts}]:${HAL0_PORT}/")
        else
            REACH_LINES+=("Tailscale"$'\t'"http://${ts}:${HAL0_PORT}/")
        fi
    done
fi
# Up to 2 globally-routable IPv6 addresses — useful for direct LAN
# access on dual-stack networks. `ip` is in iproute2; on non-Linux
# exotic minimal containers it may be missing — silent skip.
if command -v ip >/dev/null 2>&1; then
    v6_addrs=$(ip -6 addr show scope global 2>/dev/null | awk '/inet6/{print $2}' | cut -d/ -f1 | head -2)
    for v6 in $v6_addrs; do
        REACH_LINES+=("IPv6"$'\t'"http://[${v6}]:${HAL0_PORT}/")
    done
fi


# ── QR code ────────────────────────────────────────────────────────────────
# Render a QR for DASHBOARD_URL above the summary box if qrencode is on
# PATH. Skipped in --dev / --no-start (no daemon listening, so the URL
# would 404). HAL0_NO_QR=1 forces skip on headless runs; missing
# qrencode binary is a silent soft-skip — it's documented as optional.
if [[ "${DEV_MODE}" -eq 0 && "${NO_START}" -eq 0 \
      && -z "${HAL0_NO_QR:-}" ]] \
   && command -v qrencode >/dev/null 2>&1; then
    printf '\n   %sScan to open:%s  %s%s%s\n\n' "${DIM}" "${RST}" "${BLU}" "${DASHBOARD_URL}" "${RST}"
    qrencode -t ANSIUTF8 -m 2 "${DASHBOARD_URL}" 2>/dev/null | sed 's/^/   /' || true
fi

# Build the summary lines into an array, then hand off to ui_box. Lines
# are pre-padded so the column layout reads cleanly inside the box.
SUMMARY_LINES=(
    "$(printf 'CLI         %s%s%s' "${BLU}" "${HAL0_BIN}" "${RST}")"
    "$(printf 'Config      %s%s%s' "${BLU}" "${ETC_DIR}" "${RST}")"
    "$(printf 'Data        %s%s%s' "${BLU}" "${VAR_DIR}" "${RST}")"
)
if [[ "${DEV_MODE}" -eq 0 && "${NO_START}" -eq 0 ]]; then
    # hal0-api binds 0.0.0.0:8080. TLS / DNS is whatever upstream proxy
    # you put in front. Auth (password + tokens) still works — set it
    # up in the first-run wizard or via the dashboard Settings panel.
    SUMMARY_LINES+=(
        "$(printf 'Dashboard   %shttp://%s:%s%s' "${BLU}" "${HOST}" "${HAL0_PORT}" "${RST}")"
        "$(printf 'Chat        %shttp://%s:3001%s' "${BLU}" "${HOST}" "${RST}")"
        "$(printf 'TLS         %supstream-only (front with Traefik / nginx / Cloudflare Tunnel)%s' "${DIM}" "${RST}")"
        "$(printf 'Auth        %sopen on the trusted LAN — front with a reverse proxy if exposed%s' "${DIM}" "${RST}")"
        "$(printf 'Logs        %sjournalctl -fu hal0-api%s' "${DIM}" "${RST}")"
    )
fi

# Reachability list — only shown when we have entries beyond the
# already-printed Dashboard line, and only outside --dev / --no-start.
if [[ "${DEV_MODE}" -eq 0 && "${NO_START}" -eq 0 && ${#REACH_LINES[@]} -gt 0 ]]; then
    SUMMARY_LINES+=(
        ""
        "$(printf '%sReach hal0 at:%s' "${BOLD}" "${RST}")"
    )
    for entry in "${REACH_LINES[@]}"; do
        label="${entry%%$'\t'*}"
        url="${entry##*$'\t'}"
        SUMMARY_LINES+=("$(printf '  %s%-12s%s %s%s%s' "${DIM}" "${label}" "${RST}" "${BLU}" "${url}" "${RST}")")
    done
fi

# Post-install smoke failures (#2066) — repeated INSIDE the summary box so an
# rc-validate run (or a human skimming it) can't miss them among the
# scrolled-away warns above. The probes themselves are fail-soft; this is the
# loud part of that contract.
if [[ ${#SMOKE_FAILED[@]} -gt 0 ]]; then
    SUMMARY_LINES+=(
        ""
        "$(printf '%s%sVerify FAILED:%s' "${BOLD}" "${RED}" "${RST}")"
    )
    for probe in "${SMOKE_FAILED[@]}"; do
        SUMMARY_LINES+=("$(printf '  %s%s%s probe failed — see the warnings above' "${RED}" "${probe}" "${RST}")")
    done
fi

# Components the operator (or a flag) left out; omitted when none.
# Labels follow the component table; unavailable rows are not "skipped".
# Upgrades are quiet: the box already has whatever it has. Long lists wrap at
# 76 columns because ui_box does not wrap (its border still breaks below 68).
if [[ "${IS_UPGRADE}" -eq 0 ]]; then
    _summary_skipped=()
    for _summary_cid in openwebui comfyui hermes pi hindsight brain; do
        # `stopped` (an installed assistant the screens turned off) and
        # `stop-failed` (the stop did not work: it may still be running) are
        # not "skipped": the step already said so, and neither is listed here.
        if [[ "${COMPONENT_STATES[${_summary_cid}]:-}" == "skipped" ]]; then
            case "${_summary_cid}" in
                openwebui) _summary_clabel="Open WebUI" ;;
                comfyui)   _summary_clabel="ComfyUI" ;;
                hermes)    _summary_clabel="Hermes agent" ;;
                pi)        _summary_clabel="Pi agent" ;;
                hindsight) _summary_clabel="Hindsight memory" ;;
                brain)     _summary_clabel="Brain model" ;;
            esac
            _summary_skipped+=("${_summary_clabel}")
        fi
    done
    if [[ ${#_summary_skipped[@]} -gt 0 ]]; then
        _summary_prefix="Components skipped: "
        _summary_cur=""
        _summary_wrapped=()
        for _summary_clabel in "${_summary_skipped[@]}"; do
            if [[ -z "${_summary_cur}" ]]; then
                _summary_cur="${_summary_clabel}"
            elif (( ${#_summary_prefix} + ${#_summary_cur} + 2 + ${#_summary_clabel} + 1 > 76 )); then
                _summary_wrapped+=("${_summary_cur},")
                _summary_cur="${_summary_clabel}"
            else
                _summary_cur+=", ${_summary_clabel}"
            fi
        done
        _summary_wrapped+=("${_summary_cur}")
        SUMMARY_LINES+=("")
        _summary_first=1
        for _summary_cur in "${_summary_wrapped[@]}"; do
            if [[ "${_summary_first}" -eq 1 ]]; then
                SUMMARY_LINES+=("$(printf '%s%s%s%s' "${_summary_prefix}" "${DIM}" "${_summary_cur}" "${RST}")")
                _summary_first=0
            else
                SUMMARY_LINES+=("$(printf '%*s%s%s%s' "${#_summary_prefix}" "" "${DIM}" "${_summary_cur}" "${RST}")")
            fi
        done
    fi
fi

SUMMARY_LINES+=(
    ""
    "$(printf '%sNext steps:%s' "${BOLD}" "${RST}")"
    "$(printf '  %sOpen the dashboard%s   assign models to the slots this install created' "${BOLD}" "${RST}")"
    "$(printf '  %shal0 model pull <id>%s download a model (browse with %shal0 model list%s)' "${BOLD}" "${RST}" "${BOLD}" "${RST}")"
    "$(printf '  %shal0 status%s         system + slot + memory summary' "${BOLD}" "${RST}")"
    "$(printf '  %shal0 slot list%s      inspect configured slots' "${BOLD}" "${RST}")"
    "$(printf '  %shal0 update%s         check for + apply updates' "${BOLD}" "${RST}")"
    ""
    "$(printf '%sDocs %shttps://github.com/Hal0ai/hal0%s  ·  %sLogs %sjournalctl -fu hal0-api%s' "${DIM}" "${BLU}" "${RST}" "${DIM}" "${BLU}" "${RST}")"
)

ui_box "hal0 is ready" "${SUMMARY_LINES[@]}"

# Close out the last step's measured duration (ui_step only closes the
# PREVIOUS step when the next one starts, so "Service start" needs this
# explicit finalize) and report the total wall-clock time.
ui_step_finalize
# ── install-in-progress marker: remove ──────────────────────────────────────
# Every step has finished; the install is complete.
# The hal0 account owns ${VAR_DIR} and may have swapped the marker for a
# directory: a failed removal is a warning, never a failed install.
rm -f -- "${INSTALL_MARKER}" 2>/dev/null \
    || warn "could not remove ${INSTALL_MARKER}; a re-run may report this finished install as unfinished"
info "Total install time: $((SECONDS / 60))m $((SECONDS % 60))s"
[[ -n "${HAL0_INSTALL_LOG:-}" ]] && info "Install log: ${HAL0_INSTALL_LOG}"
# Keep the applied answers document (no token, no terminal grant); never fails the install.
hal0_save_answers

# ── --summary-json ───────────────────────────────────────────────────────────
# Versioned, machine-readable install summary (docs/getting-started/install.mdx).
# Written atomically (tempfile + fsync + os.replace) so a reader never sees a
# half-written file. Best-effort: a write failure here never fails the install
# that already succeeded.
if [[ -n "${SUMMARY_JSON_PATH}" ]]; then
    _summary_hw_class_id="unknown"
    _summary_hw_class_label="unknown"
    if [[ -f /etc/hal0/hardware.json ]]; then
        read -r _summary_hw_class_id _summary_hw_class_label < <(
            "${PY}" -I - <<'PYEOF' 2>/dev/null || printf 'unknown unknown\n'
import json
try:
    data = json.load(open("/etc/hal0/hardware.json"))
except Exception:
    print("unknown unknown")
else:
    # hardware.json (hal0.config.schema.HardwareInfo) has no "hardware_class"
    # key: the class id is its top-level "platform" string ('strix-halo',
    # 'bare-metal-nvidia-gpu', ...) and the label is the primary GPU's name.
    # The id must stay one token (bash `read` splits on whitespace); the label
    # is the rest of the line, so it may contain spaces.
    cid = "_".join(str(data.get("platform") or "unknown").split()) or "unknown"
    gpus = data.get("gpus") or []
    gpu_name = gpus[0].get("name") if gpus and isinstance(gpus[0], dict) else ""
    label = " ".join(str(gpu_name or cid).split()) or "unknown"
    print(f"{cid} {label}")
PYEOF
        )
    fi
    # Read the log through its open fd, not its name: the log dir is
    # writable by another uid, so the name could now point anywhere (#2407).
    _summary_log_src="/dev/null"
    if [[ -n "${HAL0_INSTALL_LOG_FD:-}" ]]; then
        _summary_log_src="/dev/fd/${HAL0_INSTALL_LOG_FD}"
    fi
    # `|| true`: no "brain model" line (or no log) is normal, and under
    # pipefail grep's exit 1 would otherwise abort the summary.
    _summary_brain_model="$(grep -m1 '^  brain model: ' "${_summary_log_src}" 2>/dev/null \
        | sed -E 's/^  brain model: ([^ ]+).*/\1/' || true)"

    _summary_steps_blob=""
    for _summary_step_title in "${!UI_STEP_DURATIONS[@]}"; do
        _summary_steps_blob+="${_summary_step_title}=${UI_STEP_DURATIONS[$_summary_step_title]}"$'\x1e'
    done
    export HAL0_STEP_DURATIONS_BLOB="${_summary_steps_blob}"

    # Component choices (COMPONENT_STATES), same RS-joined blob shape.
    _summary_components_blob=""
    for _summary_cid in "${!COMPONENT_STATES[@]}"; do
        _summary_components_blob+="${_summary_cid}=${COMPONENT_STATES[$_summary_cid]}"$'\x1e'
    done
    export HAL0_COMPONENTS_BLOB="${_summary_components_blob}"

    "${PY}" -I - \
        "${SUMMARY_JSON_PATH}" \
        "$(_ui_read_version)" \
        "${DEV_MODE}" "${NO_START}" \
        "${LIB_DIR:-}" "${MODELS_DIR:-}" \
        "${API_BIND_HOST}" "${HAL0_PORT}" "3001" \
        "${_summary_hw_class_id}" "${_summary_hw_class_label}" \
        "${_summary_brain_model:-none}" \
        "${UI_WARN_COUNT:-0}" "${UI_ERR_COUNT:-0}" \
        "${SECONDS}" \
        <<'PYEOF' || warn "could not write --summary-json to ${SUMMARY_JSON_PATH}"
import json
import os
import pathlib
import sys
import tempfile
from datetime import datetime, timezone

(
    out_file, version, dev_mode, no_start, prefix, models_dir,
    bind_host, port, openwebui_port, hw_class_id, hw_class_label,
    brain_model, warn_count, err_count, elapsed_seconds,
) = sys.argv[1:]

# UI_STEP_DURATIONS (bash assoc array "Title=seconds") is exported as one
# RS-joined (0x1e) blob via HAL0_STEP_DURATIONS_BLOB above rather than argv, since
# step titles contain spaces/parens that don't survive positional argv cleanly.
steps = {}
blob = os.environ.get("HAL0_STEP_DURATIONS_BLOB", "")
for entry in blob.split("\x1e"):
    if "=" not in entry:
        continue
    title, _, secs = entry.rpartition("=")
    if title:
        try:
            steps[title] = int(secs)
        except ValueError:
            pass

# Component choices: id -> selected | skipped | stopped | stop-failed |
# unavailable:<reason> (the state string passes through as it is), same
# RS-joined blob (HAL0_COMPONENTS_BLOB). Additive to v1; {} when absent.
components = {}
for entry in os.environ.get("HAL0_COMPONENTS_BLOB", "").split("\x1e"):
    cid, sep, state = entry.partition("=")
    if sep and cid:
        components[cid] = state

payload = {
    "schema": "hal0.install-summary.v1",
    "generated_at": datetime.now(timezone.utc).isoformat(),
    "hal0_version": version,
    "install": {
        "dev_mode": dev_mode == "1",
        "no_start": no_start == "1",
        "prefix": prefix or None,
        "models_dir": models_dir or None,
    },
    "network": {
        "bind_host": bind_host,
        "port": int(port),
        "openwebui_port": int(openwebui_port),
    },
    "hardware_class": {"id": hw_class_id, "label": hw_class_label},
    "brain_model": None if brain_model == "none" else brain_model,
    "warnings": int(warn_count),
    "errors": int(err_count),
    "elapsed_seconds": int(elapsed_seconds),
    "step_durations_seconds": steps,
    "components": components,
}

path = pathlib.Path(out_file)
path.parent.mkdir(parents=True, exist_ok=True)
fd, tmp_path = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
try:
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(payload, indent=2) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, str(path))
except BaseException:
    try:
        os.unlink(tmp_path)
    except OSError:
        pass
    raise
print(f"[INFO] Wrote install summary JSON: {out_file}")
PYEOF
fi

# ── No Stage-2 handoff (v1.0) ───────────────────────────────────────────────
# There used to be a "Launch the guided hal0 setup now? [Y/n]" prompt here
# (issue #1112's Stage-2). It is deliberately GONE: install.sh is the single
# user-facing entry point, and every answer that wizard collected is now
# either asked by this script (model store + HF token, in the "Operator input"
# block) or already done by it (slot scaffolding, extensions, NPU probe).
# Offering it again sent operators through a five-question flow that only
# re-derived what had just been derived. What is genuinely left after an
# install is picking models per slot, which is a dashboard job — see the
# "Next steps" box above. Do NOT reintroduce a post-install CLI wizard here.

# Bootstrap hand-off cleanup (#2065): remove the /tmp/hal0-install-* work
# dir this tree was unpacked into — bootstrap.sh's own EXIT trap died at
# its exec into us, so the removal is ours. No-op for git-checkout / --dev
# / tarball-direct installs (HAL0_BOOTSTRAP_WORK unset) and under
# HAL0_BOOTSTRAP_KEEP_TMP=1. Dead-last on purpose: a failed install never
# gets here (the tree stays for debugging), and persist_bootstrap_cosign
# already salvaged bootstrap's cosign out of the tree in pre-flight.
cleanup_bootstrap_workdir

# Restore the caller's umask (see the save near the top of the file).
umask "${_HAL0_ORIG_UMASK}"
