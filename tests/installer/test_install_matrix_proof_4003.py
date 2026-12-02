"""scripts/install-matrix/proofs/4003-offline-gate.sh against a pretend guest.

Real bash under subprocess. ``fakebox.py`` plays the guest the script runs on:
systemctl, journalctl, runuser, hal0, curl and stat are shims first on PATH, and
every path the script touches (resolver, runtime directory, drop-in directory,
gate, /proc, the proof directory) is a temp path reached through the script's own
``HAL0_PROOF_*`` variables. No network, no root, no real unit.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
PROOF = REPO / "scripts" / "install-matrix" / "proofs" / "4003-offline-gate.sh"
FAKEBOX = HERE / "fakebox.py"

ORIGINAL_RESOLV = "nameserver 192.0.2.1\n"
TOOLS = [
    "bash", "env", "timeout", "date", "tr", "cut", "head", "tail", "grep", "cat", "rm", "mv", "cp",
    "ln", "mkdir", "mktemp", "sleep", "sed", "wc", "dirname", "basename", "readlink", "ls",
    "mkfifo", "sha256sum", "find", "chown", "python3", "true", "false", "printf", "id", "sort", "sh", "touch", "setsid",
]  # fmt: skip

PART_A = [
    "entry-signals", "complete", "incomplete-online", "incomplete-offline", "stop-hook-refused", "recovers",
    "unit-forces", "owner-mode", "account-cannot", "stop-hook-clean", "leftover",
    "gate-removed", "missing-dir", "backoff", "evidence-scan",
]  # fmt: skip
PART_B = [
    "entry-signals", "owner-mode-boot", "complete-boot", "switch-refused-first", "no-cst-offline", "evidence-scan",
]  # fmt: skip


class Box:
    """A pretend guest in a temp tree, and the environment the proof script runs in."""

    def __init__(self, tmp: Path, *, build: bool = True):
        self.t = tmp
        self.bin = tmp / "bin"
        self.tools = tmp / "tools"
        self.state = tmp / "state"
        self.proof = tmp / "proof"
        self.resolv = tmp / "resolv.conf"
        self.run_dir = tmp / "run" / "hal0-hindsight"
        self.unit_dir = tmp / "unit.d"
        self.gate = tmp / "lib" / "hal0-hs-start-gate"
        self.proc = tmp / "proc"
        self.hf = tmp / "hf"
        if not build:  # attach to a tree another worker built
            return
        for d in (self.bin, self.tools, self.state, self.unit_dir, self.proc, self.gate.parent):
            d.mkdir(parents=True)
        for name in TOOLS:
            src = shutil.which(name)
            if src:
                (self.tools / name).symlink_to(src)
        self.resolv.write_text(ORIGINAL_RESOLV)
        (tmp / "hostname").write_text("proofbox\n")
        self.gate.write_text("#!/usr/bin/env python3\n")
        self.run_dir.mkdir(parents=True)
        (self.run_dir / "offline.env").write_text("")
        blobs = self.hf / "hub" / "models--org--emb" / "blobs"
        blobs.mkdir(parents=True)
        (blobs / "b1").write_text("{}")
        snap = self.hf / "hub" / "models--org--emb" / "snapshots" / "rev1"
        snap.mkdir(parents=True)
        (snap / "modules.json").symlink_to("../../blobs/b1")
        for name in ("systemctl", "journalctl", "runuser", "hal0", "curl"):
            self.shim(name, f'#!/usr/bin/env bash\nexec python3 "{FAKEBOX}" {name} "$@"\n')
        self.shim(
            "stat",
            "#!/usr/bin/env bash\n"
            'if [[ -n "${FAKEBOX_STAT_OK:-}" && "$1" == -c && "$2" == "%U:%G %a" ]]; then\n'
            '  case "$3" in\n'
            '    "$HAL0_PROOF_RUN_DIR") echo "${FAKEBOX_STAT_DIR:-root:root 755}"; exit 0 ;;\n'
            '    "$HAL0_PROOF_RUN_DIR/offline.env") echo "${FAKEBOX_STAT_FILE:-hal0:hal0 600}"; exit 0 ;;\n'
            "  esac\n"
            "fi\n"
            'exec /usr/bin/stat "$@"\n',
        )

    def shim(self, name: str, text: str) -> None:
        p = self.bin / name
        p.write_text(text)
        p.chmod(0o755)

    def env(self, **extra: str) -> dict[str, str]:
        env = {
            "PATH": f"{self.bin}:{self.tools}",
            "HOME": str(self.t),
            "FAKEBOX_DIR": str(self.state),
            "FAKEBOX_HF": str(self.hf),
            "FAKEBOX_RATE": "800",  # simulated seconds per real second
            "FAKEBOX_STAT_OK": "1",
            "FAKEBOX_CUT_WAIT": "5",
            "HAL0_PROOF_DIR": str(self.proof),
            "HAL0_PROOF_RESOLV": str(self.resolv),
            "HAL0_PROOF_RUN_DIR": str(self.run_dir),
            "HAL0_PROOF_UNIT_DIR": str(self.unit_dir),
            "HAL0_PROOF_GATE": str(self.gate),
            "HAL0_PROOF_HOSTNAME_FILE": str(self.t / "hostname"),
            "HAL0_PROOF_PROC": str(self.proc),
            "FAKEBOX_PROC": str(self.proc),
            "HAL0_PROOF_POLL": "0.05",
            "HAL0_PROOF_START_WAIT": "3",
            "HAL0_PROOF_RECOVER_WAIT": "4",
            "HAL0_PROOF_HEALTH_WAIT": "2",
            "HAL0_PROOF_BACKOFF_OBSERVE": "2",  # 1600 simulated s: past the 300 s ceiling
            "HAL0_PROOF_BACKOFF_STEP_WAIT": "3",
            "HAL0_PROOF_DRAIN_WAIT": "2",
            "HAL0_PROOF_SWITCH_WAIT": "30",
            "HAL0_PROOF_SWITCH_RESTORE_AFTER": "1",
            "HAL0_PROOF_UNIT_TIMEOUT": "120",
        }
        env.update(extra)
        return env

    def run(
        self, *args: str, timeout: int = 150, cwd: Path | None = None, **extra: str
    ) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(PROOF), *args],
            env=self.env(**extra),
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )

    def fake(self, name: str, *args: str, **extra: str) -> None:
        # through bash: the suite's guard refuses to run anything named systemctl itself
        subprocess.run(
            ["bash", str(self.bin / name), *args], env=self.env(**extra), check=False, timeout=30
        )


@pytest.fixture
def box(tmp_path: Path) -> Box:
    return Box(tmp_path)


def _shared_run(request, tmp_path_factory, name, build):
    """Run ``build(box)`` once per session and hand every worker the same outcome.

    A whole proof run takes tens of seconds and several tests only read what it left.
    Under xdist each worker would otherwise do its own, so the first one runs it under
    a lock in the temp directory all the workers share and the others read the result.
    """
    if not hasattr(request.config, "workerinput"):  # one process: no sharing to do
        box = Box(tmp_path_factory.mktemp(name))
        return box, build(box)
    root = tmp_path_factory.getbasetemp().parent
    with open(root / f"{name}.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        done = root / f"{name}.json"
        if not done.exists():
            box = Box(root / name)
            proc = build(box)
            done.write_text(json.dumps([proc.returncode, proc.stdout, proc.stderr]))
    code, out, err = json.loads(done.read_text())
    box = Box(root / name, build=False)
    return box, subprocess.CompletedProcess([], code, out, err)


@pytest.fixture(scope="module")
def part_a_run(request, tmp_path_factory):
    """One whole part A on a healthy box, shared by the tests that only read its outcome."""
    return _shared_run(request, tmp_path_factory, "part-a", lambda box: box.run())


@pytest.fixture(scope="module")
def part_b_run(request, tmp_path_factory):
    """One whole part B after a boot with the queue drained, shared the same way."""

    def build(box: Box) -> subprocess.CompletedProcess:
        _booted(box)
        return box.run("--after-reboot")

    return _shared_run(request, tmp_path_factory, "part-b", build)


@pytest.fixture(scope="module")
def backoff_run(request, tmp_path_factory):
    """The backoff check alone on a healthy box, shared by the tests that read its reason."""
    return _shared_run(
        request, tmp_path_factory, "backoff", lambda box: box.run("--only", "backoff")
    )


def lines(out: str) -> list[tuple[str, str, str]]:
    found = []
    for line in out.splitlines():
        m = re.fullmatch(r"PROOF ([a-z0-9-]{1,32}) (PASS|FAIL) (.+)", line)
        if m:
            found.append((m.group(1), m.group(2), m.group(3)))
    return found


def by_id(out: str) -> dict[str, tuple[str, str]]:
    return {i: (res, why) for i, res, why in lines(out)}


def only(box: Box, unit: str, **extra: str) -> dict[str, tuple[str, str]]:
    proc = box.run("--only", unit, **extra)
    assert proc.returncode == 0, proc.stderr
    return by_id(proc.stdout)


# --- the whole of part A on a healthy box ------------------------------------------


def _budget(box: Box, **extra: str) -> int:
    """part_b_budget as the script computes it, with the box's environment (sourced, not run)."""
    out = subprocess.run(
        ["bash", "-c", 'source "$1" && part_b_budget', "_", str(PROOF)],
        env=box.env(**extra), capture_output=True, text=True, timeout=30, check=True,
    )  # fmt: skip
    return int(out.stdout)


