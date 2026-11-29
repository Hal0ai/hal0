"""scripts/install-matrix/proofs/4003-offline-gate.sh against a pretend guest.

Real bash under subprocess. ``fakebox.py`` plays the guest the script runs on:
systemctl, journalctl, runuser, hal0, curl and stat are shims first on PATH, and
every path the script touches (resolver, runtime directory, drop-in directory,
gate, /proc, the proof directory) is a temp path reached through the script's own
``HAL0_PROOF_*`` variables. No network, no root, no real unit.
"""

from __future__ import annotations

import contextlib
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
    "mkfifo", "sha256sum", "find", "chown", "python3", "true", "false", "printf", "id", "sort", "sh", "touch",
]  # fmt: skip

PART_A = [
    "complete", "incomplete-online", "incomplete-offline", "stop-hook-refused", "recovers",
    "unit-forces", "owner-mode", "account-cannot", "stop-hook-clean", "leftover",
    "gate-removed", "missing-dir", "backoff",
]  # fmt: skip
PART_B = ["owner-mode-boot", "complete-boot", "switch-refused-first", "no-cst-offline"]


class Box:
    """A pretend guest in a temp tree, and the environment the proof script runs in."""

    def __init__(self, tmp: Path):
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
        for d in (self.bin, self.tools, self.state, self.unit_dir, self.proc, self.gate.parent):
            d.mkdir(parents=True)
        for name in TOOLS:
            src = shutil.which(name)
            if src:
                (self.tools / name).symlink_to(src)
        self.resolv.write_text(ORIGINAL_RESOLV)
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
            '    "$HAL0_PROOF_RUN_DIR") echo "root:root 755"; exit 0 ;;\n'
            '    "$HAL0_PROOF_RUN_DIR/offline.env") echo "hal0:hal0 600"; exit 0 ;;\n'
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
            "FAKEBOX_RATE": "100",
            "FAKEBOX_STAT_OK": "1",
            "HAL0_PROOF_DIR": str(self.proof),
            "HAL0_PROOF_RESOLV": str(self.resolv),
            "HAL0_PROOF_RUN_DIR": str(self.run_dir),
            "HAL0_PROOF_UNIT_DIR": str(self.unit_dir),
            "HAL0_PROOF_GATE": str(self.gate),
            "HAL0_PROOF_PROC": str(self.proc),
            "FAKEBOX_PROC": str(self.proc),
            "HAL0_PROOF_POLL": "0.2",
            "HAL0_PROOF_START_WAIT": "10",
            "HAL0_PROOF_RECOVER_WAIT": "10",
            "HAL0_PROOF_BACKOFF_OBSERVE": "10",
            "HAL0_PROOF_BACKOFF_STEP_WAIT": "10",
            "HAL0_PROOF_DRAIN_WAIT": "2",
            "HAL0_PROOF_SWITCH_WAIT": "30",
            "HAL0_PROOF_SWITCH_RESTORE_AFTER": "1",
            "HAL0_PROOF_UNIT_TIMEOUT": "120",
        }
        env.update(extra)
        return env

    def run(self, *args: str, timeout: int = 150, **extra: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(PROOF), *args],
            env=self.env(**extra),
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


def test_part_a_passes_on_a_healthy_box_and_ends_with_the_reboot_request(box):
    proc = box.run()
    assert proc.returncode == 0, proc.stderr
    got = lines(proc.stdout)
    assert [i for i, _, _ in got] == PART_A
    failed = [(i, why) for i, res, why in got if res != "PASS"]
    assert not failed, proc.stdout
    assert proc.stdout.rstrip("\n").splitlines()[-1] == "PROOF-REBOOT-REQUEST"
    assert box.resolv.read_text() == ORIGINAL_RESOLV, "the resolver is back"
    assert not (box.unit_dir / "zz-proof-operator.conf").exists()
    assert box.gate.exists()


def test_every_check_leaves_its_journal_and_its_reports(box):
    box.run()
    for check in ("complete", "incomplete-offline", "unit-forces", "gate-removed", "backoff"):
        assert (box.proof / f"{check}.journal").exists(), check
        assert (box.proof / f"{check}.report-before.json").exists(), check
        assert (box.proof / f"{check}.report-after.json").exists(), check
    assert (box.proof / "recovers.journal").exists()
    tsv = (box.proof / "backoff.tsv").read_text().splitlines()
    assert tsv[0] == "index\tepoch\tdelay_s" and len(tsv) > 3


