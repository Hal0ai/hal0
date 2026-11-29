"""#2446: ``hal0 doctor perms`` audits and repairs the FLM store link.

The installer runs ``doctor perms --fix --force`` before every service start,
so this is also the upgrade path for boxes whose FLM pulls already stranded in
``$HOME/.config/flm/models``. The filesystem logic lives in
``hal0.providers.flm`` (``tests/providers/test_flm_store_repair.py``); these
tests pin the command's wiring: drift is reported, ``--fix`` runs the repair as
root, a conflict fails the command, and nothing is written without ``--fix``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from hal0.cli import doctor_commands as dc
from hal0.install import perms as perms_mod
from hal0.providers import flm as flm_mod

_real_audit = flm_mod.audit_host_flm_store_link

_DRIFT = [
    {
        "path": "/var/lib/hal0/.config/flm/models",
        "label": "flm cache → FLM store link",
        "status": "drift",
        "detail": "real directory (1 entries): host pulls land here",
    }
]
_CLEAN = [
    {
        "path": "/var/lib/hal0/.config/flm/models",
        "label": "flm cache → FLM store link",
        "status": "ok",
        "detail": "links to /var/lib/hal0/models/flm/models",
    }
]


@pytest.fixture
def isolated(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Silence every other ``doctor perms`` surface; record FLM repair calls."""
    state: dict[str, Any] = {"audits": [_DRIFT, _CLEAN], "repairs": 0}
    monkeypatch.setattr(dc, "detect_editable_root", lambda start: None)
    monkeypatch.setattr(dc, "check_hermes_ownership", lambda **kw: [])
    monkeypatch.setattr(perms_mod, "plan", lambda table=None, **kw: perms_mod.OwnershipPlan(()))

    def _audit() -> list[dict[str, str]]:
        return state["audits"].pop(0) if len(state["audits"]) > 1 else state["audits"][0]

    def _repair() -> list[str]:
        state["repairs"] += 1
        return ["/var/lib/hal0/.config/flm/models → /var/lib/hal0/models/flm/models"]

    monkeypatch.setattr(flm_mod, "audit_host_flm_store_link", _audit)
    monkeypatch.setattr(flm_mod, "repair_host_flm_store_link", _repair)
    return state


def _run(*args: str) -> Any:
    return CliRunner().invoke(dc.app, ["perms", *args])


def test_audit_reports_drift_and_writes_nothing(isolated: dict[str, Any]) -> None:
    result = _run()
    assert result.exit_code == 1, result.output
    assert "FLM store link" in result.output
    assert "doctor perms --fix" in result.output
    assert isolated["repairs"] == 0


def test_fix_as_root_repairs_and_exits_clean(
    isolated: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dc.os, "geteuid", lambda: 0)
    result = _run("--fix", "--force")
    assert isolated["repairs"] == 1
    assert result.exit_code == 0, result.output
    assert "ownership clean" in result.output


def test_fix_without_root_refuses(
    isolated: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dc.os, "geteuid", lambda: 1000)
    result = _run("--fix", "--force")
    assert result.exit_code == 1
    assert "needs root" in result.output
    assert isolated["repairs"] == 0


def test_conflict_fails_the_command(
    isolated: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dc.os, "geteuid", lambda: 0)
    isolated["audits"] = [_DRIFT]

    def _conflict() -> list[str]:
        raise flm_mod.FLMStoreLinkError("both hold Gemma3-1B-NPU2. Nothing was deleted")

    monkeypatch.setattr(flm_mod, "repair_host_flm_store_link", _conflict)
    result = _run("--fix", "--force")
    assert result.exit_code == 1
    assert "Gemma3-1B-NPU2" in result.output


def test_json_carries_flm_drift(isolated: dict[str, Any]) -> None:
    result = _run("--json")
    assert result.exit_code == 1
    assert "/var/lib/hal0/.config/flm/models" in result.output


# ── #3480 review: the audit never ends the command, and output is plain ───────