def test_part_a_passes_on_a_healthy_box_and_ends_with_the_reboot_request(part_a_run):
    box, proc = part_a_run
    assert proc.returncode == 0, proc.stderr
    got = lines(proc.stdout)
    assert [i for i, _, _ in got] == PART_A
    failed = [(i, why) for i, res, why in got if res != "PASS"]
    assert not failed, proc.stdout
    assert proc.stdout.rstrip("\n").splitlines()[-1] == f"PROOF-REBOOT-REQUEST {_budget(box)}"
    assert box.resolv.read_text() == ORIGINAL_RESOLV, "the resolver is back"
    assert not (box.unit_dir / "zz-proof-operator.conf").exists()
    assert box.gate.exists()


def test_every_check_leaves_its_journal_and_its_reports(part_a_run):
    box, _proc = part_a_run
    for check in ("complete", "incomplete-offline", "unit-forces", "gate-removed", "backoff"):
        assert (box.proof / f"{check}.journal").exists(), check
        assert (box.proof / f"{check}.report-before.json").exists(), check
        assert (box.proof / f"{check}.report-after.json").exists(), check
    assert (box.proof / "recovers.journal").exists()
    tsv = (box.proof / "backoff.tsv").read_text().splitlines()
    assert tsv[0] == "index\tepoch\tdelay_s" and len(tsv) > 3


def test_the_reasons_carry_the_numbers_the_orchestrator_asked_for(part_a_run):
    got = by_id(part_a_run[1].stdout)
    recovers, backoff = got["recovers"][1], got["backoff"][1]
    assert "NRestarts=" in recovers and "after the last refused attempt" in recovers
    assert "refused starts" in backoff and "journal lines" in backoff
    assert "after a manual restart" in backoff and "after reset-failed" in backoff
    assert "simulated" in got["leftover"][1]
    assert "came up" in got["missing-dir"][1]
    assert "predicted" in got["complete"][1]


# --- part B ------------------------------------------------------------------------


def test_the_reboot_request_names_the_seconds_part_b_needs_from_its_own_bounds(box):
    """RECOVER 4 + HEALTH 2 + DRAIN 2 + SWITCH 30 + 60 + START 3 + HEALTH 2 + 600 fixed."""
    assert _budget(box) == 4 + 2 + 2 + 30 + 60 + 3 + 2 + 600


@pytest.mark.parametrize(
    "var,delta",
    [
        ("HAL0_PROOF_SWITCH_WAIT", 500),
        ("HAL0_PROOF_DRAIN_WAIT", 70),
        ("HAL0_PROOF_START_WAIT", 40),
        ("HAL0_PROOF_RECOVER_WAIT", 90),
        ("HAL0_PROOF_HEALTH_WAIT", 25),
    ],
)
def test_the_budget_follows_the_proof_environment_overrides(box, var, delta):
    base = int(box.env()[var])
    more = _budget(box, **{var: str(base + delta)})
    # the health wait is counted for two checks
    assert more - _budget(box) == delta * (2 if var.endswith("HEALTH_WAIT") else 1)


def test_the_budget_never_exceeds_the_six_digits_the_harness_reads(box):
    assert _budget(box, HAL0_PROOF_SWITCH_WAIT="99999999") == 999999


def test_part_a_prints_the_request_as_its_last_line_and_nothing_after_it(part_a_run):
    proc = part_a_run[1]
    last = proc.stdout.rstrip("\n").splitlines()[-1]
    assert re.fullmatch(r"PROOF-REBOOT-REQUEST [0-9]{1,6}", last), last


def _booted(box: Box, **env: str) -> None:
    box.proof.mkdir(exist_ok=True)
    (box.proof / "complete-boot.report-before.json").write_text('{"state": "offline"}')
    box.fake("systemctl", "start", "hindsight-api", **env)


def test_part_b_passes_after_a_boot_with_the_queue_drained(part_b_run):
    box, proc = part_b_run
    assert proc.returncode == 0, proc.stderr
    got = lines(proc.stdout)
    assert [i for i, _, _ in got] == PART_B
    assert [(i, why) for i, res, why in got if res != "PASS"] == []
    assert "PROOF-REBOOT-REQUEST" not in proc.stdout
    argv = (box.state / "switch.argv").read_text()
    assert "intfloat/e5-small-v2" in argv and "--apply" in argv
    assert "--allow-pending" not in argv and "force" not in argv
    assert box.resolv.read_text() == ORIGINAL_RESOLV


def test_the_switch_runs_last_after_the_boot_checks(part_b_run):
    out = part_b_run[1].stdout
    ids = [i for i, _, _ in lines(out)]
    assert ids[-3:] == ["switch-refused-first", "no-cst-offline", "evidence-scan"]


def test_the_switch_does_not_run_while_retains_are_pending(box):
    _booted(box)
    when = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() - 120))
    (box.state / "ops.json").write_text(
        json.dumps(
            {
                "operations": [
                    {"id": "o1", "task_type": "retain", "status": "pending", "created_at": when}
                ]
            }
        )
    )
    got = by_id(box.run("--after-reboot").stdout)
    res, why = got["switch-refused-first"]
    assert res == "FAIL"
    assert re.fullmatch(r"not run: queue not drained \(age 1[2-9][0-9], depth 1\)", why), why
    res2, why2 = got["no-cst-offline"]
    assert res2 == "FAIL" and why2 == why, "the second check is skipped the same way"
    assert not (box.state / "switch.argv").exists(), "no switch was started"


def test_a_queue_that_cannot_be_read_counts_as_not_drained(box):
    _booted(box)
    box.shim("hal0", '#!/usr/bin/env bash\n[[ "$1 $2 $3" == "memory ops list" ]] && exit 1\n'
             f'exec python3 "{FAKEBOX}" hal0 "$@"\n')  # fmt: skip
    got = by_id(box.run("--after-reboot").stdout)
    assert got["switch-refused-first"][0] == "FAIL"
    assert "queue not drained" in got["switch-refused-first"][1]


def test_complete_boot_fails_when_the_engine_never_came_up(box):
    box.proof.mkdir()
    (box.proof / "complete-boot.report-before.json").write_text('{"state": "offline"}')
    got = only(box, "complete-boot")
    assert got["complete-boot"][0] == "FAIL"
    assert "not active" in got["complete-boot"][1]


def test_complete_boot_fails_when_the_prediction_was_not_offline(box):
    _booted(box)
    (box.proof / "complete-boot.report-before.json").write_text('{"state": "online"}')
    assert only(box, "complete-boot")["complete-boot"][0] == "FAIL"


# --- each check's PASS and FAIL path ------------------------------------------------


def test_complete_passes(box):
    res, why = only(box, "complete")["complete"]
    assert res == "PASS", why


def test_complete_fails_when_the_engine_does_not_carry_the_offline_variables(box):
    empty = box.t / "emptyproc"
    empty.mkdir()
    res, why = only(box, "complete", HAL0_PROOF_PROC=str(empty))["complete"]
    assert res == "FAIL" and "environ" in why


# --- an engine that is active is not yet an engine that works offline (#4003) --------


def _offline_boxes():
    return [("no-cst-offline", False), ("complete-boot", True), ("complete", False)]


@pytest.mark.parametrize("unit,booted", _offline_boxes())
def test_the_offline_checks_pass_when_environment_health_and_journal_are_all_good(
    box, unit, booted
):
    if booted:
        _booted(box)
    res, why = only(box, unit)[unit]
    assert res == "PASS", why
    assert "engine environ has both" in why and "/health ok" in why and "no hub retry" in why


@pytest.mark.parametrize("unit,booted", _offline_boxes())
def test_an_active_engine_whose_own_environment_lacks_the_variables_fails(box, unit, booted):
    """offline.env is right and the unit is active, but the process never got the variables."""
    if booted:
        _booted(box, FAKEBOX_BUG="environ_lacks")
    res, why = only(box, unit, FAKEBOX_BUG="environ_lacks")[unit]
    assert res == "FAIL", why
    assert "engine environ lacks the offline variables" in why
    assert "/health ok" in why and "no hub retry" in why, "only the environment failed"


@pytest.mark.parametrize("unit,booted", _offline_boxes())
def test_an_active_engine_that_never_answers_health_fails_within_the_bound(box, unit, booted):
    if booted:
        _booted(box)
    started = time.monotonic()
    res, why = only(box, unit, FAKEBOX_BUG="unhealthy", HAL0_PROOF_HEALTH_WAIT="2")[unit]
    assert res == "FAIL", why
    assert time.monotonic() - started < 30, "the wait is bounded by HAL0_PROOF_HEALTH_WAIT"
    assert "/health not ok within 2s" in why
    assert "engine environ has both" in why and "no hub retry" in why, "only /health failed"


@pytest.mark.parametrize("unit,booted", _offline_boxes())
def test_a_healthy_active_engine_that_retries_the_model_hub_fails(box, unit, booted):
    """#4003 itself: active, variables right, answering, and still resolving huggingface.co."""
    if booted:
        _booted(box, FAKEBOX_BUG="hub_retry")
    res, why = only(box, unit, FAKEBOX_BUG="hub_retry")[unit]
    assert res == "FAIL", why
    assert "journal shows a hub retry" in why and "name resolution" in why
    assert "engine environ has both" in why and "/health ok" in why, "only the journal failed"


