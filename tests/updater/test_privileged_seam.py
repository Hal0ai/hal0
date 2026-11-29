"""#1464 — self-update must work on the shipped ``User=hal0`` posture.

On a v1.0 box ``hal0-api`` runs as the unprivileged ``hal0`` service account
while ``/usr/lib/hal0`` is ``root:root 0755`` and never service-writable. Every
update path wrote that tree in-process, so ``prepare``/``commit``/``rollback``
were structurally impossible — and failed only *after* a full download +
sha256 + cosign pass, as a raw ``Permission denied``.

These tests pin the fix: the three privileged phases route through the
``hal0-update`` sudo seam when (and only when) we run as the service account,
the grant surface is exactly ``check|stage|activate|discard``, only bounded
tokens cross it, and a missing grant fails fast with remediation.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from hal0.updater.privileged import SEAM_BIN, UpdateSeam, _parse_result, main
from hal0.updater.updater import (
    UpdateError,
    UpdatePrivilegeError,
    activate_release,
    assert_release_dir_name,
    assert_trusted_release_dir,
    discard_release,
    release_dir_name,
)


class FakeRun:
    """Recording stand-in for ``subprocess.run``."""

    def __init__(self, *, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.calls: list[list[str]] = []
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, self.stderr)


def _envelope(payload: dict[str, Any]) -> str:
    return json.dumps({"hal0_update_result": payload}) + "\n"


# ── release-directory tokens: the ONLY thing that crosses the boundary ─────────


def test_release_dir_name_builds_the_expected_basename() -> None:
    assert release_dir_name("1.0.0") == "hal0-1.0.0"
    assert release_dir_name("1.0.0-rc.1") == "hal0-1.0.0-rc.1"


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "hal0",
        "hal0-",
        "hal0-..",
        "hal0-../../etc",
        "hal0-1.0.0/../root",
        "/usr/lib/hal0/hal0-1.0.0",
        "../hal0-1.0.0",
        "hal0-1.0.0 ; rm -rf /",
        "hal0-" + "a" * 200,
        "venv",
        "current",
    ],
)
def test_assert_release_dir_name_refuses_anything_that_could_escape(bad: str) -> None:
    with pytest.raises(ValueError):
        assert_release_dir_name(bad)


# ── routing: seam engaged only for the hal0 service account ────────────────────


def test_seam_is_passthrough_when_not_the_service_account(monkeypatch: Any) -> None:
    """Dev shells, CI and unit tests never have the grant — never route."""
    run = FakeRun()
    seam = UpdateSeam(run=run, is_hal0_user=lambda: False)
    assert seam.routed is False

    called: list[str] = []
    monkeypatch.setattr(
        "hal0.updater.privileged.discard_release",
        lambda name, job_id=None: called.append(name),
    )
    seam.discard("hal0-1.0.0")
    assert called == ["hal0-1.0.0"]
    assert run.calls == []


def test_stage_routes_through_sudo_with_channel_and_version() -> None:
    run = FakeRun(stdout=_envelope({"version": "1.0.0", "install_dir": "/usr/lib/hal0/hal0-1.0.0"}))
    seam = UpdateSeam(run=run, is_hal0_user=lambda: True)

    import asyncio

    result = asyncio.run(seam.stage("stable", "1.0.0"))

    assert run.calls == [["sudo", "-n", SEAM_BIN, "stage", "stable", "1.0.0"]]
    assert result["version"] == "1.0.0"


def test_stage_omits_the_version_when_unpinned() -> None:
    run = FakeRun(stdout=_envelope({"version": "1.0.0"}))
    seam = UpdateSeam(run=run, is_hal0_user=lambda: True)

    import asyncio

    asyncio.run(seam.stage("nightly"))
    assert run.calls == [["sudo", "-n", SEAM_BIN, "stage", "nightly"]]


def test_activate_and_discard_route_through_sudo() -> None:
    run = FakeRun(stdout=_envelope({"previous": "/usr/lib/hal0/hal0-0.9.9"}))
    seam = UpdateSeam(run=run, is_hal0_user=lambda: True)

    import asyncio

    out = asyncio.run(seam.activate("hal0-1.0.0"))
    seam.discard("hal0-1.0.0")

    assert run.calls == [
        ["sudo", "-n", SEAM_BIN, "activate", "hal0-1.0.0"],
        ["sudo", "-n", SEAM_BIN, "discard", "hal0-1.0.0"],
    ]
    assert out["previous"] == "/usr/lib/hal0/hal0-0.9.9"


def test_seam_argv_is_the_whole_grant_surface() -> None:
    """The sudoers grant is pinned to the binary; the verb list is the allow-list."""
    run = FakeRun(stdout=_envelope({}))
    seam = UpdateSeam(run=run, is_hal0_user=lambda: True)

    import asyncio

    asyncio.run(seam.stage("stable"))
    asyncio.run(seam.activate("hal0-1.0.0"))
    seam.discard("hal0-1.0.0")
    seam.hermes_gateway()
    seam.refresh_api_unit()
    seam.refresh_podman_forward_unit()
    seam.refresh_openwebui_unit()
    seam.refresh_agent_skills()
    seam.assert_privileges() if Path(SEAM_BIN).exists() else None

    verbs = {call[3] for call in run.calls}
    assert verbs <= {
        "check",
        "stage",
        "activate",
        "discard",
        "hermes-gateway",
        "refresh-api-unit",
        "refresh-podman-forward",
        "refresh-openwebui-unit",
        "refresh-agent-skills",
    }
    assert all(call[:3] == ["sudo", "-n", SEAM_BIN] for call in run.calls)


def test_seam_refuses_an_unknown_channel() -> None:
    import asyncio

    seam = UpdateSeam(run=FakeRun(), is_hal0_user=lambda: True)
    with pytest.raises(UpdateError):
        asyncio.run(seam.stage("evil"))


def test_seam_refuses_a_traversing_dir_name() -> None:
    seam = UpdateSeam(run=FakeRun(), is_hal0_user=lambda: True)
    with pytest.raises(UpdateError):
        seam.discard("hal0-1.0.0/../../etc")


def test_seam_surfaces_the_root_helpers_stderr_on_failure() -> None:
    run = FakeRun(returncode=1, stderr="hal0-update: cosign verify-blob failed")
    seam = UpdateSeam(run=run, is_hal0_user=lambda: True)
    with pytest.raises(UpdateError) as exc:
        seam.discard("hal0-1.0.0")
    assert "cosign verify-blob failed" in exc.value.details["stderr"]


def test_successful_stage_relays_the_childs_breadcrumbs_into_the_journal() -> None:
    """#1901 gap 2: on success the root helper's stderr (its structured log)
    was captured by ``subprocess.run`` and silently discarded — no
    ``sha256_ok`` / ``cosign_verify_ok`` / ``prepare_ok`` breadcrumb ever
    reached the parent's journal. Each captured line must now be replayed
    into the parent's own log, tagged with the seam's job_id.
    """
    from structlog.testing import capture_logs

    child_stderr = (
        "2026-08-17T00:00:00Z [info] updater.sha256_ok job_id=None digest=abc123\n"
        "2026-08-17T00:00:01Z [info] updater.cosign_verify_ok job_id=None\n"
        "2026-08-17T00:00:02Z [info] updater.prepare_ok job_id=None version=1.0.0\n"
    )
    run = FakeRun(stdout=_envelope({"version": "1.0.0"}), stderr=child_stderr)
    seam = UpdateSeam(run=run, is_hal0_user=lambda: True, job_id="job-abc123")

    import asyncio

    with capture_logs() as logs:
        result = asyncio.run(seam.stage("stable", "1.0.0"))

    assert result["version"] == "1.0.0"
    relayed = [e for e in logs if e.get("event") == "updater.privileged_child_log"]
    assert len(relayed) == 3
    assert all(e["job_id"] == "job-abc123" for e in relayed)
    assert all(e["verb"] == "stage" for e in relayed)
    assert any("sha256_ok" in e["line"] for e in relayed)
    assert any("cosign_verify_ok" in e["line"] for e in relayed)
    assert any("prepare_ok" in e["line"] for e in relayed)


def test_successful_stage_relay_survives_a_long_cleanup_tail() -> None:
    """Codex review on #1901: ``_invoke`` used to truncate stderr to its last
    4000 chars BEFORE deciding what to relay. A successful extraction can log
    one cleanup line per stale quarantine/staging directory (see
    ``_reap_stale_quarantines`` / ``_reap_stale_staging_dirs``) AFTER the
    sha256/cosign breadcrumbs, so a long enough cleanup tail pushed those
    breadcrumbs out of the relayed data — reopening the exact audit gap this
    fix exists to close. The relay must see the full, untruncated stderr.
    """
    from structlog.testing import capture_logs

    breadcrumbs = (
        "2026-08-17T00:00:00Z [info] updater.sha256_ok job_id=None digest=abc123\n"
        "2026-08-17T00:00:01Z [info] updater.cosign_verify_ok job_id=None\n"
    )
    # Pad well past the old 4000-char truncation window with cleanup noise.
    cleanup_tail = "".join(
        f"2026-08-17T00:00:{i:02d}Z [info] updater.quarantine_reaped path=/x/{i}\n"
        for i in range(2, 400)
    )
    child_stderr = breadcrumbs + cleanup_tail
    assert len(child_stderr) > 4000

    run = FakeRun(stdout=_envelope({"version": "1.0.0"}), stderr=child_stderr)
    seam = UpdateSeam(run=run, is_hal0_user=lambda: True, job_id="job-abc123")

    import asyncio

    with capture_logs() as logs:
        result = asyncio.run(seam.stage("stable", "1.0.0"))

    assert result["version"] == "1.0.0"
    relayed = [e for e in logs if e.get("event") == "updater.privileged_child_log"]
    assert any("sha256_ok" in e["line"] for e in relayed)
    assert any("cosign_verify_ok" in e["line"] for e in relayed)


def test_failed_stage_also_relays_full_stderr_to_the_journal() -> None:
    """#1940: the failure path used to relay nothing, keeping only
    ``full_stderr[-4000:]`` in the raised error's details — a diagnostic
    breadcrumb, not the durable audit trail. Relaying to the journal and
    folding a bounded tail into the error are different sinks, not a double
    record of the same thing, so the failure path must do both: the full
    stderr reaches the journal via ``_relay_child_log`` AND the raised
    error still carries its own bounded tail for quick triage.
    """
    from structlog.testing import capture_logs

    run = FakeRun(returncode=1, stderr="hal0-update: cosign verify-blob failed")
    seam = UpdateSeam(run=run, is_hal0_user=lambda: True, job_id="job-abc123")

    with capture_logs() as logs, pytest.raises(UpdateError) as exc:
        seam.discard("hal0-1.0.0")

    relayed = [e for e in logs if e.get("event") == "updater.privileged_child_log"]
    assert len(relayed) == 1
    assert relayed[0]["job_id"] == "job-abc123"
    assert relayed[0]["verb"] == "discard"
    assert "cosign verify-blob failed" in relayed[0]["line"]
    assert "cosign verify-blob failed" in exc.value.details["stderr"]


def test_failed_activate_relay_survives_a_long_cleanup_tail_after_cosign() -> None:
    """#1940: a failure occurring AFTER cosign passed (e.g. during activate)
    with a long reaping tail must not push the sha256_ok/cosign_verify_ok
    breadcrumbs out of the retained evidence — this is the run where that
    evidence matters most. The bounded 4000-char tail kept in the raised
    error's details can legitimately drop the early breadcrumbs; the journal
    relay must not, because it sees the full, untruncated stderr.
    """
    from structlog.testing import capture_logs

    breadcrumbs = (
        "2026-08-17T00:00:00Z [info] updater.sha256_ok job_id=None digest=abc123\n"
        "2026-08-17T00:00:01Z [info] updater.cosign_verify_ok job_id=None\n"
    )
    # Pad well past the old 4000-char truncation window with cleanup noise
    # that runs AFTER the breadcrumbs and before the eventual failure.
    cleanup_tail = "".join(
        f"2026-08-17T00:00:{i:02d}Z [info] updater.quarantine_reaped path=/x/{i}\n"
        for i in range(2, 400)
    )
    failure_line = "2026-08-17T00:07:00Z [error] updater.activate_failed reason=disk_full\n"
    child_stderr = breadcrumbs + cleanup_tail + failure_line
    assert len(child_stderr) > 4000
    assert "sha256_ok" not in child_stderr[-4000:]

    run = FakeRun(returncode=1, stderr=child_stderr)
    seam = UpdateSeam(run=run, is_hal0_user=lambda: True, job_id="job-abc123")

    import asyncio

    with capture_logs() as logs, pytest.raises(UpdateError) as exc:
        asyncio.run(seam.activate("hal0-1.0.0"))

    relayed = [e for e in logs if e.get("event") == "updater.privileged_child_log"]
    assert any("sha256_ok" in e["line"] for e in relayed)
    assert any("cosign_verify_ok" in e["line"] for e in relayed)
    # The bounded error detail is allowed to have lost the early breadcrumbs
    # — that's exactly why the full relay above is the fix.
    assert "sha256_ok" not in exc.value.details["stderr"]
    assert "activate_failed" in exc.value.details["stderr"]


# ── preflight: fail fast, with remediation, before any download ────────────────


def test_preflight_fails_when_the_seam_binary_is_absent(tmp_path: Path) -> None:
    seam = UpdateSeam(
        run=FakeRun(), is_hal0_user=lambda: True, seam_bin=str(tmp_path / "nope" / "hal0-update")
    )
    with pytest.raises(UpdatePrivilegeError) as exc:
        seam.assert_privileges()
    assert "install.sh" in exc.value.details["hint"]


def test_preflight_fails_when_the_grant_does_not_apply(tmp_path: Path) -> None:
    fake_bin = tmp_path / "hal0-update"
    fake_bin.write_text("#!/bin/sh\n")
    run = FakeRun(returncode=1, stderr="sudo: a password is required")
    seam = UpdateSeam(run=run, is_hal0_user=lambda: True, seam_bin=str(fake_bin))

    with pytest.raises(UpdatePrivilegeError) as exc:
        seam.assert_privileges()

    assert run.calls == [["sudo", "-n", str(fake_bin), "check"]]
    assert "/etc/sudoers.d/hal0-update" in exc.value.details["sudoers"]


def test_preflight_passes_when_the_grant_works(tmp_path: Path) -> None:
    fake_bin = tmp_path / "hal0-update"
    fake_bin.write_text("#!/bin/sh\n")
    seam = UpdateSeam(run=FakeRun(returncode=0), is_hal0_user=lambda: True, seam_bin=str(fake_bin))
    seam.assert_privileges()


def test_preflight_rejects_an_unwritable_install_root_when_unrouted(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """The pre-#1464 failure mode, now caught before the download."""
    root = tmp_path / "usr-lib" / "hal0"
    root.mkdir(parents=True)
    monkeypatch.setattr("hal0.updater.privileged._usr_lib_root", lambda: root)
    monkeypatch.setattr(os, "access", lambda *a, **k: False)

    seam = UpdateSeam(run=FakeRun(), is_hal0_user=lambda: False)
    with pytest.raises(UpdatePrivilegeError) as exc:
        seam.assert_privileges()
    assert "not writable" in exc.value.message