def test_the_reasons_carry_the_numbers_the_orchestrator_asked_for(box):
    got = by_id(box.run().stdout)
    recovers, backoff = got["recovers"][1], got["backoff"][1]
    assert "NRestarts=" in recovers and "after the last refused attempt" in recovers
    assert "refused starts" in backoff and "journal lines" in backoff
    assert "after a manual restart" in backoff and "after reset-failed" in backoff
    assert "simulated" in got["leftover"][1]
    assert "came up" in got["missing-dir"][1]
    assert "predicted" in got["complete"][1]


# --- part B ------------------------------------------------------------------------


def _booted(box: Box) -> None:
    box.proof.mkdir(exist_ok=True)
    (box.proof / "complete-boot.report-before.json").write_text('{"state": "offline"}')
    box.fake("systemctl", "start", "hindsight-api")


def test_part_b_passes_after_a_boot_with_the_queue_drained(box):
    _booted(box)
    proc = box.run("--after-reboot")
    assert proc.returncode == 0, proc.stderr
    got = lines(proc.stdout)
    assert [i for i, _, _ in got] == PART_B
    assert [(i, why) for i, res, why in got if res != "PASS"] == []
    assert "PROOF-REBOOT-REQUEST" not in proc.stdout
    argv = (box.state / "switch.argv").read_text()
    assert "intfloat/e5-small-v2" in argv and "--apply" in argv
    assert "--allow-pending" not in argv and "force" not in argv
    assert box.resolv.read_text() == ORIGINAL_RESOLV


def test_the_switch_runs_last_after_the_boot_checks(box):
    _booted(box)
    out = box.run("--after-reboot").stdout
    assert [i for i, _, _ in lines(out)][-2:] == ["switch-refused-first", "no-cst-offline"]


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
    assert "status says not installed" in why and "doctor says not installed" in why
    assert box.gate.exists()
    assert not (box.proof / "gate.aside").exists()


def test_gate_removed_fails_when_status_does_not_say_so(box):
    res, why = only(box, "gate-removed", FAKEBOX_BUG="status_silent")["gate-removed"]
    assert res == "FAIL" and "does not say not installed" in why


def test_gate_removed_fails_when_the_fix_does_not_restore_it_and_the_script_does(box):
    res, why = only(box, "gate-removed", FAKEBOX_BUG="fix_no_gate")["gate-removed"]
    assert res == "FAIL" and "did not put the gate back" in why
    assert box.gate.exists(), "the script moves the gate back itself"


def test_missing_dir_passes_and_says_how_the_engine_came_back(box):
    res, why = only(box, "missing-dir")["missing-dir"]
    assert res == "PASS", why
    assert re.search(r"by itself|only on a manual restart", why)
    assert box.run_dir.is_dir()


def test_backoff_passes_with_the_numbers_in_the_reason(box):
    res, why = only(box, "backoff")["backoff"]
    assert res == "PASS", why
    assert re.search(r"longest delay (2[4-9][0-9]|3[0-5][0-9])s", why)


def test_backoff_fails_when_the_delays_never_step_up(box):
    res, why = only(box, "backoff", HAL0_PROOF_BACKOFF_OBSERVE="2")["backoff"]
    assert res == "FAIL"
    assert "longest delay" in why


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


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_a_signal_during_a_cut_restores_the_resolver(box, sig):
    proc = subprocess.Popen(
        ["bash", str(PROOF), "--only", "incomplete-offline"],
        env=box.env(FAKEBOX_BUG="hang"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 30
        while "127.0.0.9" not in box.resolv.read_text():
            assert time.monotonic() < deadline, "the resolver was never cut"
            time.sleep(0.1)
        os.killpg(proc.pid, sig)
        proc.communicate(timeout=30)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
    assert box.resolv.read_text() == ORIGINAL_RESOLV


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


def test_every_external_command_runs_under_a_deadline():
    for n, line, bare in _code_lines():
        if re.search(r"(^|[\s(|])(systemctl|journalctl|runuser|curl)\s", bare):
            assert re.search(r"(^|[\s(|])(t [0-9$]|timeout )", line), (n, line)


# --- missing pieces ---------------------------------------------------------------


def test_without_hal0_the_script_says_so_and_asks_for_no_reboot(box):
    (box.bin / "hal0").unlink()
    proc = box.run()
    assert proc.returncode == 0, proc.stderr
    assert by_id(proc.stdout)["setup"][0] == "FAIL"
    assert "PROOF-REBOOT-REQUEST" not in proc.stdout


def test_every_reason_is_one_line_of_printable_ascii_at_most_180_characters(box):
    out = box.run().stdout
    for line in out.splitlines():
        if line.startswith("PROOF "):
            reason = line.split(" ", 3)[3]
            assert len(reason) <= 180 and all(32 <= ord(c) < 127 for c in reason), line