def test_only_a_journal_line_since_the_mark_counts_as_a_hub_retry(box):
    """An old retry line from before this start does not fail it."""
    box.fake("systemctl", "start", "hindsight-api", FAKEBOX_BUG="hub_retry")
    box.fake("systemctl", "stop", "hindsight-api")
    time.sleep(1.2)  # the script's mark is a whole second after the old line
    res, why = only(box, "no-cst-offline")["no-cst-offline"]
    assert res == "PASS", why


def test_incomplete_online_passes_and_the_file_is_back(box):
    res, why = only(box, "incomplete-online")["incomplete-online"]
    assert res == "PASS", why
    assert "the file is back" in why


def test_incomplete_offline_passes_and_recovers(box):
    got = only(box, "incomplete-offline")
    assert got["incomplete-offline"][0] == "PASS", got
    assert got["stop-hook-refused"][0] == "PASS"
    assert got["recovers"][0] == "PASS"
    assert "modules.json" in got["incomplete-offline"][1]
    assert box.resolv.read_text() == ORIGINAL_RESOLV


def test_incomplete_offline_fails_when_the_report_predicted_something_else(box):
    got = only(box, "incomplete-offline", FAKEBOX_BUG="wrong_report")["incomplete-offline"]
    assert got[0] == "FAIL"
    assert "predicted offline" in got[1] and "start refused" in got[1]


def test_incomplete_offline_fails_when_the_start_was_not_refused(box):
    got = only(box, "incomplete-offline", FAKEBOX_BUG="no_refuse")["incomplete-offline"]
    assert got[0] == "FAIL"
    assert "start online" in got[1]


def test_unit_forces_after_the_checks_before_it_on_one_box(box):
    for unit in ("complete", "incomplete-online", "incomplete-offline"):
        box.run("--only", unit)
    proc = box.run("--only", "unit-forces")
    got = by_id(proc.stdout)
    if got["unit-forces"][0] != "PASS":
        pytest.fail((box.proof / "unit-forces.journal").read_text()[-900:])


def test_unit_forces_passes_and_removes_its_drop_in(box):
    res, why = only(box, "unit-forces")["unit-forces"]
    assert res == "PASS", why
    assert not (box.unit_dir / "zz-proof-operator.conf").exists()


def test_owner_mode_passes_and_fails(box):
    assert only(box, "owner-mode")["owner-mode"][0] == "PASS"
    res, why = only(box, "owner-mode", FAKEBOX_STAT_OK="")["owner-mode"]
    assert res == "FAIL" and "want root:root 755" in why


def test_account_cannot_passes(box):
    res, why = only(box, "account-cannot")["account-cannot"]
    assert res == "PASS", why
    for cmd in ("touch", "ln", "mv-away", "rename-over", "unlink"):
        assert f"{cmd} refused" in why
    assert "can write content" in why
    assert (box.run_dir / "offline.env").read_text() == "", "the file is emptied again"


def test_account_cannot_fails_when_the_account_may_create_files(box):
    res, why = only(box, "account-cannot", FAKEBOX_BUG="account_can")["account-cannot"]
    assert res == "FAIL"
    assert "touch allowed" in why
    assert not (box.run_dir / "proof-new").exists(), "what the proof made is removed"


def test_stop_hook_clean_passes(box):
    res, why = only(box, "stop-hook-clean")["stop-hook-clean"]
    assert res == "PASS", why
    assert "offline.env empty after the stop" in why


def test_leftover_passes_and_says_it_is_simulated(box):
    res, why = only(box, "leftover")["leftover"]
    assert res == "PASS", why
    assert "simulated" in why
    assert sorted(p.name for p in box.run_dir.iterdir()) == ["offline.env"]


def test_leftover_fails_when_the_fix_leaves_the_strays(box):
    res, why = only(box, "leftover", FAKEBOX_BUG="fix_leaves_strays")["leftover"]
    assert res == "FAIL" and "directory holds" in why


def test_gate_removed_passes_and_the_fix_puts_the_gate_back(box):
    res, why = only(box, "gate-removed")["gate-removed"]
    assert res == "PASS", why
    assert "status says gate not installed" in why and "doctor says gate not installed" in why
    assert box.gate.exists()
    assert not (box.proof / "gate.aside").exists()


def test_gate_removed_fails_when_status_does_not_say_so(box):
    res, why = only(box, "gate-removed", FAKEBOX_BUG="status_silent")["gate-removed"]
    assert res == "FAIL" and "status does not say gate not installed" in why


def test_gate_removed_fails_when_the_fix_does_not_restore_it_and_the_script_does(box):
    res, why = only(box, "gate-removed", FAKEBOX_BUG="fix_no_gate")["gate-removed"]
    assert res == "FAIL" and "did not put the gate back" in why
    assert box.gate.exists(), "the script moves the gate back itself"


def test_missing_dir_passes_and_says_how_the_engine_came_back(box):
    res, why = only(box, "missing-dir")["missing-dir"]
    assert res == "PASS", why
    assert re.search(r"by itself|only on a manual restart", why)
    assert box.run_dir.is_dir()


def test_backoff_passes_with_the_numbers_in_the_reason(backoff_run):
    res, why = by_id(backoff_run[1].stdout)["backoff"]
    assert res == "PASS", why
    assert re.search(r"longest delay (2[4-9][0-9]|3[0-5][0-9])s", why)


def test_backoff_fails_when_the_delays_never_step_up(box):
    # a window of 400 simulated seconds ends before the delay has reached 240 s
    res, why = only(box, "backoff", FAKEBOX_RATE="400", HAL0_PROOF_BACKOFF_OBSERVE="1")["backoff"]
    assert res == "FAIL"
    assert "longest delay" in why


BACKOFF_ENV = {"HAL0_PROOF_BACKOFF_STEP_WAIT": "3"}


def test_backoff_passes_with_stepping_delays_a_restart_at_the_ceiling_and_a_reset(backoff_run):
    res, why = by_id(backoff_run[1].stdout)["backoff"]
    assert res == "PASS", why
    assert "stepped up" in why and "reset-failed restarted from the bottom" in why


def test_backoff_fails_for_a_fixed_300_second_delay(box):
    res, why = only(box, "backoff", FAKEBOX_BUG="flat_delay", **BACKOFF_ENV)["backoff"]
    assert res == "FAIL"
    assert "first delay" in why


def test_backoff_fails_when_reset_failed_does_not_restart_the_delays(box):
    res, why = only(box, "backoff", FAKEBOX_BUG="no_reset", **BACKOFF_ENV)["backoff"]
    assert res == "FAIL"
    assert "after reset-failed" in why and "did not restart" in why


def test_backoff_fails_when_a_wait_ran_out(box):
    # 1 s is less than the 1.5 s the two delays at the ceiling take
    res, why = only(
        box, "backoff", FAKEBOX_RATE="400", HAL0_PROOF_BACKOFF_OBSERVE="3",
        HAL0_PROOF_BACKOFF_STEP_WAIT="1",
    )["backoff"]  # fmt: skip
    assert res == "FAIL"
    assert "timed out" in why


def test_backoff_says_what_it_saw_after_the_manual_restart(backoff_run):
    _res, why = by_id(backoff_run[1].stdout)["backoff"]
    assert re.search(r"after a manual restart: [0-9]+,[0-9]+", why), why


# --- the checks that must be able to fail --------------------------------------------


@pytest.mark.parametrize("unit", ["owner-mode", "owner-mode-boot"])
@pytest.mark.parametrize(
    "stat_dir", ["hal0:hal0 755", "root:root 777", "root:root 700", "root:root 775"]
)
def test_owner_mode_fails_for_a_wrong_directory(box, unit, stat_dir):
    res, why = only(box, unit, FAKEBOX_STAT_DIR=stat_dir)[unit]
    assert res == "FAIL" and stat_dir in why


@pytest.mark.parametrize("unit", ["owner-mode", "owner-mode-boot"])
@pytest.mark.parametrize(
    "stat_file", ["root:root 600", "hal0:hal0 644", "hal0:hal0 660", "hal0:hal0 666"]
)
def test_owner_mode_fails_for_a_wrong_file(box, unit, stat_file):
    res, why = only(box, unit, FAKEBOX_STAT_FILE=stat_file)[unit]
    assert res == "FAIL" and stat_file in why


def test_account_cannot_fails_when_a_refused_move_replaced_the_file_all_the_same(box):
    res, why = only(box, "account-cannot", FAKEBOX_BUG="swap_but_fail")["account-cannot"]
    assert res == "FAIL", why
    assert "rename-over refused" in why, "the command did report failure"
    assert "offline.env was replaced or removed" in why


def test_the_switch_check_fails_when_no_start_was_refused_during_the_cut(box):
    _booted(box)
    got = only(box, "switch-refused-first", FAKEBOX_BUG="switch_no_refusal")
    res, why = got["switch-refused-first"]
    assert res == "FAIL" and "no start was refused" in why


def test_the_switch_check_passes_only_with_a_refused_start_in_the_journal(box):
    _booted(box)
    res, why = only(box, "switch-refused-first")["switch-refused-first"]
    assert res == "PASS", why
    assert re.search(r"[1-9][0-9]* starts? refused during the cut", why), why


def test_the_switch_check_fails_when_the_switch_fails(box):
    _booted(box)
    res, why = only(box, "switch-refused-first", FAKEBOX_BUG="switch_fails")["switch-refused-first"]
    assert res == "FAIL" and "exited 1" in why


