"""The install-matrix report (scripts/install-matrix/report.py)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
REPORT = REPO / "scripts" / "install-matrix" / "report.py"


def make_result(shape: str, started: str, **over) -> dict:
    res = {
        "schema": "hal0.install-matrix.v1",
        "shape": shape,
        "row": None,
        "source": "stable",
        "hal0_version": "1.8.2",
        "started_at": started,
        "install_exit_code": 0,
        "timed_out": False,
        "idle_timed_out": False,
        "questions_asked": 2,
        "elapsed_seconds": 321,
        "step_durations_seconds": {"Fetch": 10, "Install runners": 200.5, "Doctor": 3},
        "last_step": "Doctor",
        "disk_used_bytes": 12_345_000_000,
        "bytes_downloaded": 5_000_000_000,
        "slot_count": 3,
        "slots": ["agent", "brain", "memory"],
        "doctor": {"ok": 20, "warn": 2, "critical": 0, "exit": 0},
        "failed_units": [],
        "api_health_seconds": 4.5,
        "chat": {
            "ok": True,
            "first_token_seconds": 1.25,
            "model": "qwen",
            "model_source": "response",
        },
        "memory": {"write_ok": True, "read_ok": False},
        "hermes": {"reply_ok": True, "reply_seconds": 7.5},
    }
    res.update(over)
    return res


def put(results: Path, name: str, payload: dict | str) -> None:
    d = results / name
    d.mkdir(parents=True)
    body = payload if isinstance(payload, str) else json.dumps(payload)
    (d / "result.json").write_text(body)


def run(
    results: Path, *extra: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-I", str(REPORT), str(results), *extra],
        capture_output=True, text=True, check=False, timeout=30,
        env={**os.environ, **env} if env else None,
    )  # fmt: skip


def table_rows(out: str) -> list[str]:
    lines = out.split("\n\n")[0].splitlines()
    return [ln for ln in lines[2:] if ln.startswith("|")]


def test_table_has_one_row_per_result(tmp_path):
    put(
        tmp_path,
        "20261128T100000Z-u2604-cpu-terminal",
        make_result("u2604-cpu-terminal", "2026-11-28T10:00:00Z"),
    )
    put(tmp_path, "20261128T110000Z-u2604-gpu", make_result("u2604-gpu", "2026-11-28T11:00:00Z"))
    proc = run(tmp_path)
    assert proc.returncode == 0, proc.stderr
    rows = table_rows(proc.stdout)
    assert len(rows) == 2
    gpu = next(r for r in rows if "u2604-gpu" in r)
    for cell in (
        "stable 1.8.2",
        "5:21",
        "Install runners 200.5s",
        "12.3",
        "5.0",
        "20/2/0",
        "4.5",
        "1.25s qwen",
        "ok/fail",
        "7.5",
    ):
        assert cell in gpu, cell


def test_report_shows_the_hermes_responder_beside_its_timing(tmp_path):
    put(
        tmp_path,
        "run",
        make_result(
            "u2604-cpu-terminal",
            "2026-11-28T10:00:00Z",
            hermes={
                "reply_ok": True,
                "reply_seconds": 7.5,
                "model": "lfm2.5-2.6b",
                "model_source": "run_runtime",
            },
        ),
    )
    proc = run(tmp_path)
    assert proc.returncode == 0
    assert "7.5 / lfm2.5-2.6b" in table_rows(proc.stdout)[0]


def test_fast_replies_without_identity_are_explicitly_unknown(tmp_path):
    put(
        tmp_path,
        "run",
        make_result(
            "u2604-cpu-terminal",
            "2026-11-28T10:00:00Z",
            chat={"ok": True, "first_token_seconds": 0.01, "model": None},
            hermes={"reply_ok": True, "reply_seconds": 0.02, "model": None},
        ),
    )
    proc = run(tmp_path)
    row = table_rows(proc.stdout)[0]
    assert "0.01s unknown" in row
    assert "0.02 / unknown" in row
    assert "ok/fail / unknown" in row


@pytest.mark.parametrize("source", [None, "status", "config"])
def test_report_never_presents_a_snapshot_as_the_responder(tmp_path, source):
    put(
        tmp_path,
        "run",
        make_result(
            "u2604-cpu-terminal",
            "2026-11-28T10:00:00Z",
            chat={
                "ok": True,
                "first_token_seconds": 0.01,
                "model": "snapshot-model",
                "model_source": source,
            },
            hermes={
                "reply_ok": True,
                "reply_seconds": 0.02,
                "model": "snapshot-model",
                "model_source": source,
            },
        ),
    )
    proc = run(tmp_path)
    assert "snapshot-model" not in proc.stdout
    assert "0.01s unknown" in table_rows(proc.stdout)[0]
    assert "0.02 / unknown" in table_rows(proc.stdout)[0]


def test_rows_in_shape_order(tmp_path):
    # Written newest-first and in reverse row order; rows 3, 1, 2 plus an unknown shape.
    put(tmp_path, "a", make_result("u2604-gpu", "2026-11-28T09:00:00Z"))
    put(tmp_path, "b", make_result("mystery-shape", "2026-11-28T09:30:00Z"))
    put(tmp_path, "c", make_result("u2604-cpu-terminal", "2026-11-28T10:00:00Z"))
    put(tmp_path, "d", make_result("u2604-cpu-unattended", "2026-11-28T11:00:00Z"))
    proc = run(tmp_path)
    order = [r.split("|")[1].strip() for r in table_rows(proc.stdout)]
    assert order == ["u2604-cpu-unattended", "u2604-cpu-terminal", "u2604-gpu", "mystery-shape"]


def test_latest_per_shape_keeps_newest(tmp_path):
    put(
        tmp_path,
        "z-old-name",
        make_result("u2604-gpu", "2026-11-28T12:00:00Z", hal0_version="1.9.0"),
    )
    put(
        tmp_path,
        "a-new-name",
        make_result("u2604-gpu", "2026-11-28T08:00:00Z", hal0_version="1.8.0"),
    )
    both = run(tmp_path)
    assert len(table_rows(both.stdout)) == 2
    latest = run(tmp_path, "--latest-per-shape")
    rows = table_rows(latest.stdout)
    assert len(rows) == 1
    assert "1.9.0" in rows[0] and "1.8.0" not in rows[0]


def test_missing_values_print_dash(tmp_path):
    bare = make_result(
        "u2604-gpu", "2026-11-28T10:00:00Z", hal0_version=None, install_exit_code=None,
        elapsed_seconds=None, step_durations_seconds=None, disk_used_bytes=None,
        bytes_downloaded=None, questions_asked=None, slot_count=None, doctor=None,
        api_health_seconds=None, chat=None, memory=None, hermes=None,
    )  # fmt: skip
    put(tmp_path, "x", bare)
    put(tmp_path, "bad-json", "{not json")
    put(tmp_path, "bad-schema", {"schema": "other.v9", "shape": "u2604-gpu"})
    proc = run(tmp_path)
    assert proc.returncode == 0
    rows = table_rows(proc.stdout)
    assert len(rows) == 1
    cells = [c.strip() for c in rows[0].strip("|").split("|")]
    assert cells[0] == "u2604-gpu"
    assert cells[1:].count("-") >= 12
    assert proc.stderr.count("\n") == 2  # one line per skipped file


def test_failed_run_listed_with_last_step(tmp_path):
    put(tmp_path, "ok", make_result("u2604-cpu-terminal", "2026-11-28T10:00:00Z"))
    put(
        tmp_path, "bad",
        make_result(
            "u2604-gpu", "2026-11-28T11:00:00Z", install_exit_code=1, last_step="Install runners",
            failed_units=["hal0-api.service", "hal0-x.service"],
        ),
    )  # fmt: skip
    proc = run(tmp_path)
    failures = proc.stdout.split("\n\n", 1)[1]
    assert "u2604-gpu" in failures
    assert "Install runners" in failures
    assert "hal0-api.service" in failures
    assert "hal0-x.service" not in failures
    assert "u2604-cpu-terminal" not in failures


def test_null_exit_code_listed_as_failed(tmp_path):
    put(
        tmp_path, "crashed",
        make_result(
            "u2604-gpu", "2026-11-28T11:00:00Z", install_exit_code=None, timed_out=None,
            idle_timed_out=None, last_step="Install runners", failed_units=["hal0-api.service"],
        ),
    )  # fmt: skip
    failures = run(tmp_path).stdout.split("\n\n", 1)[1]
    assert "u2604-gpu" in failures
    assert "no driver result" in failures
    assert "Install runners" in failures
    assert "hal0-api.service" in failures


def test_exit_zero_with_failed_units_listed(tmp_path):
    put(
        tmp_path,
        "units",
        make_result("u2604-gpu", "2026-11-28T11:00:00Z", failed_units=["hal0-x.service"]),
    )
    put(tmp_path, "clean", make_result("u2604-cpu-terminal", "2026-11-28T10:00:00Z"))
    failures = run(tmp_path).stdout.split("\n\n", 1)[1]
    assert "failed units" in failures
    assert "hal0-x.service" in failures
    assert "u2604-cpu-terminal" not in failures


def test_a_unit_that_was_already_failed_before_the_install_is_not_a_failed_run(tmp_path):
    put(
        tmp_path, "tmpl",
        make_result(
            "u2604-gpu", "2026-11-28T11:00:00Z", failed_units=["postfix.service"],
            failed_units_new=[],
        ),
    )  # fmt: skip
    proc = run(tmp_path)
    assert "## Failed runs\n\nNone." in proc.stdout


def test_a_unit_that_failed_during_the_install_is_listed_first(tmp_path):
    put(
        tmp_path, "new",
        make_result(
            "u2604-gpu", "2026-11-28T11:00:00Z",
            failed_units=["postfix.service", "hal0-x.service"], failed_units_new=["hal0-x.service"],
        ),
    )  # fmt: skip
    failures = run(tmp_path).stdout.split("\n\n", 1)[1]
    assert "failed units" in failures
    assert "first failed unit: hal0-x.service" in failures
    assert "postfix.service" not in failures


def _queued(**memory: object) -> dict:
    base = {"write_ok": True, "read_ok": False}
    return {"memory": {**base, **memory}}


def test_a_read_that_ran_out_with_retains_pending_is_not_shown_as_a_plain_fail(tmp_path):
    put(
        tmp_path, "q",
        make_result(
            "u2604-cpu-unattended", "2026-11-28T11:00:00Z",
            **_queued(read_state="queue_not_drained", queue_depth=42, queue_oldest_s=1234),
        ),
    )  # fmt: skip
    put(
        tmp_path, "f",
        make_result(
            "u2604-gpu", "2026-11-28T10:00:00Z",
            **_queued(read_state="not_recalled_after_drain", queue_depth=0),
        ),
    )  # fmt: skip
    out = run(tmp_path).stdout
    cells = {
        r.strip("|").split("|")[0].strip(): [c.strip() for c in r.strip("|").split("|")]
        for r in table_rows(out)
    }
    mem = [c for c in cells["u2604-cpu-unattended"] if c.startswith("ok/")]
    assert mem == ["ok/queued / unknown"]
    assert "ok/fail / unknown" in cells["u2604-gpu"]
    section = out.split("## Memory read not confirmed", 1)[1]
    assert "u2604-cpu-unattended" in section and "u2604-gpu" not in section
    assert "42 retain operations still pending" in section and "oldest 1234 s" in section


def test_a_queue_that_was_not_drained_does_not_change_the_runs_verdict(tmp_path):
    put(
        tmp_path, "q",
        make_result(
            "u2604-cpu-unattended", "2026-11-28T11:00:00Z",
            **_queued(read_state="queue_not_drained", queue_depth=3, queue_oldest_s=70),
        ),
    )  # fmt: skip
    out = run(tmp_path).stdout
    assert "## Failed runs\n\nNone." in out
    section = out.split("## Memory read not confirmed", 1)[1]
    assert "3 retain operations still pending" in section and "oldest 70 s" in section


def test_the_queue_section_says_what_was_seen_and_not_why(tmp_path):
    put(
        tmp_path, "q",
        make_result(
            "u2604-cpu-unattended", "2026-11-28T11:00:00Z",
            **_queued(read_state="queue_not_drained", queue_depth=3, queue_oldest_s=70),
        ),
    )  # fmt: skip
    section = run(tmp_path).stdout.split("## Memory read not confirmed", 1)[1]
    assert "at the last reading" in section
    assert "slowness" not in section and "lost write" not in section


def test_a_queue_with_an_unknown_age_still_reports_the_depth(tmp_path):
    put(
        tmp_path, "q",
        make_result(
            "u2604-cpu-unattended", "2026-11-28T11:00:00Z",
            **_queued(read_state="queue_not_drained", queue_depth=3, queue_oldest_s=None),
        ),
    )  # fmt: skip
    section = run(tmp_path).stdout.split("## Memory read not confirmed", 1)[1]
    assert "3 retain operations still pending" in section and "oldest age unknown" in section


def test_memory_queue_values_are_neutralised(tmp_path):
    out = _out(
        tmp_path,
        **_queued(read_state="queue_not_drained", queue_depth=HOSTILE, queue_oldest_s=HOSTILE),
    )
    _is_clean(out)
    section = out.split("## Memory read not confirmed", 1)[1]
    assert "retain operations still pending (count unknown)" in section
    assert "oldest age unknown" in section


def test_an_aborted_run_is_failed_and_shows_reason_and_detail(tmp_path):
    put(
        tmp_path, "aborted",
        make_result(
            "u2604-gpu", "2026-11-28T11:00:00Z", aborted="host_memory_low",
            abort_detail="host memory fell below 12 GB (5 GB available)",
        ),
    )  # fmt: skip
    put(tmp_path, "clean", make_result("u2604-cpu-terminal", "2026-11-28T10:00:00Z"))
    failures = run(tmp_path).stdout.split("\n\n", 1)[1]
    assert "u2604-gpu" in failures
    assert "aborted: host_memory_low" in failures
    assert "host memory fell below 12 GB (5 GB available)" in failures
    assert "u2604-cpu-terminal" not in failures


def test_a_run_that_ended_before_the_install_shows_why_not_an_empty_row(tmp_path):
    put(
        tmp_path, "early",
        make_result(
            "u2604-cpu-unattended", "2026-11-28T11:00:00Z", aborted="no_network",
            abort_detail="no_resolver: the guest has an address but hal0.dev did not resolve",
            install_exit_code=None, elapsed_seconds=None, step_durations_seconds=None,
            disk_used_bytes=None, bytes_downloaded=None, slot_count=None, doctor=None,
            api_health_seconds=None, chat=None, memory=None, hermes=None, last_step=None,
        ),
    )  # fmt: skip
    out = run(tmp_path).stdout
    (row,) = table_rows(out)
    assert row.split(" | ")[2] == "no network"
    assert "aborted: no_network" in out and "no_resolver" in out


def test_a_number_still_shows_as_the_exit_cell_when_the_install_ran(tmp_path):
    put(
        tmp_path, "ran",
        make_result("u2604-gpu", "2026-11-28T11:00:00Z", install_exit_code=1, aborted="start_failed"),
    )  # fmt: skip
    (row,) = table_rows(run(tmp_path).stdout)
    assert row.split(" | ")[2] == "1"


def test_a_hostile_reason_is_not_shown_raw_in_the_exit_cell(tmp_path):
    put(
        tmp_path, "evil",
        make_result(
            "u2604-gpu", "2026-11-28T11:00:00Z", install_exit_code=None,
            aborted="[x](http://evil.example)\x1b[31m", abort_detail=None,
        ),
    )  # fmt: skip
    out = run(tmp_path).stdout
    assert "\x1b" not in out and "[x](" not in out


def test_a_null_abort_does_not_fail_a_clean_run(tmp_path):
    put(
        tmp_path, "ok",
        make_result("u2604-gpu", "2026-11-28T11:00:00Z", aborted=None, abort_detail=None),
    )  # fmt: skip
    assert "None." in run(tmp_path).stdout


# --- F4: an input over the cap is never read ---------------------------------


def test_a_result_over_the_cap_is_skipped_with_one_line_on_stderr(tmp_path):
    put(tmp_path, "ok", make_result("u2604-cpu-terminal", "2026-11-28T10:00:00Z"))
    big = make_result("u2604-gpu", "2026-11-28T11:00:00Z", hal0_version="v" * 5000)
    put(tmp_path, "big", big)
    proc = run(tmp_path, env={"HAL0_MATRIX_MAX_INPUT_BYTES": "2000"})
    assert proc.returncode == 0
    assert len(table_rows(proc.stdout)) == 1
    assert proc.stderr.count("\n") == 1 and "big" in proc.stderr


# --- F7: what a guest wrote never reaches the terminal or the Markdown raw ---

# OSC 52 (a clipboard write), a bare CR, a CSI introducer (C1), a Markdown link, HTML,
# emphasis, a code span, a table pipe, a right-to-left override.
HOSTILE = (
    "\x1b]52;c;ZXZpbA==\x07hi\rEVIL \x9b31m [click](http://evil.example) <img src=x onerror=1> "
    "*bold* _it_ `code` a|b ‮txt\x7f"
)


def _is_clean(out: str) -> None:
    assert not [c for c in out if (ord(c) < 0x20 and c != "\n") or 0x7F <= ord(c) <= 0x9F]
    assert "‮" not in out
    assert not re.search(r"(?<!\\)<img", out), "no HTML"
    assert not re.search(r"(?<!\\)\]\(", out), "no link"
    assert not re.search(r"(?<!\\)`", out), "no code span"
    assert not re.search(r"(?<!\\)\*", out), "no emphasis"
    # every * _ [ ] < > | that the guest sent is escaped, so none stands bare
    # (the report's own table pipes and separators are the only bare pipes)
    assert not re.search(r"(?<!\\)<", out)
    assert not re.search(r"(?<!\\)\[", out)


def _out(tmp_path, **over):
    put(tmp_path, "x", make_result("u2604-gpu", "2026-11-28T11:00:00Z", **over))
    proc = run(tmp_path)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def test_the_reviewers_probe_p4_is_neutralised(tmp_path):
    out = _out(tmp_path, hal0_version=HOSTILE)
    _is_clean(out)
    assert "ZXZpbA" in out or "hi" in out  # the text itself is kept, only made harmless


@pytest.mark.parametrize(
    "field",
    ["source", "last_step", "started_at", "install_exit_code", "slot_count", "questions_asked"],
)
def test_every_plain_field_is_neutralised(tmp_path, field):
    out = _out(tmp_path, **{"install_exit_code": 1, field: HOSTILE})
    _is_clean(out)


def test_step_names_failed_units_and_models_are_neutralised(tmp_path):
    out = _out(
        tmp_path,
        install_exit_code=1,
        step_durations_seconds={HOSTILE: 9, "Doctor": 3},
        failed_units=[HOSTILE],
        chat={"ok": True, "first_token_seconds": 1.5, "model": HOSTILE},
        last_step=HOSTILE,
    )
    _is_clean(out)


def test_abort_reason_and_detail_are_neutralised(tmp_path):
    out = _out(tmp_path, aborted=HOSTILE, abort_detail=HOSTILE)
    _is_clean(out)
    assert "aborted:" in out


def test_values_that_are_not_strings_are_neutralised_too(tmp_path):
    out = _out(
        tmp_path, hal0_version={"a": HOSTILE}, source=[HOSTILE], slot_count={"x": "<img src=x>"}
    )
    _is_clean(out)


def test_a_value_is_cut_to_80_characters(tmp_path):
    out = _out(tmp_path, hal0_version="a" * 500, source="[" * 500)
    longest = max(len(m) for m in re.findall(r"a+", out))
    assert longest <= 80
    cell = out.split("|")[2]  # source / version
    assert all(len(part) <= 80 + 1 for part in cell.split(" ") if part)


def test_ordinary_values_are_unchanged(tmp_path):
    out = _out(tmp_path, hal0_version="1.8.2", source="stable")
    assert "stable 1.8.2" in out


def test_a_deeply_nested_result_is_skipped_not_a_crash(tmp_path):
    put(tmp_path, "ok", make_result("u2604-cpu-terminal", "2026-11-28T10:00:00Z"))
    put(tmp_path, "deep", "[" * 200000)
    proc = run(tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert len(table_rows(proc.stdout)) == 1
    assert proc.stderr.count("\n") == 1


def test_a_non_finite_number_does_not_crash_the_report(tmp_path):
    body = json.dumps(make_result("u2604-gpu", "2026-11-28T10:00:00Z"))
    body = body.replace('"elapsed_seconds": 321', '"elapsed_seconds": Infinity')
    body = body.replace('"api_health_seconds": 4.5', '"api_health_seconds": NaN')
    put(tmp_path, "inf", body)
    proc = run(tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert len(table_rows(proc.stdout)) == 1


def test_a_result_that_is_a_fifo_is_skipped_not_waited_for(tmp_path):
    put(tmp_path, "ok", make_result("u2604-cpu-terminal", "2026-11-28T10:00:00Z"))
    (tmp_path / "pipe").mkdir()
    os.mkfifo(tmp_path / "pipe" / "result.json")
    proc = run(tmp_path)
    assert proc.returncode == 0
    assert len(table_rows(proc.stdout)) == 1
    assert proc.stderr.count("\n") == 1


# --- the uninstall section ---------------------------------------------------


def _items(*bad: tuple[str, str, str]) -> list[dict]:
    ok = {"name": "path_usr_lib_hal0", "expect": "absent", "found": "absent", "pass": True}
    return [ok] + [{"name": n, "expect": e, "found": f, "pass": False} for n, e, f in bad]


def test_a_report_without_an_uninstall_has_no_uninstall_section(tmp_path):
    put(tmp_path, "a", make_result("u2604-cpu-terminal", "2026-11-28T10:00:00Z", uninstall=None))
    put(tmp_path, "b", make_result("u2404-cpu", "2026-11-28T11:00:00Z"))
    proc = run(tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert "Uninstall" not in proc.stdout


def test_each_failing_uninstall_item_is_one_line(tmp_path):
    un = {
        "mode": "purge", "source": "tree", "exit": 0,
        "items": _items(
            ("hal0_uid_procs", "0", "2 (hal0-api, python3)"),
            ("path_etc_hal0", "absent", "present"),
        ),
    }  # fmt: skip
    put(tmp_path, "a", make_result("u2604-cpu-terminal", "2026-11-28T10:00:00Z", uninstall=un))
    proc = run(tmp_path)
    assert proc.returncode == 0, proc.stderr
    section = proc.stdout.split("## Uninstall leftovers")[1]
    lines = [ln for ln in section.splitlines() if ln.startswith("- ")]
    assert len(lines) == 2
    assert "u2604-cpu-terminal" in lines[0]
    assert "hal0_uid_procs: expected 0, found 2 (hal0-api, python3)" in lines[0]
    assert "path_etc_hal0: expected absent, found present" in lines[1]
    assert "path_usr_lib_hal0" not in section, "a passing item is not listed"


def test_a_cut_collection_is_one_line_and_not_a_failed_run(tmp_path):
    put(
        tmp_path, "a",
        make_result(
            "u2604-cpu-terminal", "2026-11-28T10:00:00Z", collection_cut=True,
            collection_cut_detail="passed its 120s limit and was cut short",
        ),
    )  # fmt: skip
    put(tmp_path, "b", make_result("u2404-cpu", "2026-11-28T11:00:00Z", collection_cut=False))
    out = run(tmp_path).stdout
    section = out.split("## Collection cut short")[1]
    lines = [ln for ln in section.splitlines() if ln.startswith("- ")]
    assert len(lines) == 1 and "u2604-cpu-terminal" in lines[0] and "cut short" in lines[0]
    assert out.split("## Failed runs")[1].split("##")[0].strip() == "None."


def test_a_run_that_took_diagnostics_gets_one_line(tmp_path):
    put(
        tmp_path, "a",
        make_result(
            "u2604-cpu-terminal", "2026-11-28T10:00:00Z", diag={"exit": "timeout", "file": "diag.txt"}
        ),
    )  # fmt: skip
    put(tmp_path, "b", make_result("u2404-cpu", "2026-11-28T11:00:00Z", diag=None))
    put(tmp_path, "c", make_result("u2604-gpu", "2026-11-28T12:00:00Z"))
    out = run(tmp_path).stdout
    section = out.split("## Diagnostics")[1]
    lines = [ln for ln in section.splitlines() if ln.startswith("- ")]
    assert len(lines) == 1
    assert (
        "u2604-cpu-terminal" in lines[0] and "exit timeout" in lines[0] and "diag.txt" in lines[0]
    )


def test_no_diagnostics_means_no_such_section(tmp_path):
    put(tmp_path, "a", make_result("u2404-cpu", "2026-11-28T10:00:00Z"))
    assert "Diagnostics" not in run(tmp_path).stdout


def test_no_cut_collection_means_no_such_section(tmp_path):
    put(tmp_path, "a", make_result("u2404-cpu", "2026-11-28T10:00:00Z"))
    assert "Collection cut" not in run(tmp_path).stdout


def test_a_clean_uninstall_says_none_and_a_failed_exit_is_listed(tmp_path):
    clean = {"mode": "default", "source": "installed", "exit": 0, "items": _items()}
    put(tmp_path, "a", make_result("u2404-cpu", "2026-11-28T10:00:00Z", uninstall=clean))
    assert "None." in run(tmp_path).stdout.split("## Uninstall leftovers")[1]
    bad = {"mode": "purge", "source": "tree", "exit": "timeout", "items": _items()}
    put(tmp_path, "b", make_result("u2604-gpu", "2026-11-28T11:00:00Z", uninstall=bad))
    section = run(tmp_path).stdout.split("## Uninstall leftovers")[1]
    assert any("exit timeout" in ln for ln in section.splitlines() if ln.startswith("- "))


def test_uninstall_values_in_the_report_are_neutralised(tmp_path):
    un = {
        "mode": "purge", "source": "tree", "exit": 0,
        "items": _items(("x\x1b[31m*bold*", "<b>", "[l](http://e)‮" + "z" * 300)),
    }  # fmt: skip
    put(tmp_path, "a", make_result("u2404-cpu", "2026-11-28T10:00:00Z", uninstall=un))
    out = run(tmp_path).stdout
    assert "\x1b" not in out and "‮" not in out and "<b>" not in out
    assert max(len(ln) for ln in out.splitlines()) < 600


def test_a_malformed_uninstall_block_does_not_crash_the_report(tmp_path):
    for n, bad in enumerate(("text", 5, {"items": "x"}, {"items": [1, None, {"pass": 2}]})):
        put(tmp_path, f"r{n}", make_result("u2404-cpu", f"2026-11-28T1{n}:00:00Z", uninstall=bad))
    proc = run(tmp_path)
    assert proc.returncode == 0, proc.stderr
