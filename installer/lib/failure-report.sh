#!/usr/bin/env bash
# installer/lib/failure-report.sh
#
# Purpose: On installer failure, write one bounded, shareable
#          `hal0-install-report-<ts>-<random>.txt` an operator can attach to a bug
#          report — redacted env, `systemctl --failed`, `podman info` /
#          `podman images`, port owners, hal0 unit status, the redacted
#          api.env / hal0.toml, the hardware summary, a log tail, and the
#          hal0-api journal — instead of asking them to re-paste a
#          scrollback by hand.
# Expects: Called from install.sh's ERR trap (CURRENT_STEP, HAL0_INSTALL_LOG
#          from lib/logging.sh, ETC_DIR, and lib/ui.sh's warn()/err() are
#          already in scope by the time the trap fires). Works with none of
#          those set too — every field degrades to "unknown" rather than
#          erroring.
# Provides: hal0_write_failure_report(phase) -> prints the report path on
#           stdout and returns 0, or returns 1 if the report could not be
#           written anywhere.
# Modder notes:
#   Redaction runs in two passes over the WHOLE assembled report (#2307):
#     1. key-name pass on the structured sections (env, api.env, hal0.toml),
#        a bash mirror of src/hal0/api/_redact.py's _SENSITIVE_RE — the two
#        must be kept in sync by hand; tests/installer/test_failure_report.py
#        (test_redaction_matches_the_python_pattern) pins both against the
#        same fixture set so a drift is caught in CI;
#     2. a text pass over everything: every literal value of a sensitive key
#        (shell vars, api.env, hal0.toml, any NAME=value in the report
#        itself) is replaced wherever it appears, then secret SHAPES
#        (Bearer/Basic auth, URL credentials, NAME=value, --token flags,
#        hf_/sk-/ghp_/JWT tokens) are masked.
#   It fails closed: if the text pass cannot run, or a known literal
#   survives it, the diagnostic body is discarded and only a stub saying so
#   is written. Every diagnostic subprocess runs under `timeout`, so a wedged
#   podman/systemd cannot hang the ERR trap; a timeout is recorded in the
#   report as evidence.

# shellcheck shell=bash

[[ -n "${_HAL0_FAILURE_REPORT_SH_LOADED:-}" ]] && return 0
_HAL0_FAILURE_REPORT_SH_LOADED=1

# hal0_excl_open (create-and-open with O_EXCL, #2407) lives in logging.sh;
# sourcing it only defines functions.
if ! declare -F hal0_excl_open >/dev/null; then
    # shellcheck source-path=SCRIPTDIR source=logging.sh
    source "$(dirname "${BASH_SOURCE[0]}")/logging.sh"
fi

if ! command -v warn >/dev/null 2>&1; then
    warn() { printf 'WARN  %s\n' "$*" >&2; }
fi

# Same sentinel as hal0.redaction.MASK.
_HAL0_REPORT_MASK='***REDACTED***'

# Mirrors hal0.api._redact._SENSITIVE_RE (case-insensitive). The KEY words
# match with or without a `_`/`-` separator, so `apikey`, `apiKey` and
# `accessKey` are secrets too (#2384).
_HAL0_REPORT_SENSITIVE_RE='(SECRET|TOKEN|PASSWORD|PASS|API[_-]?KEY|ACCESS[_-]?KEY|PRIVATE[_-]?KEY|ENCRYPTION[_-]?KEY|SALT|_KEY$|^KEY$)'

# The same secret words for NAME=value / NAME: value in free text: a name
# containing one, or ending in `_KEY`, or the bare word `key`. Shared by the
# report-text harvest and the pattern pass. A name runs over `-` as over `_`,
# before and after the secret word (`api-token-prod`, `x-api-key-v2`, #2488);
# mirrors hal0.redaction._SECRET_NAME.
_HAL0_REPORT_TEXT_NAME_RE='[A-Za-z0-9_-]*(SECRET|TOKEN|PASSWORD|PASS|API[_-]?KEY|ACCESS[_-]?KEY|PRIVATE[_-]?KEY|ENCRYPTION[_-]?KEY|SALT)[A-Za-z0-9_-]*|([A-Za-z0-9_-]*[_-])?KEY'

_hal0_report_key_is_sensitive() {
    local key="$1"
    shopt -s nocasematch
    local hit=1
    if [[ "$key" =~ $_HAL0_REPORT_SENSITIVE_RE ]]; then
        hit=0
    fi
    shopt -u nocasematch
    return $hit
}

# Redact a KEY=value env-style stream on stdin: sensitive keys keep their
# name but lose their value (matches _redact.py's {value: "***REDACTED***"}
# projection, adapted to flat env-file text). An `export ` prefix (as an
# api.env line may carry) is kept.
_hal0_report_redact_env_stream() {
    local line key prefix
    while IFS= read -r line; do
        if [[ "$line" =~ ^(export[[:space:]]+)?([A-Za-z_][A-Za-z0-9_]*)= ]]; then
            # Copy the captures first: the sensitivity check's own =~
            # overwrites BASH_REMATCH.
            prefix="${BASH_REMATCH[1]}"
            key="${BASH_REMATCH[2]}"
            if _hal0_report_key_is_sensitive "$key"; then
                printf '%s%s=%s\n' "$prefix" "$key" "$_HAL0_REPORT_MASK"
                continue
            fi
        fi
        printf '%s\n' "$line"
    done
}

# TOML multi-line strings (#2385). A value that opens with `"""` (basic) or
# `'''` (literal) and does not close on the same line runs over the
# following lines, so the key-name pass and the harvest track that state:
# under a sensitive key every body line is masked and harvested, and the
# key after the closing delimiter is read as a key again.

# _hal0_report_toml_ml_opener VALUE — print the delimiter VALUE opens with
# (leading blanks ignored), or return 1 if it is not a multi-line string.
_hal0_report_toml_ml_opener() {
    local v="$1"
    v="${v#"${v%%[![:space:]]*}"}"
    case "$v" in
        '"""'*) printf '%s' '"""' ;;
        "'''"*) printf '%s' "'''" ;;
        *) return 1 ;;
    esac
}