def test_the_switch_check_fails_when_only_the_switchs_exit_status_is_bad(box):
    _booted(box)
    res, why = only(box, "switch-refused-first", FAKEBOX_BUG="switch_fails_late")[
        "switch-refused-first"
    ]
    assert res == "FAIL" and "exited 1" in why
    assert "no start was refused" not in why, "a start was refused; only the exit was bad"


def test_the_refused_start_empties_the_runtime_file_by_the_gate_itself(box):
    """The stop hook is taken away for this check (a drop-in with ExecStopPost=), the
    file is filled, and the start is refused: only the gate can have emptied it."""
    got = only(box, "incomplete-offline")
    res, why = got["stop-hook-refused"]
    assert res == "PASS", why
    assert "stop hook" in why
    assert not (box.unit_dir / "zz-proof-nostop.conf").exists(), "the drop-in is removed again"


def test_the_refused_start_check_fails_when_the_gate_leaves_the_file_filled(box):
    got = only(box, "incomplete-offline", FAKEBOX_BUG="gate_keeps_file")
    res, why = got["stop-hook-refused"]
    assert res == "FAIL" and "STALE" in why
    assert "offline.env is other after a refused start" in why
    assert not (box.unit_dir / "zz-proof-nostop.conf").exists()


def test_missing_dir_fails_when_the_report_did_not_foretell_the_refusal(box):
    res, why = only(box, "missing-dir", FAKEBOX_BUG="report_ignores_missing_dir")["missing-dir"]
    assert res == "FAIL" and "predicted" in why


def test_missing_dir_predicts_a_refusal_from_the_runtime_problem(box):
    res, why = only(box, "missing-dir")["missing-dir"]
    assert res == "PASS", why
    assert "predicted refused" in why


@pytest.mark.parametrize(
    ("bug", "word"),
    [("status_silent", "status"), ("doctor_silent", "doctor")],
)
def test_gate_removed_checks_status_and_doctor_separately(box, bug, word):
    res, why = only(box, "gate-removed", FAKEBOX_BUG=bug)["gate-removed"]
    assert res == "FAIL"
    other = "doctor" if word == "status" else "status"
    assert f"{word} does not say gate not installed" in why
    assert f"{other} says gate not installed" in why


def test_gate_removed_wants_the_products_exact_wording(box):
    res, why = only(box, "gate-removed", FAKEBOX_BUG="wording_close")["gate-removed"]
    assert res == "FAIL"
    assert "does not say gate not installed" in why


def test_a_snapshot_link_that_cannot_be_found_is_a_failure(box):
    res, why = only(box, "complete", FAKEBOX_BUG="no_models")["complete"]
    assert res == "FAIL"
    assert "snapshot" in why


def test_unit_forces_fails_when_the_gates_line_does_not_say_the_unit_forces_it(box):
    res, why = only(box, "unit-forces", FAKEBOX_BUG="forced_text_missing")["unit-forces"]
    assert res == "FAIL" and "does not say the unit forces it" in why


def test_incomplete_offline_fails_when_the_refusal_does_not_name_modules_json(box):
    got = only(box, "incomplete-offline", FAKEBOX_BUG="refusal_names_nothing")
    res, why = got["incomplete-offline"]
    assert res == "FAIL" and "does not name modules.json" in why


def test_incomplete_online_fails_when_the_engine_is_not_healthy(box):
    res, why = only(box, "incomplete-online", FAKEBOX_BUG="unhealthy")["incomplete-online"]
    assert res == "FAIL" and "not active and healthy" in why
    assert "the file is back" in why, "only the health check failed"


def test_incomplete_online_fails_when_the_file_does_not_come_back(box):
    res, why = only(box, "incomplete-online", FAKEBOX_BUG="no_fetch")["incomplete-online"]
    assert res == "FAIL" and "the file is not back" in why
    assert "engine active and healthy" in why, "only the file check failed"


# --- the saved link target outlives the process that removed the link -----------------


def _snapshot_link(box: Box) -> Path:
    return box.hf / "hub" / "models--org--emb" / "snapshots" / "rev1" / "modules.json"


def _record(box: Box) -> Path:
    return box.proof / "snapshot-link.record"


def _killed_after_unlink(box: Box) -> None:
    """A check that is KILLed (no trap runs) inside the start that follows its unlink."""
    (box.state / "hang.pid").unlink(missing_ok=True)
    _signalled(box, "incomplete-online", signal.SIGKILL, box.state / "hang.pid", bug="hang")
    assert not os.path.lexists(_snapshot_link(box)), "the link is gone"


def test_a_check_killed_after_the_unlink_leaves_the_target_on_disk(box):
    _killed_after_unlink(box)
    assert _record(box).read_text() == f"{_snapshot_link(box)}\n../../blobs/b1\n"
    assert not list(box.proof.glob("snapshot-link.record.tmp.*")), "written by rename"


def test_the_next_check_in_a_new_process_puts_the_link_back(box):
    _killed_after_unlink(box)
    # no_fetch: the engine does not make the file itself, so only the restore can
    res, why = only(box, "complete", FAKEBOX_BUG="no_fetch")["complete"]
    assert res == "PASS", why
    assert os.readlink(_snapshot_link(box)) == "../../blobs/b1"
    assert not _record(box).exists(), "removed once the link is back"


def test_the_cleanup_of_any_later_process_puts_the_link_back(box):
    _killed_after_unlink(box)
    only(box, "owner-mode")  # never reads the snapshot: only its exit cleanup can restore it
    assert os.readlink(_snapshot_link(box)) == "../../blobs/b1"
    assert not _record(box).exists()


def test_a_check_that_ends_normally_leaves_no_record_and_the_link_in_place(box):
    only(box, "incomplete-offline")
    assert os.readlink(_snapshot_link(box)) == "../../blobs/b1"
    assert not _record(box).exists()


def _tamper_cases(box: Box) -> dict[str, str]:
    link = str(_snapshot_link(box))
    return {
        "absolute-target": f"{link}\n/etc/hostname\n",
        "dot-dot-target": f"{link}\n../../blobs/..\n",
        "target-outside-blobs": f"{link}\n../../../../hostname\n",
        "link-elsewhere": f"{box.t}/hostname.link\n../../blobs/b1\n",
        "link-with-dot-dot": f"{box.hf}/hub/models--org--emb/snapshots/rev1/../rev1/modules.json\n../../blobs/b1\n",
        "target-missing-blob": f"{link}\n../../blobs/nothere\n",
        "extra-line": f"{link}\n../../blobs/b1\nmore\n",
        "empty": "",
    }


@pytest.mark.parametrize(
    "case",
    [
        "absolute-target", "dot-dot-target", "target-outside-blobs", "link-elsewhere",
        "link-with-dot-dot", "target-missing-blob", "extra-line", "empty",
    ],
)  # fmt: skip
def test_a_tampered_record_is_refused_and_reported_and_no_link_is_made(box, case):
    _killed_after_unlink(box)
    _record(box).write_text(_tamper_cases(box)[case])
    marker = box.t / "elsewhere-marker"
    got = only(box, "complete", FAKEBOX_BUG="no_fetch")
    res, why = got["snapshot-link"]
    assert res == "FAIL" and "the saved link target was refused" in why, why
    assert not os.path.lexists(_snapshot_link(box)), "nothing was linked"
    assert not os.path.lexists(box.t / "hostname.link") and not marker.exists()
    assert _record(box).exists(), "the record stays as evidence"
    # and a later process's cleanup says what could not be undone, once per exit
    out = box.run("--only", "owner-mode").stdout
    assert re.search(r"^PROOF cleanup FAIL could not undo: snapshot-link", out, re.M), out


def test_a_symlinked_record_is_refused(box):
    _killed_after_unlink(box)
    real = _record(box).read_text()
    other = box.t / "other-record"
    other.write_text(real)
    _record(box).unlink()
    _record(box).symlink_to(other)
    res, why = only(box, "complete", FAKEBOX_BUG="no_fetch")["snapshot-link"]
    assert res == "FAIL" and "not a plain file" in why
    assert not os.path.lexists(_snapshot_link(box))


# --- two smaller things: globs in the unit's environment, a resolver that was absent ------


def test_a_glob_character_in_the_units_environment_is_not_expanded(box):
    """`*` in Environment= must not expand against the files of the current directory."""
    work = box.t / "cwd"
    work.mkdir()
    (work / "HF_HOME=nonexistent-cache").write_text("")
    proc = box.run("--only", "complete", cwd=work, FAKEBOX_UNIT_ENV="*")
    assert proc.returncode == 0, proc.stderr
    res, why = by_id(proc.stdout)["complete"]
    assert res == "PASS", why


def test_a_resolver_that_was_absent_is_absent_again_after_a_cut(box):
    box.resolv.unlink()
    proc = box.run("--only", "incomplete-offline")
    assert proc.returncode == 0, proc.stderr
    assert not box.resolv.exists(), "the cut resolver was left in place"
    assert by_id(proc.stdout)["incomplete-offline"][0] == "PASS"


def test_an_absent_resolver_that_a_system_made_in_the_meantime_is_not_removed(box):
    """Only a cut resolver is taken away: a real one that appeared since stays."""
    box.resolv.unlink()
    box.run("--only", "owner-mode")  # saves "absent" and exits through the cleanup
    box.resolv.write_text(ORIGINAL_RESOLV)
    only(box, "owner-mode")
    assert box.resolv.read_text() == ORIGINAL_RESOLV