# ── the root-side helper's stdout contract ─────────────────────────────────────


def test_parse_result_ignores_noise_before_the_envelope() -> None:
    stdout = "WARNING: pip is being run as root\nnot json\n" + _envelope({"version": "1.0.0"})
    assert _parse_result(stdout, verb="stage") == {"version": "1.0.0"}


def test_parse_result_raises_when_no_envelope_was_emitted() -> None:
    with pytest.raises(UpdateError):
        _parse_result("only logs here\n", verb="stage")


def test_main_check_emits_an_envelope_and_exits_zero(capsys: Any) -> None:
    assert main(["check"]) == 0
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["hal0_update_result"]["ok"] is True


def test_main_rejects_an_unknown_verb(capsys: Any) -> None:
    assert main(["rm-rf"]) == 64


def test_main_revalidates_arguments_as_root(capsys: Any) -> None:
    """The wrapper's regexes are a convenience; Python is the boundary."""
    assert main(["activate", "../../etc"]) == 1
    assert main(["stage", "evil-channel"]) == 1


# ── hermes-gateway (ADR-0034 decision 6 amendment) ─────────────────────────────


def test_hermes_gateway_routes_through_sudo_with_no_arguments() -> None:
    run = FakeRun(stdout=_envelope({"action": "noop", "message": "current"}))
    seam = UpdateSeam(run=run, is_hal0_user=lambda: True)
    out = seam.hermes_gateway()
    assert run.calls == [["sudo", "-n", SEAM_BIN, "hermes-gateway"]]
    assert out["action"] == "noop"


