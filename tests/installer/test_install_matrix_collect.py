"""collect.sh: the measurements the install matrix takes inside the guest.

Real bash under subprocess. ``df``, ``systemctl``, ``curl`` and ``hal0`` are
stubs first on PATH; ``/sys/class/net`` and ``/etc/hal0/slots`` live in a temp
tree reached through ``HAL0_COLLECT_ROOT``. No network, no root.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
COLLECT = REPO / "scripts" / "install-matrix" / "collect.sh"

SSE = (
    'data: {"model":"hal0-agent-q4","choices":[{"delta":{"role":"assistant"}}]}\n\n'
    'data: {"model":"hal0-agent-q4","choices":[{"delta":{"content":"ready"}}]}\n\n'
    "data: [DONE]\n\n"
)

CURL_STUB = r"""#!/usr/bin/env bash
d="$STUB_DIR"
url="${*: -1}"
printf '%s\n' "$*" >> "$d/curl.args"
printf '%s\n' "$url" >> "$d/curl.urls"
want_code=0
wfmt='%{http_code}'
hdr=""
prev=""
outf=""
for a in "$@"; do
  [[ "$a" == -w ]] && want_code=1
  [[ "$prev" == -w ]] && wfmt="$a"
  [[ "$prev" == -H && "$a" == @- ]] && hdr="$(cat)"
  [[ "$prev" == -o ]] && outf="$a"
  prev="$a"
done
code() { if ((want_code)); then printf '%b' "${wfmt//'%{http_code}'/$1}"; fi; }
# a body goes to the -o file when there is one (not /dev/null), else to stdout
body() { if [[ -n "$outf" && "$outf" != /dev/null ]]; then printf '%s' "$1" > "$outf"; else printf '%s' "$1"; fi; }
case "$url" in */v1/runs*)
  if [[ "$hdr" != *"Authorization: Bearer $STUB_KEY"* ]]; then
    if [[ -e "$d/echo_key" ]]; then body '{"error":"unauthorized '"$hdr"'"}'; else body '{"error":"unauthorized"}'; fi
    code 401
    exit 0
  fi ;;
esac
case "$url" in
  */api/memory/recall)
    for a in "$@"; do [[ "$a" == \{* ]] && printf '%s' "$a" > "$d/recall.body"; done
    [[ -e "$d/recall_api_fail" ]] && exit 7
    body "$(cat "$d/recall_api.json" 2>/dev/null || echo '{"items":[]}')"
    code "$(cat "$d/recall_api.code" 2>/dev/null || echo 200)" ;;
  */api/health)
    [[ -e "$d/health_fail" ]] && exit 7
    code 200 ;;
  */v1/chat/completions)
    [[ -e "$d/chat_fail" ]] && exit 7
    cat "$d/chat.sse" ;;
  */api/memory/add)
    [[ -e "$d/memory_fail" ]] && exit 7
    for a in "$@"; do [[ "$a" == \{* ]] && printf '%s' "$a" > "$d/memory.body"; done
    body '{"id":"mem-1","operation_id":"op-write"}'
    code 200 ;;
  */v1/runs)
    [[ -e "$d/hermes_fail" ]] && exit 7
    body '{"run_id":"run_1","status":"queued"}'
    code 200 ;;
  */v1/runs/run_1)
    body "$(cat "$d/run.json")"
    code 200 ;;
  *) exit 22 ;;
esac
"""

HAL0_STUB = """#!{python}
import os, sys, time
args = sys.argv[1:]
with open(os.environ["STUB_DIR"] + "/hal0.calls", "a") as fh:
    fh.write(" ".join(args) + "\\n")
if args[:2] == ["doctor", "--json"]:
    # `hal0 doctor` has no --json option on main: a usage error, nothing on stdout
    sys.stderr.write("Error: No such option: --json\\n")
    sys.exit(2)
if args[:3] == ["doctor", "verify", "--json"]:
    print(open(os.environ["STUB_DIR"] + "/doctor.json").read())
    sys.exit(int(os.environ.get("STUB_DOCTOR_EXIT", "1")))
if args[:2] == ["memory", "recall"]:
    if os.path.exists(os.environ["STUB_DIR"] + "/recall_stderr"):
        sys.stderr.write(open(os.environ["STUB_DIR"] + "/recall_stderr").read())
    if os.path.exists(os.environ["STUB_DIR"] + "/recall_empty"):
        print('{{"items":[]}}')
    else:
        body = open(os.environ["STUB_DIR"] + "/memory.body").read()
        print('{{"items":[{{"content":' + repr(body) + '}}]}}')
    sys.exit(0)
if args[:3] == ["memory", "ops", "list"]:
    # `hal0 memory ops list --json`: {{"operations": [...]}}, every bank merged. ops.json
    # is the queue; ops_after.json replaces it after ops_after_at calls (default 1).
    d = os.environ["STUB_DIR"]
    n = 1
    if os.path.exists(d + "/ops.count"):
        n = int(open(d + "/ops.count").read()) + 1
    open(d + "/ops.count", "w").write(str(n))
    if os.path.exists(d + "/ops_fail_after") and n > int(open(d + "/ops_fail_after").read()):
        sys.stderr.write("Error: the API is not reachable\\n")
        sys.exit(1)
    src = d + "/ops.json"
    after = int(open(d + "/ops_after_at").read()) if os.path.exists(d + "/ops_after_at") else 1
    if os.path.exists(d + "/ops_after.json") and n > after:
        src = d + "/ops_after.json"
    if not os.path.exists(src):
        sys.stderr.write("Error: the API is not reachable\\n")
        sys.exit(1)
    print(open(src).read())
    sys.exit(0)
if args[:2] == ["auth", "status"]:
    if os.path.exists(os.environ["STUB_DIR"] + "/auth_hang"):
        time.sleep(30)
    print("auth_required  False")
    sys.exit(0)
if args[:2] == ["agent", "status"]:
    print("hermes: provisioned")
    sys.exit(0)