def test_an_audit_error_is_a_not_checked_row_and_perms_continues(
    isolated: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def _broken() -> list[dict[str, str]]:
        raise RuntimeError("audit bug")

    monkeypatch.setattr(flm_mod, "audit_host_flm_store_link", _broken)
    monkeypatch.setattr(dc.os, "geteuid", lambda: 0)
    result = _run("--fix", "--force")
    assert "Traceback" not in result.output and result.exception is None, result.output
    assert "not checked" in result.output
    assert isolated["repairs"] == 0  # a row that could not be checked is never repaired


def test_fix_with_only_a_not_checked_row_repairs_nothing(
    isolated: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    unknown = [
        {
            "path": "hal0.toml",
            "label": "FLM stores",
            "status": "unknown",
            "detail": "cannot read the config (not valid TOML): the FLM stores were not checked",
        }
    ]
    isolated["audits"] = [unknown]
    monkeypatch.setattr(dc.os, "geteuid", lambda: 0)
    result = _run("--fix", "--force")
    assert result.exception is None, result.output
    assert isolated["repairs"] == 0


def test_a_refusal_with_markup_and_escapes_prints_as_plain_text(
    isolated: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def _refuse() -> list[str]:
        raise flm_mod.FLMStoreLinkError("holds [bold red]X[/] and evil\x1b[2J folders")

    monkeypatch.setattr(flm_mod, "repair_host_flm_store_link", _refuse)
    monkeypatch.setattr(dc.os, "geteuid", lambda: 0)
    result = _run("--fix", "--force")
    assert result.exception is None or isinstance(result.exception, SystemExit), result.output
    assert "[bold red]X[/]" in result.output
    assert "\x1b[2J" not in result.output


def test_a_re_audit_that_fails_after_a_repair_is_not_reported_clean(
    isolated: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = {"n": 0}

    def _audit() -> list[dict[str, str]]:
        calls["n"] += 1
        if calls["n"] == 1:
            return _DRIFT
        raise RuntimeError("audit bug")

    monkeypatch.setattr(flm_mod, "audit_host_flm_store_link", _audit)
    monkeypatch.setattr(dc.os, "geteuid", lambda: 0)
    result = _run("--fix", "--force")
    assert isolated["repairs"] == 1
    assert "not checked after the repair" in result.output
    assert result.exit_code == 1, result.output
    assert "ownership clean" not in result.output


def test_audit_rows_print_without_control_characters(
    isolated: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Through the real audit and the doctor's renderer: no escape byte reaches output."""
    import os

    monkeypatch.setattr(flm_mod, "audit_host_flm_store_link", _real_audit)
    home = tmp_path / "home"
    default = home / ".config" / "flm" / "models"
    store = tmp_path / "evil\x1b[2Jstore" / "flm" / "models"
    store.mkdir(parents=True)
    default.parent.mkdir(parents=True)
    monkeypatch.setattr("hal0.config.paths.default_flm_models_dir", lambda: str(default))
    monkeypatch.setattr("hal0.config.paths.flm_models_dir", lambda: str(store))
    monkeypatch.setattr(flm_mod, "_service_ids", lambda: (os.getuid(), os.getgid()))
    result = _run()
    assert "\x1b[2J" not in result.output
    assert "FLM (NPU) store link" in result.output


# ── #4297: --json never reports an unchecked FLM link as clean ──────────────

_UNKNOWN = [
    {
        "path": "hal0.toml",
        "label": "FLM stores",
        "status": "unknown",
        "detail": "cannot read the config (not valid TOML): the FLM stores were not checked",
    }
]


def _json_diagnoses(output: str) -> list[dict[str, Any]]:
    import json

    payload = json.loads(output)
    return payload["diagnoses"] if isinstance(payload, dict) else payload


def test_json_names_an_unchecked_flm_link_as_not_checked(isolated: dict[str, Any]) -> None:
    isolated["audits"] = [_UNKNOWN]
    result = _run("--json")
    assert result.exception is None or isinstance(result.exception, SystemExit), result.output
    diagnoses = _json_diagnoses(result.output)
    summaries = [d["summary"] for d in diagnoses]
    assert "FLM store link clean" not in summaries
    [skipped] = [d for d in diagnoses if d["id"] == "HAL0-DOCTOR-SKIPPED"]
    assert skipped["severity"] == "warn"
    assert "not checked" in skipped["summary"]
    assert "not valid TOML" in skipped["summary"]
    assert skipped["next_steps"] == []


def test_json_names_a_failed_flm_audit_as_not_checked(
    isolated: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def _broken() -> list[dict[str, str]]:
        raise RuntimeError("audit bug")

    monkeypatch.setattr(flm_mod, "audit_host_flm_store_link", _broken)
    result = _run("--json")
    diagnoses = _json_diagnoses(result.output)
    assert "FLM store link clean" not in [d["summary"] for d in diagnoses]
    assert any(
        d["id"] == "HAL0-DOCTOR-SKIPPED"
        and d["severity"] == "warn"
        and "RuntimeError" in d["summary"]
        for d in diagnoses
    )


def test_json_overall_is_warn_for_an_unchecked_flm_link(isolated: dict[str, Any]) -> None:
    from hal0.diagnostics import Diagnosis, overall_verdict

    isolated["audits"] = [_UNKNOWN]
    diagnoses = _json_diagnoses(_run("--json").output)
    assert (
        overall_verdict(
            [
                Diagnosis(**{k: d[k] for k in ("id", "severity", "confidence", "summary")})
                for d in diagnoses
            ]
        )
        == "warn"
    )
    assert "HAL0-DOCTOR-OK" in [d["id"] for d in diagnoses]  # the other three checks were clean
    assert "FLM store link clean" not in [d["summary"] for d in diagnoses]


def test_json_clean_flm_link_is_still_ok_at_info(isolated: dict[str, Any]) -> None:
    isolated["audits"] = [_CLEAN]
    result = _run("--json")
    assert result.exit_code == 0, result.output
    diagnoses = _json_diagnoses(result.output)
    assert {d["id"] for d in diagnoses} == {"HAL0-DOCTOR-OK"}
    assert {d["severity"] for d in diagnoses} == {"info"}
    assert "FLM store link clean" in [d["summary"] for d in diagnoses]


def test_json_with_no_flm_on_the_box_stays_ok_at_info(isolated: dict[str, Any]) -> None:
    """A legitimate skip (no NPU, FLM not installed: the audit has no rows) is
    not a warning."""
    isolated["audits"] = [[]]
    result = _run("--json")
    assert result.exit_code == 0, result.output
    diagnoses = _json_diagnoses(result.output)
    assert {(d["id"], d["severity"]) for d in diagnoses} == {("HAL0-DOCTOR-OK", "info")}


def test_json_bounds_a_long_not_checked_reason(isolated: dict[str, Any]) -> None:
    isolated["audits"] = [[{**_UNKNOWN[0], "detail": "x" * 5000}]]
    [skipped] = [
        d for d in _json_diagnoses(_run("--json").output) if d["id"] == "HAL0-DOCTOR-SKIPPED"
    ]
    assert len(skipped["summary"]) < 400 and skipped["summary"].endswith("…")
