"""Post-install smoke probes: structured output + `hal0 update --check` (#2066).

Two blind spots this release cycle proved expensive:

* The verify step probed plain chat coherence but never a ``json_object``
  request — so extraction was silently dead on every fresh install of the
  :0820 lineage while the install summary stayed green.
* It never dry-ran ``hal0 update --check`` — which is how #2052 shipped
  through three RCs: install green, update path broken, discovered at the
  NEXT release.

Probe shape is load-bearing (live-verified on ct151 during rc.9 validation):

* the structured-output probe must go via the GATEWAY (``:$HAL0_PORT/v1``),
  never direct-to-slot — direct-to-slot 200s mask gateway-path failures
  (rc.7's #2020);
* the body must be kwarg-ABSENT (model + messages + response_format only) —
  kwarg-present bodies mask template-branch differences between backends.

Both probes are fail-soft: they warn loudly and land in the summary box,
but never abort a finished install.

Functions are extracted from install.sh and driven through fakes on PATH
(the ``test_api_restart_on_upgrade.py`` shim technique) — real daemons are
not available in CI.
"""

from __future__ import annotations

import json
import re
import shlex
import stat
import subprocess
from pathlib import Path

INSTALL_SH = Path(__file__).resolve().parents[2] / "installer" / "install.sh"
_TEXT = INSTALL_SH.read_text(encoding="utf-8")


def _extract(func_name: str) -> str:
    """Pull one top-level ``name() { ... }`` body out of install.sh."""
    start = _TEXT.index(f"{func_name}()")
    end = _TEXT.index("\n}\n", start) + 3
    return _TEXT[start:end]


def _write_exec(path: Path, body: str) -> None:
    path.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


def _chat_completion(content: str) -> str:
    """A minimal OpenAI-shaped chat-completion reply carrying ``content``."""
    return json.dumps({"choices": [{"message": {"role": "assistant", "content": content}}]})


# ── Contract: probe shape ──────────────────────────────────────────────────


def test_structured_output_probe_exists_and_targets_the_gateway() -> None:
    """The probe must hit /v1/chat/completions on the gateway port — a
    direct-to-slot probe would 200 while the gateway path is broken (#2020)."""
    func = _extract("smoke_structured_output")
    assert "/v1/chat/completions" in func
    assert "${HAL0_PORT}" in func, "probe must go through the gateway port, not a slot port"


def test_structured_output_body_is_kwarg_absent_json_object() -> None:
    """Body carries response_format json_object and NOTHING else beyond
    model + messages — extra kwargs mask template-branch differences."""
    func = _extract("smoke_structured_output")
    m = re.search(r"body='(\{.*?\})'", func, re.DOTALL)
    assert m, "expected a single-quoted JSON body literal in smoke_structured_output"
    body = json.loads(m.group(1))
    assert body["model"] == "hal0/agent"
    assert body.get("response_format") == {"type": "json_object"}
    assert set(body) == {"model", "messages", "response_format"}, (
        f"probe body must be kwarg-absent; got extra keys: {set(body)}"
    )


def test_update_check_probe_exists() -> None:
    func = _extract("smoke_update_check")
    assert "update --check" in func


# ── Behavior: driven through fakes ─────────────────────────────────────────


def _drive(
    tmp_path: Path, script_body: str, smoke_src: str | None = None
) -> subprocess.CompletedProcess[str]:
    smoke = smoke_src if smoke_src is not None else _extract("run_post_install_smoke")
    script = tmp_path / "drive.sh"
    script.write_text(
        "#!/usr/bin/env bash\nset -uo pipefail\n"
        "info() { :; }\n"
        'warn() { echo "WARN: $*" >&2; }\n'
        "HAL0_PORT=8080\nPY=python3\nHINDSIGHT_PIN=9.9.9\n"
        f"HAL0_BIN={tmp_path}/hal0\n"
        f"{_extract('smoke_structured_output')}\n"
        f"{_extract('smoke_update_check')}\n"
        f"{_extract('smoke_memory_engine_version')}\n"
        f"{smoke}\n"
        "SMOKE_FAILED=()\n"
        f"{script_body}\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "HOME": str(tmp_path)}
    return subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, text=True, timeout=30, check=False
    )