sys.exit(3)
"""

KEY = "0123456789abcdef0123"

# What `hal0 doctor verify --json` prints (doctor_verify.run_verify): an object
# with the verdict and one Diagnosis per check; a passing check is severity info.
DOCTOR = (
    '{"verdict":"critical","diagnoses":['
    '{"id":"a","severity":"info"},{"id":"b","severity":"info"},'
    '{"id":"c","severity":"warn"},{"id":"d","severity":"critical"}]}'
)

BARE_TOOLS = [
    "bash",
    "cat",
    "tr",
    "date",
    "sleep",
    "od",
    "timeout",
    "ls",
    "head",
    "tail",
    "sort",
    "readlink",
    "dirname",
    "df",
    "mkdir",
    "kill",
    "env",
    "sed",
]


# What the non-bare tests may use besides the stubs: the bare set and what the
# collector and the stubs call (never hal0, systemctl, podman, curl or python).
GUEST_TOOLS = [
    *BARE_TOOLS, "sha256sum", "seq", "rm", "grep", "awk", "id", "cp", "mv", "chmod", "touch",
    "wc", "stat", "true", "false", "printf", "uniq", "cut", "tee", "timeout", "find", "mktemp",
]  # fmt: skip


class Guest:
    def __init__(self, tmp_path: Path):
        self.root = tmp_path / "root"
        self.stubs = tmp_path / "stubs"
        self.bin = tmp_path / "bin"
        for d in (self.root, self.stubs, self.bin):
            d.mkdir()
        self.write_bin("df", "#!/usr/bin/env bash\nprintf '%s\\n' '         Used' '  4242424242'\n")
        self.write_bin(
            "systemctl",
            "#!/usr/bin/env bash\n"
            'printf \'%s\\n\' "$*" >> "$STUB_DIR/systemctl.calls"\n'
            'if [[ "$1" == show ]]; then\n'
            '  if [[ "$*" == *ActiveEnterTimestamp* ]]; then echo "Sat 2026-11-28 12:00:00 UTC"; '
            "else printf '%s\\n' ActiveState=active SubState=running NRestarts=0 "
            "ExecMainStatus=0 User=hal0 Group=hal0; fi\n"
            "  exit 0\n"
            "fi\n"
            "printf '%s\\n' '● hal0-api.service loaded failed failed hal0 API' "
            "'  hal0-slot@agent.service loaded failed failed slot'\n",
        )
        self.write_bin(
            "journalctl",
            "#!/usr/bin/env bash\n"
            'printf \'%s\\n\' "$*" >> "$STUB_DIR/journalctl.calls"\n'
            'if [[ -e "$STUB_DIR/journal_fail" ]]; then\n'
            "  echo 'No journal files were found.' >&2\n"
            "  exit 1\n"
            "fi\n"
            '[[ -e "$STUB_DIR/journal.txt" ]] && cat "$STUB_DIR/journal.txt"\n'
            "exit 0\n",
        )
        self.write_bin("curl", CURL_STUB)
        self.write_bin(
            "setsid",
            "#!/usr/bin/env bash\n"
            "printf '%s\\n' 'Usage: setsid [options] <program>' ' -w, --wait   wait for program to exit'\n",
        )
        # A shebang cannot hold a path with spaces, so reach the interpreter
        # through a symlink in the temp tree (the launcher's shebang in a guest).
        # (a wrapper script, so the venv and its PyYAML stay visible).
        py = tmp_path / "py" / "python3"
        py.parent.mkdir()
        py.write_text(f'#!/usr/bin/env bash\nexec "{sys.executable}" "$@"\n')
        py.chmod(0o755)
        self.write_bin("hal0", HAL0_STUB.format(python=py))
        (self.stubs / "chat.sse").write_text(SSE)
        self.set_run('{"run_id":"run_1","status":"completed","output":"ready"}')
        (self.stubs / "doctor.json").write_text(DOCTOR)
        self.net("lo", 999)
        self.net("eth0", 1000)
        self.net("eth1", 234)

    def set_run(self, body: str) -> None:
        (self.stubs / "run.json").write_text(body)

    def write_bin(self, name: str, text: str) -> None:
        p = self.bin / name
        p.write_text(text)
        p.chmod(0o755)

    def net(self, name: str, rx: int) -> None:
        d = self.root / "sys/class/net" / name / "statistics"
        d.mkdir(parents=True)
        (d / "rx_bytes").write_text(f"{rx}\n")

    def _tools(self, name: str, wanted: list[str]) -> Path:
        tools = self.bin.parent / name
        tools.mkdir(exist_ok=True)
        for t in wanted:
            src = shutil.which(t)
            if src and not (tools / t).exists():
                (tools / t).symlink_to(src)
        return tools

    def run(self, mode: str, extra_env: dict[str, str] | None = None, bare: bool = False):
        # The collector's PATH never includes the machine's own: a real `hal0` (a
        # CI runner has the package installed in its environment) would be found
        # before the stub that a test moved to a fixed location. Both PATHs are
        # directories of symlinks to the named system programs only.
        if bare:
            path = str(self._tools("tools", BARE_TOOLS))
        else:
            path = f"{self.bin}:{self._tools('sys-tools', GUEST_TOOLS)}"
        env = {
            "PATH": path,
            "HOME": str(self.root),
            "HAL0_COLLECT_ROOT": str(self.root),
            "STUB_DIR": str(self.stubs),
            "STUB_KEY": KEY,
            "HAL0_COLLECT_HEALTH_TRIES": "2",
            "HAL0_COLLECT_HEALTH_SLEEP": "0.05",
            "HAL0_COLLECT_POLL_SLEEP": "0.05",
            "HAL0_COLLECT_MEMORY_TIMEOUT": "2",
            "HAL0_COLLECT_HERMES_TIMEOUT": "2",
            "HAL0_COLLECT_CHAT_TIMEOUT": "5",
            "HERMES_HOME": str(self.root / "hermes"),
        }
        env.update(extra_env or {})
        bash = shutil.which("bash") or "/bin/bash"
        proc = subprocess.run(
            [bash, str(COLLECT), mode],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        return proc, parse(proc.stdout)

    def hermes_env(self) -> None:
        h = self.root / "hermes"
        h.mkdir()
        (h / ".env").write_text(f"API_SERVER_KEY={KEY}\n")


def parse(out: str) -> dict[str, str]:
    kv: dict[str, str] = {}
    for line in out.splitlines():
        k, _, v = line.partition("=")
        kv[k] = v
    return kv


@pytest.fixture
def guest(tmp_path: Path) -> Guest:
    return Guest(tmp_path)


PRE_KEYS = {"disk_used_bytes", "net_rx_bytes"}
POST_KEYS = PRE_KEYS | {
    "slot_count", "slots", "failed_units", "install_log", "failure_report",
    "guest_path", "hal0_bin", "hal0_uid",
}  # fmt: skip
PROBE_KEYS = {
    "api_health_s", "doctor_ok", "doctor_warn", "doctor_critical", "doctor_exit",
    "chat_ok", "chat_first_token_s", "chat_model", "memory_write_ok", "memory_read_ok",
    "memory_read_state", "memory_queue_depth", "memory_queue_oldest_s", "memory_write_op_done",
    "hermes_reply_ok", "hermes_reply_s", "hermes_model", "hermes_model_source",
    "chat_model_source", "memory_write_model", "memory_read_model",
}  # fmt: skip


LEFTOVER_KEYS = [
    "hal0_uid_procs", "hal0_uid_proc_names", "hal0_user", "hal0_group", "units_loaded",
    "unit_files", "unit_dropin_dirs", "quadlet_slot_files", "podman_containers", "podman_images",
    "podman_images_hal0ai", "memory_dropins", "path_etc_hal0", "path_var_lib_hal0",
    "path_usr_lib_hal0", "path_var_log_hal0", "path_run_hal0", "path_usr_local_bin_hal0",
    "path_opt_hal0", "path_usr_local_bin_hal0_agent", "path_usr_local_bin_hermes",
    "path_usr_local_bin_hal0_hermes", "sudoers_files", "wants_links",
    "containers_conf_sha256", "avahi_conf_sha256", "avahi_conf_active_hostname",
    "avahi_conf_hal0_marker", "avahi_hal0_services", "apparmor_record",
]  # fmt: skip
PRE_ALL_KEYS = PRE_KEYS | {"setsid_wait", "pre_failed_units"} | {f"pre_{k}" for k in LEFTOVER_KEYS}


def test_pre_prints_disk_and_rx_and_the_leftovers_snapshot_under_a_pre_prefix(guest: Guest):
    proc, kv = guest.run("pre")
    assert proc.returncode == 0
    assert proc.stderr == ""
    assert kv["disk_used_bytes"] == "4242424242"
    assert kv["net_rx_bytes"] == "1234"
    assert set(kv) == PRE_ALL_KEYS
    assert "hal0_user" not in kv, "only the prefixed names are printed in pre"
    assert kv["pre_failed_units"] == "hal0-api.service,hal0-slot@agent.service"


def test_pre_without_systemctl_prints_an_empty_failed_unit_list(guest: Guest):
    proc, kv = guest.run("pre", bare=True)
    assert proc.returncode == 0
    assert kv["pre_failed_units"] == ""


def test_post_counts_slots(guest: Guest):
    slots = guest.root / "etc/hal0/slots"
    slots.mkdir(parents=True)
    for n in ("memory", "agent", "brain"):
        (slots / f"{n}.toml").write_text("x = 1\n")
    logs = guest.root / "var/log/hal0"
    logs.mkdir(parents=True)
    old = logs / "install-20260101-aaaa.log"
    new = logs / "install-20260102-bbbb.log"
    old.write_text("")
    new.write_text("")
    os.utime(old, (1, 1))
    proc, kv = guest.run("post")
    assert proc.returncode == 0
    assert set(kv) == POST_KEYS
    assert kv["slot_count"] == "3"
    assert kv["slots"] == "agent,brain,memory"
    assert kv["failed_units"] == "hal0-api.service,hal0-slot@agent.service"
    assert kv["install_log"] == str(new)
    assert kv["failure_report"] == ""


def test_post_reports_failure_report_path(guest: Guest):
    logs = guest.root / "var/log/hal0"
    logs.mkdir(parents=True)
    (logs / "install-1.log").write_text("")
    rep = logs / "hal0-install-report-20260101-xyz.txt"
    rep.write_text("")
    _, kv = guest.run("post")
    assert kv["failure_report"] == str(rep)
    assert kv["install_log"].endswith("install-1.log")


def test_probe_health_timeout_prints_minus_one(guest: Guest):
    (guest.stubs / "health_fail").write_text("")
    proc, kv = guest.run("probe")
    assert proc.returncode == 0
    assert kv["api_health_s"] == "-1"


def test_probe_health_answers(guest: Guest):
    _, kv = guest.run("probe")
    assert float(kv["api_health_s"]) >= 0


def test_probe_doctor_counts(guest: Guest):
    proc, kv = guest.run("probe")
    assert proc.returncode == 0
    assert (kv["doctor_ok"], kv["doctor_warn"], kv["doctor_critical"]) == ("2", "1", "1")
    assert kv["doctor_exit"] == "1"


def test_probe_chat_success(guest: Guest):
    _, kv = guest.run("probe")
    assert kv["chat_ok"] == "1"
    assert float(kv["chat_first_token_s"]) >= 0
    assert kv["chat_model"] == "hal0-agent-q4"
    assert kv["chat_model_source"] == "response"


def test_chat_identity_belongs_to_first_text_frame(guest: Guest):
    (guest.stubs / "chat.sse").write_text(
        'data: {"model":"hal0/agent","choices":[{"delta":{"role":"assistant"}}]}\n\n'
        'data: {"model":"lfm2.5-2.6b","choices":[{"delta":{"content":"ready"}}]}\n\n'
    )
    _, kv = guest.run("probe")
    assert kv["chat_ok"] == "1"
    assert kv["chat_model"] == "lfm2.5-2.6b"
    assert kv["chat_model_source"] == "response"


@pytest.mark.parametrize(
    "model", [None, 42, "hal0/agent", "agent", "hermes-agent", "x\ny", "x" * 201]
)
def test_chat_does_not_turn_an_alias_or_bad_response_into_identity(guest: Guest, model):
    frame = {"model": model, "choices": [{"delta": {"content": "ready"}}]}
    (guest.stubs / "chat.sse").write_text(f"data: {json.dumps(frame)}\n\n")
    _, kv = guest.run("probe")
    assert kv["chat_ok"] == "1"
    assert kv["chat_model"] == kv["chat_model_source"] == ""


def test_chat_never_uses_a_role_only_model_or_a_model_in_the_answer(guest: Guest):
    (guest.stubs / "chat.sse").write_text(
        'data: {"model":"wrong-model","choices":[{"delta":{"role":"assistant"}}]}\n\n'
        'data: {"choices":[{"delta":{"content":"ready","model":"invented-model"}}]}\n\n'
    )
    _, kv = guest.run("probe")
    assert kv["chat_ok"] == "1"
    assert kv["chat_model"] == ""


def test_probe_chat_failure_is_not_fatal(guest: Guest):
    (guest.stubs / "chat_fail").write_text("")
    proc, kv = guest.run("probe")
    assert proc.returncode == 0
    assert kv["chat_ok"] == "0"
    assert kv["chat_first_token_s"] == "-1"


def test_probe_memory_roundtrip(guest: Guest):
    _, kv = guest.run("probe")
    assert (kv["memory_write_ok"], kv["memory_read_ok"]) == ("1", "1")


def test_probe_memory_write_failure(guest: Guest):
    (guest.stubs / "memory_fail").write_text("")
    proc, kv = guest.run("probe")
    assert proc.returncode == 0
    assert (kv["memory_write_ok"], kv["memory_read_ok"]) == ("0", "0")


def test_probe_hermes_reply(guest: Guest):
    guest.hermes_env()
    _, kv = guest.run("probe")
    assert kv["hermes_reply_ok"] == "1"
    assert float(kv["hermes_reply_s"]) >= 0
    assert kv["hermes_model"] == kv["hermes_model_source"] == ""


def test_hermes_records_the_served_runtime_not_the_requested_model(guest: Guest):
    # Pinned Hermes caafe538 api_server_runs._served_runtime / _drive_run:
    # top-level model echoes the request; runtime is read after the turn (and
    # any provider fallback), with requested metadata kept separately.
    guest.hermes_env()
    guest.set_run(
        json.dumps(
            {
                "run_id": "run_1",
                "status": "completed",
                "output": "ready",
                "model": "hermes-agent",
                "runtime": {
                    "provider": "custom",
                    "model": "lfm2.5-2.6b",
                    "route_source": "global",
                    "requested": {"model": "primary-model", "provider": "custom"},
                },
            }
        )
    )
    _, kv = guest.run("probe")
    assert kv["hermes_reply_ok"] == "1"
    assert kv["hermes_model"] == "lfm2.5-2.6b"
    assert kv["hermes_model_source"] == "run_runtime"


def test_hermes_top_level_model_without_runtime_is_unknown(guest: Guest):
    guest.hermes_env()
    guest.set_run(
        '{"run_id":"run_1","status":"completed","output":"ready","model":"a-physical-looking-id"}'
    )
    _, kv = guest.run("probe")
    assert kv["hermes_reply_ok"] == "1"
    assert kv["hermes_model"] == kv["hermes_model_source"] == ""


@pytest.mark.parametrize("model", [None, "hal0/agent", "hermes-agent", {}, "bad\ridentity"])
def test_hermes_unknown_responder_stays_unknown_despite_config(guest: Guest, model):
    guest.hermes_env()
    (guest.root / "hermes/config.yaml").write_text("model:\n  default: configured-model\n")
    guest.set_run(
        json.dumps(
            {
                "run_id": "run_1",
                "status": "completed",
                "output": "ready",
                "model": "plausible-but-requested-model",
                "runtime": {"model": model, "requested": {"model": "requested-model"}},
                "metadata": {"model": "another-model"},
            }
        )
    )
    _, kv = guest.run("probe")
    assert kv["hermes_reply_ok"] == "1"
    assert kv["hermes_model"] == kv["hermes_model_source"] == ""


def test_failed_hermes_run_does_not_identify_a_responder(guest: Guest):
    guest.hermes_env()
    guest.set_run('{"status":"failed","runtime":{"model":"a-model"},"output":""}')
    _, kv = guest.run("probe")
    assert kv["hermes_reply_ok"] == "0"
    assert kv["hermes_model"] == ""


def test_memory_roundtrip_does_not_infer_an_extraction_responder(guest: Guest):
    _, kv = guest.run("probe")
    assert kv["memory_write_ok"] == kv["memory_read_ok"] == "1"
    assert kv["memory_write_model"] == kv["memory_read_model"] == ""
    assert not any(
        "graph/status" in u for u in (guest.stubs / "curl.urls").read_text().splitlines()
    )


@pytest.mark.parametrize("hermes_model", ["lfm2.5-2.6b", None, "hal0/agent"])
def test_throwaway_probe_to_result_to_report(guest: Guest, tmp_path: Path, hermes_model):
    """Real collector, assembler and report; bounded local stubs, no hosts."""
    guest.hermes_env()
    guest.set_run(
        json.dumps(
            {
                "run_id": "run_1",
                "status": "completed",
                "output": "ready",
                "model": "hermes-agent",
                "runtime": {"model": hermes_model, "provider": "custom", "route_source": "global"},
            }
        )
    )
    proc, _ = guest.run("probe")
    assert proc.returncode == 0
    result_dir = tmp_path / "results" / "throwaway"
    result_dir.mkdir(parents=True)
    probe = result_dir / "probe.txt"
    probe.write_text(proc.stdout)
    result_file = result_dir / "result.json"
    assembled = subprocess.run(
        [
            sys.executable,
            "-I",
            str(COLLECT.with_name("result.py")),
            "assemble",
            "--shape",
            "u2604-cpu-unattended",
            "--source",
            "throwaway",
            "--vmid",
            "172",
            "--started",
            "2026-11-30T00:00:00Z",
            "--probe",
            str(probe),
            "--out",
            str(result_file),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert assembled.returncode == 0, assembled.stderr
    result = json.loads(result_file.read_text())
    assert result["chat"]["model"] == "hal0-agent-q4"
    expected_model = None if hermes_model == "hal0/agent" else hermes_model
    assert result["hermes"]["model"] == expected_model
    assert result["hermes"]["reply_ok"] is True
    assert result["memory"]["write_ok"] is result["memory"]["read_ok"] is True
    assert result["memory"]["write_model"] is result["memory"]["read_model"] is None
    report = subprocess.run(
        [
            sys.executable,
            "-I",
            str(COLLECT.with_name("report.py")),
            str(result_dir.parent),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert report.returncode == 0, report.stderr
    assert "hal0-agent-q4" in report.stdout
    assert (expected_model or "unknown") in report.stdout
    assert "ok/ok / unknown" in report.stdout


def test_probe_hermes_completed_with_empty_output_is_not_a_reply(guest: Guest):
    guest.hermes_env()
    for body in (
        '{"run_id":"run_1","status":"completed","output":""}',
        '{"run_id":"run_1","status":"completed","output":null}',
        '{"run_id":"run_1","status":"completed","error":"boom"}',
    ):
        guest.set_run(body)
        proc, kv = guest.run("probe")
        assert proc.returncode == 0
        assert (kv["hermes_reply_ok"], kv["hermes_reply_s"]) == ("0", "-1"), body


def test_probe_hermes_failed_run(guest: Guest):
    guest.hermes_env()
    guest.set_run('{"run_id":"run_1","status":"failed","output":"partial"}')
    proc, kv = guest.run("probe")
    assert proc.returncode == 0
    assert (kv["hermes_reply_ok"], kv["hermes_reply_s"]) == ("0", "-1")


def test_probe_hermes_never_completes_times_out(guest: Guest):
    guest.hermes_env()
    guest.set_run('{"run_id":"run_1","status":"running","output":"thinking"}')
    t0 = time.monotonic()
    proc, kv = guest.run("probe", {"HAL0_COLLECT_HERMES_TIMEOUT": "1"})
    assert time.monotonic() - t0 < 10
    assert proc.returncode == 0
    assert (kv["hermes_reply_ok"], kv["hermes_reply_s"]) == ("0", "-1")


def test_probe_memory_never_recalled_ends_at_timeout(guest: Guest):
    (guest.stubs / "recall_empty").write_text("")
    t0 = time.monotonic()
    proc, kv = guest.run("probe", {"HAL0_COLLECT_MEMORY_TIMEOUT": "1"})
    assert time.monotonic() - t0 < 10
    assert proc.returncode == 0
    assert (kv["memory_write_ok"], kv["memory_read_ok"]) == ("1", "0")


def _iso_ago(seconds: int) -> str:
    when = datetime.now(UTC) - timedelta(seconds=seconds)
    return when.strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _op(op_id: str, status: str, task: str = "retain", age: int = 5) -> dict:
    return {
        "id": op_id, "task_type": task, "status": status, "created_at": _iso_ago(age),
        "bank_id": "b1",
    }  # fmt: skip


def _ops(guest: Guest, name: str, *ops: dict) -> None:
    (guest.stubs / name).write_text(json.dumps({"operations": list(ops)}))


def test_memory_probe_reports_recalled_with_the_queue_it_saw(guest: Guest):
    _ops(guest, "ops.json", _op("op-write", "completed"))
    _, kv = guest.run("probe")
    assert (kv["memory_write_ok"], kv["memory_read_ok"]) == ("1", "1")
    assert kv["memory_read_state"] == "recalled"


def test_memory_probe_recalled_with_no_queue_api_is_still_recalled(guest: Guest):
    _, kv = guest.run("probe")
    assert kv["memory_read_state"] == "recalled"
    assert kv["memory_read_ok"] == "1"


def test_memory_probe_drained_and_absent_is_a_real_fail(guest: Guest):
    (guest.stubs / "recall_empty").write_text("")
    _ops(guest, "ops.json", _op("op-write", "pending", age=30), _op("op-x", "pending", age=60))
    _ops(guest, "ops_after.json", _op("op-write", "completed"), _op("op-x", "completed"))
    proc, kv = guest.run("probe", {"HAL0_COLLECT_MEMORY_TIMEOUT": "20"})
    assert proc.returncode == 0
    assert (kv["memory_write_ok"], kv["memory_read_ok"]) == ("1", "0")
    assert kv["memory_read_state"] == "not_recalled_after_drain"
    assert kv["memory_queue_depth"] == "0"
    assert kv["memory_write_op_done"] == "1"


def test_memory_probe_an_empty_operation_list_is_not_a_drained_queue(guest: Guest):
    """The list is paged and unordered, and an empty list exits 0: depth 0 without
    the probe's own operation seen done says nothing about the write."""
    (guest.stubs / "recall_empty").write_text("")
    _ops(guest, "ops.json")
    proc, kv = guest.run("probe", {"HAL0_COLLECT_MEMORY_TIMEOUT": "1"})
    assert proc.returncode == 0
    assert kv["memory_read_ok"] == "0"
    assert kv["memory_read_state"] == "unknown"
    assert kv["memory_queue_depth"] == "0"
    assert kv["memory_write_op_done"] == "-1"