# --- the signals the script was started with -------------------------------------------


def _cut_log(box: Box) -> Path:
    """A journalctl shim that records the resolver every time it is called."""
    seen = box.t / "resolv-seen"
    box.shim(
        "journalctl",
        f'#!/usr/bin/env bash\ncat "{box.resolv}" >> "{seen}"\n'
        f'exec python3 "{FAKEBOX}" journalctl "$@"\n',
    )
    return seen


def _run_ignoring(box: Box, sigs, *args: str, **env: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(PROOF), *args],
        env=box.env(**env),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        preexec_fn=_ignoring(*sigs),
    )


def test_the_script_says_which_signals_were_ignored_when_it_started(box):
    _booted(box)
    out = by_id(_run_ignoring(box, [], "--after-reboot").stdout)
    assert out["entry-signals"] == ("PASS", "ignored on entry: none")


def test_an_ignored_int_and_hup_are_recorded_and_the_run_goes_on(box):
    _booted(box)
    proc = _run_ignoring(box, [signal.SIGINT, signal.SIGHUP], "--after-reboot")
    got = by_id(proc.stdout)
    assert got["entry-signals"] == ("PASS", "ignored on entry: HUP,INT")
    assert got["complete-boot"][0] == "PASS", "the checks still run"


def test_the_first_line_of_a_run_is_the_entry_signals_line(box):
    _booted(box)
    first = _run_ignoring(box, [], "--after-reboot").stdout.splitlines()[0]
    assert first.startswith("PROOF entry-signals PASS ")


@pytest.mark.parametrize(
    "unit",
    ["incomplete-offline", "backoff", "switch-refused-first", "no-cst-offline"],
)
def test_with_term_ignored_on_entry_the_resolver_is_never_cut(box, unit):
    """A signal that is ignored cannot be trapped, so the cut could never be undone:
    every check that would cut says so and cuts nothing."""
    _booted(box)
    seen = _cut_log(box)
    proc = _run_ignoring(box, [signal.SIGTERM], "--only", unit)
    got = by_id(proc.stdout)
    assert got[unit][0] == "FAIL" and "TERM is ignored" in got[unit][1], proc.stdout
    assert box.resolv.read_text() == ORIGINAL_RESOLV
    assert "127.0.0.9" not in (seen.read_text() if seen.exists() else "")


def test_with_term_ignored_on_entry_the_whole_run_says_so_and_cuts_nothing(box):
    _booted(box)
    seen = _cut_log(box)
    proc = _run_ignoring(box, [signal.SIGTERM], "--after-reboot")
    got = by_id(proc.stdout)
    res, why = got["entry-signals"]
    assert res == "FAIL" and "TERM is ignored on entry" in why and "no cut is made" in why
    assert got["switch-refused-first"][0] == "FAIL"
    assert got["no-cst-offline"][0] == "FAIL"
    assert box.resolv.read_text() == ORIGINAL_RESOLV
    assert "127.0.0.9" not in (seen.read_text() if seen.exists() else "")
    assert not (box.state / "switch.argv").exists(), "the switch was never started"


# --- the shared helpers decide agreement from both sides --------------------------------


def test_a_check_fails_when_only_the_prediction_was_wrong(box):
    """The start and the files agree with what the check expects; the report said another thing."""
    res, why = only(box, "incomplete-online", FAKEBOX_BUG="wrong_report")["incomplete-online"]
    assert res == "FAIL" and "predicted offline" in why and "start online" in why


def test_a_check_fails_when_only_the_start_was_wrong(box):
    """The report foretold the refusal; the start went ahead."""
    got = only(box, "incomplete-offline", FAKEBOX_BUG="start_online_despite_cut")
    res, why = got["incomplete-offline"]
    assert res == "FAIL" and "predicted refused" in why and "start online" in why


def test_an_after_report_that_calls_a_whole_snapshot_online_is_a_failure(box):
    res, why = only(box, "complete", FAKEBOX_BUG="late_report_online")["complete"]
    assert res == "FAIL" and "disagrees with the files" in why
    assert "predicted offline, start offline" in why, "only the report after was wrong"


def test_an_after_report_that_calls_a_missing_file_offline_is_a_failure(box):
    got = only(box, "incomplete-offline", FAKEBOX_BUG="late_report_offline")
    res, why = got["incomplete-offline"]
    assert res == "FAIL" and "disagrees with the files" in why
    assert "predicted refused, start refused" in why


def test_the_switch_check_fails_when_its_after_report_disagrees_with_the_files(box):
    _booted(box)
    res, why = only(box, "switch-refused-first", FAKEBOX_BUG="late_report_online")[
        "switch-refused-first"
    ]
    assert res == "FAIL" and "disagrees with the files" in why
    assert "no start was refused" not in why and "exited" not in why


def test_the_boot_check_fails_when_its_after_report_disagrees_with_the_files(box):
    _booted(box)
    res, why = only(box, "complete-boot", FAKEBOX_BUG="late_report_online")["complete-boot"]
    assert res == "FAIL" and "after-report online" in why


def test_the_cut_check_after_a_switch_fails_when_the_start_is_not_offline(box):
    _booted(box)
    res, why = only(box, "no-cst-offline", FAKEBOX_BUG="complete_start_online")["no-cst-offline"]
    assert res == "FAIL" and "predicted offline, start online" in why


def test_unit_forces_fails_when_a_whole_snapshot_still_refuses_to_start(box):
    res, why = only(box, "unit-forces", FAKEBOX_BUG="forced_blocks_complete")["unit-forces"]
    assert res == "FAIL" and "with the snapshot whole" in why


# --- the account cannot ----------------------------------------------------------------


def test_a_command_that_is_not_refused_at_all_is_a_failure_even_if_it_did_nothing(box):
    res, why = only(box, "account-cannot", FAKEBOX_BUG="account_noop_success")["account-cannot"]
    assert res == "FAIL"
    for cmd in ("touch", "ln", "mv-away", "rename-over", "unlink"):
        assert f"{cmd} allowed" in why, why


@pytest.mark.parametrize(
    ("bug", "word"),
    [
        ("touch_but_fail", "touch left a file"),
        ("ln_but_fail", "ln left a link"),
        ("mv_away_but_fail", "mv moved offline.env away"),
    ],
)
def test_a_refusal_that_still_changed_the_directory_is_a_failure(box, bug, word):
    res, why = only(box, "account-cannot", FAKEBOX_BUG=bug)["account-cannot"]
    assert res == "FAIL" and word in why, why
    assert sorted(p.name for p in box.run_dir.iterdir()) == ["offline.env"], (
        "what it made is undone"
    )


def test_an_account_that_cannot_write_the_file_is_a_failure(box):
    res, why = only(box, "account-cannot", FAKEBOX_BUG="account_write_denied")["account-cannot"]
    assert res == "FAIL" and "cannot write content" in why


def test_an_account_that_cannot_empty_the_file_again_is_a_failure(box):
    res, why = only(box, "account-cannot", FAKEBOX_BUG="account_empty_denied")["account-cannot"]
    assert res == "FAIL" and "could not empty it again" in why


# --- backoff: what each assertion pins -----------------------------------------------------


def test_backoff_fails_when_a_delay_goes_down_again(box):
    res, why = only(box, "backoff", FAKEBOX_BUG="dip_delay", **BACKOFF_ENV)["backoff"]
    assert res == "FAIL" and "did not step up" in why
    assert "first delay 3s" in why, "only the stepping was wrong"


def test_backoff_fails_when_a_manual_restart_makes_no_attempt_at_once(box):
    res, why = only(box, "backoff", FAKEBOX_BUG="restart_no_attempt_now", **BACKOFF_ENV)["backoff"]
    assert res == "FAIL" and "no attempt at once" in why


def test_backoff_fails_when_a_manual_restart_starts_the_delays_over(box):
    res, why = only(box, "backoff", FAKEBOX_BUG="restart_resets_steps", **BACKOFF_ENV)["backoff"]
    assert res == "FAIL" and "(not the ceiling)" in why


def test_backoff_fails_when_the_first_delays_are_too_long_until_reset_failed(box):
    """Delays that never shrink (so the stepping check passes), long at the start, right
    again after reset-failed: only the first-delay bound can catch it."""
    res, why = only(box, "backoff", FAKEBOX_BUG="slow_start_until_reset", **BACKOFF_ENV)["backoff"]
    assert res == "FAIL" and "first delay 100s" in why
    assert "stepped up" in why and "restarted from the bottom" in why


def test_backoff_fails_when_only_the_manual_restart_wait_runs_out(box):
    res, why = only(box, "backoff", FAKEBOX_BUG="manual_restart_slow_first", **BACKOFF_ENV)[
        "backoff"
    ]
    assert res == "FAIL" and "after a manual restart: a wait timed out" in why, why
    assert "after reset-failed restarted from the bottom" in why, "the reset wait was fine"


def test_backoff_fails_when_only_the_reset_failed_wait_runs_out(box):
    res, why = only(box, "backoff", FAKEBOX_BUG="reset_stalls", **BACKOFF_ENV)["backoff"]
    assert res == "FAIL" and "after reset-failed a wait timed out" in why, why
    assert re.search(r"after a manual restart: [0-9]+,[0-9]+", why), "the manual wait was fine"


