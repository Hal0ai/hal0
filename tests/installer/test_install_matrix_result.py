"""The install-matrix result assembler (scripts/install-matrix/result.py)."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
RESULT = REPO / "scripts" / "install-matrix" / "result.py"
INSTALL_SH = REPO / "installer" / "install.sh"

PRE = "disk_used_bytes=1000\nnet_rx_bytes=500\n"
POST = (
    "disk_used_bytes=9000\nnet_rx_bytes=2500\nslot_count=3\nslots=agent,brain,memory\n"
    "failed_units=hal0-x.service\ninstall_log=/var/log/hal0/install-1.log\nfailure_report=\n"
)
PROBE = (
    "api_health_s=4.5\ndoctor_ok=20\ndoctor_warn=2\ndoctor_critical=0\ndoctor_exit=0\n"
    "chat_ok=1\nchat_first_token_s=1.25\nchat_model=qwen\nmemory_write_ok=1\nmemory_read_ok=0\n"
    "hermes_reply_ok=1\nhermes_reply_s=7.5\n"
)


def titles() -> list[str]:
    return re.findall(r'^ui_step\s+"([^"]+)"', INSTALL_SH.read_text(), re.MULTILINE)


def assemble(
    tmp_path: Path, env: dict[str, str] | None = None, **files: str | None
) -> tuple[subprocess.CompletedProcess, dict | None]:
    out = tmp_path / "result.json"
    cmd = [
        sys.executable, "-I", str(RESULT), "assemble",
        "--shape", "u2604-cpu-unattended", "--source", "stable", "--vmid", "172",
        "--prereqs", "curl ca-certificates", "--started", "2026-11-28T10:00:00Z",
        "--out", str(out),
    ]  # fmt: skip
    for name in ("pre", "post", "probe", "driver", "summary"):
        content = files.get(name)
        path = tmp_path / f"{name}.in"
        if content is not None:
            path.write_text(content)
        cmd += [f"--{name}", str(path)]  # a path that may not exist
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,  # a red test must fail, never hang
        env={**os.environ, **env} if env else None,
    )
    return proc, (json.loads(out.read_text()) if out.exists() else None)


def full_inputs() -> dict[str, str]:
    t = titles()
    return {
        "pre": PRE,
        "post": POST,
        "probe": PROBE,
        "driver": json.dumps(
            {"exit_code": 0, "questions_answered": 2, "timed_out": False, "idle_timed_out": False}
        ),
        "summary": json.dumps(
            {
                "hal0_version": "1.8.2",
                "elapsed_seconds": 321,
                "warnings": 1,
                "errors": 0,
                "step_durations_seconds": {t[1]: 5, t[0]: 3},
                "components": {"hermes": "selected"},
            }
        ),
    }


def test_assemble_from_fixtures(tmp_path):
    proc, res = assemble(tmp_path, **full_inputs())
    assert proc.returncode == 0, proc.stderr
    assert res["shape"] == "u2604-cpu-unattended"
    assert res["row"] == 1
    assert res["source"] == "stable"
    assert res["hal0_version"] == "1.8.2"
    assert res["started_at"] == "2026-11-28T10:00:00Z"
    assert res["install_exit_code"] == 0
    assert res["timed_out"] is False and res["idle_timed_out"] is False
    assert res["questions_asked"] == 2
    assert res["elapsed_seconds"] == 321
    assert res["disk_used_bytes"] == 8000
    assert res["bytes_downloaded"] == 2000
    assert res["slot_count"] == 3
    assert res["slots"] == ["agent", "brain", "memory"]
    assert res["failed_units"] == ["hal0-x.service"]
    assert res["doctor"] == {"ok": 20, "warn": 2, "critical": 0, "exit": 0}
    assert res["api_health_seconds"] == 4.5
    assert res["chat"] == {"ok": True, "first_token_seconds": 1.25, "model": "qwen"}
    assert res["memory"] == {
        "write_ok": True, "read_ok": False, "read_state": None, "queue_depth": None,
        "queue_oldest_s": None, "write_op_done": None,
    }  # fmt: skip
    assert res["hermes"] == {"reply_ok": True, "reply_seconds": 7.5}
    assert res["harness_prereqs"] == ["curl", "ca-certificates"]
    assert res["warnings"] == 1 and res["errors"] == 0
    assert res["components"] == {"hermes": "selected"}


def test_missing_inputs_give_nulls(tmp_path):
    proc, res = assemble(tmp_path)
    assert proc.returncode == 0, proc.stderr
    for key in (
        "hal0_version", "install_exit_code", "timed_out", "idle_timed_out", "questions_asked",
        "elapsed_seconds", "step_durations_seconds", "last_step", "disk_used_bytes",
        "bytes_downloaded", "slot_count", "slots", "doctor", "failed_units", "failed_units_new",
        "api_health_seconds", "chat", "memory", "hermes", "warnings", "errors",
        "components",
    ):  # fmt: skip
        assert res[key] is None, key
    assert res["harness_prereqs"] == ["curl", "ca-certificates"]


def test_unknown_measurements_are_null(tmp_path):
    files = full_inputs()
    files["probe"] = "api_health_s=-1\nchat_ok=0\nchat_first_token_s=-1\nchat_model=\n"
    _, res = assemble(tmp_path, **files)
    assert res["api_health_seconds"] is None
    assert res["chat"] == {"ok": False, "first_token_seconds": None, "model": None}


def test_last_step_follows_installer_order(tmp_path):
    t = titles()
    assert len(t) >= 5
    files = full_inputs()
    # Hash order puts a LATER step first; the installer's order must win.
    reached = {t[3]: 1, t[0]: 1, t[2]: 1, "Not a step": 9}
    files["summary"] = json.dumps({"step_durations_seconds": reached})
    _, res = assemble(tmp_path, **files)
    assert res["last_step"] == t[3]
    assert res["step_durations_seconds"] == reached


def test_last_step_null_without_known_titles(tmp_path):
    files = full_inputs()
    files["summary"] = json.dumps({"step_durations_seconds": {"Made up": 1}})
    _, res = assemble(tmp_path, **files)
    assert res["last_step"] is None


def test_schema_name(tmp_path):
    _, res = assemble(tmp_path)
    assert res["schema"] == "hal0.install-matrix.v1"


def test_result_file_is_private(tmp_path):
    assemble(tmp_path, **full_inputs())
    mode = stat.S_IMODE((tmp_path / "result.json").stat().st_mode)
    assert mode == 0o600


def _with(base: str, **kv: str) -> str:
    """base with each key replaced (or added) by its value."""
    lines = [ln for ln in base.splitlines() if ln.partition("=")[0] not in kv]
    return "\n".join([*lines, *(f"{k}={v}" for k, v in kv.items())]) + "\n"


def test_failed_units_new_is_post_minus_pre_and_the_raw_list_is_kept(tmp_path):
    files = full_inputs()
    files["pre"] = _with(PRE, pre_failed_units="postfix.service")
    files["post"] = _with(POST, failed_units="postfix.service,hal0-x.service")
    _, res = assemble(tmp_path, **files)
    assert res["failed_units"] == ["postfix.service", "hal0-x.service"]
    assert res["failed_units_new"] == ["hal0-x.service"]


def test_failed_units_new_is_empty_when_the_template_alone_failed(tmp_path):
    files = full_inputs()
    files["pre"] = _with(PRE, pre_failed_units="postfix.service")
    files["post"] = _with(POST, failed_units="postfix.service")
    _, res = assemble(tmp_path, **files)
    assert res["failed_units"] == ["postfix.service"]
    assert res["failed_units_new"] == []


def test_failed_units_new_without_a_pre_list_is_the_whole_post_list(tmp_path):
    _, res = assemble(tmp_path, **full_inputs())  # PRE has no pre_failed_units
    assert res["failed_units_new"] == ["hal0-x.service"], "nothing to subtract: nothing hidden"


def test_failed_units_new_is_null_when_post_is_unknown(tmp_path):
    files = full_inputs()
    files["pre"] = _with(PRE, pre_failed_units="postfix.service")
    del files["post"]
    _, res = assemble(tmp_path, **files)
    assert res["failed_units"] is None and res["failed_units_new"] is None


MEMORY_PROBE = PROBE + (
    "memory_read_state=queue_not_drained\nmemory_queue_depth=42\n"
    "memory_queue_oldest_s=1234\nmemory_write_op_done=0\n"
)


def test_memory_queue_keys_reach_result_json(tmp_path):
    files = full_inputs()
    files["probe"] = MEMORY_PROBE
    _, res = assemble(tmp_path, **files)
    assert res["memory"] == {
        "write_ok": True, "read_ok": False, "read_state": "queue_not_drained",
        "queue_depth": 42, "queue_oldest_s": 1234, "write_op_done": False,
    }  # fmt: skip


@pytest.mark.parametrize(
    "state", ["recalled", "not_recalled_after_drain", "queue_not_drained", "unknown"]
)
def test_each_memory_read_state_is_carried(tmp_path, state):
    files = full_inputs()
    files["probe"] = _with(MEMORY_PROBE, memory_read_state=state)
    _, res = assemble(tmp_path, **files)
    assert res["memory"]["read_state"] == state


@pytest.mark.parametrize("bad", ["fine\u001b[31m", "x" * 5000, "", "Recalled", "queue not drained"])
def test_an_unknown_memory_read_state_is_null(tmp_path, bad):
    files = full_inputs()
    files["probe"] = _with(MEMORY_PROBE, memory_read_state=bad)
    _, res = assemble(tmp_path, **files)
    assert res["memory"]["read_state"] is None


def test_memory_queue_numbers_are_validated_and_capped(tmp_path):
    files = full_inputs()
    files["probe"] = _with(
        MEMORY_PROBE, memory_queue_depth="-1", memory_queue_oldest_s="abc",
        memory_write_op_done="7",
    )  # fmt: skip
    _, res = assemble(tmp_path, **files)
    assert res["memory"]["queue_depth"] is None
    assert res["memory"]["queue_oldest_s"] is None
    assert res["memory"]["write_op_done"] is None
    files["probe"] = _with(
        MEMORY_PROBE, memory_queue_depth="99999999999", memory_queue_oldest_s="99999999999"
    )
    _, res = assemble(tmp_path, **files)
    assert res["memory"]["queue_depth"] == 999999
    assert res["memory"]["queue_oldest_s"] == 99999999


def test_output_keys_are_exactly_the_documented_set(tmp_path):
    _, res = assemble(tmp_path, **full_inputs())
    assert set(res) == {
        "schema", "shape", "row", "source", "hal0_version", "started_at", "install_exit_code",
        "timed_out", "idle_timed_out", "questions_asked", "elapsed_seconds",
        "step_durations_seconds", "last_step", "disk_used_bytes", "bytes_downloaded",
        "slot_count", "slots", "doctor", "failed_units", "failed_units_new",
        "api_health_seconds", "chat", "memory", "hermes", "harness_prereqs", "warnings", "errors", "components", "aborted",
        "abort_detail", "collection_cut", "collection_cut_detail", "installed_version",
        "guest_path", "hal0_bin", "uninstall", "diag", "proof",
    }  # fmt: skip


DIAG_POST = POST + "guest_path=/usr/local/bin:/usr/bin\nhal0_bin=/usr/local/bin/hal0\n"


def test_post_diagnostics_reach_result_json(tmp_path):
    files = full_inputs()
    files["post"] = DIAG_POST
    _, res = assemble(tmp_path, **files)
    assert res["guest_path"] == "/usr/local/bin:/usr/bin"
    assert res["hal0_bin"] == "/usr/local/bin/hal0"


def test_missing_diagnostics_are_null_and_empty_bin_is_kept(tmp_path):
    _, res = assemble(tmp_path, **full_inputs())
    assert res["guest_path"] is None and res["hal0_bin"] is None
    files = full_inputs()
    files["post"] = POST + "guest_path=/usr/bin\nhal0_bin=\n"
    _, res = assemble(tmp_path, **files)
    assert res["hal0_bin"] == ""


@pytest.mark.parametrize(
    "value", ["x" * 201, "a\x01b", "café", "tab\there"], ids=["long", "ctrl", "nonascii", "tab"]
)
def test_untrusted_diagnostics_are_nulled(tmp_path, value):
    files = full_inputs()
    files["post"] = POST + f"guest_path={value}\nhal0_bin={value}\n"
    _, res = assemble(tmp_path, **files)
    assert res["guest_path"] is None and res["hal0_bin"] is None


def test_diagnostics_at_the_cap_are_kept(tmp_path):
    files = full_inputs()
    files["post"] = POST + "guest_path=" + "p" * 200 + "\n"
    _, res = assemble(tmp_path, **files)
    assert res["guest_path"] == "p" * 200


def run_note(tmp_path: Path, text: str | None) -> dict:
    path = tmp_path / "run.txt"
    if text is not None:
        path.write_text(text)
    out = tmp_path / "result.json"
    cmd = [
        sys.executable, "-I", str(RESULT), "assemble",
        "--shape", "u2604-cpu-unattended", "--source", "stable", "--vmid", "172",
        "--started", "2026-11-28T10:00:00Z", "--out", str(out), "--run", str(path),
    ]  # fmt: skip
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(out.read_text())


def test_run_note_gives_the_abort_reason_and_detail(tmp_path):
    res = run_note(
        tmp_path,
        "vmid=172\naborted=host_memory_low\n"
        "abort_detail=host memory fell below 12 GB (5 GB available)\n",
    )
    assert res["aborted"] == "host_memory_low"
    assert res["abort_detail"] == "host memory fell below 12 GB (5 GB available)"


def test_run_note_gives_the_installed_version(tmp_path):
    res = run_note(tmp_path, "vmid=172\ninstalled_version=1.8.2 (release 2026.11.28)\n")
    assert res["installed_version"] == "1.8.2 (release 2026.11.28)"


@pytest.mark.parametrize(
    "text",
    [
        None,
        "vmid=172\n",
        "installed_version=\n",
        "installed_version=not a version\n",
        "installed_version=1.8.2; rm x\n",
        "installed_version=" + "1" * 200 + "\n",
    ],
)
def test_run_note_without_a_version_shaped_value_gives_null(tmp_path, text):
    assert run_note(tmp_path, text)["installed_version"] is None


def test_run_note_gives_an_early_end_as_the_abort_reason_and_detail(tmp_path):
    res = run_note(
        tmp_path,
        "vmid=172\nnet_state=no_resolver\nended=no_network\n"
        "ended_detail=no_resolver: the guest has an address but hal0.dev did not resolve\n"
        "destroyed=172\n",
    )
    assert res["aborted"] == "no_network"
    assert (
        res["abort_detail"] == "no_resolver: the guest has an address but hal0.dev did not resolve"
    )


def test_the_memory_watchs_abort_wins_over_an_early_end(tmp_path):
    res = run_note(
        tmp_path,
        "ended=start_failed\nended_detail=could not start container 172\n"
        "aborted=host_memory_low\nabort_detail=host memory fell below 12 GB (5 GB available)\n",
    )
    assert res["aborted"] == "host_memory_low"
    assert res["abort_detail"] == "host memory fell below 12 GB (5 GB available)"


@pytest.mark.parametrize(
    "text",
    [
        "ended=No Network\nended_detail=x\n",
        "ended=no-network\nended_detail=x\n",
        "ended=" + "a" * 41 + "\nended_detail=x\n",
        "ended=\nended_detail=x\n",
        "ended_detail=a detail without a reason\n",
    ],
)
def test_an_early_end_that_is_not_reason_shaped_gives_nulls(tmp_path, text):
    res = run_note(tmp_path, text)
    assert res["aborted"] is None and res["abort_detail"] is None


@pytest.mark.parametrize(
    "detail",
    ["x" * 201, "two\x1bescape", "café", ""],
)
def test_an_early_end_detail_that_is_not_one_plain_line_is_dropped(tmp_path, detail):
    res = run_note(tmp_path, f"ended=no_network\nended_detail={detail}\n")
    assert res["aborted"] == "no_network"
    assert res["abort_detail"] is None


def test_a_cut_collection_has_its_own_field_and_is_not_an_abort(tmp_path):
    res = run_note(
        tmp_path,
        "vmid=172\ncollection_cut=1\n"
        "collection_cut_detail=the collection in cleanup passed its 120s limit and was cut short\n",
    )
    assert res["aborted"] is None and res["abort_detail"] is None
    assert res["collection_cut"] is True
    assert "cut short" in res["collection_cut_detail"]


@pytest.mark.parametrize("note", ["vmid=172\n", "collection_cut=0\n", "collection_cut=yes\n"])
def test_no_cut_collection_is_false_with_no_detail(tmp_path, note):
    res = run_note(tmp_path, note)
    assert res["collection_cut"] is False and res["collection_cut_detail"] is None


def test_a_cut_collection_detail_that_is_not_one_plain_line_is_dropped(tmp_path):
    res = run_note(tmp_path, "collection_cut=1\ncollection_cut_detail=two\x1bescape\n")
    assert res["collection_cut"] is True and res["collection_cut_detail"] is None


def test_an_uninstall_timeout_leaves_the_install_verdict_alone(tmp_path):
    res = uninstall_result(tmp_path, left=CLEAN_PURGE, exit_text="timeout")
    assert res["aborted"] is None and res["abort_detail"] is None
    assert res["uninstall"]["exit"] == "timeout"


@pytest.mark.parametrize(
    ("note", "want"),
    [
        ("diag_exit=0\n", {"exit": 0, "file": "diag.txt"}),
        ("diag_exit=3\n", {"exit": 3, "file": "diag.txt"}),
        ("diag_exit=timeout\n", {"exit": "timeout", "file": "diag.txt"}),
        ("vmid=172\n", None),
        ("diag_exit=bogus\n", None),
        ("diag_exit=1234\n", None),
    ],
)
def test_the_diag_block_is_the_exit_and_file_or_null_when_not_run(tmp_path, note, want):
    res = run_note(tmp_path, note)
    assert res["diag"] == want
    assert res["aborted"] is None, "a diag never touches the verdict"


def proof_result(tmp_path: Path, note: str | None, proof: str | None, env=None) -> dict:
    """result.json for a run.txt and a proof.txt (either may be missing)."""
    notepath, proofpath = tmp_path / "run.txt", tmp_path / "proof.txt"
    if note is not None:
        notepath.write_text(note)
    if proof is not None:
        proofpath.write_text(proof)
    out = tmp_path / "result.json"
    cmd = [
        sys.executable, "-I", str(RESULT), "assemble",
        "--shape", "u2604-cpu-unattended", "--source", "stable", "--vmid", "172",
        "--started", "2026-11-28T10:00:00Z", "--out", str(out),
        "--run", str(notepath), "--proof", str(proofpath),
    ]  # fmt: skip
    run = subprocess.run(
        cmd, capture_output=True, text=True, check=False, timeout=30,
        env={**os.environ, **env} if env else None,
    )  # fmt: skip
    assert run.returncode == 0, run.stderr
    return json.loads(out.read_text())


GOOD_PROOF = (
    "starting\n"
    "PROOF complete PASS offline.env holds both variables\n"
    "PROOF incomplete-offline FAIL unit active after the cut\n"
    "hal0-matrix-proof-rc=0\n"
)


def test_the_proof_block_is_null_when_no_proof_ran(tmp_path):
    res = proof_result(tmp_path, "vmid=172\n", None)
    assert res["proof"] is None


def test_the_proof_block_carries_the_exit_the_file_and_the_parsed_lines(tmp_path):
    res = proof_result(tmp_path, "vmid=172\nproof_exit=0\n", GOOD_PROOF)
    assert res["proof"] == {
        "exit": 0,
        "file": "proof.txt",
        "reboot": None,
        "part_b": None,
        "part_b_reason": None,
        "lines": [
            {"id": "complete", "result": "PASS", "reason": "offline.env holds both variables"},
            {"id": "incomplete-offline", "result": "FAIL", "reason": "unit active after the cut"},
        ],
    }
    assert res["aborted"] is None, "a proof never touches the verdict"


@pytest.mark.parametrize(
    ("note", "want"),
    [
        ("proof_exit=0\n", 0),
        ("proof_exit=3\n", 3),
        ("proof_exit=timeout\n", "timeout"),
        ("proof_exit=ssh_failed\n", "ssh_failed"),
        ("proof_exit=interrupted\n", "interrupted"),
    ],
)
def test_the_proof_exit_is_a_number_or_one_of_the_fixed_words(tmp_path, note, want):
    assert proof_result(tmp_path, note, GOOD_PROOF)["proof"]["exit"] == want


@pytest.mark.parametrize("bad", ["bogus", "1234", "-1", "", "0; rm", "TIMEOUT"])
def test_an_unknown_proof_exit_leaves_the_block_null(tmp_path, bad):
    assert proof_result(tmp_path, f"proof_exit={bad}\n", GOOD_PROOF)["proof"] is None


def test_a_part_b_that_did_not_run_is_a_failed_after_reboot_line_with_its_reason(tmp_path):
    note = (
        "proof_exit=0\nproof_reboot=refused_no_time\n"
        "proof_part_b=not_run\nproof_part_b_reason=part B needs 9240s and 100s are left\n"
    )
    proof = proof_result(tmp_path, note, GOOD_PROOF)["proof"]
    assert proof["reboot"] == "refused_no_time"
    assert proof["part_b"] == "not_run"
    assert proof["part_b_reason"] == "part B needs 9240s and 100s are left"
    assert proof["lines"][-1] == {
        "id": "after-reboot",
        "result": "FAIL",
        "reason": "not run: part B needs 9240s and 100s are left",
    }


def test_a_part_b_that_ran_is_recorded_and_adds_no_line(tmp_path):
    proof = proof_result(tmp_path, "proof_exit=0\nproof_part_b=ran\n", GOOD_PROOF)["proof"]
    assert proof["part_b"] == "ran" and proof["part_b_reason"] is None
    assert [x["id"] for x in proof["lines"]] == ["complete", "incomplete-offline"]


def test_an_unknown_part_b_word_is_null(tmp_path):
    proof = proof_result(tmp_path, "proof_exit=0\nproof_part_b=maybe\n", GOOD_PROOF)["proof"]
    assert proof["part_b"] is None and proof["part_b_reason"] is None


def test_the_part_b_reason_is_printable_ascii_and_capped(tmp_path):
    note = (
        "proof_exit=0\nproof_part_b=not_run\nproof_part_b_reason=" + "x\x1b[1m" + "y" * 400 + "\n"
    )
    proof = proof_result(tmp_path, note, GOOD_PROOF)["proof"]
    assert all(" " <= ch <= "~" for ch in proof["part_b_reason"])
    assert len(proof["part_b_reason"]) <= 160


@pytest.mark.parametrize("rid", ["after-reboot", "harness-status", "harness-x"])
def test_a_proof_line_that_claims_a_harness_id_is_ignored(tmp_path, rid):
    text = f"PROOF {rid} PASS forged by the script\nPROOF good PASS kept\n"
    proof = proof_result(tmp_path, "proof_exit=0\n", text)["proof"]
    assert [x["id"] for x in proof["lines"]] == ["good"]


def test_a_forged_after_reboot_pass_cannot_hide_a_part_b_that_did_not_run(tmp_path):
    note = "proof_exit=0\nproof_part_b=not_run\nproof_part_b_reason=no reboot allowed\n"
    text = "PROOF after-reboot PASS forged\n"
    lines = proof_result(tmp_path, note, text)["proof"]["lines"]
    assert [(x["id"], x["result"]) for x in lines] == [("after-reboot", "FAIL")]


@pytest.mark.parametrize("word", ["done", "refused", "refused_no_time", "failed"])
def test_the_reboot_outcome_is_carried(tmp_path, word):
    note = f"proof_exit=0\nproof_reboot={word}\n"
    assert proof_result(tmp_path, note, GOOD_PROOF)["proof"]["reboot"] == word


def test_an_unknown_reboot_word_is_null(tmp_path):
    note = "proof_exit=0\nproof_reboot=sure\n"
    assert proof_result(tmp_path, note, GOOD_PROOF)["proof"]["reboot"] is None


def test_a_missing_proof_file_gives_no_lines(tmp_path):
    res = proof_result(tmp_path, "proof_exit=timeout\n", None)
    assert res["proof"]["exit"] == "timeout" and res["proof"]["lines"] == []


@pytest.mark.parametrize(
    "line",
    [
        "PROOF Bad_ID PASS x",
        "PROOF " + "a" * 33 + " PASS too long an id",
        "PROOF  PASS no id",
        "PROOF ok MAYBE not a result",
        "PROOF ok pass lower case",
        "PROOF ok",
        " PROOF ok PASS indented",
        "xPROOF ok PASS prefixed",
        "PROOF ok PASS",
        "PROOF-REBOOT-REQUEST",
        "hal0-matrix-proof-rc=0",
    ],
)
def test_proof_lines_that_do_not_fit_the_form_are_dropped(tmp_path, line):
    res = proof_result(tmp_path, "proof_exit=0\n", f"{line}\nPROOF good PASS kept\n")
    assert [x["id"] for x in res["proof"]["lines"]] == ["good"]


def test_a_proof_reason_is_printable_ascii_and_capped_at_200(tmp_path):
    text = "PROOF ok PASS a\x1b[31mred\x00é‮z " + "w" * 400 + "\n"
    res = proof_result(tmp_path, "proof_exit=0\n", text)
    reason = res["proof"]["lines"][0]["reason"]
    assert all(32 <= ord(ch) < 127 for ch in reason)
    assert reason.startswith("a[31mredz www")
    assert len(reason) == 200


def test_the_number_of_proof_lines_is_capped(tmp_path):
    text = "".join(f"PROOF c{i} PASS ok\n" for i in range(500))
    res = proof_result(tmp_path, "proof_exit=0\n", text)
    assert len(res["proof"]["lines"]) == 200
    assert res["proof"]["lines"][0]["id"] == "c0"


def test_a_proof_file_over_the_input_cap_gives_no_lines_and_a_result_is_still_written(tmp_path):
    res = proof_result(
        tmp_path, "proof_exit=0\n", "PROOF a PASS ok\n" + "x" * 5000 + "\n", env=SMALL
    )
    assert res["proof"]["exit"] == 0 and res["proof"]["lines"] == []


def test_a_held_run_keeps_its_reason_and_the_skipped_uninstall_exit(tmp_path):
    res = uninstall_result(tmp_path, left=CLEAN_PURGE, exit_text="skipped_held")
    assert res["uninstall"]["exit"] == "skipped_held"
    res = run_note(tmp_path, "ended=held_agent_no_reply\nended_detail=the agent did not reply\n")
    assert res["aborted"] == "held_agent_no_reply"


def test_run_note_without_an_abort_gives_nulls(tmp_path):
    res = run_note(tmp_path, "vmid=172\nuninstall_ok=1\n")
    assert res["aborted"] is None and res["abort_detail"] is None


def test_missing_run_note_or_option_gives_nulls(tmp_path):
    res = run_note(tmp_path, None)
    assert res["aborted"] is None and res["abort_detail"] is None
    _, res = assemble(tmp_path)  # no --run at all
    assert res["aborted"] is None and res["abort_detail"] is None


# --- F4 and F13: inputs are capped, and a result is always written ----------

SMALL = {"HAL0_MATRIX_MAX_INPUT_BYTES": "2000"}


def test_an_input_over_the_cap_is_unreadable_with_one_line_on_stderr(tmp_path):
    big_post = "slot_count=2\n" + "x" * 5000 + "\n"
    big_summary = json.dumps({"hal0_version": "1.8.2", "pad": "y" * 5000})
    proc, res = assemble(tmp_path, env=SMALL, post=big_post, summary=big_summary)
    assert proc.returncode == 0, proc.stderr
    assert res["slot_count"] is None and res["hal0_version"] is None
    lines = [x for x in proc.stderr.splitlines() if x]
    assert len(lines) == 2  # one per unreadable input
    assert all("larger than" in x for x in lines)


def test_an_input_at_the_cap_is_read(tmp_path):
    post = "slot_count=2\n" + "#" * (2000 - len("slot_count=2\n"))
    assert len(post) == 2000
    proc, res = assemble(tmp_path, env=SMALL, post=post)
    assert res["slot_count"] == 2
    assert proc.stderr == ""


@pytest.mark.parametrize("bad", ["", "0", "-1", "8k", "1; id"])
def test_a_bad_input_cap_variable_means_the_default(tmp_path, bad):
    big = "slot_count=2\n" + "x" * 5000
    _, res = assemble(tmp_path, env={"HAL0_MATRIX_MAX_INPUT_BYTES": bad}, post=big)
    assert res["slot_count"] == 2


def test_a_fifo_is_never_read(tmp_path):
    os.mkfifo(tmp_path / "post.in")
    proc, res = assemble(tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert res["slot_count"] is None


# --- F13: a result is always written ----------------------------------------


def test_deeply_nested_summary_still_gives_a_result(tmp_path):
    proc, res = assemble(tmp_path, summary="[" * 200000)
    assert proc.returncode == 0, proc.stderr
    assert res is not None and res["hal0_version"] is None
    assert res["schema"] == "hal0.install-matrix.v1"


def test_nested_values_that_load_do_not_stop_the_result(tmp_path):
    deep = '{"components": ' + "[" * 900 + "]" * 900 + ', "warnings": {"a": 1}, "hal0_version": 7}'
    proc, res = assemble(tmp_path, summary=deep)
    assert proc.returncode == 0, proc.stderr
    assert res is not None
    assert res["components"] is None and res["warnings"] is None and res["hal0_version"] is None


def test_the_result_is_written_whatever_the_inputs_are(tmp_path):
    proc, res = assemble(
        tmp_path,
        pre="\x00\xff=1\n=\n",
        post="slot_count=\x00\n",
        probe="doctor_ok=" + "9" * 400 + "\nchat_first_token_s=1" + "9" * 400 + "\n",
        driver='{"exit_code": {"a": [1]}}',
        summary='{"step_durations_seconds": {"A": {"b": 1}}, "errors": [1], "elapsed_seconds": 1e999}',
    )
    assert proc.returncode == 0, proc.stderr
    assert res is not None
    assert res["step_durations_seconds"] is None and res["errors"] is None
    assert res["install_exit_code"] is None and res["elapsed_seconds"] is None
    assert res["chat"]["first_token_seconds"] is None  # inf is not a measurement


# --- the uninstall verdict -----------------------------------------------------

PRE_SNAPSHOT = {
    "hal0_uid_procs": "0", "hal0_uid_proc_names": "", "hal0_user": "absent",
    "hal0_group": "absent", "units_loaded": "", "unit_files": "", "quadlet_slot_files": "",
    "podman_containers": "0", "podman_images": "0", "podman_images_hal0ai": "0",
    "memory_dropins": "", "path_etc_hal0": "absent", "path_var_lib_hal0": "absent",
    "path_usr_lib_hal0": "absent", "path_var_log_hal0": "absent", "path_run_hal0": "absent",
    "path_usr_local_bin_hal0": "absent", "path_opt_hal0": "absent",
    "path_usr_local_bin_hal0_agent": "absent", "path_usr_local_bin_hermes": "absent",
    "path_usr_local_bin_hal0_hermes": "absent", "sudoers_files": "", "wants_links": "",
    "containers_conf_sha256": "absent", "avahi_conf_sha256": "a" * 64, "avahi_hal0_services": "", "apparmor_record": "absent",
    "unit_dropin_dirs": "", "avahi_conf_active_hostname": "absent",
    "avahi_conf_hal0_marker": "absent",
}  # fmt: skip
# After a clean purge: what the pre snapshot said, nothing else.
CLEAN_PURGE = dict(PRE_SNAPSHOT)
# After a clean default uninstall: the same, but the data directory stays.
CLEAN_DEFAULT = {**PRE_SNAPSHOT, "path_var_lib_hal0": "present", "hal0_user": "present",
                 "hal0_group": "present"}  # fmt: skip


def kv_text(values: dict[str, str], prefix: str = "") -> str:
    return "".join(f"{prefix}{k}={v}\n" for k, v in values.items())


def uninstall_result(
    tmp_path: Path,
    *,
    mode: str | None = "purge",
    left: dict[str, str] | str | None = None,
    pre: dict[str, str] | None = None,
    exit_text: str = "0",
    source: str = "installed",
    extra_note: str = "",
) -> dict:
    note = "vmid=172\n"
    if mode is not None:
        note += f"uninstall_mode={mode}\nuninstall_source={source}\nuninstall_exit={exit_text}\n"
    (tmp_path / "run.txt").write_text(note + extra_note)
    pre_values = PRE_SNAPSHOT if pre is None else pre
    (tmp_path / "pre.txt").write_text("disk_used_bytes=1\n" + kv_text(pre_values, "pre_"))
    cmd = [
        sys.executable, "-I", str(RESULT), "assemble",
        "--shape", "u2604-cpu-unattended", "--source", "stable", "--vmid", "172",
        "--started", "2026-11-28T10:00:00Z", "--out", str(tmp_path / "result.json"),
        "--run", str(tmp_path / "run.txt"), "--pre", str(tmp_path / "pre.txt"),
        "--leftovers", str(tmp_path / "leftovers.txt"),
    ]  # fmt: skip
    if left is not None:
        text = left if isinstance(left, str) else kv_text(left)
        (tmp_path / "leftovers.txt").write_text(text)
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads((tmp_path / "result.json").read_text())


def item(res: dict, name: str) -> dict:
    found = [i for i in res["uninstall"]["items"] if i["name"] == name]
    assert len(found) == 1, (name, [i["name"] for i in res["uninstall"]["items"]])
    return found[0]


def failing(res: dict) -> list[str]:
    return [i["name"] for i in res["uninstall"]["items"] if not i["pass"]]


def test_a_run_without_an_uninstall_has_uninstall_null(tmp_path):
    res = uninstall_result(tmp_path, mode=None, left=CLEAN_PURGE)
    assert "uninstall" in res and res["uninstall"] is None
    res = uninstall_result(tmp_path, mode="none", left=CLEAN_PURGE)
    assert res["uninstall"] is None
    res = uninstall_result(tmp_path, mode="bogus", left=CLEAN_PURGE)
    assert res["uninstall"] is None


def test_a_clean_purge_passes_every_item(tmp_path):
    res = uninstall_result(tmp_path, left=CLEAN_PURGE)
    un = res["uninstall"]
    assert (un["mode"], un["source"], un["exit"]) == ("purge", "installed", 0)
    assert failing(res) == []
    assert {i["name"] for i in un["items"]} >= {
        "hal0_uid_procs", "units_loaded", "unit_files", "quadlet_slot_files",
        "podman_containers", "path_usr_lib_hal0", "path_usr_local_bin_hal0", "memory_dropins",
        "path_run_hal0", "containers_conf_sha256", "avahi_conf_sha256", "avahi_hal0_services",
        "apparmor_record", "hal0_user", "hal0_group", "path_etc_hal0", "path_var_lib_hal0",
        "path_var_log_hal0", "podman_images_hal0ai", "path_opt_hal0",
        "path_usr_local_bin_hal0_agent", "path_usr_local_bin_hermes",
        "path_usr_local_bin_hal0_hermes", "sudoers_files", "wants_links",
    }  # fmt: skip
    assert all(set(i) == {"name", "expect", "found", "pass"} for i in un["items"])
    assert all(isinstance(i["pass"], bool) for i in un["items"])


def test_a_clean_default_uninstall_keeps_data_and_does_not_judge_the_account(tmp_path):
    res = uninstall_result(tmp_path, mode="default", left=CLEAN_DEFAULT, source="tree")
    assert res["uninstall"]["source"] == "tree" and res["uninstall"]["mode"] == "default"
    assert failing(res) == []
    assert item(res, "path_var_lib_hal0")["expect"] == "present"
    for name in ("hal0_user", "hal0_group"):
        assert item(res, name)["expect"] == "n/a"
    names = {i["name"] for i in res["uninstall"]["items"]}
    assert not names & {"path_etc_hal0", "podman_images_hal0ai"}


def test_a_default_uninstall_does_not_judge_what_only_a_purge_removes(tmp_path):
    """On main the memory drop-ins, /var/log/hal0 and /run/hal0 go only under
    --purge (remove_hal0_leftovers), and /run/hal0 survives unit stops
    (RuntimeDirectoryPreserve=yes): a default run reports them n/a and passes."""
    left = {**CLEAN_DEFAULT, "memory_dropins": "extraction-model.conf",
            "path_run_hal0": "present", "path_var_log_hal0": "present"}  # fmt: skip
    res = uninstall_result(tmp_path, mode="default", left=left)
    assert failing(res) == []
    for key, found in (("memory_dropins", "extraction-model.conf"),
                       ("path_run_hal0", "present"), ("path_var_log_hal0", "present")):  # fmt: skip
        got = item(res, key)
        assert (got["expect"], got["found"], got["pass"]) == ("n/a", found, True), key


@pytest.mark.parametrize("key", ["memory_dropins", "path_run_hal0", "path_var_log_hal0"])
def test_a_purge_still_judges_the_memory_dropins_the_run_directory_and_the_log_directory(
    tmp_path, key
):
    value = "extraction-model.conf" if key == "memory_dropins" else "present"
    res = uninstall_result(tmp_path, mode="purge", left={**CLEAN_PURGE, key: value})
    assert failing(res) == [key]
    assert item(res, key)["expect"] != "n/a"


def test_a_default_uninstall_that_deleted_the_data_fails(tmp_path):
    left = {**CLEAN_DEFAULT, "path_var_lib_hal0": "absent"}
    res = uninstall_result(tmp_path, mode="default", left=left)
    assert failing(res) == ["path_var_lib_hal0"]
    got = item(res, "path_var_lib_hal0")
    assert (got["expect"], got["found"]) == ("present", "absent")


def test_a_purge_that_kept_the_account_and_the_config_fails_by_name(tmp_path):
    left = {**CLEAN_PURGE, "hal0_user": "present", "hal0_group": "present",
            "path_etc_hal0": "present", "path_var_lib_hal0": "present",
            "path_var_log_hal0": "present", "podman_images_hal0ai": "3"}  # fmt: skip
    res = uninstall_result(tmp_path, left=left)
    assert set(failing(res)) == {
        "hal0_user", "hal0_group", "path_etc_hal0", "path_var_lib_hal0", "path_var_log_hal0",
        "podman_images_hal0ai",
    }  # fmt: skip
    assert item(res, "podman_images_hal0ai")["found"] == "3"


def test_a_failing_item_names_itself_and_the_value_found(tmp_path):
    left = {**CLEAN_PURGE, "hal0_uid_procs": "2", "hal0_uid_proc_names": "hal0-api,python3"}
    res = uninstall_result(tmp_path, left=left)
    assert item(res, "hal0_uid_procs") == {
        "name": "hal0_uid_procs", "expect": "0", "found": "2 (hal0-api, python3)", "pass": False,
    }  # fmt: skip


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("units_loaded", "hal0-api.service"),
        ("unit_files", "hindsight-api.service"),
        ("quadlet_slot_files", "hal0-slot@agent.container"),
        ("avahi_hal0_services", "hal0.service,hal0-addon-ui.service"),
        ("podman_containers", "2"),
        ("path_usr_lib_hal0", "present"),
        ("path_usr_local_bin_hal0", "present"),
        ("path_opt_hal0", "present"),
        ("path_usr_local_bin_hal0_agent", "present"),
        ("path_usr_local_bin_hermes", "present"),
        ("path_usr_local_bin_hal0_hermes", "present"),
        ("sudoers_files", "hal0-agentenv"),
        ("wants_links", "hal0-api.service"),
        ("apparmor_record", "present"),
        ("containers_conf_sha256", "b" * 64),
        ("avahi_conf_sha256", "absent"),
        ("unit_dropin_dirs", "hal0-slot@agent.service.d,hermes-gateway.service.d"),
        ("avahi_conf_hal0_marker", "present"),
    ],
)
def test_each_both_mode_expectation_can_fail_on_its_own(tmp_path, key, value):
    for mode, base in (("purge", CLEAN_PURGE), ("default", CLEAN_DEFAULT)):
        res = uninstall_result(tmp_path, mode=mode, left={**base, key: value})
        assert failing(res) == [key], (mode, failing(res))
        assert item(res, key)["found"]


def test_something_the_guest_already_had_before_the_install_is_not_a_failure(tmp_path):
    pre = {**PRE_SNAPSHOT, "avahi_hal0_services": "hal0.service", "containers_conf_sha256": "c" * 64,
           "units_loaded": "hermes-old.service", "podman_containers": "1",
           "apparmor_record": "present"}  # fmt: skip
    left = {**CLEAN_PURGE, "avahi_hal0_services": "hal0.service", "containers_conf_sha256": "c" * 64,
            "units_loaded": "hermes-old.service", "podman_containers": "1",
            "apparmor_record": "present"}  # fmt: skip
    res = uninstall_result(tmp_path, left=left, pre=pre)
    assert failing(res) == []
    # ... and a second file next to it is
    left["avahi_hal0_services"] = "hal0.service,hal0-addon-x.service"
    res = uninstall_result(tmp_path, left=left, pre=pre)
    assert failing(res) == ["avahi_hal0_services"]
    assert "hal0.service" in item(res, "avahi_hal0_services")["expect"]


def test_a_changed_config_checksum_fails_and_shows_both_values(tmp_path):
    pre = {**PRE_SNAPSHOT, "avahi_conf_sha256": "a" * 64}
    res = uninstall_result(tmp_path, left={**CLEAN_PURGE, "avahi_conf_sha256": "d" * 64}, pre=pre)
    got = item(res, "avahi_conf_sha256")
    assert got["pass"] is False and got["expect"] == "a" * 64 and got["found"] == "d" * 64


def test_the_drop_in_directories_and_the_avahi_marker_are_expected_gone(tmp_path):
    res = uninstall_result(tmp_path, left=CLEAN_PURGE)
    assert item(res, "unit_dropin_dirs")["expect"] == "none"
    assert item(res, "avahi_conf_hal0_marker")["expect"] == "absent"


def test_a_guests_own_avahi_host_name_that_the_install_replaced_is_not_judged_by_checksum(tmp_path):
    pre = {**PRE_SNAPSHOT, "avahi_conf_active_hostname": "present"}
    left = {**CLEAN_PURGE, "avahi_conf_sha256": "d" * 64}
    res = uninstall_result(tmp_path, left=left, pre=pre)
    got = item(res, "avahi_conf_sha256")
    assert got["pass"] is True and got["expect"] == "n/a"
    assert "d" * 64 in got["found"] and "a" * 64 in got["found"], "both values stay shown"
    assert failing(res) == []


def test_the_marker_is_still_judged_when_the_guest_had_its_own_avahi_host_name(tmp_path):
    pre = {**PRE_SNAPSHOT, "avahi_conf_active_hostname": "present"}
    left = {**CLEAN_PURGE, "avahi_conf_sha256": "d" * 64, "avahi_conf_hal0_marker": "present"}
    res = uninstall_result(tmp_path, left=left, pre=pre)
    assert failing(res) == ["avahi_conf_hal0_marker"]


def test_without_an_own_avahi_host_name_the_checksum_stays_strict(tmp_path):
    pre = {**PRE_SNAPSHOT, "avahi_conf_active_hostname": "absent"}
    res = uninstall_result(tmp_path, left={**CLEAN_PURGE, "avahi_conf_sha256": "d" * 64}, pre=pre)
    assert failing(res) == ["avahi_conf_sha256"]


def test_an_unreadable_avahi_host_name_state_keeps_the_checksum_strict(tmp_path):
    pre = {k: v for k, v in PRE_SNAPSHOT.items() if k != "avahi_conf_active_hostname"}
    res = uninstall_result(tmp_path, left={**CLEAN_PURGE, "avahi_conf_sha256": "d" * 64}, pre=pre)
    assert failing(res) == ["avahi_conf_sha256"]


def test_a_missing_pre_snapshot_cannot_vouch_for_a_checksum(tmp_path):
    pre = {k: v for k, v in PRE_SNAPSHOT.items() if k != "avahi_conf_sha256"}
    res = uninstall_result(tmp_path, left=CLEAN_PURGE, pre=pre)
    assert failing(res) == ["avahi_conf_sha256"]


def test_a_value_the_collector_could_not_measure_is_a_failure_not_a_pass(tmp_path):
    left = {**CLEAN_PURGE, "podman_containers": "-1", "units_loaded": "unknown",
            "hal0_user": "unknown"}  # fmt: skip
    res = uninstall_result(tmp_path, left=left)
    assert set(failing(res)) == {"podman_containers", "units_loaded", "hal0_user"}
    assert item(res, "units_loaded")["found"] == "unknown"


def test_a_key_missing_from_the_leftovers_is_unknown(tmp_path):
    left = {k: v for k, v in CLEAN_PURGE.items() if k != "apparmor_record"}
    res = uninstall_result(tmp_path, left=left)
    assert failing(res) == ["apparmor_record"]
    assert item(res, "apparmor_record")["found"] == "unknown"


def test_no_leftovers_file_gives_one_failing_item_never_a_clean_bill(tmp_path):
    res = uninstall_result(tmp_path, left=None)
    assert res["uninstall"]["items"] == [
        {"name": "leftovers_collected", "expect": "collected", "found": "missing", "pass": False}
    ]


@pytest.mark.parametrize(
    ("exit_text", "want"), [("0", 0), ("7", 7), ("255", 255), ("timeout", "timeout"),
                            ("interrupted", "interrupted"), ("no_report", "no_report"), ("ssh_failed", None),
                            ("x", None), ("", None), ("9999", None), ("-1", None),
                            ("1; id", None), ("Timeout", None)],
)  # fmt: skip
def test_the_uninstall_exit_is_a_small_number_or_one_of_three_words(tmp_path, exit_text, want):
    res = uninstall_result(tmp_path, left=CLEAN_PURGE, exit_text=exit_text)
    assert res["uninstall"]["exit"] == want


def test_an_unknown_source_is_null(tmp_path):
    res = uninstall_result(tmp_path, left=CLEAN_PURGE, source="somewhere; id")
    assert res["uninstall"]["source"] is None


def test_values_from_the_guest_are_sanitised_and_capped(tmp_path):
    names = ",".join(f"w{n}" for n in range(40))
    left = {
        **CLEAN_PURGE,
        "hal0_uid_procs": "3",
        "hal0_uid_proc_names": "a b;$(id)\x1b[31m," + names + ",é",
        "units_loaded": "x" * 5000,
        "avahi_hal0_services": "ok.service,\x00bad\x7f.service",
        "hal0_user": "present\x1b[2J",
        "podman_containers": "9" * 400,
    }
    res = uninstall_result(tmp_path, left=left)
    for i in res["uninstall"]["items"]:
        for field in ("name", "expect", "found"):
            assert isinstance(i[field], str) and len(i[field]) <= 200, (i["name"], field)
            assert all(" " <= ch <= "~" for ch in i[field]), (i["name"], field, i[field])
    procs = item(res, "hal0_uid_procs")["found"]
    assert procs.startswith("3 (") and ";" not in procs and "$" not in procs
    assert procs.count(",") <= 20, "at most 20 names"
    assert item(res, "hal0_user")["found"] == "unknown", "not exactly present or absent"
    assert item(res, "podman_containers")["found"] == "unknown"
    assert item(res, "avahi_hal0_services")["found"] == "ok.service,bad.service"


def test_an_oversized_leftovers_file_is_unreadable_like_any_other_input(tmp_path):
    (tmp_path / "x").write_text("")
    big = "units_loaded=" + "a" * 5000 + "\n"
    proc_env = {**os.environ, "HAL0_MATRIX_MAX_INPUT_BYTES": "2000"}
    (tmp_path / "run.txt").write_text(
        "uninstall_mode=purge\nuninstall_source=tree\nuninstall_exit=0\n"
    )
    (tmp_path / "leftovers.txt").write_text(big)
    cmd = [
        sys.executable, "-I", str(RESULT), "assemble", "--shape", "u2604-cpu-unattended",
        "--source", "stable", "--vmid", "172", "--started", "2026-11-28T10:00:00Z",
        "--out", str(tmp_path / "result.json"), "--run", str(tmp_path / "run.txt"),
        "--leftovers", str(tmp_path / "leftovers.txt"),
    ]  # fmt: skip
    proc = subprocess.run(
        cmd, capture_output=True, text=True, check=False, timeout=30, env=proc_env
    )
    assert proc.returncode == 0, proc.stderr
    res = json.loads((tmp_path / "result.json").read_text())
    assert [i["name"] for i in res["uninstall"]["items"]] == ["leftovers_collected"]