def test_memory_probe_a_list_without_the_probes_operation_is_not_a_drained_queue(guest: Guest):
    (guest.stubs / "recall_empty").write_text("")
    _ops(
        guest,
        "ops.json",
        _op("op-other", "completed"),
        _op("op-c", "completed", task="consolidation"),
    )
    _, kv = guest.run("probe", {"HAL0_COLLECT_MEMORY_TIMEOUT": "1"})
    assert kv["memory_read_state"] == "unknown"
    assert kv["memory_write_op_done"] == "-1"


def test_memory_probe_the_operation_seen_pending_then_done_is_drained(guest: Guest):
    (guest.stubs / "recall_empty").write_text("")
    _ops(guest, "ops.json", _op("op-write", "pending", age=40))
    _ops(guest, "ops_after.json", _op("op-write", "completed"))
    (guest.stubs / "ops_after_at").write_text("3")
    _, kv = guest.run("probe", {"HAL0_COLLECT_MEMORY_TIMEOUT": "20"})
    assert kv["memory_read_state"] == "not_recalled_after_drain"
    assert kv["memory_write_op_done"] == "1"
    assert int((guest.stubs / "ops.count").read_text()) >= 4, "it kept waiting while it was pending"


def test_memory_probe_a_write_with_no_operation_id_still_ends_on_an_empty_queue(guest: Guest):
    """No id came back, so the own-operation check cannot be made: an empty queue ends it."""
    (guest.stubs / "recall_empty").write_text("")
    guest.write_bin(
        "curl",
        CURL_STUB.replace(
            """body '{"id":"mem-1","operation_id":"op-write"}'""", """body '{"id":"mem-1"}'"""
        ),
    )
    _ops(guest, "ops.json")
    _, kv = guest.run("probe", {"HAL0_COLLECT_MEMORY_TIMEOUT": "20"})
    assert kv["memory_read_state"] == "not_recalled_after_drain"


def test_memory_probe_a_failed_last_read_keeps_the_last_good_reading(guest: Guest):
    (guest.stubs / "recall_empty").write_text("")
    _ops(guest, "ops.json", _op("op-write", "pending", age=90), _op("op-a", "pending", age=200))
    (guest.stubs / "ops_fail_after").write_text("2")
    _, kv = guest.run("probe", {"HAL0_COLLECT_MEMORY_TIMEOUT": "1"})
    assert kv["memory_read_state"] == "queue_not_drained"
    assert kv["memory_queue_depth"] == "2"
    assert 200 <= int(kv["memory_queue_oldest_s"]) <= 230