def test_missing_dir_fails_when_only_the_reports_json_misses_the_problem(box):
    """The status text names the directory; the JSON the prediction is read from does not."""
    res, why = only(box, "missing-dir", FAKEBOX_BUG="json_problem_missing")["missing-dir"]
    assert res == "FAIL" and "the report did not predict a refusal" in why
    assert "names the directory and the fix command" in why and "neither" not in why


def test_backoff_fails_when_the_delays_climb_past_the_ceiling(box):
    # a window long enough (3 s = 2400 simulated seconds) to see the delay past 360 s
    res, why = only(
        box, "backoff", FAKEBOX_BUG="ceiling_600", HAL0_PROOF_BACKOFF_OBSERVE="3", **BACKOFF_ENV
    )["backoff"]
    assert res == "FAIL" and re.search(r"longest delay (4|5|6)[0-9][0-9]s", why), why


# --- the rest ----------------------------------------------------------------------------


def test_unit_forces_fails_when_only_the_prediction_for_the_forced_start_is_wrong(box):
    res, why = only(box, "unit-forces", FAKEBOX_BUG="wrong_report")["unit-forces"]
    assert res == "FAIL" and "forced start: predicted offline, start refused" in why
    assert "the gate's line says the unit forces it" in why, "only the prediction was wrong"


def test_stop_hook_clean_fails_when_its_after_report_disagrees_with_the_files(box):
    res, why = only(box, "stop-hook-clean", FAKEBOX_BUG="late_report_online")["stop-hook-clean"]
    assert res == "FAIL" and "disagrees with the files" in why
    assert "started again" in why, "the rest of the check passed"


def test_gate_removed_fails_when_the_engine_does_not_start_without_the_gate(box):
    res, why = only(box, "gate-removed", FAKEBOX_BUG="gate_missing_refuses")["gate-removed"]
    assert res == "FAIL" and "start refused" in why
    assert "status says gate not installed" in why, "only the start was wrong"


def test_the_refused_start_check_fails_when_the_start_was_not_refused(box):
    # online without fetching: the runtime file IS empty, but the start was not refused
    got = only(box, "incomplete-offline", FAKEBOX_BUG="start_online_despite_cut,no_fetch")
    res, why = got["stop-hook-refused"]
    assert res == "FAIL" and "(start online)" in why


def test_the_complete_check_fails_when_the_engine_is_not_healthy(box):
    res, why = only(box, "complete", FAKEBOX_BUG="unhealthy")["complete"]
    assert res == "FAIL" and "/health not ok" in why


def test_leftover_fails_when_the_fix_writes_through_a_stray_link(box):
    res, why = only(box, "leftover", FAKEBOX_BUG="fix_follows_link")["leftover"]
    assert res == "FAIL" and "the hostname file changed" in why
    assert (box.t / "hostname").read_text() == "proofbox\nchanged\n"


def test_a_child_of_a_check_that_ignores_term_is_killed_with_the_group(box):
    """The restart a check was inside has a child that ignores TERM and that the restart's
    own timeout cannot see: only the KILL of the check's whole group ends it."""
    proc = box.run(
        "--after-reboot", FAKEBOX_BUG="hang,grandchild_ignores_term",
        HAL0_PROOF_UNIT_TIMEOUT="2", timeout=150,
    )  # fmt: skip
    assert proc.returncode == 0, proc.stderr
    child = int((box.state / "hang.child.pid").read_text().split()[0])
    assert _wait_dead(child), "a child that ignores TERM was left running"


def test_a_check_that_will_not_stop_for_term_is_killed_after_the_pause(box):
    started = time.monotonic()
    proc = box.run(
        "--after-reboot", FAKEBOX_BUG="hang,hang_ignores_term", HAL0_PROOF_UNIT_TIMEOUT="2",
        timeout=150,
    )  # fmt: skip
    assert proc.returncode == 0, proc.stderr
    assert time.monotonic() - started < 120
    for pid in [int(p) for p in (box.state / "hang.pid").read_text().split()]:
        deadline = time.monotonic() + 10
        while _alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _alive(pid), f"pid {pid} ignored TERM and was not killed"


def test_stop_hook_clean_fails_when_the_stop_leaves_the_file_filled(box):
    res, why = only(box, "stop-hook-clean", FAKEBOX_BUG="stop_keeps_file")["stop-hook-clean"]
    assert res == "FAIL" and "offline.env is offline after the stop" in why


def test_stop_hook_clean_fails_when_the_engine_does_not_start_again(box):
    res, why = only(box, "stop-hook-clean", FAKEBOX_BUG="start_dead")["stop-hook-clean"]
    assert res == "FAIL" and "did not start again" in why


def test_leftover_fails_when_the_directory_is_not_root_owned_afterwards(box):
    res, why = only(box, "leftover", FAKEBOX_STAT_DIR="hal0:hal0 755")["leftover"]
    assert res == "FAIL" and "directory not root:root 755" in why


def test_leftover_fails_when_the_engine_does_not_start_afterwards(box):
    res, why = only(box, "leftover", FAKEBOX_BUG="start_dead")["leftover"]
    assert res == "FAIL" and "engine did not start" in why


def test_missing_dir_fails_when_the_start_is_not_refused(box):
    res, why = only(box, "missing-dir", FAKEBOX_BUG="start_ignores_missing_dir")["missing-dir"]
    assert res == "FAIL" and "(want refused)" in why


def test_missing_dir_fails_when_neither_status_nor_the_check_names_the_directory(box):
    res, why = only(box, "missing-dir", FAKEBOX_BUG="problem_text_vague")["missing-dir"]
    assert res == "FAIL" and "names the directory and the fix command" in why


def test_missing_dir_fails_when_the_engine_stays_down_after_the_fix(box):
    res, why = only(box, "missing-dir", FAKEBOX_BUG="fix_no_dir")["missing-dir"]
    assert res == "FAIL" and "did not come up after the fix" in why


def test_backoff_fails_when_the_report_did_not_foretell_the_refusals(box):
    res, why = only(box, "backoff", FAKEBOX_BUG="wrong_report", **BACKOFF_ENV)["backoff"]
    assert res == "FAIL" and "predicted offline" in why


def test_backoff_fails_when_the_engine_does_not_recover_once_the_network_is_back(box):
    res, why = only(box, "backoff", FAKEBOX_BUG="never_recover", **BACKOFF_ENV)["backoff"]
    assert res == "FAIL" and "engine did not recover" in why


def test_recovers_fails_when_the_engine_never_comes_up(box):
    got = only(box, "incomplete-offline", FAKEBOX_BUG="never_recover")
    assert got["recovers"][0] == "FAIL" and "not active within" in got["recovers"][1]


def test_the_switch_check_fails_when_the_switch_never_finishes(box):
    _booted(box)
    res, why = only(
        box, "switch-refused-first", FAKEBOX_BUG="switch_hangs", HAL0_PROOF_SWITCH_WAIT="3"
    )["switch-refused-first"]
    assert res == "FAIL" and "still running" in why
    assert not _alive(int((box.state / "switch.pid").read_text())), "and it was stopped"


# --- evidence -----------------------------------------------------------------------

PLANTED = {
    "hf": "hf_" + "A1b2C3d4E5f6G7h8I9j0K1",
    "bearer": "Bearer abcdefghijklmnop.qrstu-vwx",
    "sk": "sk-" + "ABCDEFGHIJKLMNOPQRSTUVWX",
    "kv": "api_key=" + "Zx9" * 15,
    "colon": "secret: " + "0123456789abcdef" * 3,
}
REVISION = "241c31fa81801ed1fedc5370a008b89d8ccba025"


def _plant(box: Box) -> None:
    box.proof.mkdir(exist_ok=True)
    (box.proof / "a.journal").write_text(
        "\n".join(
            [
                f"token {PLANTED['hf']} in a line",
                f"Authorization: {PLANTED['bearer']}",
                f"key {PLANTED['sk']} here",
                PLANTED["kv"],
                PLANTED["colon"],
                f"model hindsight-ai/hs-embed-1 at {REVISION}",
            ]
        )
        + "\n"
    )
    (box.proof / "b.report-after.json").write_text(
        json.dumps({"token": "hf_" + "Q" * 30, "revision": REVISION}) + "\n"
    )
    (box.proof / "clean.tsv").write_text("index\tepoch\n1\t100\n")


def test_the_evidence_scan_replaces_token_shaped_strings_and_says_how_many(box):
    _plant(box)
    res, why = only(box, "evidence-scan")["evidence-scan"]
    assert res == "PASS", why
    assert re.match(r"6 replaced in 2 files", why), why
    text = (box.proof / "a.journal").read_text()
    for secret in (
        PLANTED["hf"], "abcdefghijklmnop.qrstu-vwx", PLANTED["sk"], "Zx9" * 15, "0123456789abcdef" * 3,
    ):  # fmt: skip
        assert secret not in text, secret
    assert text.count("<redacted>") == 5
    assert "api_key=<redacted>" in text and "secret: <redacted>" in text
    assert "Bearer <redacted>" in text
    assert "<redacted>" in (box.proof / "b.report-after.json").read_text()


def test_the_evidence_scan_leaves_a_plain_revision_and_clean_files_alone(box):
    _plant(box)
    only(box, "evidence-scan")
    assert REVISION in (box.proof / "a.journal").read_text()
    assert REVISION in (box.proof / "b.report-after.json").read_text()
    assert (box.proof / "clean.tsv").read_text() == "index\tepoch\n1\t100\n"


