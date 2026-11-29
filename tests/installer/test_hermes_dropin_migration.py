"""Hermes drop-in ships as 10-hal0.conf; legacy override.conf migrates safely (#2391).

hal0 used to ship the drop-in as ``override.conf`` (the name ``systemctl edit``
hands the operator). The installer now writes ``10-hal0.conf`` and removes a
legacy ``override.conf`` only when its sha256 matches a version hal0 shipped.
Driven by extracting the drop-in block from install.sh and running it against
a tmp ``UNIT_DIR`` (same technique as ``test_api_unit_journal_group.py``).
"""

from __future__ import annotations

import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
INSTALL_SH = REPO / "installer" / "install.sh"
SHIPPED = REPO / "installer" / "systemd" / "hal0-agent@hermes.service.d" / "10-hal0.conf"
# The last content hal0 shipped as override.conf (sha256 9ef07ea4…, the first
# entry in install.sh's allow-list). 10-hal0.conf has moved on since (the
# HERMES_DASHBOARD_TUI line went in #2615 PR 4), so the migration test needs
# the frozen bytes, not today's drop-in.
LAST_SHIPPED_OVERRIDE = (
    Path(__file__).parent / "fixtures" / "hermes-override-conf-last-shipped.conf"
)


def _run(tmp_path: Path, legacy: str | None) -> tuple[Path, str]:
    text = INSTALL_SH.read_text(encoding="utf-8")
    start = text.index('    AGENT_DROPIN_SRC="')
    end = text.index("    # Session-start hook: inject-system-state.sh", start)
    unit_dir = tmp_path / "units"
    dropin_dir = unit_dir / "hal0-agent@hermes.service.d"
    dropin_dir.mkdir(parents=True)
    if legacy is not None:
        (dropin_dir / "override.conf").write_text(legacy, encoding="utf-8")
    script = (
        'info() { echo "INFO: $*"; }\nwarn() { echo "WARN: $*"; }\n'
        f'REPO_ROOT="{REPO}"\nUNIT_DIR="{unit_dir}"\n' + text[start:end]
    )
    proc = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script], capture_output=True, text=True, check=True
    )
    return dropin_dir, proc.stdout + proc.stderr


def test_fresh_install_writes_10_hal0_conf(tmp_path: Path) -> None:
    d, _ = _run(tmp_path, None)
    assert (d / "10-hal0.conf").read_text() == SHIPPED.read_text()
    assert not (d / "override.conf").exists()


def test_hash_matched_override_conf_is_removed(tmp_path: Path) -> None:
    # A legacy override.conf byte-identical to a version hal0 shipped.
    d, out = _run(tmp_path, LAST_SHIPPED_OVERRIDE.read_text())
    assert not (d / "override.conf").exists()
    assert (d / "10-hal0.conf").exists()
    assert "WARN" not in out


def test_operator_edited_override_conf_is_kept_with_warning(tmp_path: Path) -> None:
    edited = SHIPPED.read_text() + "\nEnvironment=OPERATOR_TWEAK=1\n"
    d, out = _run(tmp_path, edited)
    assert (d / "override.conf").read_text() == edited
    assert (d / "10-hal0.conf").exists()
    assert "operator-owned" in out and "re-declares" in out


def test_warning_names_redeclared_hal0_directives(tmp_path: Path) -> None:
    # Stock file plus an operator line, as `systemctl edit` would leave it.
    edited = SHIPPED.read_text() + "\nEnvironment=OPERATOR_TWEAK=1\n"
    _, out = _run(tmp_path, edited)
    assert "re-declares or resets hal0-owned directives" in out
    for name in ("Wants", "EnvironmentFile", "Environment=HERMES_HOME"):
        assert name in out
    assert "OPERATOR_TWEAK" not in out.split("re-declares")[1]


def test_warning_omits_directive_list_when_no_overlap(tmp_path: Path) -> None:
    _, out = _run(tmp_path, "[Service]\nNice=5\n")
    assert out.count("WARN") == 1
    assert "re-declares" not in out


def test_quoted_environment_form_is_detected(tmp_path: Path) -> None:
    _, out = _run(tmp_path, '[Service]\nEnvironment="HAL0_INFERENCE_BASE=http://x"\n')
    listed = out.split("re-declares or resets hal0-owned directives:")[1].split(".")[0]
    assert listed.strip() == "Environment=HAL0_INFERENCE_BASE"


def test_unreadable_override_does_not_fail_install(tmp_path: Path) -> None:
    # Non-UTF8 / odd content must never abort the install under set -euo pipefail.
    d, out = _run(tmp_path, "\xff\xfe[Service\n")
    assert (d / "10-hal0.conf").exists()
    assert "WARN" in out


def test_empty_reset_line_is_named(tmp_path: Path) -> None:
    _, out = _run(tmp_path, "[Service]\nEnvironmentFile=\n")
    assert "re-declares or resets" in out
    assert out.split("directives:")[1].split(".")[0].strip() == "EnvironmentFile"


def test_old_render_context_exec_start_pre_is_called_out(tmp_path: Path) -> None:
    # render-context moved to hal0-agent-context@ (ADR-0065); an operator
    # copy of an old drop-in would still run it inside the agent unit.
    _, out = _run(
        tmp_path, "[Service]\nExecStartPre=-/usr/local/bin/hal0-agent %i render-context\n"
    )
    assert "still runs render-context" in out
    assert "hal0-agent-context@hermes.service" in out


def test_no_render_context_call_out_without_one(tmp_path: Path) -> None:
    _, out = _run(tmp_path, "[Service]\nNice=5\n")
    assert "render-context" not in out