def test_memory_probe_guest_calls_have_a_kill_after():
    for line in COLLECT.read_text().splitlines():
        if (
            "timeout" in line
            and ('"$HAL0_BIN" memory' in line)
            and not line.lstrip().startswith("#")
        ):
            assert "timeout -k 2 " in line, line


def test_memory_probe_bound_hit_with_retains_pending_reports_depth_and_age(guest: Guest):
    (guest.stubs / "recall_empty").write_text("")
    _ops(
        guest, "ops.json",
        _op("op-write", "pending", age=100), _op("op-a", "pending", age=300),
        _op("op-b", "processing", age=200), _op("op-c", "completed", age=900),
        _op("op-d", "pending", task="consolidation", age=999),
    )  # fmt: skip
    t0 = time.monotonic()
    proc, kv = guest.run("probe", {"HAL0_COLLECT_MEMORY_TIMEOUT": "1"})
    assert time.monotonic() - t0 < 10
    assert proc.returncode == 0
    assert (kv["memory_write_ok"], kv["memory_read_ok"]) == ("1", "0")
    assert kv["memory_read_state"] == "queue_not_drained"
    assert kv["memory_queue_depth"] == "3", "pending and processing retains only"
    assert 300 <= int(kv["memory_queue_oldest_s"]) <= 330
    assert kv["memory_write_op_done"] == "0"


def test_memory_probe_with_the_queue_api_unavailable_is_unknown(guest: Guest):
    (guest.stubs / "recall_empty").write_text("")
    proc, kv = guest.run("probe", {"HAL0_COLLECT_MEMORY_TIMEOUT": "1"})
    assert proc.returncode == 0
    assert kv["memory_read_ok"] == "0"
    assert kv["memory_read_state"] == "unknown"
    assert (kv["memory_queue_depth"], kv["memory_queue_oldest_s"]) == ("-1", "-1")
    assert kv["memory_write_op_done"] == "-1"


def test_memory_probe_without_a_write_is_unknown(guest: Guest):
    (guest.stubs / "memory_fail").write_text("")
    _, kv = guest.run("probe")
    assert kv["memory_read_state"] == "unknown"


def test_memory_probe_reads_the_queue_through_hal0s_own_command(guest: Guest):
    (guest.stubs / "recall_empty").write_text("")
    _ops(guest, "ops.json", _op("op-write", "pending"))
    guest.run("probe", {"HAL0_COLLECT_MEMORY_TIMEOUT": "1"})
    assert "memory ops list --json" in _hal0_calls(guest)


def test_memory_probe_values_are_validated_numbers(guest: Guest):
    (guest.stubs / "recall_empty").write_text("")
    _ops(guest, "ops.json", {"id": "op-write", "task_type": "retain", "status": "pending"})
    _, kv = guest.run("probe", {"HAL0_COLLECT_MEMORY_TIMEOUT": "1"})
    assert kv["memory_queue_depth"] == "1"
    assert kv["memory_queue_oldest_s"] == "-1", "no created_at: the age is unknown, not zero"


def test_memory_probe_bad_queue_json_is_unknown(guest: Guest):
    (guest.stubs / "recall_empty").write_text("")
    (guest.stubs / "ops.json").write_text("not json at all")
    _, kv = guest.run("probe", {"HAL0_COLLECT_MEMORY_TIMEOUT": "1"})
    assert kv["memory_read_state"] == "unknown"
    assert kv["memory_queue_depth"] == "-1"


def test_memory_probe_stores_a_named_fact(guest: Guest):
    guest.run("probe")
    body = (guest.stubs / "memory.body").read_text()
    assert "install check code is hal0check" in body


def _hermes_urls(guest: Guest) -> list[str]:
    return [u for u in (guest.stubs / "curl.urls").read_text().split() if "/v1/runs" in u]


def test_hermes_endpoint_from_env_file(guest: Guest):
    guest.hermes_env()
    env = guest.root / "hermes" / ".env"
    env.write_text(env.read_text() + "API_SERVER_HOST=10.9.8.7\nAPI_SERVER_PORT=8650\n")
    _, kv = guest.run("probe")
    assert kv["hermes_reply_ok"] == "1"
    assert _hermes_urls(guest)[0] == "http://10.9.8.7:8650/v1/runs"


def test_hermes_endpoint_and_key_from_config_yaml(guest: Guest):
    h = guest.root / "hermes"
    h.mkdir()
    (h / "config.yaml").write_text(
        "gateway:\n  platforms:\n    api_server:\n"
        f"      host: 127.0.0.2\n      port: 9191\n      key: {KEY}\n"
    )
    (h / ".env").write_text("API_SERVER_PORT=8650\nAPI_SERVER_KEY=short\n")
    _, kv = guest.run("probe")
    assert kv["hermes_reply_ok"] == "1"
    assert _hermes_urls(guest)[0] == "http://127.0.0.2:9191/v1/runs"


def test_hermes_config_yaml_ignored_without_python(guest: Guest):
    guest.hermes_env()
    (guest.root / "hermes" / "config.yaml").write_text(
        "gateway:\n  platforms:\n    api_server:\n      port: 9191\n"
    )
    guest.write_bin("hal0", "#!/usr/bin/env bash\nexit 1\n")
    _, kv = guest.run("probe")
    assert kv["hermes_reply_ok"] == "1"
    assert _hermes_urls(guest)[0] == "http://127.0.0.1:8642/v1/runs"


def test_hermes_key_stays_out_of_arguments_and_output(guest: Guest):
    guest.hermes_env()
    proc, kv = guest.run("probe")
    assert kv["hermes_reply_ok"] == "1"
    assert KEY not in proc.stdout + proc.stderr
    assert KEY not in (guest.stubs / "curl.args").read_text()


@pytest.mark.parametrize("mode", ["pre", "post", "probe", "leftovers", "diag"])
def test_no_stray_stderr(guest: Guest, mode: str):
    guest.hermes_env()
    proc, _ = guest.run(mode)
    assert proc.stderr == ""


def test_probe_hermes_without_key_is_not_fatal(guest: Guest):
    proc, kv = guest.run("probe")
    assert proc.returncode == 0
    assert (kv["hermes_reply_ok"], kv["hermes_reply_s"]) == ("0", "-1")


def test_values_are_single_line(guest: Guest):
    (guest.stubs / "doctor.json").write_text(DOCTOR.replace(",", ",\n"))
    guest.write_bin(
        "systemctl",
        "#!/usr/bin/env bash\nprintf '%s\\n' 'a.service loaded failed failed A' 'b.service x y z'\n",
    )
    for mode in ("pre", "post", "probe", "leftovers"):
        proc, _ = guest.run(mode)
        for line in proc.stdout.splitlines():
            key, sep, _ = line.partition("=")
            assert sep == "=" and key and " " not in key, line
        assert proc.stdout.endswith("\n")


@pytest.mark.parametrize(
    ("mode", "keys"),
    [
        ("pre", PRE_ALL_KEYS),
        ("post", POST_KEYS),
        ("probe", PROBE_KEYS),
        ("leftovers", set(LEFTOVER_KEYS)),
    ],
)
def test_every_key_prints_with_no_tools(guest: Guest, mode: str, keys: set[str]):
    """A failed install: no hal0, curl, systemctl or Python. Every key, exit 0."""
    proc, kv = guest.run(mode, bare=True)
    assert proc.returncode == 0
    assert set(kv) == keys
    if mode == "probe":
        assert kv["api_health_s"] == "-1"
        assert kv["doctor_ok"] == "-1"
        assert kv["doctor_exit"] == "-1"
        assert kv["chat_ok"] == "0"
        assert kv["memory_write_ok"] == "0"
        assert kv["hermes_reply_ok"] == "0"


def test_doctor_without_python_is_minus_one(guest: Guest):
    guest.write_bin("hal0", '#!/usr/bin/env bash\ncat "$STUB_DIR/doctor.json"\nexit 1\n')
    _, kv = guest.run("probe")
    assert (kv["doctor_ok"], kv["doctor_warn"], kv["doctor_critical"]) == ("-1", "-1", "-1")
    assert kv["doctor_exit"] == "1"


def _hide_hal0_from_path(guest: Guest, where: str) -> Path:
    """Move the hal0 stub off PATH to ``where`` under the collector's root."""
    target = guest.root / where / "hal0"
    target.parent.mkdir(parents=True)
    shutil.move(str(guest.bin / "hal0"), str(target))
    return target


@pytest.mark.parametrize("where", ["usr/local/bin", "usr/lib/hal0/venv/bin"])
def test_probes_find_hal0_by_full_path_when_path_lacks_it(guest: Guest, where: str):
    target = _hide_hal0_from_path(guest, where)
    _, kv = guest.run("probe")
    assert (kv["doctor_ok"], kv["doctor_warn"], kv["doctor_critical"]) == ("2", "1", "1")
    assert kv["doctor_exit"] == "1"
    assert kv["memory_read_ok"] == "1"
    _, post = guest.run("post")
    assert post["hal0_bin"] == str(target)