def test_probe_passes_when_gateway_returns_parseable_json(tmp_path: Path) -> None:
    _gateway(tmp_path, _LOADED)
    res = _drive(tmp_path, "smoke_structured_output")
    assert res.returncode == 0, res.stderr


def test_probe_fails_on_non_json_content(tmp_path: Path) -> None:
    """The regression this probe exists for: a coherent chat reply ('Paris')
    is NOT structured output — the probe must fail on it."""
    _gateway(tmp_path, _LOADED, content="Paris")
    res = _drive(tmp_path, "smoke_structured_output")
    assert res.returncode == 1


def test_probe_fails_when_the_chat_request_fails(tmp_path: Path) -> None:
    _gateway(tmp_path, _LOADED, post_fails=True)
    res = _drive(tmp_path, "smoke_structured_output")
    assert res.returncode == 1


def test_update_check_invokes_hal0_update_check(tmp_path: Path) -> None:
    calls = tmp_path / "hal0.calls"
    _write_exec(tmp_path / "hal0", f'echo "$@" >> "{calls}"')
    res = _drive(tmp_path, "smoke_update_check")
    assert res.returncode == 0, res.stderr
    assert "update --check" in calls.read_text(encoding="utf-8")


def test_smoke_is_fail_soft_and_records_failures(tmp_path: Path) -> None:
    """Both probes failing must not abort the driver (exit 0) — install
    completes; failures land in SMOKE_FAILED for the summary box."""
    _gateway(tmp_path, _LOADED, post_fails=True)
    _write_exec(tmp_path / "hal0", "exit 1")
    res = _drive(
        tmp_path,
        'run_post_install_smoke\nprintf "%s\\n" "${SMOKE_FAILED[@]}"\nexit 0',
    )
    assert res.returncode == 0, res.stderr
    assert "structured-output" in res.stdout
    assert "update-check" in res.stdout
    assert "WARN:" in res.stderr, "fail-soft still has to be LOUD"


def test_memory_engine_probe_passes_on_pin_match(tmp_path: Path) -> None:
    unit = tmp_path / "hindsight-api.service"
    unit.write_text("[Service]\n", encoding="utf-8")
    _write_exec(tmp_path / "curl", 'echo \'{"api_version": "9.9.9"}\'')
    res = _drive(tmp_path, f'HINDSIGHT_UNIT_DST="{unit}"\nsmoke_memory_engine_version')
    assert res.returncode == 0, res.stderr


def test_memory_engine_probe_fails_on_stale_engine(tmp_path: Path) -> None:
    unit = tmp_path / "hindsight-api.service"
    unit.write_text("[Service]\n", encoding="utf-8")
    _write_exec(tmp_path / "curl", 'echo \'{"api_version": "0.8.4"}\'')
    res = _drive(tmp_path, f'HINDSIGHT_UNIT_DST="{unit}"\nsmoke_memory_engine_version')
    assert res.returncode != 0


def test_memory_engine_probe_returns_2_when_memory_is_turned_off(tmp_path: Path) -> None:
    """HAL0_SKIP_HINDSIGHT=1 (--no-memory): skipped by choice, status 2 — not
    the 0 a pass returns. Curl faked dead proves it never even probes."""
    _write_exec(tmp_path / "curl", "exit 7")
    res = _drive(tmp_path, "HAL0_SKIP_HINDSIGHT=1\nsmoke_memory_engine_version")
    assert res.returncode == 2, res.stderr