def test_hermes_gateway_verb_outlasts_a_stop_that_runs_to_its_timeout() -> None:
    """#2895: a restart waits out TimeoutStopSec; the sudo call must not time out before systemd."""
    from hal0.agents.hermes_gateway_regen import TIMEOUT_STOP_SEC

    seen: dict[str, Any] = {}

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.update(kwargs)
        return subprocess.CompletedProcess(argv, 0, _envelope({"action": "noop"}), "")

    UpdateSeam(run=run, is_hal0_user=lambda: True).hermes_gateway()
    assert seen["timeout"] > TIMEOUT_STOP_SEC


def test_hermes_gateway_failure_raises_update_error() -> None:
    run = FakeRun(returncode=1, stderr="hal0-update: hermes gateway: loginctl failed")
    seam = UpdateSeam(run=run, is_hal0_user=lambda: True)
    with pytest.raises(UpdateError):
        seam.hermes_gateway()


def test_hermes_gateway_unrouted_non_root_is_skipped(monkeypatch: Any) -> None:
    monkeypatch.setattr("hal0.updater.privileged.os.geteuid", lambda: 1000)
    run = FakeRun()
    out = UpdateSeam(run=run, is_hal0_user=lambda: False).hermes_gateway()
    assert out["action"] == "skipped"
    assert run.calls == []