def test_a_real_hal0_on_the_runners_path_is_hidden_from_the_collector(
    guest: Guest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """On a CI runner the hal0 package is installed into the job's environment, so
    a real `hal0` console script is early on the PATH the tests inherit. The
    collector's PATH is built from the fixture's own directories only, so it
    never sees it: the stub moved to the fixed location is the one that is found."""
    runner_bin = tmp_path / "runner-bin"
    runner_bin.mkdir()
    real = runner_bin / "hal0"
    real.write_text("#!/usr/bin/env bash\nexit 1\n")  # prints nothing, exits 1
    real.chmod(0o755)
    monkeypatch.setenv("PATH", f"{runner_bin}:{os.environ['PATH']}")
    target = _hide_hal0_from_path(guest, "usr/local/bin")
    _, kv = guest.run("probe")
    assert (kv["doctor_ok"], kv["doctor_warn"], kv["doctor_critical"]) == ("2", "1", "1")
    _, post = guest.run("post")
    assert post["hal0_bin"] == str(target)
    assert str(runner_bin) not in post["guest_path"]


def test_hal0_on_path_wins_over_the_fixed_locations(guest: Guest):
    other = guest.root / "usr/local/bin"
    other.mkdir(parents=True)
    (other / "hal0").write_text("#!/usr/bin/env bash\nexit 9\n")
    (other / "hal0").chmod(0o755)
    _, kv = guest.run("post")
    assert kv["hal0_bin"] == str(guest.bin / "hal0")


def test_a_non_executable_candidate_is_skipped(guest: Guest):
    (guest.bin / "hal0").unlink()
    local = guest.root / "usr/local/bin"
    local.mkdir(parents=True)
    (local / "hal0").write_text("not executable\n")
    (local / "hal0").chmod(0o644)
    _, kv = guest.run("post", bare=True)  # bare: no real hal0 on the PATH
    assert kv["hal0_bin"] == ""


def test_no_hal0_anywhere_reports_empty_bin_and_minus_one(guest: Guest):
    (guest.bin / "hal0").unlink()
    _, post = guest.run("post", bare=True)
    assert post["hal0_bin"] == ""
    _, kv = guest.run("probe", bare=True)
    assert kv["doctor_exit"] == "-1"
    assert kv["memory_read_ok"] == "0"


def test_post_reports_the_guest_path(guest: Guest):
    _, kv = guest.run("post")
    assert kv["guest_path"] == f"{guest.bin}:{guest.root.parent / 'sys-tools'}"[:200]


def test_diagnostics_are_printable_and_capped(guest: Guest):
    long_dir = "/d" * 300
    proc, kv = guest.run("post", extra_env={"PATH": f"{guest.bin}:/a\tb\x01c:{long_dir}"})
    assert proc.returncode == 0
    assert set(kv) == POST_KEYS
    assert kv["guest_path"].startswith(f"{guest.bin}:/abc:/d/d")
    assert len(kv["guest_path"]) == 200
    assert all(" " <= ch <= "~" for ch in kv["guest_path"])


def test_hal0_bin_value_is_sanitised(guest: Guest):
    weird = guest.bin.parent / "we\tird"
    weird.mkdir()
    (weird / "hal0").write_text("#!/usr/bin/env bash\nexit 0\n")
    (weird / "hal0").chmod(0o755)
    (guest.bin / "hal0").unlink()
    tools = guest.root.parent / "sys-tools"
    guest.run("post")  # makes the tools directory
    _, kv = guest.run("post", extra_env={"PATH": f"{weird}:{guest.bin}:{tools}"})
    assert kv["hal0_bin"].endswith("/weird/hal0")
    assert all(" " <= ch <= "~" for ch in kv["hal0_bin"] if ch.isascii())


def test_unknown_mode_exits_zero(guest: Guest):
    proc, kv = guest.run("bogus")
    assert proc.returncode == 0
    assert kv == {}


# --- leftovers: what an uninstall left in the guest ---------------------------


def _clean_guest(guest: Guest) -> None:
    """A guest with no hal0 anywhere: root only in passwd and group, no
    processes of another user, systemctl lists nothing, no podman."""
    (guest.root / "etc").mkdir(exist_ok=True)
    (guest.root / "etc/passwd").write_text("root:x:0:0:root:/root:/bin/bash\n")
    (guest.root / "etc/group").write_text("root:x:0:\n")
    (guest.root / "proc").mkdir(exist_ok=True)
    guest.write_bin("systemctl", "#!/usr/bin/env bash\nexit 0\n")


def _proc(guest: Guest, pid: int, name: str, uid: int) -> None:
    d = guest.root / "proc" / str(pid)
    d.mkdir(parents=True)
    (d / "status").write_text(
        f"Name:\t{name}\nState:\tS (sleeping)\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n"
    )


def _touch(guest: Guest, rel: str, text: str = "x\n") -> Path:
    p = guest.root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    return p


def test_leftovers_of_a_clean_guest(guest: Guest):
    _clean_guest(guest)
    _touch(guest, "root/.hal0-matrix-uid", "995\n")  # what `post` recorded, the account now gone
    proc, kv = guest.run("leftovers")
    assert proc.returncode == 0 and proc.stderr == ""
    assert list(kv) == LEFTOVER_KEYS, "fixed key names, in a fixed order"
    assert kv["hal0_uid_procs"] == "0" and kv["hal0_uid_proc_names"] == ""
    assert kv["hal0_user"] == "absent" and kv["hal0_group"] == "absent"
    for key in (
        "units_loaded", "unit_files", "unit_dropin_dirs", "quadlet_slot_files", "memory_dropins",
        "sudoers_files", "wants_links",
    ):  # fmt: skip
        assert kv[key] == "", key
    assert (kv["podman_containers"], kv["podman_images"], kv["podman_images_hal0ai"]) == (
        "0", "0", "0",
    )  # fmt: skip
    for key in LEFTOVER_KEYS:
        if key.startswith("path_"):
            assert kv[key] == "absent", key
    assert kv["containers_conf_sha256"] == "absent" and kv["avahi_conf_sha256"] == "absent"
    assert kv["avahi_hal0_services"] == "" and kv["apparmor_record"] == "absent"
    assert kv["avahi_conf_active_hostname"] == "absent"
    assert kv["avahi_conf_hal0_marker"] == "absent"


def test_leftovers_count_the_processes_of_the_hal0_uid(guest: Guest):
    _clean_guest(guest)
    (guest.root / "etc/passwd").write_text(
        "root:x:0:0:root:/root:/bin/bash\nhal0:x:995:994::/var/lib/hal0:/usr/sbin/nologin\n"
    )
    (guest.root / "etc/group").write_text("root:x:0:\nhal0:x:994:\n")
    _proc(guest, 101, "hal0-api", 995)
    _proc(guest, 102, "sshd", 0)
    _proc(guest, 103, "python3", 995)
    _, kv = guest.run("leftovers")
    assert kv["hal0_user"] == "present" and kv["hal0_group"] == "present"
    assert kv["hal0_uid_procs"] == "2"
    assert kv["hal0_uid_proc_names"] == "hal0-api,python3"


def test_leftovers_name_at_most_twenty_processes_and_keep_names_plain(guest: Guest):
    _clean_guest(guest)
    _touch(guest, "etc/passwd", "hal0:x:995:994::/var/lib/hal0:/bin/false\n")
    for pid in range(200, 230):
        _proc(guest, pid, f"w{pid}", 995)
    _proc(guest, 300, "ev il;$(id)\x1b", 995)
    _, kv = guest.run("leftovers")
    assert kv["hal0_uid_procs"] == "31", "the count is not capped, the names are"
    names = kv["hal0_uid_proc_names"].split(",")
    assert len([n for n in names if n != "+more"]) <= 20
    assert all(set(n) <= set("abcdefghijklmnopqrstuvwxyz0123456789@._:+-") for n in names), names
    assert len(kv["hal0_uid_proc_names"]) <= 200


def test_leftovers_name_the_loaded_units_that_match(guest: Guest):
    _clean_guest(guest)
    guest.write_bin(
        "systemctl",
        "#!/usr/bin/env bash\n"
        'printf "%s\\n" "$*" >> "$STUB_DIR/systemctl.args"\n'
        "printf '%s\\n' 'hal0-api.service loaded failed failed hal0 API' "
        "'  hindsight-api.service loaded inactive dead x' "
        "'● hermes-gateway.service loaded inactive dead y' "
        "'ssh.service loaded active running z' 'hal0-slot@agent.service loaded active running s'\n",
    )
    _, kv = guest.run("leftovers")
    assert (guest.stubs / "systemctl.args").read_text().split() == [
        "list-units", "--all", "--plain", "--no-legend",
    ]  # fmt: skip
    assert kv["units_loaded"] == (
        "hal0-api.service,hindsight-api.service,hermes-gateway.service,hal0-slot@agent.service"
    )


def test_a_stale_not_found_or_masked_inactive_unit_is_not_counted_as_loaded(guest: Guest):
    _clean_guest(guest)
    guest.write_bin(
        "systemctl",
        "#!/usr/bin/env bash\n"
        "printf '%s\\n' '● hermes-gateway.service not-found inactive dead hermes' "
        "'  hindsight-api.service not-found inactive dead x' "
        "'  hal0-old.service masked inactive dead y' "
        "'  hal0-api.service loaded active running hal0 API' "
        "'● hal0-slot@agent.service not-found active running still up' "
        "'  hal0-slot@b.service loaded inactive dead s'\n",
    )
    _, kv = guest.run("leftovers")
    assert kv["units_loaded"] == "hal0-api.service,hal0-slot@agent.service,hal0-slot@b.service"


def test_pre_says_whether_setsid_has_wait(guest: Guest):
    _, kv = guest.run("pre")
    assert kv["setsid_wait"] == "yes", "the stub's help lists -w, --wait"
    guest.write_bin("setsid", "#!/usr/bin/env bash\necho 'Usage: setsid [options] program'\n")
    _, kv = guest.run("pre")
    assert kv["setsid_wait"] == "no", "a help text without -w"
    guest.write_bin("setsid", "#!/usr/bin/env bash\nexit 1\n")
    _, kv = guest.run("pre")
    assert kv["setsid_wait"] == "no", "a setsid that fails and says nothing"
    (guest.bin / "setsid").unlink()
    _, kv = guest.run("pre")
    assert kv["setsid_wait"] == "no", "no setsid at all"


def test_leftovers_name_unit_files_quadlets_dropins_and_avahi_services(guest: Guest):
    _clean_guest(guest)
    for rel in (
        "etc/systemd/system/hal0-api.service",
        "etc/systemd/system/hindsight-api.service",
        "etc/systemd/system/hermes-gateway.service",
        "etc/systemd/system/ssh.service",
        "etc/containers/systemd/hal0-slot@agent.container",
        "etc/containers/systemd/other.container",
        "etc/systemd/system/hindsight-api.service.d/extraction-model.conf",
        "etc/systemd/system/hindsight-api.service.d/zzzz-hal0-memory-fold-in.conf",
        "etc/systemd/system/hindsight-api.service.d/someone-elses.conf",
        "etc/avahi/services/hal0.service",
        "etc/avahi/services/hal0-addon-ui.service",
        "etc/avahi/services/ssh.service",
        "etc/hal0/containers-apparmor-previous",
    ):
        _touch(guest, rel)
    _, kv = guest.run("leftovers")
    assert kv["unit_files"] == "hal0-api.service,hindsight-api.service,hermes-gateway.service", (
        "a drop-in directory is not a unit file: only memory_dropins reports it"
    )
    assert kv["quadlet_slot_files"] == "hal0-slot@agent.container"
    assert kv["memory_dropins"] == "extraction-model.conf,zzzz-hal0-memory-fold-in.conf"
    assert kv["avahi_hal0_services"] == "hal0.service,hal0-addon-ui.service"
    assert kv["apparmor_record"] == "present"
    assert kv["path_etc_hal0"] == "present"


def test_leftovers_report_each_hal0_path(guest: Guest):
    _clean_guest(guest)
    for rel in ("var/lib/hal0/x", "usr/lib/hal0/current/y", "run/hal0/z", "var/log/hal0/l"):
        _touch(guest, rel)
    link = guest.root / "usr/local/bin/hal0"
    link.parent.mkdir(parents=True)
    link.symlink_to("/nowhere/at/all")  # a dangling link still counts as present
    _, kv = guest.run("leftovers")
    assert kv["path_var_lib_hal0"] == "present"
    assert kv["path_usr_lib_hal0"] == "present"
    assert kv["path_run_hal0"] == "present"
    assert kv["path_var_log_hal0"] == "present"
    assert kv["path_usr_local_bin_hal0"] == "present"
    assert kv["path_etc_hal0"] == "absent"


def test_leftovers_report_the_prefix_the_shims_the_sudoers_grants_and_the_wants_links(
    guest: Guest,
):
    _clean_guest(guest)
    _touch(guest, "opt/hal0/x")
    for rel in ("hal0-agent", "hermes", "hal0-hermes"):
        _touch(guest, f"usr/local/bin/{rel}")
    for rel in ("hal0-agentenv", "hal0-systemctl", "someone-else"):
        _touch(guest, f"etc/sudoers.d/{rel}")
    wants = guest.root / "etc/systemd/system/multi-user.target.wants"
    wants.mkdir(parents=True)
    for name in ("hal0-api.service", "hindsight-api.service", "ssh.service", "hal0.target"):
        (wants / name).symlink_to("/nowhere")  # dangling links count
    (wants / "dir.d").mkdir()
    _, kv = guest.run("leftovers")
    assert kv["path_opt_hal0"] == "present"
    assert kv["path_usr_local_bin_hal0_agent"] == "present"
    assert kv["path_usr_local_bin_hermes"] == "present"
    assert kv["path_usr_local_bin_hal0_hermes"] == "present"
    assert kv["path_usr_local_bin_hal0"] == "absent"
    assert kv["sudoers_files"] == "hal0-agentenv,hal0-systemctl", "only hal0-* names"
    assert kv["wants_links"] == "hal0-api.service,hal0.target,hindsight-api.service"


def test_a_leftover_hal0_directory_in_the_unit_directory_is_not_a_unit_file(guest: Guest):
    _clean_guest(guest)
    _touch(guest, "etc/systemd/system/hal0-api.service")
    for rel in ("hindsight-api.service.d", "hal0.target.wants", "hal0-slot@x.service.d"):
        (guest.root / "etc/systemd/system" / rel).mkdir(parents=True)
    _, kv = guest.run("leftovers")
    assert kv["unit_files"] == "hal0-api.service"


def test_leftover_drop_in_directories_are_named_apart_from_the_unit_files(guest: Guest):
    _clean_guest(guest)
    unit_dir = guest.root / "etc/systemd/system"
    _touch(guest, "etc/systemd/system/hal0-slot@plain.service.d")  # a file: not a directory
    for rel in (
        "hal0-slot@agent.service.d", "hal0-agent@main.service.d", "hermes-gateway.service.d",
        "hindsight-api.service.d", "hal0.target.wants", "ssh.service.d",
    ):  # fmt: skip
        (unit_dir / rel).mkdir(parents=True)
    _, kv = guest.run("leftovers")
    assert kv["unit_dropin_dirs"] == (
        "hal0-slot@agent.service.d,hal0-agent@main.service.d,hermes-gateway.service.d"
    ), "the three the uninstaller removes; not the memory engine's, the target's or another unit's"
    assert kv["unit_files"] == "hal0-slot@plain.service.d"


def test_pre_snapshots_the_drop_in_directories_too(guest: Guest):
    _clean_guest(guest)
    (guest.root / "etc/systemd/system/hermes-gateway.service.d").mkdir(parents=True)
    _, kv = guest.run("pre")
    assert kv["pre_unit_dropin_dirs"] == "hermes-gateway.service.d"


AVAHI_MARKER = "# managed by hal0 install.sh — HAL0_HOSTNAME sync (#2060)"


@pytest.mark.parametrize(
    ("conf", "active", "marker"),
    [
        ("[server]\nhost-name=template\n", "present", "absent"),
        ("[server]\n  host-name = template\n", "present", "absent"),
        ("[server]\n#host-name=foo\n", "absent", "absent"),
        ("[wide-area]\nhost-name=x\n[server]\nuse-ipv4=yes\n", "absent", "absent"),
        (f"[server]\n{AVAHI_MARKER}\nhost-name=hal0box\n", "absent", "present"),
        (f"[server]\n{AVAHI_MARKER}\nhost-name=hal0box\nhost-name=other\n", "present", "present"),
        ("", "absent", "absent"),
    ],
)  # fmt: skip
def test_leftovers_tell_a_guests_own_avahi_host_name_from_the_installers(
    guest: Guest, conf: str, active: str, marker: str
):
    _clean_guest(guest)
    _touch(guest, "etc/avahi/avahi-daemon.conf", conf)
    _, kv = guest.run("leftovers")
    assert kv["avahi_conf_active_hostname"] == active
    assert kv["avahi_conf_hal0_marker"] == marker


def test_pre_snapshots_the_avahi_host_name_state(guest: Guest):
    _clean_guest(guest)
    _touch(guest, "etc/avahi/avahi-daemon.conf", "[server]\nhost-name=template\n")
    _, kv = guest.run("pre")
    assert kv["pre_avahi_conf_active_hostname"] == "present"
    assert kv["pre_avahi_conf_hal0_marker"] == "absent"


def test_leftovers_checksum_the_two_config_files(guest: Guest):
    import hashlib

    _clean_guest(guest)
    _touch(guest, "etc/containers/containers.conf", '[containers]\napparmor_profile="x"\n')
    _touch(guest, "etc/avahi/avahi-daemon.conf", "[server]\nhost-name=box\n")
    _, kv = guest.run("leftovers")
    want = hashlib.sha256(b'[containers]\napparmor_profile="x"\n').hexdigest()
    assert kv["containers_conf_sha256"] == want
    assert kv["avahi_conf_sha256"] == hashlib.sha256(b"[server]\nhost-name=box\n").hexdigest()


PODMAN_STUB = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$STUB_DIR/podman.args"
case "$1" in
  ps) printf '%s\\n' aaa111 bbb222 ;;
  images) printf '%s\\n' 'i1 ghcr.io/hal0ai/hal0-runner-vulkan' 'i1 ghcr.io/hal0ai/hal0-runner-vulkan' \\
    'i2 docker.io/library/debian' 'i3 ghcr.io/hal0ai/halogen' ;;