# _hal0_report_toml_ml_close_at DELIM TEXT — print the offset of the first
# delimiter in TEXT that closes the string, or return 1 if none does. In a
# basic string a delimiter preceded by an odd run of backslashes is escaped
# content; a literal string has no escapes.
_hal0_report_toml_ml_close_at() {
    local delim="$1" text="$2" i=0 j bs
    [[ "$text" == *"$delim"* ]] || return 1
    while ((i + 3 <= ${#text})); do
        if [[ "${text:i:3}" == "$delim" ]]; then
            bs=0
            j=$((i - 1))
            if [[ "$delim" == '"""' ]]; then
                while ((j >= 0)) && [[ "${text:j:1}" == "\\" ]]; do
                    bs=$((bs + 1))
                    j=$((j - 1))
                done
            fi
            if ((bs % 2 == 0)); then
                printf '%s' "$i"
                return 0
            fi
        fi
        i=$((i + 1))
    done
    return 1
}

# TOML arrays under a sensitive key (#2402). An array value can run over
# several lines, so its extent is found by scanning brackets outside
# strings: _hal0_report_toml_array_scan TEXT feeds one line (or the value
# part of the key line) through a small lexer whose state lives in
# _HAL0_TA_* globals (it must not run in a subshell). Each string element
# it completes is appended to _HAL0_TA_FOUND; a multi-line string element
# contributes each of its lines. _HAL0_TA_DEPTH drops to 0 when the array
# closes. Only a sensitive key's array is tracked: any other array keeps
# being read line by line, as before.
_hal0_report_toml_array_reset() {
    _HAL0_TA_DEPTH=0 _HAL0_TA_STR="" _HAL0_TA_BUF=""
    _HAL0_TA_FOUND=()
}

_hal0_report_toml_array_take() {
    _HAL0_TA_FOUND+=("$_HAL0_TA_BUF")
    _HAL0_TA_BUF=""
}

_hal0_report_toml_array_scan() {
    local text="$1" i=0 c
    while ((i < ${#text})); do
        c="${text:i:1}"
        case "$_HAL0_TA_STR" in
            '"""' | "'''")
                if [[ "${text:i:3}" == "$_HAL0_TA_STR" ]]; then
                    _hal0_report_toml_array_take
                    _HAL0_TA_STR=""
                    i=$((i + 3))
                    continue
                fi
                if [[ "$_HAL0_TA_STR" == '"""' && "$c" == "\\" ]]; then
                    _HAL0_TA_BUF+="${text:i:2}"
                    i=$((i + 2))
                    continue
                fi
                _HAL0_TA_BUF+="$c"
                ;;
            '"')
                if [[ "$c" == "\\" ]]; then
                    _HAL0_TA_BUF+="${text:i:2}"
                    i=$((i + 2))
                    continue
                fi
                if [[ "$c" == '"' ]]; then
                    _hal0_report_toml_array_take
                    _HAL0_TA_STR=""
                else
                    _HAL0_TA_BUF+="$c"
                fi
                ;;
            "'")
                if [[ "$c" == "'" ]]; then
                    _hal0_report_toml_array_take
                    _HAL0_TA_STR=""
                else
                    _HAL0_TA_BUF+="$c"
                fi
                ;;
            *)
                case "$c" in
                    '#') break ;;
                    '[') _HAL0_TA_DEPTH=$((_HAL0_TA_DEPTH + 1)) ;;
                    ']')
                        _HAL0_TA_DEPTH=$((_HAL0_TA_DEPTH - 1))
                        ((_HAL0_TA_DEPTH > 0)) || return 0
                        ;;
                    '"' | "'")
                        if [[ "${text:i:3}" == "$c$c$c" ]]; then
                            _HAL0_TA_STR="$c$c$c"
                            i=$((i + 3))
                            continue
                        fi
                        _HAL0_TA_STR="$c"
                        ;;
                esac
                ;;
        esac
        i=$((i + 1))
    done
    # A multi-line string element: take this line's part now. A one-line
    # string left open at the end of the line is not valid TOML; take it
    # and drop the string state.
    if [[ -n "$_HAL0_TA_STR" ]]; then
        _hal0_report_toml_array_take
        [[ ${#_HAL0_TA_STR} -eq 3 ]] || _HAL0_TA_STR=""
    fi
    return 0
}

# True if a TOML value (leading blanks ignored) opens an array.
_hal0_report_toml_is_array() {
    local v="$1"
    v="${v#"${v%%[![:space:]]*}"}"
    [[ "$v" == '['* ]]
}

# Same key-name pass for TOML (`key = value`, dotted / quoted keys judged by
# their last segment). A multi-line string or array under a sensitive key
# prints one mask per body line, through the line that closes it.
_hal0_report_redact_toml_stream() {
    local line key lead name sep val delim="" mask_body=0 in_array=0
    while IFS= read -r line; do
        if ((in_array)); then
            printf '%s\n' "$_HAL0_REPORT_MASK"
            _hal0_report_toml_array_scan "$line"
            ((_HAL0_TA_DEPTH > 0)) || in_array=0
            continue
        fi
        if [[ -n "$delim" ]]; then
            if ((mask_body)); then
                printf '%s\n' "$_HAL0_REPORT_MASK"
            else
                printf '%s\n' "$line"
            fi
            if _hal0_report_toml_ml_close_at "$delim" "$line" >/dev/null; then
                delim=""
            fi
            continue
        fi
        if [[ "$line" =~ ^([[:space:]]*)([A-Za-z0-9_.\"\'-]+)([[:space:]]*=)(.*)$ ]]; then
            lead="${BASH_REMATCH[1]}" name="${BASH_REMATCH[2]}" sep="${BASH_REMATCH[3]}"
            val="${BASH_REMATCH[4]}"
            key="${name##*.}"
            key="${key//\"/}"
            key="${key//\'/}"
            if delim="$(_hal0_report_toml_ml_opener "$val")"; then
                val="${val#"${val%%[![:space:]]*}"}"
                if _hal0_report_toml_ml_close_at "$delim" "${val:3}" >/dev/null; then
                    delim=""
                fi
            fi
            mask_body=0
            if _hal0_report_key_is_sensitive "$key"; then
                mask_body=1
                printf '%s%s%s "%s"\n' "$lead" "$name" "$sep" "$_HAL0_REPORT_MASK"
                if _hal0_report_toml_is_array "$val"; then
                    _hal0_report_toml_array_reset
                    _hal0_report_toml_array_scan "$val"
                    ((_HAL0_TA_DEPTH <= 0)) || in_array=1
                fi
                continue
            fi
        fi
        printf '%s\n' "$line"
    done
}

# ── literal-secret harvesting (pass 2a) ─────────────────────────────────────

# Print each line of a secret value worth masking: ≥4 chars, not purely
# numeric, not a plain boolean/null word, not a substring of the mask
# itself. Every line printed is masked as a substring EVERYWHERE in the
# report, so a number would erase unrelated text: a `4096` harvested from a
# limit turned an `ss` Send-Q column and `context_size = 4096` in the log
# tail into the mask (#2439). The key-name pass still masks a numeric value
# on its own line. Multi-line values (a PEM key in an env var) are split so
# every line is masked on its own.
_hal0_report_emit_secret() {
    local value="$1" line
    while IFS= read -r line; do
        # One trailing CR off. Not `${line%$'\r'}`: bash tries every suffix
        # length against that pattern, so on a line as long as a megabyte it is
        # quadratic (#2618); a substring is linear.
        [[ "${line: -1}" == $'\r' ]] && line="${line::${#line}-1}"
        [[ ${#line} -ge 4 ]] || continue
        # Digits alone or inside one matching quote pair (`'12345'`, `"86400"`):
        # the env harvest emits the raw value too, quotes included.
        [[ "$line" =~ ^[0-9]+$ || "$line" =~ ^\"[0-9]+\"$ || "$line" =~ ^\'[0-9]+\'$ ]] && continue
        case "${line,,}" in
            true | false | none | null | unset) continue ;;
        esac
        [[ "$_HAL0_REPORT_MASK" == *"$line"* ]] && continue
        printf '%s\n' "$line"
    done <<<"$value"
}

# Strip one matching pair of surrounding quotes.
_hal0_report_unquote() {
    local v="$1"
    if [[ ${#v} -ge 2 && ( "$v" == \"*\" || "$v" == \'*\' ) ]]; then
        v="${v:1:${#v}-2}"
    fi
    printf '%s' "$v"
}

# A TOML basic string, its body in group 1 (an escape is a backslash and the
# character after it).
_HAL0_REPORT_TOML_BASIC_RE='^"(([^"\\]|\\.)*)"'

# Values of every sensitive-named shell variable (exported or not — the
# installer may hold a credential in a plain shell var).
_hal0_report_harvest_shell_vars() {
    local name
    while IFS= read -r name; do
        _hal0_report_key_is_sensitive "$name" || continue
        _hal0_report_emit_secret "${!name-}"
    done < <(compgen -v)
}

# Values of sensitive keys in an env-style file (`[export ]KEY=value`).
_hal0_report_harvest_env_file() {
    local file="$1" line raw
    [[ -r "$file" ]] || return 0
    while IFS= read -r line || [[ -n "$line" ]]; do
        if [[ "$line" =~ ^[[:space:]]*(export[[:space:]]+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]]; then
            raw="${BASH_REMATCH[3]}"
            _hal0_report_key_is_sensitive "${BASH_REMATCH[2]}" || continue
            _hal0_report_emit_secret "$raw"
            _hal0_report_emit_secret "$(_hal0_report_unquote "$raw")"
        fi
    done <"$file"
}

# One body line of a sensitive TOML multi-line string: blanks and a
# line-ending backslash are trimmed so the value also matches where it
# appears bare elsewhere in the report.
_hal0_report_emit_toml_body_line() {
    local v="$1"
    v="${v#"${v%%[![:space:]]*}"}"
    v="${v%"${v##*[![:space:]]}"}"
    v="${v%\\}"
    _hal0_report_emit_secret "$v"
}

# Values of sensitive keys in a TOML file (`key = "value"` / bare value /
# a `"""` or `'''` multi-line string, every body line harvested / every
# string element of an array, one-line or multi-line, #2402).
_hal0_report_harvest_toml_file() {
    local file="$1" line key raw delim="" take=0 at in_array=0 elem
    [[ -r "$file" ]] || return 0
    while IFS= read -r line || [[ -n "$line" ]]; do
        if ((in_array)); then
            _HAL0_TA_FOUND=()
            _hal0_report_toml_array_scan "$line"
            for elem in ${_HAL0_TA_FOUND[@]+"${_HAL0_TA_FOUND[@]}"}; do
                _hal0_report_emit_toml_body_line "$elem"
            done
            ((_HAL0_TA_DEPTH > 0)) || in_array=0
            continue
        fi
        if [[ -n "$delim" ]]; then
            if at="$(_hal0_report_toml_ml_close_at "$delim" "$line")"; then
                line="${line:0:at}"
                delim=""
            fi
            if ((take)); then
                _hal0_report_emit_toml_body_line "$line"
            fi
            continue
        fi
        if [[ "$line" =~ ^[[:space:]]*([A-Za-z0-9_.\"\'-]+)[[:space:]]*=[[:space:]]*(.*)$ ]]; then
            key="${BASH_REMATCH[1]##*.}"
            raw="${BASH_REMATCH[2]}"
            key="${key//\"/}"
            key="${key//\'/}"
            take=0
            if _hal0_report_key_is_sensitive "$key"; then
                take=1
            fi
            if delim="$(_hal0_report_toml_ml_opener "$raw")"; then
                raw="${raw:3}"
                if at="$(_hal0_report_toml_ml_close_at "$delim" "$raw")"; then
                    raw="${raw:0:at}"
                    delim=""
                fi
                if ((take)); then
                    _hal0_report_emit_toml_body_line "$raw"
                fi
                continue
            fi
            ((take)) || continue
            if _hal0_report_toml_is_array "$raw"; then
                _hal0_report_toml_array_reset
                _hal0_report_toml_array_scan "$raw"
                for elem in ${_HAL0_TA_FOUND[@]+"${_HAL0_TA_FOUND[@]}"}; do
                    _hal0_report_emit_toml_body_line "$elem"
                done
                ((_HAL0_TA_DEPTH <= 0)) || in_array=1
                continue
            fi
            # A basic string holds `\"` and `\\` escapes (#2604); a literal one none.
            if [[ "$raw" =~ $_HAL0_REPORT_TOML_BASIC_RE || "$raw" =~ ^\'([^\']*)\' ]]; then
                raw="${BASH_REMATCH[1]}"
            else
                raw="${raw%%#*}"
                raw="${raw%%[[:space:]]*}"
                # A string that never closes (a malformed file): its opening
                # quote is no part of the secret.
                raw="${raw#[\"\']}"
            fi
            _hal0_report_emit_secret "$raw"
        fi
    done <"$file"
    return 0
}

# True if NAME=VALUE seen in free report text is worth harvesting as a
# literal. The harvested value is masked as a substring EVERYWHERE, so a
# value that is not a plausible secret would erase unrelated text: a number
# (`max_tokens=4096` turned "port 14096" into "port 1***REDACTED***"), a
# short word, or an env-var name (`key=OPENAI_API_KEY` in a structlog line
# masked that name throughout the report). The bare field name `key` is
# skipped too: in log text it names a setting, not a credential. This is
# deliberately narrower than _hal0_report_key_is_sensitive (which keeps
# _redact.py's ^KEY$); the pattern pass still masks the value on its own
# line, and the env/api.env/TOML harvests are unaffected (they share only
# _hal0_report_emit_secret's filter, which skips numbers, #2439). Names
# whose value is not the secret itself are skipped as well (#2384): a token
# count or tokenizer (`max_tokens`, `token_count`, `tokenizer=Qwen/...`) and
# a field naming where a secret lives (`api_key_env`, `token_file`,
# `api-token-file`, `..._path`; judged as written, so a camelCase `tokenEnv`
# or `secretEnv` is still a secret).
#
# Plural `tokens` is a count only with a count qualifier (#2466), as in
# hal0.redaction._BENIGN_NAME_PART_RE: a count word right before it
# (`max_tokens`, `extraction_max_tokens`, `HAL0_MAX_TOKENS`); a weaker word
# (`new`, `cached`, `tool`, `draft`, `content`, `thinking`, ...) only at the
# start of the name or right after a count word (`cached_tokens`,
# `draft_tokens`, `max_new_tokens`, `max_thinking_tokens`; `github_new_tokens`
# and `cms_draft_tokens` are secrets, #2488); `tokens_count` or
# `tokens_per_<time or count unit>` (`api_tokens_per_host` is a secret); or
# the whole name `tokens_in`, `tokens_out`, `tokens_completed`, ...
# (`api_tokens_in` is a secret). Only the benign part is removed, so a name
# with another secret word left (`max_tokens_secret`) is still harvested.
# camelCase humps and `-` count as `_` for this (`maxTokens`, `max-tokens`).
# The hump split and the strip are quadratic in bash, so a name longer than
# _HAL0_REPORT_NAME_JUDGED_WHOLE_MAX is judged as written with no part
# removed, as hal0.redaction does: it is harvested whenever it holds a
# secret word at all.
_HAL0_REPORT_BENIGN_NAME_PART_RE='(^|_)(max|min|num|n|total|prompt|completion|context|ctx|input|output|text|image|audio|video|budget|requested|expected|generated|reasoning|remaining|floor|prediction|predicted)_?((new|cache|cached|tool_?call|tool_?response|tool|used|extra|draft|content|thinking|generation)_?)?tokens(_|$)|^(new|cache|cached|tool_?call|tool_?response|tool|used|extra|draft|content|thinking|generation)_?tokens(_|$)|(^|_)tokens_?(count|per_?(s|sec|second|ms|min|minute|hour|request|req|iteration|iter|step|1k|k))(_|$)|^tokens_?(in|out|completed|predicted|evaluated|cached|used)$|tokenizer|token_?count'
_HAL0_REPORT_NAME_JUDGED_WHOLE_MAX=128
_hal0_report_text_value_is_secret() {
    local name="$1" value="$2" whole=0 stripped="" rest part i n
    while [[ "$name" == -* ]]; do name="${name#-}"; done
    [[ "${name,,}" == key ]] && return 1
    [[ "${name,,}" =~ [_-](env|file|path|dir)$ ]] && return 1
    if ((${#name} > _HAL0_REPORT_NAME_JUDGED_WHOLE_MAX)); then
        whole=1
    fi
    if ((!whole)); then
        while [[ "$name" =~ ^(.*[a-z0-9])([A-Z].*)$ ]]; do
            name="${BASH_REMATCH[1]}_${BASH_REMATCH[2]}"
        done
    fi
    name="${name,,}"
    name="${name//-/_}"
    # One left-to-right pass, as re.sub: what a strip exposes is not matched
    # again, and the leading `_` kept on the rest stops a `^` match there.
    # `=~` reports the match but not where it starts, so each offset is tried
    # in turn and the cut is made at the match, not at an earlier copy of its
    # text (`a_max_tokensx_max_tokens` keeps `max_tokensx`). Past offset 0 a
    # `#` stands in front, so the pattern's `^` cannot match mid-name.
    if ((!whole)); then
        rest="$name"
        while [[ "$rest" =~ $_HAL0_REPORT_BENIGN_NAME_PART_RE ]]; do
            n=${#rest} part=""
            for ((i = 0; i < n; i++)); do
                if ((i == 0)); then
                    [[ "$rest" =~ ^(${_HAL0_REPORT_BENIGN_NAME_PART_RE}) ]] || continue
                else
                    [[ "#${rest:i}" =~ ^#(${_HAL0_REPORT_BENIGN_NAME_PART_RE}) ]] || continue
                fi
                part="${BASH_REMATCH[1]}"
                break
            done
            [[ -n "$part" ]] || break
            stripped+="${rest:0:i}_"
            rest="_${rest:i+${#part}}"
        done
        name="$stripped$rest"
    fi
    [[ "$name" =~ (secret|token|pass|api[_-]?key|access[_-]?key|private[_-]?key|encryption[_-]?key|salt|_key$|^key$) ]] || return 1
    [[ ${#value} -ge 8 ]] || return 1
    [[ "$value" =~ ^[0-9]+$ ]] && return 1
    [[ "$value" =~ ^[A-Z][A-Z0-9]*(_[A-Z0-9]+)+$ ]] && return 1
    return 0
}

# True if $1 matches the ERE $2 (the `NAME[=:]` tail of a harvested value).
# bash's `=~` backtracks over the pattern's unbounded name run at every start
# position, so a long value of name characters took quadratic time (320 KB of
# `a` took 1.3 s, #2626). A value past _HAL0_REPORT_TAIL_BASH_MAX characters
# goes to grep -E instead: the same pattern in the same locale, which GNU grep
# runs as a DFA, linear in the value (a here-string, not a pipe, so grep -q
# closing early cannot fail the pipeline under pipefail). Short values stay on
# `=~`, where the quadratic is below a millisecond and grep's process start
# would cost more.
# $1 must be one line, as a harvested hit always is: grep judges a line at a
# time while `=~` anchors `$` at the end of the whole string.
_HAL0_REPORT_TAIL_BASH_MAX=8192
_hal0_report_ends_in_name() {
    if ((${#1} <= _HAL0_REPORT_TAIL_BASH_MAX)); then
        [[ "$1" =~ $2 ]]
    else
        grep -qaE -- "$2" <<<"$1"
    fi
}

# Values of every `SENSITIVE_NAME=value` or `SENSITIVE_NAME: value` (a JSON
# field, a YAML key, an HTTP header; #2400) that appears anywhere in the
# assembled report (an echoed export, a command line), so the same value is
# also masked where it later appears bare (in a URL, a journal line). Only
# plausible secrets are harvested (_hal0_report_text_value_is_secret). A
# value ends before a packed secret (#2529), as in the pattern pass, so
# `abc;Bearer` is not one literal whose mask would hide the token's name. A
# secret that a value would swallow (#2593-#2595) has its own value
# harvested, but that value is not: what comes before the secret may end in
# a name (`HF_TOKEN=x-api-key=b_token= v`), and masking it elsewhere would
# hide that name. Nor is a value that ends in a name and its separator
# (`api_key=` in `Y_KEY=   api_key= `), for the same reason (#2594).
# Returns non-zero only if sed or grep itself errored — no match is fine.
_hal0_report_harvest_report_text() {
    local file="$1" hits rc=0 hit name value expr k="$_HAL0_REPORT_PACKED"
    local w="$_HAL0_REPORT_SWALLOW" kw="$_HAL0_REPORT_KEYWORD" v="$_HAL0_REPORT_NAME_VALUE"
    local tail="(^|[^a-z0-9_-])(${_HAL0_REPORT_TEXT_NAME_RE,,})[\"']?[[:space:]]*[=:]\$"
    local -a cut=()
    while IFS= read -r expr; do
        cut+=(-e "$expr")
    done < <(_hal0_report_swallow_cut_exprs)
    LC_ALL=C sed -E -e "s#[${k}${w}${kw}${v}]##g" -e "$(_hal0_report_packed_mark_expr)" \
        "${cut[@]}" "$file" >"${file}.packed" || return 1
    hits="$(LC_ALL=C grep -oiE \
        "(^|[^A-Za-z0-9_-])(${_HAL0_REPORT_TEXT_NAME_RE})[\"']?[[:space:]]*[=:][[:space:]]*[\"']?[^\"'[:space:],}&${k}${w}]+${w}?" \
        "${file}.packed")" || rc=$?
    rm -f "${file}.packed"
    [[ $rc -le 1 ]] || return 1
    while IFS= read -r hit; do
        [[ "$hit" == *"$w" ]] && continue
        [[ "$hit" =~ ([A-Za-z0-9_-]+)[\"\']?[[:space:]]*[=:][[:space:]]*[\"\']?(.*)$ ]] || continue
        name="${BASH_REMATCH[1]}" value="${BASH_REMATCH[2]}"
        # A hyphenated name is judged whole (`x-api-key`, `max-tokens`, #2466);
        # a flag's leading dashes do not count.
        while [[ "$name" == -* ]]; do name="${name#-}"; done
        _hal0_report_ends_in_name "${value,,}" "$tail" && continue
        _hal0_report_text_value_is_secret "$name" "$value" || continue
        _hal0_report_emit_secret "$value"
    done <<<"$hits"
    return 0
}

# ── text redaction (pass 2b) ────────────────────────────────────────────────

# stdin -> stdout: replace every literal listed (one per line) in $1,
# longest first so a secret containing another is masked whole. index()
# based, so no secret is ever interpreted as a regex. Exits non-zero if the
# secrets file cannot be read.
_hal0_report_mask_literals() {
    LC_ALL=C awk -v secfile="$1" -v mask="$_HAL0_REPORT_MASK" '
        BEGIN {
            n = 0
            while ((rc = (getline s < secfile)) > 0) {
                if (s != "") sec[++n] = s
            }
            if (rc < 0) exit 3
            close(secfile)
            for (i = 2; i <= n; i++) {
                v = sec[i]; j = i - 1
                while (j > 0 && length(sec[j]) < length(v)) { sec[j + 1] = sec[j]; j-- }
                sec[j + 1] = v
            }
        }
        {
            line = $0
            for (i = 1; i <= n; i++) {
                s = sec[i]; L = length(s); out = ""
                while ((p = index(line, s)) > 0) {
                    out = out substr(line, 1, p - 1) mask
                    line = substr(line, p + L)
                }
                line = out line
            }
            print line
        }'
}

# stdin -> stdout: mask secret SHAPES (no literal known in advance). Mirrors
# hal0.redaction.LOG_SECRET_RE and extends it for a shareable file: quoted
# and unquoted NAME=value / NAME: value, Basic/token auth, a scheme-less
# `Authorization: <value>`: a known scheme is kept, any other value of 8+
# characters is masked to the end of the header (#2410), URL credentials,
# --token-style flags, and well-known token prefixes. Case-insensitive. A
# header with a known scheme is kept from the raw rule by a
# _HAL0_REPORT_KEYWORD byte after its `authorization`, so a raw one on the same
# line is still masked (#2595).
# HTTP auth schemes whose name is kept when an Authorization value is masked;
# mirrors hal0.redaction._AUTH_SCHEMES.
_HAL0_REPORT_AUTH_SCHEMES='(basic|bearer|token|apikey|api-key|key|bot|ssws|negotiate|digest|ntlm|oauth|hawk|dpop|aws4-hmac-sha256)'

# Packed secrets (#2529): a bare value ends before a `;` or `,` that starts
# another secret, so in `X_KEY=abc;Bearer tok` or `A_TOKEN=x,HF_TOKEN= y` the
# second secret keeps its name and its value is masked. sed has no lookahead,
# so this byte is put before each such separator first, every bare value
# class stops at it, and it is removed at the end (a stray one in the input
# is dropped first). A separator followed by anything else stays in the value
# and is masked with it. Mirrors hal0.redaction._starts_secret, without its
# benign names: this pass masks a `max_tokens` value too.
_HAL0_REPORT_PACKED=$'\001'

# The sed expression that marks each packed separator. A secret starts with
# a name whose value this pass masks, a Bearer token, an Authorization header
# value or a --token flag, maybe behind opening quotes or brackets.
_hal0_report_packed_mark_expr() {
    local heads="bearer[[:space:]]+([A-Za-z0-9._~+/=-]|[*]{3}REDACTED[*]{3})"
    heads+="|authorization[\"']?[[:space:]]*:[[:space:]]*[\"']?(${_HAL0_REPORT_AUTH_SCHEMES}[[:space:]]+[^[:space:],]|[^[:space:]\"',]{8})"
    heads+="|--[A-Za-z0-9-]*(secret|token|password|pass|api-key|apikey|private-key)[A-Za-z0-9-]*(=|[[:space:]]+)[^-[:space:]]"
    heads+="|(${_HAL0_REPORT_TEXT_NAME_RE})[\"']?[[:space:]]*[=:][[:space:]]*[^[:space:],}&]"
    printf '%s' "s#([;,])([\"'([{<]*(${heads}))#${_HAL0_REPORT_PACKED}\\1\\2#gI"
}

# Swallowed secrets (#2593, #2594, #2595): a value can take in the start of
# another secret whose own value lies past it, which was then left visible:
# after an empty value (`KEY=  X_KEY= v`), glued on with no separator
# (`Authorization: Bearer abcX-Api-Key: def`), or past a quote that does not
# close where it should (`--api-key="v, db-password": w`). Where a NAME
# begins is unknown (`abcX-Api-Key` may be a token glued to a name), so no
# value is cut before one: every NAME[=:]value value is masked first, and a
# value that swallows the name is then masked over it as before. A quoted
# value that a NAME's separator or quoted value would straddle, or that does
# not close, is masked to the end of the line. Mirrors the "Swallowed
# secrets" block in hal0.redaction, which extends the first mask instead. No
# value takes in a Bearer, Authorization or --flag keyword (a value glued on
# to one is cut off it), so each of those secrets is masked by its own rule:
# the keyword is all that stays in clear.
#
# sed has no lookahead and its matches do not overlap, so bytes mark these
# places: _HAL0_REPORT_SWALLOW where the value starts of a NAME whose
# separator holds whitespace or a quote, or whose value is quoted, as such a
# NAME may straddle the end of a quoted value; _HAL0_REPORT_NAME_VALUE where
# any other NAME's value starts; and _HAL0_REPORT_KEYWORD before a keyword
# that a value would take in, where every bare value class stops. All are
# removed at the end (a stray one in the input is dropped first).
_HAL0_REPORT_SWALLOW=$'\002'
_HAL0_REPORT_KEYWORD=$'\003'
_HAL0_REPORT_NAME_VALUE=$'\004'

# A Bearer, Authorization or --flag secret's start.
_HAL0_REPORT_KEYWORD_HEAD="bearer[[:space:]]+([A-Za-z0-9._~+/=-]|[*]{3}REDACTED[*]{3})|authorization[\"']?[[:space:]]*:|--[A-Za-z0-9-]*(secret|token|password|pass|api-key|apikey|private-key)[A-Za-z0-9-]*(=|[[:space:]]+)[^-[:space:]]"

# The sed expressions that mark the pattern pass: each glued keyword, then
# where each NAME's value starts. The NAME marks are made twice: a match
# takes the character before a name, so in a run of them (`A=  B=  C= v`)
# every other one is marked the first time. A NAME value that is a keyword's
# secret (`token= Bearer x`, `tokenizer=  --password x`) is not masked
# first: its mark becomes a _HAL0_REPORT_KEYWORD one, so the keyword's own
# rule masks that secret and the NAME[=:]value one leaves it alone.
_hal0_report_swallow_mark_exprs() {
    local w="$_HAL0_REPORT_SWALLOW" kw="$_HAL0_REPORT_KEYWORD" v="$_HAL0_REPORT_NAME_VALUE"
    local name="(^|[^A-Za-z0-9_-])(${_HAL0_REPORT_TEXT_NAME_RE})"
    local spaced="s#(${name}([\"'][[:space:]]*[=:][[:space:]]*|[[:space:]]*[=:][[:space:]]+))#\\1${w}#gI"
    local quoted="s#(${name}[[:space:]]*[=:])([\"'])#\\1${w}\\6#gI"
    local plain="s#(${name}[[:space:]]*[=:])([^[:space:]\"'${w}${kw}${v}])#\\1${v}\\6#gI"
    printf '%s\n' "s#([^[:space:]])(${_HAL0_REPORT_KEYWORD_HEAD})#\\1${kw}\\2#gI"
    printf '%s\n' "$spaced" "$quoted" "$plain" "$spaced" "$quoted" "$plain"
    printf '%s\n' "s#[${w}${v}]+(${_HAL0_REPORT_KEYWORD_HEAD})#${kw}\\1#gI"
}

# The sed expressions that mask each marked value: a quoted one to its
# closing quote, unless a mark comes first or it does not close, and then to
# the end of the line; a bare one to the end of the NAME[=:]value class.
_hal0_report_swallow_mask_exprs() {
    local m="$_HAL0_REPORT_MASK" k="$_HAL0_REPORT_PACKED"
    local w="$_HAL0_REPORT_SWALLOW" kw="$_HAL0_REPORT_KEYWORD" v="$_HAL0_REPORT_NAME_VALUE"
    printf '%s\n' "s#${w}+#${w}#g"
    printf '%s\n' "s#${w}\"([^\"\\${w}]|\\\\[^${w}])*\"#\"${m}\"#g" "s#${w}'([^'\\${w}]|\\\\[^${w}])*'#'${m}'#g"
    printf '%s\n' "s#${w}([\"']).*\$#\\1${m}#"
    printf '%s\n' "s#([${w}${v}])[^\"'[:space:],}&${k}${w}${kw}${v}]+#\\1${m}#g"
}

# The sed expressions that put _HAL0_REPORT_SWALLOW before each secret that
# a value could swallow, for the literal harvest only: a harvested value ends
# there, so it is never a literal that, masked elsewhere, hides that secret's
# name. The secret's own value is harvested in turn.
_hal0_report_swallow_cut_exprs() {
    local w="$_HAL0_REPORT_SWALLOW" name="(${_HAL0_REPORT_TEXT_NAME_RE})"
    local heads="${_HAL0_REPORT_KEYWORD_HEAD}|${name}[\"']?[[:space:]]*[=:][[:space:]]*[^[:space:],}&]"
    # A value that starts, after whitespace, with another secret (#2594);
    # twice, as a match takes the character before the next name.
    local empty="s#((^|[^A-Za-z0-9_-])${name}[\"']?[[:space:]]*[=:][[:space:]]+)([\"'([{<]*(${heads}))#\\1${w}\\6#gI"
    # A NAME glued on to a value (#2595), or past its quote (#2593), whose
    # value lies past that value.
    local glued="s#([^A-Za-z0-9_[:space:]${w}-])(${name}([\"'][[:space:]]*[=:]|[[:space:]]*[=:][[:space:]]+|[[:space:]]*[=:][[:space:]]*[\"']))#\\1${w}\\2#gI"
    printf '%s\n' "$empty" "$empty" "$glued" "$glued"
    printf '%s\n' "s#(${_HAL0_REPORT_KEYWORD_HEAD})#${w}\\1#gI"
}

# The sed expressions that mask an `Authorization` value that opens with a
# quote, after a known scheme (#2605): the quoted text is the credential,
# spaces and all, and its quotes are kept. As for any quoted value, an escaped
# quote does not close it (#2604); one that a NAME mark or a glued keyword (a
# secret the value swallows) would straddle, or that does not close, is masked
# to the end of the line.
_hal0_report_quoted_auth_exprs() {
    local m="$_HAL0_REPORT_MASK" w="$_HAL0_REPORT_SWALLOW" kw="$_HAL0_REPORT_KEYWORD" q
    local head="(authorization[\"']?[[:space:]]*:[[:space:]]*[\"']?${_HAL0_REPORT_AUTH_SCHEMES}[[:space:]]+)"
    for q in '"' "'"; do
        printf '%s\n' "s#${head}${q}(([^${q}\\${w}${kw}]|\\\\.)*)${q}#\\1${q}${m}${q}#gI"
        printf '%s\n' "s#${head}${q}(([^${q}\\${w}${kw}]|\\\\.)*)[${w}${kw}].*\$#\\1${q}${m}#I"
        printf '%s\n' "s#${head}${q}(([^${q}\\]|\\\\.)*)\\\\?\$#\\1${q}${m}#I"
    done
}

# Escaped quotes (#2616): text that was escaped to sit inside a string, a JSON
# value in a log message or a command line in a JSON field, holds `\"a b\"`
# where a plain one holds `"a b"`, and `\"password\": \"a b\"` for
# `"password": "a b"`. The delimiters are `\` repeated k times and a quote; a
# value is closed by the same delimiter (exactly k backslashes), so a longer
# run inside it does not close it. Masked whole, delimiters and all, with the
# mask the rules after these see in place of any value.
#
# The sed expressions that take the backslashes out of an escaped quote after
# the name of a secret or of an `Authorization` header, or before a scheme, so
# every rule that reads `NAME": ` reads `NAME\": ` too. Only lines that hold an
# escaped quote are looked at.
_hal0_report_escaped_name_exprs() {
    local scheme="$_HAL0_REPORT_AUTH_SCHEMES"
    printf '%s\n' "/\\\\+[\"']/{"
    # The name pattern holds two groups of its own, so the quote is group 4.
    printf '%s\n' "s#(${_HAL0_REPORT_TEXT_NAME_RE})\\\\+([\"'][[:space:]]*[=:])#\\1\\4#gI"
    printf '%s\n' "s#(authorization)\\\\+([\"'][[:space:]]*:)#\\1\\2#gI"
    printf '%s\n' "s#(authorization[\"']?[[:space:]]*:[[:space:]]*)\\\\+([\"']${scheme}[[:space:]])#\\1\\2#gI"
    printf '%s\n' "}"
}

# The sed expressions that mask an escaped quoted value after a secret NAME[=:],
# a `--secret` flag or an `Authorization` scheme, for each k up to 8 and each
# quote; an opener with more backslashes masks to the end of its line. So does
# a quote that does not close, or that a NAME mark or a glued keyword (a secret
# the value swallows) would straddle. Run between the marks and their masks, so
# what they leave is no longer a value.
_hal0_report_escaped_value_exprs() {
    local m="$_HAL0_REPORT_MASK" k="$_HAL0_REPORT_PACKED" w="$_HAL0_REPORT_SWALLOW"
    local kw="$_HAL0_REPORT_KEYWORD" v="$_HAL0_REPORT_NAME_VALUE"
    local pre="((^|[^A-Za-z0-9_-])(${_HAL0_REPORT_TEXT_NAME_RE})[\"']?[[:space:]]*[=:][[:space:]]*)"
    local flag="(--[A-Za-z0-9-]*(secret|token|password|pass|api-key|apikey|private-key)[A-Za-z0-9-]*(=|[[:space:]]+))"
    local auth="(authorization[\"']?[[:space:]]*:[[:space:]]*[\"']?${_HAL0_REPORT_AUTH_SCHEMES}[[:space:]]+)"
    local marks="[${k}${w}${kw}${v}]*" stops="${w}${kw}${v}" ctx n q j body bodystop
    printf '%s\n' "/\\\\+[\"']/{"
    for ctx in "$pre" "$flag" "$auth"; do
        for q in '"' "'"; do
            for n in 1 2 3 4 5 6 7 8; do
                # What a value holds: a character, a run of backslashes and the
                # character after it, or a run of any other length and a quote.
                body="[^\\\\]|\\\\+[^\\\\${q}]"
                bodystop="[^\\\\${stops}]|\\\\+[^\\\\${q}${stops}]"
                for ((j = 1; j <= 8; j++)); do
                    ((j == n)) && continue
                    body+="|\\\\{${j}}${q}"
                    bodystop+="|\\\\{${j}}${q}"
                done
                body+="|\\\\{9,}${q}"
                bodystop+="|\\\\{9,}${q}"
                printf '%s\n' "s#${ctx}${marks}\\\\{${n}}${q}(${bodystop})*\\\\{${n}}${q}#\\1${m}#gI"
                printf '%s\n' "s#${ctx}${marks}\\\\{${n}}${q}(${bodystop})*[${stops}].*\$#\\1${m}#I"
                printf '%s\n' "s#${ctx}${marks}\\\\{${n}}${q}(${body})*(\\\\)?\$#\\1${m}#I"
            done
            # An opener past that range is masked to the end of its line.
            printf '%s\n' "s#${ctx}${marks}\\\\{9,}${q}.*\$#\\1${m}#I"
        done
    done
    printf '%s\n' "}"
    # A plain quoted value after a `--secret` flag, which the bare-value rule
    # would mask only to its first space; a backslash and the character after it
    # are one unit in it, as in hal0.redaction.
    printf '%s\n' "/--/{"
    for q in '"' "'"; do
        printf '%s\n' "s#${flag}${marks}${q}(([^\\\\${q}${stops}]|\\\\[^${stops}])*)${q}#\\1${m}#gI"
        printf '%s\n' "s#${flag}${marks}${q}(([^\\\\${q}${stops}]|\\\\[^${stops}])*)[${stops}].*\$#\\1${m}#I"
        printf '%s\n' "s#${flag}${marks}${q}(([^\\\\${q}]|\\\\.)*)(\\\\)?\$#\\1${m}#I"
    done
    printf '%s\n' "}"
}

_hal0_report_mask_patterns() {
    local m="$_HAL0_REPORT_MASK" k="$_HAL0_REPORT_PACKED" mark expr
    local w="$_HAL0_REPORT_SWALLOW" kw="$_HAL0_REPORT_KEYWORD" v="$_HAL0_REPORT_NAME_VALUE"
    local pre="((^|[^A-Za-z0-9_-])(${_HAL0_REPORT_TEXT_NAME_RE})[\"']?[[:space:]]*[=:][[:space:]]*)"
    local -a swallow=()
    while IFS= read -r expr; do
        swallow+=(-e "$expr")
    done < <(_hal0_report_swallow_mark_exprs && _hal0_report_escaped_value_exprs \
        && _hal0_report_quoted_auth_exprs && _hal0_report_swallow_mask_exprs)
    mark="$(_hal0_report_packed_mark_expr)"
    local -a esc_name=()
    while IFS= read -r expr; do
        esc_name+=(-e "$expr")
    done < <(_hal0_report_escaped_name_exprs)
    LC_ALL=C sed -E \
        -e "s#[${k}${w}${kw}${v}]##g" \
        "${esc_name[@]}" \
        -e "$mark" \
        "${swallow[@]}" \
        -e "s#(authorization:[[:space:]]*(basic|token)[[:space:]]+)[^[:space:]'\"${k}${w}${kw}${v}][^[:space:]'\"${k}${kw}]*#\\1${m}#gI" \
        -e "s#(bearer[[:space:]]+)[A-Za-z0-9._~+/=-]+#\\1${m}#gI" \
        -e "s#(authorization[\"']?[[:space:]]*:[[:space:]]*[\"']?${_HAL0_REPORT_AUTH_SCHEMES}[[:space:]]+)[^[:space:]\"',${k}${w}${kw}${v}][^[:space:]\"',${k}${kw}]*#\\1${m}#gI" \
        -e "s#(authorization)([\"']?[[:space:]]*:[[:space:]]*[\"']?${_HAL0_REPORT_AUTH_SCHEMES}([[:space:]]|\$))#\\1${kw}\\2#gI" \
        -e "s#(authorization[\"']?[[:space:]]*:[[:space:]]*[\"']?)[^[:space:]\"',]{8,}[^\"',]*#\\1${m}#gI" \
        -e "s#(authorization)${kw}#\\1#gI" \
        -e "s#([a-z][a-z0-9+.-]*://[^/@[:space:]:]*):[^/@[:space:]]+@#\\1:${m}@#gI" \
        -e "s#([a-z][a-z0-9+.-]*://)[^/@[:space:]:]{16,}@#\\1${m}@#gI" \
        -e "s#${pre}\"([^\"\\\\]|\\\\.)*\"#\\1\"${m}\"#gI" \
        -e "s#${pre}'([^'\\\\]|\\\\.)*'#\\1'${m}'#gI" \
        -e "s#${pre}[^\"'[:space:],}&${k}${w}${kw}${v}][^\"'[:space:],}&${k}${kw}]*#\\1${m}#gI" \
        -e "s#(--[A-Za-z0-9-]*(secret|token|password|pass|api-key|apikey|private-key)[A-Za-z0-9-]*(=|[[:space:]]+))[^-[:space:]${k}${kw}][^[:space:]${k}${kw}]*#\\1${m}#gI" \
        -e "s#(client_id=)[A-Za-z0-9_.-]{16,}#\\1${m}#gI" \
        -e "s#eyJ[A-Za-z0-9_-]{10,}\\.[A-Za-z0-9_-]{10,}\\.[A-Za-z0-9_-]{10,}#${m}#g" \
        -e "s#hal0(bk|ag)_[a-z0-9_-]+\\.[A-Za-z0-9_-]{20,}#${m}#g" \
        -e "s#(hf_|sk-|gh[pousr]_|github_pat_|xox[baprs]-|hal0ak_)[A-Za-z0-9_-]{20,}#${m}#g" \
        -e "s#AKIA[0-9A-Z]{16}#${m}#g" \
        -e "s#[${k}${w}${kw}${v}]##g" \
        -e "s#([*]{3}REDACTED[*]{3})+#${m}#g"
}

# _hal0_report_redact_file SECRETS IN OUT WORKDIR — run the text pass and
# verify no harvested literal survived it. Any failure returns non-zero and
# the caller discards the body (fail closed).
_hal0_report_redact_file() {
    local sec="$1" in="$2" out="$3" work="$4" rc=0
    _hal0_report_mask_literals "$sec" <"$in" >"${work}/mid" || return 1
    _hal0_report_mask_patterns <"${work}/mid" >"$out" || return 1
    [[ -s "$out" ]] || return 1
    if [[ -s "$sec" ]]; then
        LC_ALL=C grep -qF -f "$sec" "$out" || rc=$?
        # 1 == no literal found (good); 0 == a literal survived; 2 == error.
        [[ $rc -eq 1 ]] || return 1
    fi
    return 0
}

# ── bounded diagnostics ─────────────────────────────────────────────────────

_hal0_report_have_timeout() { command -v timeout >/dev/null 2>&1; }

# _hal0_report_probe OUTFILE cmd... — run cmd under `timeout`, its output
# (capped at 200 lines) and a one-line verdict printed on stdout. Output goes
# through a file, not a pipe, so a grandchild that keeps the fd open cannot
# stall us after the timeout fires. Never fails.
_hal0_report_probe() {
    local tmp="$1"
    shift
    local secs="${HAL0_REPORT_PROBE_TIMEOUT:-10}" rc=0
    echo "\$ $*"
    if ! command -v "$1" >/dev/null 2>&1; then
        echo "[$1 not found on this host]"
        return 0
    fi
    if ! _hal0_report_have_timeout; then
        echo "[timeout(1) unavailable; $1 not run so a wedged $1 cannot hang the failure trap]"
        return 0
    fi
    timeout -k 2 "$secs" "$@" </dev/null >"$tmp" 2>&1 || rc=$?
    head -n 200 "$tmp" 2>/dev/null || true
    case "$rc" in
        0) ;;
        124 | 137) echo "[timed out after ${secs}s: $*]" ;;
        *) echo "[exit ${rc}: $*]" ;;
    esac
    return 0
}

_hal0_report_port_line() {
    local label="$1" port="$2" ss_out="$3"
    local detail=""
    if [[ -s "$ss_out" ]]; then
        detail="$(awk -v p=":${port}\$" '$4 ~ p {print}' "$ss_out" 2>/dev/null || true)"
    fi
    if [[ -n "$detail" ]]; then
        printf -- '- %s :%s occupied\n%s\n' "$label" "$port" "$(printf '%s\n' "$detail" | sed 's/^/    /')"
    else
        printf -- '- %s :%s free (or ss unavailable / needs root to show the owner)\n' "$label" "$port"
    fi
}

_hal0_report_body() {
    local phase="$1" work="$2"
    local etc="${ETC_DIR:-/etc/hal0}"
    echo "hal0 install failure report"
    echo "Generated: $(date -u '+%Y-%m-%dT%H:%M:%SZ')"
    echo "Phase: ${phase}"
    echo ""
    echo "Privacy note"
    echo "- Values of secret-named keys (SECRET/TOKEN/PASSWORD/PASS/API_KEY/...KEY) are"
    echo "  redacted, and every such value is also masked wherever else it appears"
    echo "  (log tail, journal, command lines, URLs), as are Bearer tokens and URL"
    echo "  credentials. Redaction is pattern-based: review before posting publicly."
    echo ""
    echo "Summary"
    echo "- hal0 version: $(_ui_read_version 2>/dev/null || echo unknown)"
    echo "- Install log: ${HAL0_INSTALL_LOG:-none}"
    echo "- Prefix: ${LIB_DIR:-${HAL0_PREFIX:-unknown}}"
    echo ""
    echo "Environment (redacted)"
    env | sort | _hal0_report_redact_env_stream
    echo ""
    echo "systemctl --failed"
    _hal0_report_probe "${work}/probe" systemctl --failed --no-pager
    echo ""
    echo "podman info"
    _hal0_report_probe "${work}/probe" podman info
    echo ""
    echo "podman images"
    _hal0_report_probe "${work}/probe" podman images
    echo ""
    echo "Port owners"
    _hal0_report_probe "${work}/ss" ss -ltnp >/dev/null
    _hal0_report_port_line "hal0-api" "${HAL0_PORT:-8080}" "${work}/ss"
    _hal0_report_port_line "hal0-openwebui" "3001" "${work}/ss"
    echo ""
    echo "hal0 systemd units"
    _hal0_report_probe "${work}/probe" systemctl status --no-pager -l 'hal0-api' 'hal0-openwebui' 'hal0.target'
    echo ""
    echo "api.env (redacted) — ${etc}/api.env"
    if [[ -r "${etc}/api.env" ]]; then
        _hal0_report_redact_env_stream <"${etc}/api.env"
    else
        echo "not present"
    fi
    echo ""
    echo "hal0.toml (redacted) — ${etc}/hal0.toml"
    if [[ -r "${etc}/hal0.toml" ]]; then
        _hal0_report_redact_toml_stream <"${etc}/hal0.toml"
    else
        echo "not present"
    fi
    echo ""
    echo "Hardware probe (${etc}/hardware.json)"
    if [[ -f "${etc}/hardware.json" ]]; then
        cat "${etc}/hardware.json"
    else
        echo "not present"
    fi
    echo ""
    echo "Install log tail (last 160 lines)"
    # Prefer the log's open fd over its name (#2407): the log dir can be
    # writable by another uid, which could swap the name for a symlink to a
    # root-only file and have its tail copied into the report.
    if [[ -n "${HAL0_INSTALL_LOG_FD:-}" && -r "/dev/fd/${HAL0_INSTALL_LOG_FD}" ]]; then
        tail -n 160 "/dev/fd/${HAL0_INSTALL_LOG_FD}"
    elif [[ -n "${HAL0_INSTALL_LOG:-}" && -f "${HAL0_INSTALL_LOG}" ]]; then
        tail -n 160 "${HAL0_INSTALL_LOG}"
    else
        echo "install log unavailable"
    fi
    echo ""
    echo "journalctl -u hal0-api -n 100"
    _hal0_report_probe "${work}/probe" journalctl -u hal0-api -n 100 --no-pager
}

# Written instead of the body when redaction cannot be trusted.
_hal0_report_stub() {
    local phase="$1"
    echo "hal0 install failure report"
    echo "Generated: $(date -u '+%Y-%m-%dT%H:%M:%SZ')"
    echo "Phase: ${phase}"
    echo ""
    echo "Privacy note"
    echo "- Secret redaction could not run cleanly on this host, so the diagnostic"
    echo "  body (environment, config, log tail, journal) was discarded rather than"
    echo "  written unredacted. Attach this file and describe the failure instead."
    echo "- The full install log is ${HAL0_INSTALL_LOG:-unavailable}. It is NOT redacted:"
    echo "  do not post it publicly."
}

# EXIT-trap entry (#2438). die() and explicit `exit 1` paths never fire the
# ERR trap, so install.sh also traps EXIT and calls this with the exit
# status. No-op on success, and when the ERR trap already wrote a report
# (_HAL0_REPORT_WRITTEN=1). Never changes the exit status of the caller.
hal0_report_on_exit() {
    local rc="${1:-0}"
    [[ "$rc" -ne 0 ]] || return 0
    [[ -z "${_HAL0_REPORT_WRITTEN:-}" ]] || return 0
    _HAL0_REPORT_WRITTEN=1
    local path
    path="$(hal0_write_failure_report "${CURRENT_STEP:-pre-init}" 2>/dev/null || true)"
    [[ -n "$path" ]] && warn "Failure report saved: ${path} — attach it to a bug report."
    return 0
}

# Runs in a subshell so its umask and temp state never leak into install.sh.
hal0_write_failure_report() (
    phase="${1:-unknown}"
    umask 077
    stamp="$(date -u +%Y%m%d-%H%M%S)"
    if [[ -n "${HAL0_INSTALL_LOG:-}" ]]; then
        dir="$(dirname "${HAL0_INSTALL_LOG}")"
    elif [[ "$(id -u)" -eq 0 ]]; then
        dir="/var/log/hal0"
    else
        dir="/tmp"
    fi
    mkdir -p "$dir" 2>/dev/null || dir="/tmp"
    # Create-and-open once, then never touch the report by name again
    # (#2407). dir is /tmp after a log fallback, or /var/log/hal0, which the
    # hal0 service user owns (src/hal0/install/perms.py). Either way another
    # uid can plant a symlink at a guessable name, or unlink our file and put
    # a symlink in its place mid-harvest; a later `>"$report"`, `mv` or
    # `chmod` by name would then follow it as root. hal0_excl_open creates a
    # random name with O_EXCL at 0600 and every write goes through its fd.
    hal0_excl_open "${dir}/hal0-install-report-${stamp}-" .txt ||
        hal0_excl_open "/tmp/hal0-install-report-${stamp}-" .txt ||
        exit 1
    report="$HAL0_EXCL_PATH"
    rfd="$HAL0_EXCL_FD"

    # Scratch space holds the unredacted body, so it lives in a root-made
    # 0700 mktemp dir in sticky /tmp, never in the (possibly foreign-owned)
    # report dir, where its name could be swapped for an attacker's dir.
    work="$(mktemp -d /tmp/hal0-install-report.XXXXXX 2>/dev/null)" || work=""
    if [[ -n "$work" ]]; then
        trap 'rm -rf "$work"' EXIT
        _hal0_report_body "$phase" "$work" >"${work}/raw" 2>&1 || true
        ok=0
        {
            _hal0_report_harvest_shell_vars
            _hal0_report_harvest_env_file "${ETC_DIR:-/etc/hal0}/api.env"
            _hal0_report_harvest_toml_file "${ETC_DIR:-/etc/hal0}/hal0.toml"
        } >"${work}/secrets" 2>/dev/null || ok=1
        _hal0_report_harvest_report_text "${work}/raw" >>"${work}/secrets" 2>/dev/null || ok=1
        if [[ $ok -eq 0 ]] &&
            _hal0_report_redact_file "${work}/secrets" "${work}/raw" "${work}/out" "$work" 2>/dev/null; then
            cat "${work}/out" 1>&"$rfd" 2>/dev/null || true
        else
            _hal0_report_stub "$phase" 1>&"$rfd" 2>/dev/null || true
        fi
    else
        _hal0_report_stub "$phase" 1>&"$rfd" 2>/dev/null || true
    fi

    # Only hand the path back if it still names the file we wrote: if the
    # name was swapped underneath us, printing it would point the operator
    # at someone else's file.
    if [[ -s "/dev/fd/${rfd}" ]] &&
        [[ "$(stat -L -c '%d:%i' "/dev/fd/${rfd}" 2>/dev/null)" == "$(stat -c '%d:%i' "$report" 2>/dev/null)" ]]; then
        printf '%s\n' "$report"
        exit 0
    fi
    # Nothing written: drop the empty file (rm never follows a symlink).
    [[ -s "/dev/fd/${rfd}" ]] || rm -f "$report" 2>/dev/null || true
    exit 1
)