def test_hermes_gateway_unrouted_root_runs_in_process(monkeypatch: Any) -> None:
    from hal0.agents import hermes_gateway_regen as regen

    monkeypatch.setattr("hal0.updater.privileged.os.geteuid", lambda: 0)
    monkeypatch.setattr(
        regen, "regenerate_gateway_unit", lambda: regen.RegenResult("noop", "current")
    )
    run = FakeRun()
    out = UpdateSeam(run=run, is_hal0_user=lambda: False).hermes_gateway()
    assert out["action"] == "noop"
    assert run.calls == []


def test_main_hermes_gateway_emits_the_result_and_one_line(capsys: Any, monkeypatch: Any) -> None:
    from hal0.agents import hermes_gateway_regen as regen

    monkeypatch.setattr(
        regen,
        "regenerate_gateway_unit",
        lambda: regen.RegenResult(
            "regenerated",
            "hermes-gateway.service: unit rewritten, linger on for hal0",
            unit_rewritten=True,
            linger_enabled=True,
        ),
    )
    assert main(["hermes-gateway"]) == 0
    out = capsys.readouterr()
    payload = json.loads(out.out.strip().splitlines()[-1])["hal0_update_result"]
    assert payload["action"] == "regenerated" and payload["unit_rewritten"] is True
    assert out.err.strip() == (
        "hal0-update: hermes-gateway.service: unit rewritten, linger on for hal0"
    )