esac
"""


def test_leftovers_count_podman_containers_and_images(guest: Guest):
    _clean_guest(guest)
    guest.write_bin("podman", PODMAN_STUB)
    _, kv = guest.run("leftovers")
    assert kv["podman_containers"] == "2"
    assert kv["podman_images"] == "3", "one image under two tags counts once"
    assert kv["podman_images_hal0ai"] == "2"
    args = (guest.stubs / "podman.args").read_text()
    assert "ps" in args and "images" in args


def test_a_podman_that_fails_is_not_a_zero(guest: Guest):
    _clean_guest(guest)
    guest.write_bin("podman", "#!/usr/bin/env bash\nexit 125\n")
    _, kv = guest.run("leftovers")
    assert (kv["podman_containers"], kv["podman_images"], kv["podman_images_hal0ai"]) == (
        "-1", "-1", "-1",
    )  # fmt: skip


def test_a_missing_passwd_file_is_unknown_not_absent(guest: Guest):
    _clean_guest(guest)
    (guest.root / "etc/passwd").unlink()
    _, kv = guest.run("leftovers")
    assert kv["hal0_user"] == "unknown"
    assert kv["hal0_uid_procs"] == "-1"


HAL0_PASSWD = "root:x:0:0:root:/root:/bin/bash\nhal0:x:995:994::/var/lib/hal0:/usr/sbin/nologin\n"


def test_post_records_the_hal0_uid_in_its_output_and_in_a_root_only_file(guest: Guest):
    _clean_guest(guest)
    (guest.root / "etc/passwd").write_text(HAL0_PASSWD)
    _, kv = guest.run("post")
    assert kv["hal0_uid"] == "995"
    record = guest.root / "root/.hal0-matrix-uid"
    assert record.read_text() == "995\n"
    assert record.stat().st_mode & 0o777 == 0o600, "root-only"


def test_post_records_nothing_when_there_is_no_hal0_account(guest: Guest):
    _clean_guest(guest)
    _, kv = guest.run("post")
    assert kv["hal0_uid"] == ""
    assert not (guest.root / "root/.hal0-matrix-uid").exists()


def test_after_a_purge_the_processes_of_the_old_uid_are_still_counted(guest: Guest):
    """The account is gone from /etc/passwd; the number `post` recorded is not."""
    _clean_guest(guest)
    _touch(guest, "root/.hal0-matrix-uid", "995\n")
    _proc(guest, 101, "hal0-api", 995)
    _proc(guest, 102, "sshd", 0)
    _proc(guest, 103, "python3", 995)
    _, kv = guest.run("leftovers")
    assert kv["hal0_user"] == "absent"
    assert kv["hal0_uid_procs"] == "2"
    assert kv["hal0_uid_proc_names"] == "hal0-api,python3"


def test_a_purge_with_no_recorded_uid_is_unknown_never_zero(guest: Guest):
    _clean_guest(guest)
    _proc(guest, 101, "hal0-api", 995)
    _, kv = guest.run("leftovers")
    assert kv["hal0_user"] == "absent"
    assert kv["hal0_uid_procs"] == "-1", "no number known: unknown, not 0"
    assert kv["hal0_uid_proc_names"] == ""


@pytest.mark.parametrize("content", ["", "abc\n", "995; id\n", "-1\n", "99999999999\n", "0x3e3\n"])
def test_a_recorded_uid_that_is_not_digits_is_not_used(guest: Guest, content: str):
    _clean_guest(guest)
    _touch(guest, "root/.hal0-matrix-uid", content)
    _proc(guest, 101, "hal0-api", 995)
    _, kv = guest.run("leftovers")
    assert kv["hal0_uid_procs"] == "-1"


def test_the_account_in_passwd_wins_over_the_recorded_number(guest: Guest):
    _clean_guest(guest)
    (guest.root / "etc/passwd").write_text(HAL0_PASSWD)
    _touch(guest, "root/.hal0-matrix-uid", "777\n")
    _proc(guest, 101, "hal0-api", 995)
    _proc(guest, 102, "other", 777)
    _, kv = guest.run("leftovers")
    assert kv["hal0_uid_procs"] == "1" and kv["hal0_uid_proc_names"] == "hal0-api"


def test_the_pre_install_snapshot_reads_no_account_as_no_process(guest: Guest):
    """Before the install there is nothing to record: that baseline is 0, and a
    guest whose passwd cannot be read is still unknown."""
    _clean_guest(guest)
    _, kv = guest.run("pre")
    assert kv["pre_hal0_uid_procs"] == "0"
    (guest.root / "etc/passwd").unlink()
    _, kv = guest.run("pre")
    assert kv["pre_hal0_uid_procs"] == "-1"


def test_the_leftovers_worst_case_fits_the_harnesss_deadline_for_it(guest: Guest):
    """The sum of every bound in collect.sh (systemctl, two podman calls, two
    checksums) is under run-shape.sh's 120 s default for the whole collector."""
    text = COLLECT.read_text()
    lo = int(re.search(r"HAL0_COLLECT_LEFTOVERS_TIMEOUT:-([0-9]+)", text).group(1))
    podman = int(re.search(r"HAL0_COLLECT_PODMAN_TIMEOUT:-([0-9]+)", text).group(1))
    run_shape = (COLLECT.parent / "run-shape.sh").read_text()
    deadline = int(re.search(r'_pve_t LEFTOVERS ([0-9]+)\)"', run_shape).group(1))
    worst = lo + 2 * podman + 2 * lo
    assert worst <= deadline - 20, (worst, deadline)