def test_memory_engine_probe_returns_3_when_the_unit_is_missing(tmp_path: Path) -> None:
    """Memory wanted but no unit file: the engine install did not complete.
    Status 3, distinct from both the pass (0) and the by-choice skip (2)."""
    _write_exec(tmp_path / "curl", "exit 7")
    missing = shlex.quote(f"{tmp_path}/missing")
    res = _drive(tmp_path, f"HINDSIGHT_UNIT_DST={missing}\nsmoke_memory_engine_version")
    assert res.returncode == 3, res.stderr


# ── #4007: the closing check must not say "ok" for an engine never installed ─


def _memory_run(
    tmp_path: Path,
    setup: str,
    version: str | None = None,
    tail: str | None = None,
    smoke_src: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run the whole smoke with the other probes passing; ``setup`` shapes the
    memory-engine inputs, ``version`` is what a fake :9177/version answers.
    Every curl call is logged to ``curl.calls``. ``tail`` replaces the default
    script ending, ``smoke_src`` the ``run_post_install_smoke`` text."""
    _write_exec(tmp_path / "hal0", "exit 0")
    (tmp_path / "reply.json").write_text(_chat_completion('{"ok": true}'), encoding="utf-8")
    (tmp_path / "slots.json").write_text(json.dumps(_LOADED), encoding="utf-8")
    ver = f'echo \'{{"api_version": "{version}"}}\'; exit 0' if version else "exit 7"
    _write_exec(
        tmp_path / "curl",
        f'echo "$@" >> {shlex.quote(f"{tmp_path}/curl.calls")}\n'
        'for a in "$@"; do\n'
        f'  case "$a" in */api/slots) cat {shlex.quote(f"{tmp_path}/slots.json")}; exit 0 ;; esac\n'
        f'  case "$a" in */version) {ver} ;; esac\n'
        "done\n"
        f"cat {shlex.quote(f'{tmp_path}/reply.json')}",
    )
    return _drive(tmp_path, f"{setup}\n{tail if tail is not None else _SHOW}", smoke_src)


def test_no_memory_run_says_skipped_not_ok(tmp_path: Path) -> None:
    res = _memory_run(tmp_path, "HAL0_SKIP_HINDSIGHT=1")
    assert "INFO: memory-engine check skipped — memory was turned off for this run" in res.stdout
    assert "memory-engine version probe ok" not in res.stdout
    assert "FAILED:memory-engine-version" not in res.stdout
    assert "memory-engine" not in res.stderr


def test_missing_unit_with_memory_wanted_warns_and_is_recorded(tmp_path: Path) -> None:
    missing = shlex.quote(f"{tmp_path}/missing")
    res = _memory_run(tmp_path, f"HINDSIGHT_UNIT_DST={missing}")
    assert "memory-engine check FAILED — the memory engine is not installed" in res.stderr
    assert "HAL0_HINDSIGHT_PYTHON" in res.stderr
    assert "see the warnings above for the cause" in res.stderr
    assert "memory-engine version probe ok" not in res.stdout
    assert "FAILED:memory-engine-version" in res.stdout


# The installer runs the smoke under `set -euo pipefail`. It does not use
# `set -E`, so an ERR trap does not fire inside a function; `set -e` is what
# would end the run. The caller reads the probe's status with `|| _me_rc=$?`,
# so a non-zero status must be recorded, never raised.
_STRICT_SETUP = "set -euo pipefail\nsmoke_memory_engine_version() { return %d; }\n"
_STRICT_TAIL = "run_post_install_smoke\necho REACHED_AFTER_SMOKE"


def test_nonzero_probe_status_does_not_abort_the_install(tmp_path: Path) -> None:
    for status in (1, 2, 3):
        run_dir = tmp_path / f"s{status}"
        run_dir.mkdir()
        res = _memory_run(run_dir, _STRICT_SETUP % status, tail=_STRICT_TAIL)
        assert "REACHED_AFTER_SMOKE" in res.stdout, f"status {status}: {res.stderr}"
        assert res.returncode == 0, f"status {status}: {res.stderr}"


def test_the_strict_harness_catches_a_call_that_raises_the_status(tmp_path: Path) -> None:
    """Red proof for the test above: with `|| _me_rc=$?` dropped from a COPY of
    the function, the same run must die before the marker."""
    src = _extract("run_post_install_smoke")
    call = "smoke_memory_engine_version || _me_rc=$?"
    assert call in src
    for status in (1, 2, 3):
        run_dir = tmp_path / f"s{status}"
        run_dir.mkdir()
        res = _memory_run(
            run_dir,
            _STRICT_SETUP % status,
            tail=_STRICT_TAIL,
            smoke_src=src.replace(call, "smoke_memory_engine_version"),
        )
        assert "REACHED_AFTER_SMOKE" not in res.stdout, f"status {status}"
        assert res.returncode != 0, f"status {status}"


def test_no_memory_run_with_a_unit_file_skips_without_probing(tmp_path: Path) -> None:
    """Memory turned off, no reason set, and the engine's unit file exists on
    the box: skipped by choice, nothing recorded, and :9177 is never asked."""
    unit = tmp_path / "hindsight-api.service"
    unit.write_text("[Service]\n", encoding="utf-8")
    setup = f"HAL0_SKIP_HINDSIGHT=1\nHINDSIGHT_UNIT_DST={shlex.quote(str(unit))}"
    res = _memory_run(tmp_path, setup, version="9.9.9")
    assert "INFO: memory-engine check skipped — memory was turned off for this run" in res.stdout
    assert "memory-engine version probe ok" not in res.stdout
    assert "FAILED:memory-engine-version" not in res.stdout
    assert "memory-engine" not in res.stderr
    calls = (tmp_path / "curl.calls").read_text(encoding="utf-8")
    assert "/version" not in calls and "9177" not in calls


# ── #4007: a missing shipped unit file must be named where it is detected ──


def _unit_guard_region() -> str:
    """The memory-engine install block, from the unit-source assignment to the
    next section's comment."""
    start = _TEXT.index('HINDSIGHT_UNIT_SRC="${REPO_ROOT}/installer/systemd/hindsight-api.service"')
    end = _TEXT.index("    # podman<->Docker FORWARD reconciliation", start)
    return _TEXT[start:end]


_REGION_STUBS = ("systemctl", "install", "pip", "python3", "curl", "chown", "mkdir", "cmp", "grep")


def _run_unit_guard(tmp_path: Path, setup: str) -> subprocess.CompletedProcess[str]:
    tree = tmp_path / "tree"
    tree.mkdir()  # an install tree without installer/systemd/hindsight-api.service
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name in _REGION_STUBS:
        _write_exec(stubs / name, f"echo {name} >> {shlex.quote(f'{tmp_path}/stub.calls')}\nexit 1")
    script = tmp_path / "guard.sh"
    script.write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\n"
        'info() { echo "INFO: $*"; }\nwarn() { echo "WARN: $*" >&2; }\n'
        f"REPO_ROOT={shlex.quote(str(tree))}\n"
        f"HAL0_BIN={shlex.quote(str(stubs / 'systemctl'))}\nVAR_DIR={shlex.quote(str(tmp_path / 'var'))}\n"
        f"{setup}\n"
        f"{_unit_guard_region()}\necho REGION_DONE\n",
        encoding="utf-8",
    )
    return subprocess.run(
        ["/usr/bin/bash", str(script)],
        env={"PATH": str(stubs), "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_missing_shipped_unit_file_is_named_in_a_warning(tmp_path: Path) -> None:
    res = _run_unit_guard(tmp_path, "unset HAL0_SKIP_HINDSIGHT")
    assert "REGION_DONE" in res.stdout, res.stderr
    assert (
        "memory engine not set up on this run — installer/systemd/hindsight-api.service is missing"
        in res.stderr
    )
    assert "setting up Hindsight" not in res.stdout
    assert not (tmp_path / "stub.calls").exists(), "the region must not start anything"


def test_missing_shipped_unit_file_is_silent_when_memory_is_off(tmp_path: Path) -> None:
    res = _run_unit_guard(tmp_path, "HAL0_SKIP_HINDSIGHT=1")
    assert "REGION_DONE" in res.stdout, res.stderr
    assert res.stderr == ""
    assert not (tmp_path / "stub.calls").exists(), "the region must not start anything"


def test_no_usable_python_with_no_unit_is_a_failed_check(tmp_path: Path) -> None:
    """Memory wanted, no Python found (install.sh sets SKIP + a reason): not
    a choice, so the check fails and says why."""
    missing = shlex.quote(f"{tmp_path}/missing")
    setup = f"HAL0_SKIP_HINDSIGHT=1\nHINDSIGHT_UNAVAILABLE_REASON='no usable Python 3.11-3.14'\nHINDSIGHT_UNIT_DST={missing}"
    res = _memory_run(tmp_path, setup)
    assert "turned off" not in res.stdout
    assert (
        "memory-engine check FAILED — the memory engine is not installed (no usable Python 3.11-3.14)"
        in res.stderr
    )
    assert "FAILED:memory-engine-version" in res.stdout


def test_no_usable_python_but_a_healthy_engine_is_probed_normally(tmp_path: Path) -> None:
    unit = tmp_path / "hindsight-api.service"
    unit.write_text("[Service]\n", encoding="utf-8")
    setup = (
        "HAL0_SKIP_HINDSIGHT=1\nHINDSIGHT_UNAVAILABLE_REASON='no usable Python 3.11-3.14'\n"
        f"HINDSIGHT_UNIT_DST={shlex.quote(str(unit))}"
    )
    res = _memory_run(tmp_path, setup, version="9.9.9")
    assert "INFO: memory-engine version probe ok (hindsight-api 9.9.9 on :9177)" in res.stdout
    assert "FAILED:memory-engine-version" not in res.stdout
    assert "memory-engine" not in res.stderr


def test_passing_engine_keeps_the_ok_line_exactly(tmp_path: Path) -> None:
    unit = tmp_path / "hindsight-api.service"
    unit.write_text("[Service]\n", encoding="utf-8")
    res = _memory_run(tmp_path, f"HINDSIGHT_UNIT_DST={shlex.quote(str(unit))}", version="9.9.9")
    assert "INFO: memory-engine version probe ok (hindsight-api 9.9.9 on :9177)" in res.stdout
    assert "FAILED:memory-engine-version" not in res.stdout


def test_stale_engine_keeps_the_failed_warning_exactly(tmp_path: Path) -> None:
    unit = tmp_path / "hindsight-api.service"
    unit.write_text("[Service]\n", encoding="utf-8")
    res = _memory_run(tmp_path, f"HINDSIGHT_UNIT_DST={shlex.quote(str(unit))}", version="0.8.4")
    assert (
        "WARN: memory-engine version probe FAILED — :9177/version does not report the pinned 9.9.9"
        in res.stderr
    )
    assert (
        "the engine is unreachable or stale; check 'journalctl -u hindsight-api -n 40'"
        in res.stderr
    )
    assert "FAILED:memory-engine-version" in res.stdout


# ── #2131: a failed probe must name the unbound brain slot, not just fail ───
#
# The 0.9.8 → 1.0.0 upgrade ended at a bare "structured-output probe failed"
# while the cause — the default brain model downloaded but never bound — was
# one command away from a fix and mentioned nowhere. The probe's failure branch
# now asks `brain_model --check-binding`, which prints the remediation when
# (and only when) that is actually the shape on disk.


def test_probe_failure_asks_for_the_brain_binding_diagnosis() -> None:
    func = _extract("run_post_install_smoke")
    assert "hal0.install.brain_model --check-binding" in func, (
        "a failed structured-output probe must check for the #2131 unbound-brain "
        "shape instead of leaving 'check hal0 status' as the only lead"
    )


def _fake_venv(tmp_path: Path, body: str) -> Path:
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True, exist_ok=True)
    _write_exec(venv / "bin" / "python", body)
    return venv


def test_probe_failure_prints_the_brain_remediation_when_one_is_offered(
    tmp_path: Path,
) -> None:
    venv = _fake_venv(tmp_path, "echo 'bind it: hal0 slot edit brain --model lfm2.5-2.6b'")
    _gateway(tmp_path, _LOADED, post_fails=True)
    _write_exec(tmp_path / "hal0", "exit 0")
    res = _drive(tmp_path, f'VENV_DIR="{venv}"\nrun_post_install_smoke\nexit 0')
    assert res.returncode == 0, res.stderr
    assert "hal0 slot edit brain --model lfm2.5-2.6b" in res.stderr


def test_probe_failure_says_nothing_extra_when_the_slot_is_bound(tmp_path: Path) -> None:
    """`--check-binding` prints nothing when the binding is fine, so a
    fresh-install probe failure reads exactly as it did before."""
    venv = _fake_venv(tmp_path, "exit 0")
    _gateway(tmp_path, _LOADED, post_fails=True)
    _write_exec(tmp_path / "hal0", "exit 0")
    res = _drive(tmp_path, f'VENV_DIR="{venv}"\nrun_post_install_smoke\nexit 0')
    assert res.returncode == 0, res.stderr
    assert "slot edit brain" not in res.stderr


def test_probe_failure_survives_a_missing_venv(tmp_path: Path) -> None:
    """The hint runs under `set -euo pipefail` while the installer is ALREADY
    reporting a failure — an absent venv (or an unset VENV_DIR) must not turn
    a warning into an aborted install."""
    _gateway(tmp_path, _LOADED, post_fails=True)
    _write_exec(tmp_path / "hal0", "exit 0")
    res = _drive(
        tmp_path,
        'set -e\nrun_post_install_smoke\nprintf "%s\\n" "${SMOKE_FAILED[@]}"\nexit 0',
    )
    assert res.returncode == 0, res.stderr
    assert "structured-output" in res.stdout


def test_smoke_failures_surface_in_the_summary_box() -> None:
    """The summary builder must fold SMOKE_FAILED into SUMMARY_LINES so an
    rc-validate run catches failures without scrolling the warn stream."""
    assert "SMOKE_FAILED" in _TEXT.split("SUMMARY_LINES=(", 1)[1], (
        "SMOKE_FAILED is never referenced after the summary box starts building"
    )


# ── Skip gate: no bound model, or a cold slot the probe would load ─────────


def _slot(name: str, model: str | None, status: str, kind: str = "local") -> dict[str, object]:
    return {"name": name, "kind": kind, "type": "llm", "model_default": model, "status": status}


_LOADED = [_slot("agent", "small-model", "ready")]


def _gateway(
    tmp_path: Path,
    slots: list[dict[str, object]] | str,
    content: str = '{"ok": true}',
    *,
    post_fails: bool = False,
    post_rc: int = 7,
) -> Path:
    """Fake curl: ``/api/slots`` answers ``slots`` (a raw string is sent as
    is); every other request is logged, so a test can assert the chat POST
    never happened, and answers ``content`` or fails like a dead gateway."""
    posts = tmp_path / "posts.log"
    raw = slots if isinstance(slots, str) else json.dumps(slots)
    (tmp_path / "slots.json").write_text(raw, encoding="utf-8")
    (tmp_path / "reply.json").write_text(_chat_completion(content), encoding="utf-8")
    _write_exec(
        tmp_path / "curl",
        'for a in "$@"; do\n'
        f'  case "$a" in */api/slots) cat "{tmp_path}/slots.json"; exit 0 ;; esac\n'
        "done\n"
        f'echo post >> "{posts}"\n'
        + (f"exit {post_rc}" if post_fails else f'cat "{tmp_path}/reply.json"'),
    )
    return posts


_SHOW = 'info() { echo "INFO: $*"; }\nrun_post_install_smoke\nprintf "FAILED:%s\\n" "${SMOKE_FAILED[@]}"\nexit 0'


def test_fresh_install_with_no_bound_model_skips_without_failing(tmp_path: Path) -> None:
    """First-run seeding binds no model by design, so the probe cannot pass
    on a fresh box; it must not count as a verify failure."""
    posts = _gateway(tmp_path, [_slot("agent", None, "offline"), _slot("memory", "", "offline")])
    _write_exec(tmp_path / "hal0", "exit 0")
    res = _drive(tmp_path, _SHOW)
    assert "structured-output probe skipped — no model bound yet" in res.stdout
    assert "FAILED:structured-output" not in res.stdout
    assert not posts.exists(), "the chat probe must not be sent when nothing is bound"


def test_a_cold_target_slot_is_skipped_not_loaded(tmp_path: Path) -> None:
    """hal0/agent resolves to a bound agent slot even when it is cold and
    the request would load it; a warm brain does not change the target."""
    posts = _gateway(
        tmp_path,
        [_slot("brain", "big-model", "ready"), _slot("agent", "small-model", "offline")],
    )
    _write_exec(tmp_path / "hal0", "exit 0")
    res = _drive(tmp_path, _SHOW)
    assert "structured-output probe skipped — slot 'agent' is not loaded (offline)" in res.stdout
    assert "FAILED:structured-output" not in res.stdout
    assert not posts.exists(), "the probe must not cold-load a slot"


def test_a_loaded_anchor_is_probed_when_memory_has_no_model(tmp_path: Path) -> None:
    posts = _gateway(
        tmp_path, [_slot("memory", None, "offline"), _slot("agent", "big-model", "serving")]
    )
    res = _drive(tmp_path, "smoke_structured_output")
    assert res.returncode == 0, res.stderr
    assert posts.read_text(encoding="utf-8").count("post") == 1


def test_a_loaded_target_that_returns_prose_still_fails(tmp_path: Path) -> None:
    _gateway(tmp_path, [_slot("agent", "small-model", "ready")], content="Paris")
    _write_exec(tmp_path / "hal0", "exit 0")
    res = _drive(tmp_path, _SHOW)
    assert "FAILED:structured-output" in res.stdout


def test_remote_upstreams_do_not_count_as_a_bound_slot(tmp_path: Path) -> None:
    """/api/slots also lists synthetic remote upstreams; hal0/agent never
    resolves to one, so a box with only remotes has no model bound."""
    remote = {
        "name": "openrouter",
        "kind": "remote",
        "type": None,
        "model": "x",
        "status": "serving",
    }
    posts = _gateway(tmp_path, [remote, _slot("agent", None, "offline")])
    res = _drive(tmp_path, "smoke_structured_output")
    assert res.returncode == 2
    assert not posts.exists()


def test_a_target_slot_in_error_fails_without_sending_the_request(tmp_path: Path) -> None:
    """A crash-looping slot is exactly what the probe exists to catch, so it
    is a failure, not a skip; sending the request would only retry the load."""
    posts = _gateway(tmp_path, [_slot("agent", "small-model", "error")])
    _write_exec(tmp_path / "hal0", "exit 0")
    res = _drive(tmp_path, _SHOW)
    assert "FAILED:structured-output" in res.stdout
    assert "slot 'agent' is in error" in res.stderr
    assert not posts.exists()


def test_a_stale_runtime_model_id_does_not_count_as_bound(tmp_path: Path) -> None:
    """A row's model_id outlives a cleared binding; the resolver reads only the
    configured model, so hal0/agent goes to the warm agent and is probed."""
    stale = {**_slot("memory", None, "offline"), "model_id": "old-model"}
    posts = _gateway(tmp_path, [stale, _slot("agent", "big-model", "ready")])
    res = _drive(tmp_path, "smoke_structured_output")
    assert res.returncode == 0, res.stderr
    assert posts.read_text(encoding="utf-8").count("post") == 1


def test_an_unknown_state_skips_as_cold(tmp_path: Path) -> None:
    """Fail closed: only DISPATCHABLE_STATES (ready, serving, idle) are probed.
    A state this list does not know might mean the request would load it."""
    posts = _gateway(tmp_path, [_slot("agent", "small-model", "rebooting")])
    _write_exec(tmp_path / "hal0", "exit 0")
    res = _drive(tmp_path, _SHOW)
    assert "slot 'agent' is not loaded (rebooting)" in res.stdout
    assert "FAILED:structured-output" not in res.stdout
    assert not posts.exists()


def test_an_unreachable_slot_list_skips_without_a_chat_post(tmp_path: Path) -> None:
    """Fail closed: when the slot list cannot be read the probe cannot tell
    whether it would load a slot, so it skips. API reachability is covered by
    the earlier verify steps, so this is not a failure."""
    calls = tmp_path / "curl.calls"
    _write_exec(tmp_path / "curl", f'echo "$@" >> "{calls}"\nexit 22')
    _write_exec(tmp_path / "hal0", "exit 0")
    res = _drive(tmp_path, _SHOW)
    assert "structured-output probe skipped — could not read the slot list" in res.stdout
    assert "FAILED:structured-output" not in res.stdout
    assert "/v1/chat/completions" not in calls.read_text(encoding="utf-8")


def test_a_non_json_slot_list_skips_without_a_chat_post(tmp_path: Path) -> None:
    posts = _gateway(tmp_path, "<html>401 Unauthorized</html>")
    _write_exec(tmp_path / "hal0", "exit 0")
    res = _drive(tmp_path, _SHOW)
    assert "structured-output probe skipped — could not read the slot list" in res.stdout
    assert "FAILED:structured-output" not in res.stdout
    assert not posts.exists()


# ── #2952: a curl timeout is advisory, not a Verify FAILED ─────────────────


def test_probe_timeout_returns_3(tmp_path: Path) -> None:
    _gateway(tmp_path, _LOADED, post_fails=True, post_rc=28)
    res = _drive(tmp_path, "smoke_structured_output")
    assert res.returncode == 3


def test_probe_timeout_warns_without_recording_a_failure(tmp_path: Path) -> None:
    _gateway(tmp_path, _LOADED, post_fails=True, post_rc=28)
    _write_exec(tmp_path / "hal0", "exit 0")
    res = _drive(tmp_path, f"HAL0_SKIP_HINDSIGHT=1\n{_SHOW}")
    assert "structured-output probe timed out" in res.stderr
    assert "FAILED" not in res.stderr
    assert "FAILED:structured-output" not in res.stdout
    assert "FAILED:" not in res.stdout.replace("FAILED:\n", "")


def test_probe_http_error_still_fails(tmp_path: Path) -> None:
    _gateway(tmp_path, _LOADED, post_fails=True, post_rc=22)
    _write_exec(tmp_path / "hal0", "exit 0")
    res = _drive(tmp_path, _SHOW)
    assert "structured-output probe FAILED" in res.stderr
    assert "FAILED:structured-output" in res.stdout


def test_probe_bad_json_still_fails_in_the_run(tmp_path: Path) -> None:
    _gateway(tmp_path, _LOADED, content="Paris")
    _write_exec(tmp_path / "hal0", "exit 0")
    res = _drive(tmp_path, _SHOW)
    assert "structured-output probe FAILED" in res.stderr
    assert "FAILED:structured-output" in res.stdout


def test_probe_success_in_the_run_is_clean(tmp_path: Path) -> None:
    _gateway(tmp_path, _LOADED)
    _write_exec(tmp_path / "hal0", "exit 0")
    res = _drive(tmp_path, _SHOW)
    assert "structured-output probe ok" in res.stdout
    assert "FAILED:structured-output" not in res.stdout
    assert "structured-output" not in res.stderr