def test_main_hermes_gateway_takes_no_arguments(monkeypatch: Any) -> None:
    from hal0.agents import hermes_gateway_regen as regen

    called: list[bool] = []
    monkeypatch.setattr(regen, "regenerate_gateway_unit", lambda: called.append(True))
    assert main(["hermes-gateway", "/etc/passwd"]) == 1
    assert called == []


def test_main_hermes_gateway_failure_exits_one(capsys: Any, monkeypatch: Any) -> None:
    from hal0.agents import hermes_gateway_regen as regen

    def boom() -> None:
        raise regen.GatewayRegenError("loginctl enable-linger hal0 failed: nope")

    monkeypatch.setattr(regen, "regenerate_gateway_unit", boom)
    assert main(["hermes-gateway"]) == 1
    assert "loginctl enable-linger hal0 failed" in capsys.readouterr().err


# ── activate/discard against a real (HAL0_HOME) tree ───────────────────────────


def _install_root() -> Path:
    from hal0.updater.updater import _usr_lib_root

    root = _usr_lib_root()
    root.mkdir(parents=True, exist_ok=True)
    return root


def test_activate_release_swaps_the_symlink_and_reports_previous(monkeypatch: Any) -> None:
    monkeypatch.setattr("hal0.updater.updater._is_editable_install", lambda: True)
    root = _install_root()
    old = root / "hal0-0.9.9"
    new = root / "hal0-1.0.0"
    old.mkdir()
    new.mkdir()
    os.symlink(old, root / "current")

    result = activate_release("hal0-1.0.0")

    assert (root / "current").resolve() == new.resolve()
    assert Path(result["previous"]).resolve() == old.resolve()


