"""#3467: the packaged OpenWebUI unit starts after the distro's podman auto-update.

At boot ``hal0-openwebui.service`` runs ``podman rm -f hal0-openwebui`` to clear
a container left by an unclean stop, and the distro's
``podman-auto-update.service`` (a oneshot) scans podman's containers at the same
moment. A removal inside that scan made the auto-update unit fail with status
125 on every boot. Ordering OpenWebUI after it makes the removal wait for the
scan. The order must not pull the auto-update unit in: hal0 neither enables
nor needs it.
"""

from __future__ import annotations

from tests.openwebui._owui_unit import PACKAGED_UNIT, unit_sections

_AUTO_UPDATE = "podman-auto-update.service"


def _values(lines: list[str], key: str) -> list[str]:
    prefix = f"{key}="
    out: list[str] = []
    for line in lines:
        if line.startswith(prefix):
            out.extend(line[len(prefix) :].split())
    return out


def test_the_unit_starts_after_podman_auto_update() -> None:
    sections = unit_sections(PACKAGED_UNIT.read_text(encoding="utf-8"))
    assert _AUTO_UPDATE in _values(sections.get("Unit", []), "After")


def test_the_order_does_not_pull_the_auto_update_unit_in() -> None:
    sections = unit_sections(PACKAGED_UNIT.read_text(encoding="utf-8"))
    unit = sections.get("Unit", [])
    for key in ("Wants", "Requires", "Requisite", "BindsTo", "PartOf", "Upholds"):
        assert _AUTO_UPDATE not in _values(unit, key), key


def test_the_removal_it_orders_is_still_a_pre_start_step() -> None:
    """The reason for the order: the stale-container removal before the start."""
    sections = unit_sections(PACKAGED_UNIT.read_text(encoding="utf-8"))
    pre = [ln for ln in sections.get("Service", []) if ln.startswith("ExecStartPre=")]
    assert any("podman rm -f hal0-openwebui" in ln for ln in pre)