def test_the_evidence_scan_keeps_each_files_mode(box):
    _plant(box)
    (box.proof / "a.journal").chmod(0o640)
    only(box, "evidence-scan")
    assert oct((box.proof / "a.journal").stat().st_mode & 0o777) == "0o640"


def test_the_evidence_scan_with_nothing_to_replace_passes_with_zero(box):
    box.proof.mkdir()
    (box.proof / "x.journal").write_text("nothing secret here\n")
    res, why = only(box, "evidence-scan")["evidence-scan"]
    assert res == "PASS" and why.startswith("0 replaced")


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
def test_the_evidence_scan_fails_when_it_cannot_read_a_file(box):
    _plant(box)
    (box.proof / "locked.journal").write_text("x")
    (box.proof / "locked.journal").chmod(0)
    res, why = only(box, "evidence-scan")["evidence-scan"]
    assert res == "FAIL" and "locked.journal" in why


def test_the_scan_runs_before_the_reboot_request_and_at_the_end_of_part_b(part_a_run):
    out = part_a_run[1].stdout.splitlines()
    assert re.fullmatch(r"PROOF-REBOOT-REQUEST [0-9]+", out[-1]), out[-1]
    assert out[-2].startswith("PROOF evidence-scan ")


# --- cleanup after an interruption ------------------------------------------------------


def test_a_term_inside_the_unit_forces_check_removes_the_operator_drop_in(box):
    marker = box.state / "hang.pid"
    _signalled(box, "unit-forces", signal.SIGTERM, marker, bug="hang")
    assert not (box.unit_dir / "zz-proof-operator.conf").exists()
    assert box.resolv.read_text() == ORIGINAL_RESOLV


def test_a_term_inside_the_gate_removed_check_puts_the_gate_back(box):
    marker = box.state / "hang.pid"
    _signalled(box, "gate-removed", signal.SIGTERM, marker, bug="hang")
    assert box.gate.exists()
    assert not (box.proof / "gate.aside").exists()


def test_a_term_inside_the_refused_start_check_removes_its_stop_hook_drop_in(box):
    marker = box.state / "hang.pid"
    _signalled(box, "incomplete-offline", signal.SIGTERM, marker, bug="hang")
    assert not (box.unit_dir / "zz-proof-nostop.conf").exists()


def _leave_everything(box: Box) -> None:
    """What a run killed with KILL leaves: a cut resolver, both drop-ins, a gate set aside."""
    box.proof.mkdir(exist_ok=True)
    shutil.copyfile(box.resolv, box.proof / "resolv.conf.orig")
    box.resolv.write_text("nameserver 127.0.0.9\n")
    (box.unit_dir / "zz-proof-operator.conf").write_text("[Service]\n")
    (box.unit_dir / "zz-proof-nostop.conf").write_text("[Service]\n")
    shutil.move(str(box.gate), str(box.proof / "gate.aside"))


def test_a_run_that_starts_on_what_a_killed_one_left_undoes_it_and_says_what(box):
    _leave_everything(box)
    _booted(box)
    got = by_id(box.run("--after-reboot").stdout)
    res, why = got["startup-cleanup"]
    assert res == "FAIL"
    for what in ("resolver", "operator-conf", "nostop-conf", "gate-aside"):
        assert what in why.split("undone:")[1].split("could not")[0], why
    assert "could not undo: none" in why
    assert box.resolv.read_text() == ORIGINAL_RESOLV
    assert box.gate.exists()
    assert not (box.unit_dir / "zz-proof-operator.conf").exists()
    assert not (box.unit_dir / "zz-proof-nostop.conf").exists()


def test_what_could_not_be_undone_is_named(box):
    _leave_everything(box)
    (box.proof / "resolv.conf.orig").unlink()
    _booted(box)
    got = by_id(box.run("--after-reboot").stdout)
    res, why = got["startup-cleanup"]
    assert res == "FAIL" and "could not undo: resolver" in why


def test_a_clean_start_prints_no_startup_cleanup_line(part_b_run):
    assert "startup-cleanup" not in by_id(part_b_run[1].stdout)


def test_a_proof_line_never_carries_a_token(box):
    """What leaves the guest on stdout is scanned too: a reason built from a journal line."""
    journal = f"hal0-hs-start-gate: refusing the start: {PLANTED['hf']} modules.json\n"
    shim = (
        "#!/usr/bin/env bash\n"
        f'if [[ "$*" == *"-o cat"* ]]; then printf "%s" {json.dumps(journal)}; exit 0; fi\n'
        f'exec python3 "{FAKEBOX}" journalctl "$@"\n'
    )
    box.shim("journalctl", shim)
    proc = box.run("--only", "incomplete-offline")
    assert "PROOF incomplete-offline" in proc.stdout
    assert PLANTED["hf"] not in proc.stdout
    assert "<redacted>" in proc.stdout


# --- the resolver ---------------------------------------------------------------


def test_the_resolver_is_cut_by_naming_127_0_0_9_and_restored(box):
    seen = box.t / "seen-during-cut"
    box.shim(
        "journalctl",
        f'#!/usr/bin/env bash\ncat "{box.resolv}" >> "{seen}"\n'
        f'exec python3 "{FAKEBOX}" journalctl "$@"\n',
    )
    only(box, "incomplete-offline")
    assert "nameserver 127.0.0.9" in seen.read_text()
    assert box.resolv.read_text() == ORIGINAL_RESOLV


def test_a_resolver_that_is_a_link_is_restored_as_a_link(box):
    target = box.t / "real-resolv"
    target.write_text(ORIGINAL_RESOLV)
    box.resolv.unlink()
    box.resolv.symlink_to(target)
    only(box, "incomplete-offline")
    assert box.resolv.is_symlink() and os.readlink(box.resolv) == str(target)
    assert target.read_text() == ORIGINAL_RESOLV


SIGNALS = [signal.SIGTERM, signal.SIGINT, signal.SIGHUP]
LOOPS = 3


def _default_signals() -> None:
    """In the child, before it runs bash: INT, HUP and TERM at their defaults.

    A process started from a background job has SIGINT ignored, one started under
    nohup has SIGHUP ignored, and an ignored signal stays ignored through every exec
    (and bash cannot trap one that was ignored on entry). Without this the signal tests
    depend on how pytest was launched, not on the script."""
    for sig in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, signal.SIG_DFL)


def _ignoring(*sigs: int):
    """A preexec_fn that makes the child start with ``sigs`` ignored."""

    def apply() -> None:
        for sig in sigs:
            signal.signal(sig, signal.SIG_IGN)

    return apply


def _wait_for(path: Path, what: str, limit: float = 60) -> None:
    """Wait on an event (a file the fake leaves), not on a fixed sleep."""
    deadline = time.monotonic() + limit
    while not path.exists():
        assert time.monotonic() < deadline, f"{what} never happened"
        time.sleep(0.05)


def _signalled(box, unit, sig, marker, *, group=True, bug="", **env):
    """Run ``--only unit``, wait until ``marker`` shows the script is inside the
    step under test, signal it (its whole process group, as the harness does, or the
    script alone), and return the finished process. The wait for it to end is a fixed
    30 s: a script whose traps work is out in well under one."""
    proc = subprocess.Popen(
        ["bash", str(PROOF), "--only", unit],
        env=box.env(FAKEBOX_BUG=bug, **env),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
        preexec_fn=_default_signals,
    )
    try:
        _wait_for(marker, f"the step {marker.name}")
        proc.resolv_at_signal = ""
        # During restore, the old resolver has been removed and the copy can
        # still be in flight. Send the signal even in that intermediate state.
        with contextlib.suppress(FileNotFoundError):
            proc.resolv_at_signal = box.resolv.read_text()
        if group:
            os.killpg(proc.pid, sig)
        else:
            os.kill(proc.pid, sig)
        # the script itself, not the pipes: an orphan the script left (a `sleep`) would hold
        # them open until it ends
        proc.wait(timeout=30)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
    proc.stdout_text, proc.stderr_text = proc.communicate()
    return proc


@pytest.mark.parametrize("sig", SIGNALS)
def test_a_signal_inside_a_long_foreground_command_restores_the_resolver(box, sig):
    """The fakebox hang: `systemctl restart` sleeps 60 s with the network cut."""
    for n in range(LOOPS):
        box.resolv.write_text(ORIGINAL_RESOLV)
        (box.state / "hang.pid").unlink(missing_ok=True)
        _signalled(box, "incomplete-offline", sig, box.state / "hang.pid", bug="hang")
        assert box.resolv.read_text() == ORIGINAL_RESOLV, (sig, n)


def _slow_tool(box: Box, name: str, when: str, marker: str) -> None:
    """A shim that, when ``when`` matches its arguments, leaves ``marker`` and then
    takes half a second with the signals ignored (a command that cannot be interrupted)."""
    real = shutil.which(name)
    box.shim(
        name,
        "#!/usr/bin/env bash\n"
        f'if [[ -n "${{FAKEBOX_SLOW:-}}" && {when} ]]; then\n'
        f'  trap "" INT TERM HUP\n  touch "$FAKEBOX_DIR/{marker}"\n  sleep 0.5\nfi\n'
        f'exec {real} "$@"\n',
    )


