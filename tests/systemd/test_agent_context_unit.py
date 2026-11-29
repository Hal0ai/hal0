"""render-context runs as hal0 in ``hal0-agent-context@.service`` (ADR-0065 section 2).

It used to be ``ExecStartPre=-/usr/local/bin/hal0-agent %i render-context`` in
the agent's own unit. The oneshot keeps that hook's behaviour: it runs before
every start of the agent, with the same environment, and a failure never
blocks the agent (``Wants=``, not ``Requires=``).
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SYSTEMD = REPO / "installer" / "systemd"
CONTEXT_UNIT = SYSTEMD / "hal0-agent-context@.service"
TEMPLATE = SYSTEMD / "hal0-agent@.service"
DROPIN = SYSTEMD / "hal0-agent@hermes.service.d" / "10-hal0.conf"
INSTALL_SH = REPO / "installer" / "install.sh"
UNINSTALL_SH = REPO / "installer" / "uninstall.sh"


def _directives(text: str) -> list[tuple[str, str, str]]:
    """``(section, key, value)`` for every directive line."""
    out: list[tuple[str, str, str]] = []
    section = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
            continue
        key, _, value = line.partition("=")
        out.append((section, key.strip(), value.strip()))
    return out


def _values(text: str, section: str, key: str) -> list[str]:
    return [v for s, k, v in _directives(text) if s == section and k == key]


def test_the_oneshot_runs_render_context_as_hal0() -> None:
    text = CONTEXT_UNIT.read_text(encoding="utf-8")
    assert _values(text, "Service", "Type") == ["oneshot"]
    assert _values(text, "Service", "User") == ["hal0"]
    assert _values(text, "Service", "Group") == ["hal0"]
    assert _values(text, "Service", "ExecStart") == ["/usr/local/bin/hal0-agent %i render-context"]
    # Goes inactive after each run, so the agent's next start runs it again.
    assert _values(text, "Service", "RemainAfterExit") == []
    # A oneshot has no start timeout by default: it must have one.
    assert _values(text, "Service", "TimeoutStartSec") == ["90"]
    assert _values(text, "Service", "NoNewPrivileges") == ["yes"]
    assert _values(text, "Service", "ProtectSystem") == ["strict"]
    # No [Install]: it is only ever pulled in by the agent unit.
    assert not any(s == "Install" for s, _, _ in _directives(text))


def test_the_oneshot_gets_the_environment_the_exec_start_pre_had() -> None:
    have = {
        (k, v)
        for s, k, v in _directives(CONTEXT_UNIT.read_text(encoding="utf-8"))
        if s == "Service" and k in ("Environment", "EnvironmentFile")
    }
    agent = [
        (k, v)
        for text in (TEMPLATE.read_text(encoding="utf-8"), DROPIN.read_text(encoding="utf-8"))
        for s, k, v in _directives(text)
        if s == "Service" and k in ("Environment", "EnvironmentFile")
    ]
    assert agent
    for item in agent:
        assert item in have, item


def test_the_oneshot_writes_where_the_agent_unit_let_it() -> None:
    text = CONTEXT_UNIT.read_text(encoding="utf-8")
    (rw,) = _values(text, "Service", "ReadWritePaths")
    paths = {p.lstrip("-") for p in rw.split()}
    assert paths == {"/var/lib/hal0", "/etc/hal0", "/var/log/hal0", "/run/hal0"}
    # Paths a box may not have yet are optional, so they cannot fail the unit.
    assert "/var/lib/hal0" in rw.split()
    assert "-/run/hal0" in rw.split()


def test_the_agent_unit_no_longer_runs_render_context() -> None:
    for text in (TEMPLATE.read_text(encoding="utf-8"), DROPIN.read_text(encoding="utf-8")):
        assert not [
            v
            for _, k, v in _directives(text)
            if k.startswith("ExecStart") and "render-context" in v
        ]


def test_the_agent_pulls_the_oneshot_in_softly_and_waits_for_it() -> None:
    text = DROPIN.read_text(encoding="utf-8")
    assert "hal0-agent-context@%i.service" in _values(text, "Unit", "Wants")
    assert "hal0-agent-context@%i.service" in _values(text, "Unit", "After")
    for hard in ("Requires", "Requisite", "BindsTo", "PartOf"):
        for unit_text in (text, TEMPLATE.read_text(encoding="utf-8")):
            assert not [v for _, k, v in _directives(unit_text) if k == hard and "context" in v]


def test_install_writes_the_oneshot_next_to_the_template(tmp_path: Path) -> None:
    text = INSTALL_SH.read_text(encoding="utf-8")
    start = text.index('AGENT_UNIT_SRC="${REPO_ROOT}/installer/systemd/hal0-agent@.service"')
    end = text.index('    AGENT_DROPIN_SRC="', start)
    unit_dir = tmp_path / "units"
    unit_dir.mkdir()
    script = (
        'info() { echo "INFO: $*"; }\nwarn() { echo "WARN: $*"; }\n'
        f'REPO_ROOT="{REPO}"\nUNIT_DIR="{unit_dir}"\n' + text[start:end] + "fi\n"
    )
    subprocess.run(["bash", "-euo", "pipefail", "-c", script], check=True, capture_output=True)
    assert (unit_dir / "hal0-agent@.service").read_text() == TEMPLATE.read_text()
    assert (unit_dir / "hal0-agent-context@.service").read_text() == CONTEXT_UNIT.read_text()


def test_uninstall_removes_the_oneshot() -> None:
    text = UNINSTALL_SH.read_text(encoding="utf-8")
    assert re.search(r'"\$\{UNIT_DIR\}/hal0-agent-context@\.service" \\$', text, re.MULTILINE)