def test_activate_release_refuses_a_missing_tree() -> None:
    _install_root()
    with pytest.raises(UpdateError):
        activate_release("hal0-9.9.9")


def test_root_boundary_refuses_a_service_writable_tree() -> None:
    """`activate` ends in `pip install`, which runs the build backend as root.

    A tree the unprivileged service account could write must never reach it —
    that would turn the narrow grant into arbitrary root code execution. The
    assertion lives at the ROOT boundary (`main`), not in the shared primitive,
    and takes an injected euid so it needs neither root nor a global
    `os.geteuid` patch (which other suites monkeypatch).
    """
    root = _install_root()
    tree = root / "hal0-1.0.0"
    tree.mkdir()

    # Group-writable: the hal0 group could plant code here before activation.
    tree.chmod(0o775)
    with pytest.raises(UpdatePrivilegeError) as exc:
        assert_trusted_release_dir(tree, euid=0)
    assert "not root-owned" in exc.value.message
    assert "chown -R root:root" in exc.value.details["hint"]

    # Not root-owned (files here belong to the test user) — refused too.
    tree.chmod(0o755)
    with pytest.raises(UpdatePrivilegeError):
        assert_trusted_release_dir(tree, euid=0)

    # Below euid 0 there is no privilege boundary to protect: never enforced.
    assert_trusted_release_dir(tree, euid=1000)


def test_main_activate_runs_the_trust_check_before_touching_the_symlink(
    monkeypatch: Any,
) -> None:
    """The refusal must land at the root boundary, not inside the primitive."""
    root = _install_root()
    (root / "hal0-1.0.0").mkdir()
    called: list[str] = []
    monkeypatch.setattr(
        "hal0.updater.privileged.activate_release", lambda *a, **k: called.append("ran") or {}
    )
    monkeypatch.setattr(
        "hal0.updater.privileged.assert_trusted_release_dir",
        lambda path, **k: (_ for _ in ()).throw(UpdatePrivilegeError("not root-owned")),
    )

    assert main(["activate", "hal0-1.0.0"]) == 1
    assert called == []