@pytest.mark.parametrize("sig", SIGNALS)
def test_a_signal_during_the_cut_itself_restores_the_resolver(box, sig):
    _slow_tool(box, "rm", '"$*" == *"$HAL0_PROOF_RESOLV"*', "slow-rm.started")
    for n in range(LOOPS):
        box.resolv.write_text(ORIGINAL_RESOLV)
        (box.state / "slow-rm.started").unlink(missing_ok=True)
        _signalled(box, "incomplete-offline", sig, box.state / "slow-rm.started", FAKEBOX_SLOW="1")
        assert box.resolv.read_text() == ORIGINAL_RESOLV, (sig, n)


@pytest.mark.parametrize("sig", SIGNALS)
def test_a_signal_during_the_restore_still_leaves_the_resolver_restored(box, sig):
    _slow_tool(box, "cp", '"${@: -1}" == "$HAL0_PROOF_RESOLV"', "slow-cp.started")
    for n in range(LOOPS):
        box.resolv.write_text(ORIGINAL_RESOLV)
        (box.state / "slow-cp.started").unlink(missing_ok=True)
        _signalled(box, "incomplete-offline", sig, box.state / "slow-cp.started", FAKEBOX_SLOW="1")
        assert box.resolv.read_text() == ORIGINAL_RESOLV, (sig, n)


@pytest.mark.parametrize("sig", SIGNALS)
def test_a_signal_to_the_script_alone_ends_its_background_switch_by_its_recorded_group(box, sig):
    _booted(box)
    marker = box.state / "switch.pid"
    marker.unlink(missing_ok=True)
    proc = _signalled(
        box, "switch-refused-first", sig, marker, group=False,
        HAL0_PROOF_SWITCH_RESTORE_AFTER="30", HAL0_PROOF_SWITCH_WAIT="120",
    )  # fmt: skip
    # the signal came while the script was still waiting out the 30 s with the cut in place,
    # and it was out at once: the wait is one a trapped signal ends
    assert "127.0.0.9" in proc.resolv_at_signal
    pid = int(marker.read_text())
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        os.kill(pid, signal.SIGKILL)  # the test's own recorded pid, never a pattern
        pytest.fail("the background switch was left running")
    assert box.resolv.read_text() == ORIGINAL_RESOLV


def _wait_dead(pid: int, limit: float = 10) -> bool:
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGKILL)  # the test's own recorded pid, never a pattern
    return False


def test_a_signal_to_the_script_alone_ends_a_switch_child_that_ignores_term(box):
    """The group KILL after the pause: a timeout above the switch sees only its own child."""
    _booted(box)
    marker = box.state / "switch.child.pid"
    marker.unlink(missing_ok=True)
    _signalled(
        box, "switch-refused-first", signal.SIGTERM, marker, group=False,
        bug="switch_grandchild_ignores_term",
        HAL0_PROOF_SWITCH_RESTORE_AFTER="30", HAL0_PROOF_SWITCH_WAIT="120",
    )  # fmt: skip
    assert _wait_dead(int(marker.read_text())), "a child that ignores TERM was left running"


def test_a_signal_to_the_script_alone_gives_the_switch_a_TERM_before_the_KILL(box):
    _booted(box)
    marker = box.state / "switch.pid"
    marker.unlink(missing_ok=True)
    (box.state / "switch.term-seen").unlink(missing_ok=True)
    _signalled(
        box, "switch-refused-first", signal.SIGTERM, marker, group=False,
        bug="switch_marks_term",
        HAL0_PROOF_SWITCH_RESTORE_AFTER="30", HAL0_PROOF_SWITCH_WAIT="120",
    )  # fmt: skip
    assert _wait_dead(int(marker.read_text()))
    assert (box.state / "switch.term-seen").exists(), "it was killed without being asked to stop"


def test_a_check_cut_off_by_its_deadline_restores_what_it_changed_itself(box):
    """TERM first: the check's own trap restores the resolver and ends its switch, so the
    script has nothing left to undo and says nothing; a straight KILL would leave a cut."""
    _booted(box)
    proc = box.run(
        "--after-reboot", FAKEBOX_BUG="switch_hangs", HAL0_PROOF_UNIT_TIMEOUT="4",
        HAL0_PROOF_SWITCH_RESTORE_AFTER="60", HAL0_PROOF_SWITCH_WAIT="120", timeout=150,
    )  # fmt: skip
    assert proc.returncode == 0, proc.stderr
    assert not [x for x in proc.stdout.splitlines() if x.startswith("PROOF cleanup-")], proc.stdout
    assert box.resolv.read_text() == ORIGINAL_RESOLV
    assert _wait_dead(int((box.state / "switch.pid").read_text()))


def test_a_term_inside_the_stop_hook_phase_of_the_refused_start_check_removes_the_drop_in(box):
    """The drop-in exists only while the engine is stopped and started again: the hang is
    in that start, not in the first restart."""
    marker = box.state / "hang.pid"
    _signalled(box, "incomplete-offline", signal.SIGTERM, marker, bug="hang_on_start_only")
    assert not (box.unit_dir / "zz-proof-nostop.conf").exists()
    assert box.resolv.read_text() == ORIGINAL_RESOLV


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_a_check_that_times_out_is_killed_with_everything_it_started(box):
    """Each check runs in its own process group and the group is killed on its
    deadline: the restart it was inside does not run on into the next check."""
    started = time.monotonic()
    proc = box.run("--after-reboot", FAKEBOX_BUG="hang", HAL0_PROOF_UNIT_TIMEOUT="2", timeout=150)
    assert proc.returncode == 0, proc.stderr
    assert time.monotonic() - started < 120
    pids = [int(p) for p in (box.state / "hang.pid").read_text().split()]
    assert pids, "the fake never hung"
    for pid in pids:
        deadline = time.monotonic() + 8
        while _alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _alive(pid), f"pid {pid} (an in-flight restart) is still running"
    assert box.resolv.read_text() == ORIGINAL_RESOLV


def test_a_signal_to_the_script_reaches_the_check_it_is_running(box):
    """The harness ends a proof by signalling its process group; the checks are in
    groups of their own, so the script has to pass the signal on."""
    _booted(box)
    marker = box.state / "hang.pid"
    proc = subprocess.Popen(
        ["bash", str(PROOF), "--after-reboot"],
        env=box.env(FAKEBOX_BUG="hang", HAL0_PROOF_UNIT_TIMEOUT="100"),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
        preexec_fn=_default_signals,
    )  # fmt: skip
    try:
        _wait_for(marker, "the hang")
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=30)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
    proc.communicate()
    for pid in [int(p) for p in marker.read_text().split()]:
        deadline = time.monotonic() + 8
        while _alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _alive(pid)


def test_a_unit_that_hangs_is_cut_by_its_own_deadline_and_reported(box):
    proc = box.run("--after-reboot", FAKEBOX_BUG="hang", HAL0_PROOF_UNIT_TIMEOUT="1", timeout=120)
    assert proc.returncode == 0, proc.stderr
    got = by_id(proc.stdout)
    assert got["complete-boot"][0] == "FAIL"
    assert box.resolv.read_text() == ORIGINAL_RESOLV


def _code_lines() -> list[tuple[int, str, str]]:
    """(number, line, the line without comments and quoted text) for every line of the script."""
    found = []
    for n, line in enumerate(PROOF.read_text().splitlines(), 1):
        bare = re.sub(r"\"[^\"]*\"|'[^']*'", "", line.split("#", 1)[0])
        found.append((n, line, bare))
    return found


def test_no_command_reaches_a_host_or_the_network():
    for n, line, bare in _code_lines():
        assert not re.search(r"\b(ssh|scp|rsync|wget|pct|qm|nc|ncat)\b", bare), (n, line)
        assert "--allow-pending" not in bare and "--force" not in bare, (n, line)


COMMAND_AT_START = re.compile(
    r"(?:^\s*|\$\(|[|;&]\s*|\bthen\s+|\bif\s+!?\s*)"
    r"(?:systemctl|journalctl|runuser|curl|find|PYBIN|HALBIN)\b"
)


def test_every_external_command_runs_under_a_deadline():
    """A command word where a command starts, with no `t N` (the script's timeout
    wrapper) before it: the hal0 and interpreter calls, find, and a switch started in
    the background count as much as systemctl and curl do."""
    for n, line in enumerate(PROOF.read_text().splitlines(), 1):
        code = line.split("#", 1)[0].replace('"$PY"', "PYBIN").replace('"$HAL0"', "HALBIN")
        code = re.sub(r"\"[^\"]*\"|'[^']*'", "", code)
        assert not COMMAND_AT_START.search(code), (n, line)


# --- missing pieces ---------------------------------------------------------------


def test_without_hal0_the_script_says_so_and_asks_for_no_reboot(box):
    (box.bin / "hal0").unlink()
    proc = box.run()
    assert proc.returncode == 0, proc.stderr
    assert by_id(proc.stdout)["setup"][0] == "FAIL"
    assert "PROOF-REBOOT-REQUEST" not in proc.stdout


def test_every_reason_is_one_line_of_printable_ascii_at_most_200_characters(part_a_run):
    out = part_a_run[1].stdout
    for line in out.splitlines():
        if line.startswith("PROOF "):
            reason = line.split(" ", 3)[3]
            assert len(reason) <= 200 and all(32 <= ord(c) < 127 for c in reason), line
