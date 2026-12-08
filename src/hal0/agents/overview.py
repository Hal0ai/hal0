"""Pure builders behind the agent overview route.

Every function takes already-fetched inputs and returns plain dicts, so the
route owns all I/O and each rule here is testable on its own.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from hal0.components.status import _PENDING_STATUSES

if TYPE_CHECKING:
    from hal0.agents.hermes_release import Release


def _live_dict(release: Release) -> dict[str, Any]:
    """The live release as the overview shows it."""
    data = release.data
    return {
        "id": release.id,
        "ref": release.ref,
        "describe": data.get("describe"),
        "built_at": data.get("built_at"),
        "python_minor": release.python_minor,
        "extras": list(data.get("extras") or []),
        "platform_extras": list(data.get("platform_extras") or []),
        "hal0_version": data.get("hal0_version"),
    }


def hermes_version(
    live: Release | None,
    previous: Release | None,
    pin_ref: str,
    component: dict[str, Any] | None,
) -> dict[str, Any]:
    """Version block for the Hermes card.

    ``component`` is the Hermes row of ``component_status_snapshot()``;
    ``update_available`` follows the Services page rule: installed differs
    from pinned, or the derived status is one of the pending ones.
    """
    # A box held at a `--target` override differs from the pin on purpose.
    update_available = bool(
        component is not None
        and component.get("status") != "override"
        and (
            component.get("installed") != component.get("pinned")
            or component.get("status") in _PENDING_STATUSES
        )
    )
    return {
        "live": _live_dict(live) if live is not None else None,
        "previous": (
            {"id": previous.id, "ref": previous.ref, "describe": previous.data.get("describe")}
            if previous is not None
            else None
        ),
        "pin": {"ref": pin_ref, "describe": None},
        "component": component,
        "update_available": update_available,
    }


#: ``UnitFileState`` values that mean the operator turned the gateway off
#: (``systemctl disable`` / ``mask``; ADR-0034 keeps both supported), and the
#: ones that mean it is meant to run.
_GATEWAY_OFF_FILE_STATES = frozenset({"disabled", "masked", "masked-runtime"})
_GATEWAY_ON_FILE_STATES = frozenset(
    {"enabled", "enabled-runtime", "static", "linked", "generated", "transient"}
)


def unit_file_enabled(unit_file_state: str | None) -> bool | None:
    """Whether a unit's ``UnitFileState`` says it is meant to run.

    ``False`` for ``disabled``, ``masked`` and ``masked-runtime``; ``True`` for
    ``enabled``, ``enabled-runtime``, ``static``, ``linked``, ``generated`` and
    ``transient``; ``None`` for anything else (including ``unknown``).
    """
    if unit_file_state in _GATEWAY_OFF_FILE_STATES:
        return False
    if unit_file_state in _GATEWAY_ON_FILE_STATES:
        return True
    return None


def unit_states(
    agent_active: bool | None, gateway: str | None, *, gateway_enabled: bool | None = None
) -> dict[str, Any]:
    """Systemd state of the agent unit and the gateway unit.

    ``agent_active`` is the boolean liveness probe (``None`` when systemd could
    not answer); ``gateway`` is the unit's active state string or ``None``.
    ``gateway_enabled`` says whether the gateway is meant to run (see
    :func:`unit_file_enabled`); ``None`` when that is not known.
    """
    agent = {True: "active", False: "inactive", None: "unknown"}[agent_active]
    return {"agent": agent, "gateway": gateway or "unknown", "gateway_enabled": gateway_enabled}


#: ``config_write`` phase details the card lifts to the top of the summary.
_CONFIG_WRITE_KEYS = (
    "primary_model",
    "delegation_model",
    "chat_slot_count",
    "mcp_server_count",
    "memory_provider",
    "persona",
    "terminal_tool",
    "approvals_mode",
)


def parse_timestamp(value: object) -> datetime | None:
    """An ISO-8601 timestamp as an aware datetime, or ``None`` when it is not one.

    A trailing ``Z`` is read as UTC and a naive time is taken to be UTC, so
    values written by different hal0 components compare.
    """
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def provision_summary(data: dict[str, Any] | None) -> dict[str, Any]:
    """Summarise ``provision.json`` (the last provision run) for the card.

    Phases keep file order. ``ok``/``warn``/``fail`` count phases by status;
    ``skip`` counts nowhere. The ``config_write`` phase's details are lifted
    so the card does not need the raw blob. ``reported_at`` is the newest
    phase time (as written), ``None`` when no phase carries a parseable one.
    ``data`` is ``None`` when no run has been recorded.
    """
    data = data or {}
    phases = [
        {
            "name": name,
            "status": entry.get("status"),
            "at": entry.get("at"),
            "failure_count": entry.get("failure_count"),
            "reason": entry.get("reason"),
        }
        for name, entry in (data.get("phases") or {}).items()
    ]
    config_write = ((data.get("phases") or {}).get("config_write") or {}).get("details") or {}
    stamped = [(t, p["at"]) for p in phases if (t := parse_timestamp(p["at"])) is not None]
    newest = max(stamped, key=lambda pair: pair[0], default=None)
    return {
        "present": bool(data),
        "hal0_version": data.get("hal0_version"),
        "hermes_version": data.get("hermes_version"),
        "completed_at": data.get("completed_at"),
        "reported_at": newest[1] if newest else None,
        "phases": phases,
        "ok": sum(1 for p in phases if p["status"] == "ok"),
        "warn": sum(1 for p in phases if p["status"] == "warn"),
        "fail": sum(1 for p in phases if p["status"] == "fail"),
        **{key: config_write.get(key) for key in _CONFIG_WRITE_KEYS},
    }


def _ownership_row(ownership: list[dict[str, Any]]) -> dict[str, str]:
    """Collapse the per-path ownership audit into one doctor row."""
    drifted = [f"{r['label']}: {r['detail']}" for r in ownership if r["status"] == "drift"]
    if drifted:
        return {"id": "ownership", "status": "fail", "detail": "; ".join(drifted)}
    return {"id": "ownership", "status": "ok", "detail": "no ownership drift"}


def doctor_rows(
    sqlite: dict[str, str],
    plugins: dict[str, str],
    ownership: list[dict[str, Any]],
    gateway_unit: dict[str, str] | None,
) -> list[dict[str, str]]:
    """Doctor rows for the card: interpreter, plugins, ownership, gateway unit.

    ``sqlite`` and ``plugins`` are the ``{status, detail}`` results of
    ``check_hermes_sqlite`` and ``check_hermes_plugins``; ``ownership`` is the
    row list from ``check_hermes_ownership``; ``gateway_unit`` is ``None``
    when that check is not available.
    """
    rows = [
        {"id": "interpreter", "status": sqlite["status"], "detail": sqlite["detail"]},
        {"id": "plugins", "status": plugins["status"], "detail": plugins["detail"]},
        _ownership_row(ownership),
    ]
    if gateway_unit is not None:
        rows.append(
            {
                "id": "gateway_unit",
                "status": gateway_unit["status"],
                "detail": gateway_unit["detail"],
            }
        )
    return rows


#: The root-only command that repairs ownership drift (the daemon runs as
#: ``hal0`` and cannot ``chown`` the Hermes tree itself).
_OWNERSHIP_REPAIR_COMMAND = "sudo hal0 agent reprovision hermes --repair"

#: The root-only command that installs the gateway unit. The daemon cannot: the
#: unit lives under ``/etc/systemd/system``.
_GATEWAY_INSTALL_COMMAND = "sudo hal0 agent install hermes"

#: Doctor rows whose fix is a root CLI command, with that command. Every other
#: row is fixed by a Repair job.
_DOCTOR_CLI_FIXES = {
    "ownership": _OWNERSHIP_REPAIR_COMMAND,
    "gateway_unit": _GATEWAY_INSTALL_COMMAND,
}


def _reason(reason: str, detail: str, fix: str, command: str | None = None) -> dict[str, Any]:
    """One degraded reason: what is wrong, and the card control that fixes it."""
    return {"reason": reason, "detail": detail, "fix": fix, "command": command}


def _approvals_reason(approvals: dict[str, Any]) -> dict[str, Any]:
    """The reason for ``config.yaml`` drifting from the effective approvals mode.

    A re-sync rewrites ``config.yaml`` from the operator setting, so it only
    helps when the setting (or the default) owns the mode. When
    ``overrides.yaml`` owns it the re-sync is a no-op and the operator has to
    edit that file.
    """
    if approvals.get("source") == "overrides":
        path = approvals.get("overrides_path") or "overrides.yaml"
        return _reason(
            "approvals_drift",
            f"config.yaml does not match approvals.mode in {path}",
            "none",
        )
    return _reason(
        "approvals_drift",
        f"config.yaml does not match the setting ({approvals.get('mode')})",
        "resync_approvals",
    )


def _doctor_fix(row: dict[str, Any]) -> tuple[str, str | None]:
    """The fix for one drifted doctor row: ``(fix, command)``."""
    if row["id"] == "gateway_unit" and row["status"] == "unreadable":
        return "none", None  # a read error is not a missing unit
    command = _DOCTOR_CLI_FIXES.get(row["id"])
    return ("cli", command) if command else ("repair", None)


def degraded_reasons(
    *,
    units: dict[str, Any],
    api_healthy: bool,
    provision: dict[str, Any],
    doctor: list[dict[str, Any]],
    approvals: dict[str, Any],
    gateway_settling: bool = False,
    gateway_note: str | None = None,
) -> list[dict[str, Any]]:
    """Why a running Hermes is degraded, in display order, each with its fix.

    ``gateway_down`` fires when the gateway is in a state other than ``active``,
    ``unknown`` or ``absent``, unless ``units["gateway_enabled"]`` is ``False``:
    an operator who disabled or masked the gateway (ADR-0034 keeps both) wants
    it off, and the card shows that from ``units``. ``unknown`` means the probe
    could not answer, which is not evidence of a fault. ``absent`` (no unit file)
    raises nothing here: the ``gateway_unit`` doctor row covers it, with the
    command that installs the unit. ``api_unhealthy`` needs an active gateway
    (the API server runs inside it, and an inactive gateway already produced
    ``gateway_down``) and is not raised while ``gateway_settling`` (the gateway
    is starting, reloading or in maintenance, so its API may not answer yet).
    ``gateway_note``, when given, replaces the state in the ``gateway_down``
    detail (``crash-looping (auto-restart)``).
    ``doctor_drift`` covers every doctor row whose status is not ``ok`` or
    ``absent``, one reason per distinct fix: the ``ownership`` row needs a root
    CLI command (hal0 cannot ``chown`` its own tree), the ``gateway_unit`` row
    another (hal0 cannot write ``/etc/systemd/system``), and the rest are fixed
    by a Repair job. A ``gateway_unit`` row that is ``unreadable`` (the check
    could not read Hermes' home) is a read error, not a missing unit, and has
    no fix. ``in_sync`` of ``None`` (Hermes not provisioned) is not
    drift. A ``provision`` marked ``stale`` (its report predates the live
    release) raises neither ``provision_failed`` nor ``provision_warn``, and
    neither does any single phase marked ``stale``: ``hal0 update`` rewrites
    only the ``install`` phase after a build (#2914), so the others can
    predate the live release while the report as a whole does not.
    """
    reasons: list[dict[str, Any]] = []
    gateway = units.get("gateway") or "unknown"
    if gateway not in ("active", "unknown", "absent"):
        if units.get("gateway_enabled") is not False:
            detail = f"hermes-gateway.service is {gateway_note or gateway}"
            reasons.append(_reason("gateway_down", detail, "restart_gateway"))
    elif gateway == "active" and not api_healthy and not gateway_settling:
        reasons.append(
            _reason(
                "api_unhealthy",
                "the Hermes API server did not answer its health check",
                "restart_gateway",
            )
        )

    stale = bool(provision.get("stale"))
    phases = provision.get("phases") or []
    if any(p.get("stale") for p in phases):
        # Some phases predate the live release (a converge refreshed only
        # ``install``): count the current ones alone.
        phases = [p for p in phases if not p.get("stale")]
        failed = sum(1 for p in phases if p.get("status") == "fail")
        warned = any(p.get("status") == "warn" for p in phases)
    else:
        failed = provision.get("fail", 0)
        warned = bool(provision.get("warn"))
    if stale:
        failed, warned = 0, False
    if failed:
        names = [p["name"] for p in phases if p.get("status") == "fail"]
        detail = f"{failed} provision phase(s) failed"
        reasons.append(
            _reason(
                "provision_failed", f"{detail}: {', '.join(names)}" if names else detail, "repair"
            )
        )
    if not stale and (warned or any(p.get("failure_count") for p in phases)):
        reasons.append(
            _reason("provision_warn", "the last provision run recorded warnings", "none")
        )

    # Group the drifted rows by fix, in row order, so each reason names one command.
    fixes: dict[tuple[str, str | None], list[dict[str, Any]]] = {}
    for row in doctor:
        if row.get("status") not in ("ok", "absent"):
            fixes.setdefault(_doctor_fix(row), []).append(row)
    for (fix, command), rows in fixes.items():
        detail = "; ".join(f"{row['id']}: {row['detail']}" for row in rows)
        reasons.append(_reason("doctor_drift", detail, fix, command))

    if approvals.get("in_sync") is False:
        reasons.append(_approvals_reason(approvals))
    return reasons


def hermes_phase(
    *,
    installed: bool,
    status: str,
    unit_active: bool | None,
    degraded: list[dict[str, Any]],
    job: dict[str, Any] | None,
) -> str:
    """The card's phase. First match wins.

    ``serving`` is not decided here: it needs the slot the UI holds, so the
    server answers ``ready`` and the UI upgrades it.
    """
    if not installed:
        return "not_installed"
    if job is not None and job.get("state") in ("queued", "running"):
        return "working"
    if status == "broken":
        return "broken"
    if unit_active is None:
        return "unknown"
    if not unit_active:
        return "down"
    return "degraded" if degraded else "ready"