def test_every_leftovers_command_is_bounded(guest: Guest):
    """systemctl and podman hang: each is cut by its own deadline, and every
    other key still prints."""
    _clean_guest(guest)
    guest.write_bin("systemctl", "#!/usr/bin/env bash\nexec sleep 30\n")
    guest.write_bin("podman", "#!/usr/bin/env bash\nexec sleep 30\n")
    started = time.monotonic()
    proc, kv = guest.run(
        "leftovers",
        extra_env={"HAL0_COLLECT_LEFTOVERS_TIMEOUT": "1", "HAL0_COLLECT_PODMAN_TIMEOUT": "1"},
    )
    assert time.monotonic() - started < 25
    assert proc.returncode == 0
    assert list(kv) == LEFTOVER_KEYS
    assert kv["units_loaded"] == "unknown"
    assert kv["podman_containers"] == "-1"
    assert kv["hal0_user"] == "absent"


def test_leftover_values_are_printable_and_capped(guest: Guest):
    _clean_guest(guest)
    guest.write_bin(
        "systemctl",
        '#!/usr/bin/env bash\nfor i in $(seq 1 60); do echo "hal0-unit-number-$i.service loaded a b"; done\n',
    )
    _touch(guest, "etc/systemd/system/hal0-we\tird\x01.service")
    proc, kv = guest.run("leftovers")
    assert proc.returncode == 0
    for key, value in kv.items():
        assert len(value) <= 200, key
        assert all(" " <= ch <= "~" for ch in value), (key, value)
    assert kv["units_loaded"].endswith("+more"), "a list cut at the cap says so"
    assert "weird.service" in kv["unit_files"]


# --- the doctor probe's command -------------------------------------------------


def _hal0_calls(guest: Guest) -> list[str]:
    return (guest.stubs / "hal0.calls").read_text().splitlines()


def test_the_doctor_probe_calls_the_verify_form_that_has_json(guest: Guest):
    """`hal0 doctor` has no --json option on main (src/hal0/cli/doctor_commands.py:
    only `doctor verify` has); the probe asks for the form that does."""
    guest.run("probe")
    calls = _hal0_calls(guest)
    assert "doctor verify --json" in calls
    assert "doctor --json" not in calls


def test_the_doctor_probe_counts_info_as_ok_and_fail_with_the_warnings(guest: Guest):
    """The Diagnosis severities are info, warn, fail and critical (diagnostics.py);
    a passing check is info. A fail is neither ok nor critical: counted with warn."""
    (guest.stubs / "doctor.json").write_text(
        '{"verdict":"critical","diagnoses":[{"severity":"info"},{"severity":"info"},'
        '{"severity":"info"},{"severity":"warn"},{"severity":"fail"},{"severity":"critical"}]}'
    )
    _, kv = guest.run("probe")
    assert (kv["doctor_ok"], kv["doctor_warn"], kv["doctor_critical"]) == ("3", "2", "1")


# --- the probe's time window ----------------------------------------------------

STAMP = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")


def _probe_times(guest: Guest) -> tuple[str, str]:
    f = guest.root / "root" / ".hal0-matrix-probe-times"
    lines = f.read_text().splitlines()
    assert [ln.split("=")[0] for ln in lines] == ["start", "end"], lines
    start, end = (ln.split("=", 1)[1] for ln in lines)
    assert STAMP.fullmatch(start) and STAMP.fullmatch(end)
    assert (f.stat().st_mode & 0o777) == 0o600, "root-only"
    return start, end


def test_the_probe_records_its_start_and_end_times_in_a_root_only_file(guest: Guest):
    guest.run("probe")
    start, end = _probe_times(guest)
    assert start <= end


# --- diag ------------------------------------------------------------------------


def _sections(out: str) -> dict[str, str]:
    """The text under each `### name` header."""
    found: dict[str, str] = {}
    name = None
    for line in out.splitlines(keepends=True):
        if line.startswith("### "):
            name = line[4:].strip()
            found[name] = ""
        elif name is not None:
            found[name] += line
    return found


def _diag(guest: Guest, extra: dict[str, str] | None = None, bare: bool = False):
    proc, _ = guest.run("diag", extra, bare=bare)
    assert proc.returncode == 0
    return proc, _sections(proc.stdout)


def test_diag_prints_the_recall_and_agent_sections_and_exits_zero(guest: Guest):
    guest.hermes_env()
    guest.run("probe")
    proc, sections = _diag(guest)
    assert list(sections) == ["recall", "agent"]
    assert proc.stderr == ""


def test_diag_recall_shows_the_cli_command_and_its_streams_apart(guest: Guest):
    guest.run("probe")
    (guest.stubs / "recall_stderr").write_text("recall warning on stderr\n")
    _, s = _diag(guest)
    recall = s["recall"]
    assert 'hal0 memory recall "install check code" --json' in recall
    assert "cli_exit=0" in recall
    out_part = recall.split("--- stdout", 1)[1].split("--- stderr", 1)[0]
    err_part = recall.split("--- stderr", 1)[1].split("api_recall_status", 1)[0]
    assert '"items"' in out_part and "recall warning" not in out_part
    assert "recall warning on stderr" in err_part and '"items"' not in err_part


def test_diag_recall_runs_the_same_query_through_the_api_the_way_the_write_is_sent(guest: Guest):
    (guest.stubs / "recall_api.json").write_text('{"items":[],"note":"api body"}')
    (guest.stubs / "recall_api.code").write_text("503")
    guest.run("probe")
    _, s = _diag(guest)
    assert "api_recall_status=503" in s["recall"]
    assert '"note":"api body"' in s["recall"]
    sent = (guest.stubs / "recall.body").read_text()
    assert sent == '{"query":"install check code","max_tokens":4096}'
    args = [
        ln for ln in (guest.stubs / "curl.args").read_text().splitlines() if "/api/memory/" in ln
    ]
    write = next(a for a in args if a.endswith("/api/memory/add"))
    recall = next(a for a in args if a.endswith("/api/memory/recall"))
    # the same headers and no credentials, as probe_memory's write
    assert "-H Content-Type: application/json" in write
    assert "-H Content-Type: application/json" in recall
    assert "Authorization" not in recall and "Bearer" not in recall


def test_diag_recall_body_is_cut_at_4_kib(guest: Guest):
    (guest.stubs / "recall_api.json").write_text("w " * 10000)
    _, s = _diag(guest)
    body = s["recall"].split("api_recall_status=", 1)[1]
    first = body.split("\n", 1)[1]
    api = first.split("$ hal0 auth status", 1)[0]
    assert 4000 < len(api) <= 4096 + 200