def test_discard_release_is_idempotent_and_bounded() -> None:
    root = _install_root()
    tree = root / "hal0-1.0.0"
    tree.mkdir()
    (tree / "VERSION").write_text("1.0.0")

    discard_release("hal0-1.0.0")
    assert not tree.exists()
    discard_release("hal0-1.0.0")  # idempotent

    with pytest.raises(UpdateError):
        discard_release("../../etc")


# ── refresh-agent-skills (#4091) ────────────────────────────────────────────


def test_refresh_agent_skills_routes_through_sudo_with_no_arguments() -> None:
    run = FakeRun(stdout=_envelope({"agent_skills": {"status": "shipped"}}))
    seam = UpdateSeam(run=run, is_hal0_user=lambda: True)
    out = seam.refresh_agent_skills()
    assert run.calls == [["sudo", "-n", SEAM_BIN, "refresh-agent-skills"]]
    assert out["agent_skills"]["status"] == "shipped"


def test_refresh_agent_skills_unrouted_non_root_is_skipped(monkeypatch: Any) -> None:
    monkeypatch.setattr("hal0.updater.privileged.os.geteuid", lambda: 1000)
    run = FakeRun()
    out = UpdateSeam(run=run, is_hal0_user=lambda: False).refresh_agent_skills()
    assert out == {"agent_skills": {"status": "skipped"}}
    assert run.calls == []


def test_main_refresh_agent_skills_takes_no_arguments(capsys: Any) -> None:
    assert main(["refresh-agent-skills", "/tmp/elsewhere"]) == 1
    assert "takes no arguments" in capsys.readouterr().err


def test_main_refresh_agent_skills_ships_from_the_trusted_current_tree(
    monkeypatch: Any, capsys: Any, tmp_path: Path
) -> None:
    """The source is the tree ``current`` names, after the root-owned check; nothing
    the caller passes or sets names a path."""
    import hal0.agents.bundled_skills as bs
    import hal0.updater.privileged as priv

    release = tmp_path / "hal0-9.9.9"
    release.mkdir()
    link = tmp_path / "current"
    link.symlink_to(release)
    checked: list[Path] = []
    shipped: list[Path] = []
    monkeypatch.setattr(priv, "_current_symlink", lambda: link)
    monkeypatch.setattr(priv, "assert_trusted_release_dir", lambda p: checked.append(p))
    monkeypatch.setattr(
        bs, "ship_bundled_skills", lambda p: shipped.append(p) or {"status": "shipped"}
    )
    assert main(["refresh-agent-skills"]) == 0
    assert checked == [release] and shipped == [release]
    assert '"status": "shipped"' in capsys.readouterr().out


def test_main_refresh_agent_skills_does_not_ship_from_an_untrusted_tree(
    monkeypatch: Any, tmp_path: Path
) -> None:
    import hal0.agents.bundled_skills as bs
    import hal0.updater.privileged as priv

    def refuse(_p: Path) -> None:
        raise UpdateError("not root-owned", details={})

    shipped: list[Path] = []
    monkeypatch.setattr(priv, "_current_symlink", lambda: tmp_path)
    monkeypatch.setattr(priv, "assert_trusted_release_dir", refuse)
    monkeypatch.setattr(bs, "ship_bundled_skills", lambda p: shipped.append(p) or {})
    assert main(["refresh-agent-skills"]) == 1
    assert shipped == []


def test_converge_agent_skills_never_raises(monkeypatch: Any) -> None:
    from hal0.updater import updater as upd

    def boom(self: Any) -> dict[str, Any]:
        raise UpdateError("bad cmd: refresh-agent-skills", details={})

    monkeypatch.setattr(UpdateSeam, "refresh_agent_skills", boom)
    assert upd.converge_agent_skills(job_id="j") == "failed"
    monkeypatch.setattr(
        UpdateSeam, "refresh_agent_skills", lambda self: {"agent_skills": {"status": "shipped"}}
    )
    assert upd.converge_agent_skills(job_id="j") == "shipped"