def test_diag_recall_includes_auth_status_and_the_journal_of_the_probe_window(guest: Guest):
    guest.run("probe")
    start, end = _probe_times(guest)
    _, s = _diag(guest)
    assert "auth_required  False" in s["recall"]
    calls = (guest.stubs / "journalctl.calls").read_text().splitlines()
    want_until = subprocess.run(
        ["date", "-d", f"{end} + 60 seconds", "+%Y-%m-%d %H:%M:%S"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()  # fmt: skip
    assert (
        f"-u hindsight-api -u hal0-api --since {start} --until {want_until} -o short-iso --no-pager"
        in calls
    )


def test_diag_without_probe_times_skips_the_journal_window_and_says_so(guest: Guest):
    _, s = _diag(guest)
    assert "probe times unknown" in s["recall"]
    calls = (guest.stubs / "journalctl.calls").read_text().splitlines()
    assert not [c for c in calls if "hindsight-api" in c]


def test_diag_agent_section_shows_status_unit_journal_owners_and_the_reply_attempt(guest: Guest):
    guest.hermes_env()
    home = guest.root / "hermes"
    (home / "config.yaml").write_text("gateway: {}\n")
    (guest.root / "var/lib/hal0/state/agents/hermes").mkdir(parents=True)
    (guest.root / "var/lib/hal0/hermes").mkdir(parents=True)
    guest.run("probe")
    _, s = _diag(guest)
    agent = s["agent"]
    assert "hermes: provisioned" in agent
    assert "ActiveState=active" in agent and "NRestarts=0" in agent
    show = (guest.stubs / "systemctl.calls").read_text().splitlines()
    assert (
        "show hal0-agent@hermes -p ActiveState,SubState,NRestarts,ExecMainStatus,User,Group" in show
    )
    jcalls = (guest.stubs / "journalctl.calls").read_text().splitlines()
    assert (
        "-u hal0-agent@hermes --since Sat 2026-11-28 12:00:00 UTC --no-pager -o short-iso" in jcalls
    )
    owner = subprocess.run(
        ["id", "-un"], capture_output=True, text=True, check=True
    ).stdout.strip()  # fmt: skip
    for name in (".env", "config.yaml"):
        assert re.search(rf"{owner}:\S+ \d{{3,4}} {re.escape(str(home))}/{re.escape(name)}", agent)
    assert re.search(rf"{owner}:\S+ \d{{3,4}} {re.escape(str(home))}$", agent, re.M)
    assert "var/lib/hal0/state/agents/hermes" in agent
    assert "var/lib/hal0/hermes" in agent
    assert "reply_status=200" in agent
    assert '"run_id"' in agent


def test_diag_reply_attempt_records_the_status_and_error_body(guest: Guest):
    h = guest.root / "hermes"
    h.mkdir()
    (h / ".env").write_text("API_SERVER_KEY=wrongwrongwrongwrong\n")
    _, s = _diag(guest)
    assert "reply_status=401" in s["agent"]
    assert '"error":"unauthorized"' in s["agent"]


def test_diag_reply_attempt_without_a_usable_key_makes_no_request(guest: Guest):
    _, s = _diag(guest)
    assert "no usable key" in s["agent"]
    assert "/v1/runs" not in (guest.stubs / "curl.urls").read_text()


def test_diag_never_puts_the_key_in_a_process_argument(guest: Guest):
    guest.hermes_env()
    guest.run("probe")
    proc, s = _diag(guest)
    assert "reply_status=200" in s["agent"], "the attempt was made"
    assert KEY not in (guest.stubs / "curl.args").read_text()
    assert KEY not in proc.stdout + proc.stderr


PLANTED = "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789_-abcdE"  # 43 characters, token_urlsafe(32)'s shape


def test_diag_redacts_keys_in_the_journal_and_in_what_the_reply_attempt_echoes(guest: Guest):
    wrong = "wrongwrongwrongwrong"
    h = guest.root / "hermes"
    h.mkdir()
    (h / ".env").write_text(f"API_SERVER_KEY={wrong}\n")
    (guest.stubs / "echo_key").write_text("")  # the fake server echoes the Authorization header
    (guest.stubs / "journal.txt").write_text(
        "2026-11-28T12:00:01+0000 hal0-api started\n"
        f"2026-11-28T12:00:02+0000 env API_SERVER_KEY={KEY}\n"
        f"2026-11-28T12:00:03+0000 header Authorization: Bearer {PLANTED}\n"
        f'2026-11-28T12:00:04+0000 body {{"api_key": "{KEY}", "x": 1}}\n'
        f"2026-11-28T12:00:05+0000 bare {PLANTED}\n"
        f"2026-11-28T12:00:06+0000 yaml key: {KEY}\n"
        f"2026-11-28T12:00:07+0000 literal {wrong} in a free sentence\n"
        "2026-11-28T12:00:08+0000 max_tokens: 4096\n"
    )
    guest.run("probe")
    proc, s = _diag(guest)
    everything = proc.stdout
    for secret in (KEY, PLANTED, wrong):
        assert secret not in everything, secret
    assert everything.count("<redacted>") >= 6
    assert "hal0-api started" in s["recall"] and "max_tokens: 4096" in s["recall"]
    assert "reply_status=401" in s["agent"], "the attempt still shows its status"


def test_diag_redacts_a_key_that_sits_in_config_yaml_only(guest: Guest):
    h = guest.root / "hermes"
    h.mkdir()
    (h / "config.yaml").write_text(
        f"gateway:\n  platforms:\n    api_server:\n      port: 9191\n      key: {KEY}\n"
    )
    (guest.stubs / "journal.txt").write_text(f"stray line with the value {KEY} in it\n")
    guest.run("probe")
    proc, s = _diag(guest)
    assert "stray line with the value" in s["recall"], "the line is there, the key is not"
    assert KEY not in proc.stdout


def _body_lines(text: str) -> list[str]:
    return text.splitlines()


def test_diag_sections_are_cut_at_300_lines_with_a_marker(guest: Guest):
    guest.run("probe")
    (guest.stubs / "journal.txt").write_text("".join(f"journal line {i}\n" for i in range(1, 1001)))
    _, s = _diag(guest)
    for name in ("recall", "agent"):
        lines = _body_lines(s[name])
        assert len(lines) <= 301, (name, len(lines))
        assert lines[-1] == "[cut: more than 300 lines]", name
    assert "journal line 1000" not in s["recall"]


def _engine_journal(guest: Guest, filler: int, workers: int, extra: str = "") -> None:
    lines = [f"2026-11-28T12:00:00+0000 hindsight-api noise line {i}\n" for i in range(filler)]
    lines += [
        f"2026-11-28T12:01:00+0000 hindsight-api WORKER_TASK seq={i:04d} retain extract\n"
        for i in range(1, workers + 1)
    ]
    (guest.stubs / "journal.txt").write_text("".join(lines) + extra)


def test_diag_keeps_the_engines_worker_lines_when_the_window_is_longer_than_the_cap(guest: Guest):
    guest.run("probe")
    _engine_journal(guest, filler=500, workers=200)
    _, s = _diag(guest)
    recall = s["recall"]
    assert "seq=0200" in recall, "the newest worker line is kept"
    assert "seq=0051" in recall, "150 worker lines are kept"
    assert "seq=0050" not in recall, "the oldest beyond 150 are dropped, the newest kept"
    assert "noise line 0" in recall, "the rest of the window still follows"
    assert recall.rstrip().endswith("[cut: more than 300 lines]")
    assert len(_body_lines(recall)) <= 301


def test_diag_worker_lines_come_before_the_rest_of_the_window(guest: Guest):
    guest.run("probe")
    _engine_journal(guest, filler=400, workers=5)
    _, s = _diag(guest)
    recall = s["recall"]
    assert recall.index("seq=0001") < recall.index("noise line 0")


def test_diag_matches_the_other_engine_markers_too(guest: Guest):
    guest.run("probe")
    extra = "".join(
        f"2026-11-28T12:02:00+0000 hindsight-api {marker} detail\n"
        for marker in ("PENDING_BREAKDOWN", "WORKER_STATS", "retain batch", "extract facts")
    )
    _engine_journal(guest, filler=500, workers=0, extra=extra)
    _, s = _diag(guest)
    recall = s["recall"]
    for marker in ("PENDING_BREAKDOWN", "WORKER_STATS", "retain batch", "extract facts"):
        assert marker in recall, marker


def test_diag_worker_lines_are_asked_of_the_engine_unit_alone_in_the_probe_window(guest: Guest):
    guest.run("probe")
    start, _ = _probe_times(guest)
    _diag(guest)
    calls = (guest.stubs / "journalctl.calls").read_text().splitlines()
    mine = [c for c in calls if c.startswith("-u hindsight-api --since")]
    assert mine, calls
    assert f"--since {start}" in mine[0] and mine[0].endswith("-o short-iso --no-pager")


def _worker_part(recall: str) -> str:
    """The text of the worker-line command: from its header to the full journal command."""
    start = recall.index("| grep -E")
    return recall[start : recall.index("$ journalctl -u hindsight-api -u hal0-api", start)]


def test_diag_worker_lines_show_the_commands_exit_status(guest: Guest):
    guest.run("probe")
    _engine_journal(guest, filler=3, workers=3)
    _, s = _diag(guest)
    assert _worker_part(s["recall"]).rstrip().endswith("(exit 0)")


def test_diag_worker_lines_keep_the_status_and_one_error_line_of_a_failed_journalctl(guest: Guest):
    guest.run("probe")
    (guest.stubs / "journal_fail").write_text("")
    _, s = _diag(guest)
    part = _worker_part(s["recall"])
    assert "(exit 1)" in part
    assert "No journal files were found." in part
    assert part.count("No journal files were found.") == 1, "one line, not the whole stderr"


def test_diag_worst_case_fits_the_deadline_run_shape_gives_it(guest: Guest):
    """14 bounded commands (the recall command counts twice) plus the reply poll's
    wait and one pass of its sleep stay 30 s inside the harness's 180 s."""
    src = COLLECT.read_text()
    per = int(re.search(r'DIAG_TIMEOUT="\$\{HAL0_COLLECT_DIAG_TIMEOUT:-(\d+)\}"', src).group(1))
    wait = int(
        re.search(r'DIAG_HERMES_WAIT="\$\{HAL0_COLLECT_DIAG_HERMES_WAIT:-(\d+)\}"', src).group(1)
    )
    assert 14 * per + wait + 6 <= 180 - 30


def test_diag_still_redacts_the_worker_lines(guest: Guest):
    guest.run("probe")
    extra = (
        f"2026-11-28T12:03:00+0000 hindsight-api WORKER_TASK api_key={KEY} retain\n"
        f"2026-11-28T12:03:01+0000 hindsight-api retain Authorization: Bearer {PLANTED}\n"
    )
    _engine_journal(guest, filler=500, workers=200, extra=extra)
    proc, s = _diag(guest)
    assert KEY not in proc.stdout and PLANTED not in proc.stdout
    assert "<redacted>" in s["recall"]
    assert "WORKER_TASK api_key=<redacted>" in s["recall"]


def test_diag_sections_are_cut_at_64_kib_with_a_marker(guest: Guest):
    guest.run("probe")
    (guest.stubs / "journal.txt").write_text("".join("word " * 10000 + "\n" for _ in range(4)))
    _, s = _diag(guest)
    for name in ("recall", "agent"):
        assert len(s[name].encode()) <= 65536 + 100, name
        assert s[name].rstrip().endswith("[cut: more than 65536 bytes]"), name


def test_diag_sections_under_the_caps_have_no_marker(guest: Guest):
    guest.hermes_env()
    guest.run("probe")
    _, s = _diag(guest)
    assert "[cut:" not in s["recall"] and "[cut:" not in s["agent"]


def test_diag_gives_every_command_its_own_deadline(guest: Guest):
    guest.run("probe")
    (guest.stubs / "auth_hang").write_text("")
    t0 = time.monotonic()
    _, s = _diag(guest, {"HAL0_COLLECT_DIAG_TIMEOUT": "1"})
    assert time.monotonic() - t0 < 25
    assert re.search(r"\$ \S+ auth status\n\(exit 124\)", s["recall"]), s["recall"]
    assert "ActiveState=active" in s["agent"], "the commands after the hung one still ran"


def test_diag_with_no_tools_still_prints_both_sections_and_exits_zero(guest: Guest):
    (guest.bin / "hal0").unlink()
    proc, s = _diag(guest, bare=True)
    assert list(s) == ["recall", "agent"]
    assert "hal0 not found" in s["recall"]
    assert proc.stderr == ""
