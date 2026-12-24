"""``hal0 doctor all`` — one read-only evidence pass over the box (§21.4).

The individual ``doctor`` subcommands each audit one surface (``perms``,
``models``, ``profiles``) and ``doctor verify`` renders the
live-API report card. ``doctor all`` composes the *read-only* evidence into a
single roll-up so an operator (or a bug report) gets the whole picture in one
command, with ``--json`` for machine consumers.

It re-uses the tested :class:`hal0.cli.doctor_verify.Check` row type and the
verify report-card classifiers (API, runners, DNS, capabilities, memory,
OpenWebUI, Hermes), then adds the broader health rows the retrofit calls for:
auth posture, model-store integrity, a stale-dashboard
``HAL0_UI_DIST`` override (#1589), bound slot ports, the ``hal0.target``
boot-enable anchor (r5-sync-assessment §6.1), the privileged sudo seams
every slot op + self-update runs through (#1465), whether the bundled agent
shares ``hal0-api``'s UID (ADR-0002 — advisory, it is the shipped default),
and the context window behind
Hermes' anchor model (#1867 — the smoke probes never run on an in-place
upgrade, which is the only shape that defect survives in). It also flags a
Hermes ``config.yaml`` whose ``approvals.mode`` drifted from the operator's
command-approvals setting (advisory).

Read-only — there is no ``--fix`` here; the per-surface subcommands own
repair. The one exception to pure reads is the memory extraction speed row
(#2353), which may run one bounded completion against the extraction slot
(<= 512 prompt + 32 decode tokens, capped at 30 s). Exit codes:

* 0 — everything clean (advisory ``warn`` rows may still print)
* 1 — at least one non-critical ``fail`` (actionable finding)
* 2 — a critical row failed (API unreachable / zero healthy runners)
"""

from __future__ import annotations

import contextlib
import grp
import json as jsonlib
import os
import pwd
import re
import shutil
import sqlite3
import stat
import subprocess
import time
import tomllib
from collections.abc import Callable
from functools import wraps
from pathlib import Path
from typing import TYPE_CHECKING, Any, ParamSpec

import typer
from rich.console import Console
from rich.table import Table
from rich.text import Text

from hal0.cli.doctor_verify import (
    _FAIL,
    _PASS,
    _WARN,
    Check,
    build_checks,
    gather_payloads,
)
from hal0.config import paths
from hal0.system.seam_check import REMEDIATION, SeamStatus, probe_seams

if TYPE_CHECKING:
    from hal0.bridge.hermes_client import HermesGateway
    from hal0.bridge.store import BridgeStore

console = Console()

_P = ParamSpec("_P")


def _file_problem(exc: BaseException) -> str:
    """What is wrong with a file, for a doctor detail, never its text.

    A refusal gives its reason; a YAML error gives its type and the line and
    column only (PyYAML's own message quotes lines of the file, which in a
    Hermes config.yaml can hold a key); anything else gives its type."""
    import yaml

    from hal0.agents import agent_files
    from hal0.agents import hermes_provision as hp

    if isinstance(exc, agent_files.REFUSED_ERRORS):
        return agent_files.refusal_reason(exc)
    if isinstance(exc, yaml.YAMLError):
        return hp._yaml_error_summary(exc)
    return type(exc).__name__


def _can_list(path: Path) -> bool:
    """Whether this account can list directory ``path``, tried by descriptor
    (no link followed); only a permission error answers ``False``."""
    from hal0.agents import agent_files

    try:
        agent_files.list_dir(path)
    except PermissionError:
        return False
    except OSError:
        return True
    return True


def _report_unreadable(
    key: str, label: str
) -> Callable[[Callable[_P, Check]], Callable[_P, Check]]:
    """Keep filesystem errors, including errors in helpers, local to their doctor row."""

    def decorate(check: Callable[_P, Check]) -> Callable[_P, Check]:
        @wraps(check)
        def guarded(*args: _P.args, **kwargs: _P.kwargs) -> Check:
            try:
                return check(*args, **kwargs)
            except OSError as exc:
                return Check(
                    key,
                    label,
                    _WARN,
                    f"could not run this check as this user: {exc} — "
                    "re-run with `sudo hal0 doctor all`",
                )

        return guarded

    return decorate


# ── extra read-only classifiers (pure — take parsed JSON, return a Check) ──────


def check_auth_posture(auth: dict[str, Any] | None) -> Check:
    """Auth exposure posture from ``GET /api/auth/status`` (advisory, #1822).

    ``auth_required`` + ``has_admin_key`` describe whether the box gates
    access; ``lan_exposed`` (added for #1822) says whether the bind reaches
    beyond loopback. The old version of this check printed PASS "dev/loopback"
    for ANY box with ``auth_required`` off, never looking at the bind — a
    LAN-bound, auth-off box (hal0-api's shipped default) got a clean bill of
    health while reachable from every device on the network. Missing
    ``lan_exposed`` from an older API build degrades to ``False`` (unknown ->
    assume loopback) rather than raising, so this stays advisory-safe.
    """
    if auth is None:
        return Check("auth", "Auth posture", _WARN, "auth status unreachable")
    required = bool(auth.get("auth_required"))
    has_key = bool(auth.get("has_admin_key"))
    lan_exposed = bool(auth.get("lan_exposed"))
    if not required:
        if lan_exposed:
            if not has_key:
                return Check(
                    "auth",
                    "Auth posture",
                    _WARN,
                    "reachable from your network with auth off and no admin key set — every "
                    "route, including model pulls, slot deletes and config writes, is "
                    "unauthenticated from any LAN device. Mint an admin key with "
                    "`sudo hal0 auth reset-key` (other devices then need it for admin routes), "
                    "then `hal0 auth require on` to require a key everywhere, or bind "
                    "loopback (HAL0_BIND_HOST=127.0.0.1) to close this.",
                )
            return Check(
                "auth",
                "Auth posture",
                _WARN,
                "reachable from your network with auth off — other devices must sign in "
                "with the admin key for admin routes (settings, memory, logs, approvals, "
                "model pulls, slot and config changes), but inference (/v1), the memory "
                "tool mount (/mcp/memory) and the slot, model and hardware lists "
                "stay open to any LAN device. `hal0 auth require on` requires a key for "
                "those too; binding loopback (HAL0_BIND_HOST=127.0.0.1) takes the box off "
                "the LAN.",
            )
        return Check("auth", "Auth posture", _PASS, "open (auth not required — dev/loopback)")
    if not has_key:
        return Check(
            "auth",
            "Auth posture",
            _WARN,
            "auth required but no admin key set — mint one (HAL0_ADMIN_KEY) with "
            "`sudo hal0 auth reset-key` so an operator can log in",
        )
    return Check("auth", "Auth posture", _PASS, "auth required, admin key configured")


# ── local callers (ADR-0065 section 5, #4184) — read GET /api/auth/local-callers ──


def _local_callers_unavailable(key: str, label: str, auth: dict[str, Any] | None) -> Check:
    """The row's answer when the ADMIN report could not be read."""
    if auth is None:
        why = "hal0-api did not answer"
    else:
        why = (
            "GET /api/auth/local-callers needs the admin tier (or hal0-api is older than "
            "this CLI); re-run with `sudo hal0 doctor all`, or export HAL0_ADMIN_KEY"
        )
    return Check(key, label, _WARN, f"could not run this check: {why}")


def check_local_attribution(report: dict[str, Any] | None, *, auth: dict[str, Any] | None) -> Check:
    """Whether hal0-api can tell which account a local connection comes from (#4184).

    Reports the start-up self-test and the lookup path it chose. It fails when
    neither path attributes hal0-api's own test connection, which is what the
    enforcing half (#4280) will need. Nothing reads this to decide access.
    """
    key, label = "local-attribution", "Local attribution"
    if report is None:
        return _local_callers_unavailable(key, label, auth)
    attribution = report.get("attribution") or {}
    test = attribution.get("self_test") or {}
    forwarded = report.get("forwarded") or {}
    if forwarded.get("source") == "environment":
        return Check(
            key,
            label,
            _WARN,
            "hal0-api is not running under `hal0 serve`, so no local connection is "
            "attributed; start it with `hal0 serve` (the hal0-api unit does)",
        )
    if not test.get("ran"):
        return Check(key, label, _WARN, "the start-up check has not run yet")
    detail = test.get("detail") or {}
    if not test.get("ok"):
        reasons = "; ".join(f"{path}: {why}" for path, why in sorted(detail.items()))
        return Check(
            key,
            label,
            _FAIL,
            "neither kernel lookup attributes a local connection to its account "
            f"({reasons}); local callers all read as unattributed",
        )
    paths = ", ".join(test.get("paths") or [])
    timing = attribution.get("lookup_ms") or {}
    tail = ""
    if timing.get("p50") is not None:
        tail = f"; lookup p50 {timing['p50']} ms, p99 {timing.get('p99')} ms"
    return Check(key, label, _PASS, f"local connections are attributed (path: {paths}){tail}")


def _top(counts: dict[str, int], limit: int = 5) -> str:
    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
    return ", ".join(f"{name} ({n})" for name, n in ordered)


def check_loopback_keyless(report: dict[str, Any] | None, *, auth: dict[str, Any] | None) -> Check:
    """Keyless ADMIN requests from the box since hal0-api started (warn-only rule 1, #4184).

    These are admitted today. Once rule 1 is enforced (#4281) each needs a
    credential, so the row names who makes them and where.
    """
    key, label = "loopback-keyless", "Loopback keyless ADMIN"
    if report is None:
        return _local_callers_unavailable(key, label, auth)
    if not report.get("has_admin_key"):
        return Check(key, label, _PASS, "no admin key on this box: rule 1 does not apply")
    counts = report.get("loopback_keyless") or {}
    total = int(counts.get("total") or 0)
    if total == 0:
        return Check(
            key, label, _PASS, "no keyless ADMIN request from the box since hal0-api started"
        )
    return Check(
        key,
        label,
        _WARN,
        f"{total} keyless ADMIN request(s) from the box since hal0-api started; "
        f"by account: {_top(counts.get('by_account') or {})}; "
        f"by route: {_top(counts.get('by_route') or {})}. They are admitted today and will "
        "need a credential once rule 1 is enforced: run the CLI as `sudo hal0 ...`, or "
        "send the admin key",
    )


def _allow_list(value: Any) -> list[str]:
    if isinstance(value, list | tuple):
        return [str(v).strip() for v in value if str(v).strip()]
    return [part.strip() for part in str(value or "").split(",") if part.strip()]


def _beyond_loopback(entries: list[str]) -> list[str]:
    import ipaddress

    wide: list[str] = []
    for entry in entries:
        if entry.startswith("unix:"):
            continue
        try:
            if ipaddress.ip_network(entry, strict=False).is_loopback:
                continue
        except ValueError:
            pass
        wide.append(entry)
    return wide


def check_forwarded_allow_ips(
    report: dict[str, Any] | None, *, auth: dict[str, Any] | None
) -> Check:
    """WARN when uvicorn trusts ``X-Forwarded-For`` from more than loopback (#4184).

    uvicorn rewrites a request's address from that header for every peer on its
    trusted list (``FORWARDED_ALLOW_IPS``, 127.0.0.1 by default), and hal0's
    sign-in decisions read the rewritten address.
    """
    key, label = "forwarded-allow-ips", "Forwarded proxy trust"
    if report is None:
        return _local_callers_unavailable(key, label, auth)
    forwarded = report.get("forwarded") or {}
    if not forwarded.get("proxy_headers", True):
        return Check(key, label, _PASS, "uvicorn ignores forwarded headers")
    entries = _allow_list(forwarded.get("forwarded_allow_ips"))
    wide = _beyond_loopback(entries)
    if not wide:
        return Check(key, label, _PASS, "uvicorn trusts forwarded headers from loopback only")
    return Check(
        key,
        label,
        _WARN,
        f"uvicorn trusts X-Forwarded-For from {', '.join(wide)} (FORWARDED_ALLOW_IPS in "
        "hal0-api's environment): a request from any of them can name another caller's "
        "address, and hal0's sign-in decisions read that address. Keep the list to 127.0.0.1",
    )


def check_forwarded_for_agreement(
    report: dict[str, Any] | None, *, auth: dict[str, Any] | None
) -> Check:
    """WARN when sign-in and the login rate limiter disagree about a caller's address (#4184).

    The sign-in decisions read the address uvicorn hands the app, rewritten
    from ``X-Forwarded-For`` for its trusted proxies only. The rate limiter,
    with ``[security].trust_forwarded_for`` on, takes the header's left-most
    entry from any caller.
    """
    key, label = "forwarded-for-agreement", "Forwarded address agreement"
    if report is None:
        return _local_callers_unavailable(key, label, auth)
    forwarded = report.get("forwarded") or {}
    if not forwarded.get("trust_forwarded_for"):
        return Check(key, label, _PASS, "sign-in and the login rate limiter read the same address")
    proxy_headers = forwarded.get("proxy_headers", True)
    entries = _allow_list(forwarded.get("forwarded_allow_ips"))
    if proxy_headers and "*" in entries:
        return Check(
            key, label, _PASS, "sign-in and the login rate limiter both trust X-Forwarded-For"
        )
    sign_in = (
        f"the address uvicorn rewrites for {', '.join(entries) or 'no peer'} only"
        if proxy_headers
        else "the raw peer address"
    )
    return Check(
        key,
        label,
        _WARN,
        f"sign-in decisions read {sign_in}, but the login rate limiter "
        "(`[security].trust_forwarded_for` on) takes X-Forwarded-For from any caller: "
        "the two disagree about whose address a request has. Turn trust_forwarded_for off "
        "unless your reverse proxy overwrites that header",
    )


#: Secret-bearing files whose mode ``doctor`` refuses to let drift open.
_SECRET_FILES: tuple[Callable[[], Path], ...] = (
    lambda: paths.api_env(),
    lambda: paths.openwebui_env(),
)


@_report_unreadable("secret-modes", "Secret file modes")
def check_secret_file_modes() -> Check:
    """Secret-bearing config files must not be group- or world-readable.

    An independent backstop for #1466, deliberately NOT derived from
    ``install/perms.py``'s table: that table is what got it wrong — it pinned
    ``api.env`` at 0644 behind a ``FIXME(phase4)`` while the file held live
    provider tokens and, after a rotation, the box's admin key. A check
    generated from the same table would have agreed with the bug. This one
    asserts the property directly, so a fifth writer, a re-widened PermRow, or
    a hand ``chmod`` all surface here.

    Critical: the finding is "every local account can read your API keys".
    A missing file is clean — plenty of boxes have no ``openwebui.env``.
    """
    offenders: list[str] = []
    for resolve in _SECRET_FILES:
        path = resolve()
        try:
            mode = path.stat().st_mode & 0o777
        except FileNotFoundError:
            continue  # absent — nothing to assert
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            offenders.append(f"{path.name} is {mode:o} ({path})")
    if offenders:
        return Check(
            "secret-modes",
            "Secret file modes",
            _FAIL,
            "world/group-readable secret file(s): "
            + "; ".join(offenders)
            + f" — expected {paths.API_ENV_MODE:o}; fix with `hal0 doctor perms --fix`",
            critical=True,
        )
    return Check("secret-modes", "Secret file modes", _PASS, "secret files are owner-only")


@_report_unreadable("openwebui-task-model", "Open WebUI task model")
def check_openwebui_task_model(slots: list[dict[str, Any]] | None = None) -> Check:
    """Warn when Open WebUI's configured task slot has been removed."""
    key, label = "openwebui-task-model", "Open WebUI task model"
    env_path = paths.openwebui_env()
    if not env_path.is_file():
        return Check(key, label, _PASS, "Open WebUI env is absent")
    target = next(
        (
            line.partition("=")[2].strip().strip("\"'")
            for line in env_path.read_text(encoding="utf-8").splitlines()
            if line.startswith("TASK_MODEL_EXTERNAL=")
        ),
        "",
    )
    if not target or slots is None:
        return Check(key, label, _PASS, "no task slot to validate")
    names = {str(slot.get("name")) for slot in slots if isinstance(slot, dict)}
    # `hal0/<x>` is always a local lane (the prefix names a slot, never an
    # upstream model). A BARE value is a slot reference only when it is in
    # the slot vocabulary — the live slots, the seed names, and the
    # retired `utility` seed. Anything else is an upstream model id
    # (``TASK_MODEL_EXTERNAL`` may name one), which this row must not
    # warn about.
    from hal0.install.static_seeds import STATIC_SEED_SLOTS

    if target.startswith("hal0/"):
        name = target.removeprefix("hal0/")
    elif target in names or target in STATIC_SEED_SLOTS or target == "utility":
        name = target
    else:
        return Check(key, label, _PASS, f"task model {target} is not a slot reference")
    if name not in names:
        return Check(
            key,
            label,
            _WARN,
            f"TASK_MODEL_EXTERNAL={target} names no slot; set it to hal0/agent in {env_path}",
        )
    return Check(key, label, _PASS, f"task slot {name} exists")


@_report_unreadable("hardware_freshness", "Hardware probe freshness")
def check_hardware_freshness() -> Check:
    """The cached hardware.json must be fresh enough to trust (#1862/H9).

    Runs the SAME staleness check ``_host_has_capable_gpu`` (VRAM/RAM
    attribution) and the ROCm/Vulkan lane derivation now fall back through
    (:func:`hal0.hardware.freshness.staleness_reason`), so this row explains
    OUT LOUD, on every ``hal0 doctor`` run, why a box might be getting a
    live re-probe on every capacity read instead of the cheap cached one —
    a missing probe (fresh install, ``hal0 config hardware --refresh`` never run), a cache that
    predates a kernel upgrade/reboot, or one written before the #1799
    capability fields existed.

    Warn-only: a live-probe fallback keeps the box CORRECT even while stale
    (never silently wrong), just not as cheap — so this is an actionable
    heads-up, not a failure.
    """
    from hal0.config.loader import load_hardware_info
    from hal0.hardware.freshness import staleness_reason

    name, title = "hardware_freshness", "Hardware probe freshness"
    path = paths.hardware_json()
    has_file = path.exists()
    if not has_file:
        return Check(
            name,
            title,
            _WARN,
            f"{path} does not exist — run `hal0 config hardware --refresh` (until then, VRAM/RAM "
            "attribution and the ROCm/Vulkan lane derivation fall back to a live "
            "re-probe on every read)",
        )
    try:
        info = load_hardware_info()
    except OSError:
        raise
    except Exception as exc:
        return Check(
            name,
            title,
            _WARN,
            f"{path} is unreadable ({exc}) — run `hal0 config hardware --refresh`",
        )
    reason = staleness_reason(info, has_file=True)
    if reason is None:
        return Check(
            name, title, _PASS, f"hardware.json is fresh (probed {info.probed_at or 'unknown'})"
        )
    return Check(
        name,
        title,
        _WARN,
        f"hardware.json is stale ({reason}) — falling back to a live re-probe on every "
        f"VRAM/RAM and ROCm/Vulkan-lane read; run `hal0 config hardware --refresh` to refresh the cache",
    )


def check_gtt_leak(
    slots: Any = None,
    *,
    sample: Any = None,
    sys_root: str = "/sys",
) -> Check:
    """GPU memory held by a dead process that only a host reboot frees (suspected).

    The same signature the halogen load path warns on
    (:func:`hal0.slots.gtt_guard.gtt_leak_message`), so the doctor names the
    state before an operator tries a load and watches it hang: unexplained amdgpu
    GTT above the threshold, no GPU slot of this box that could hold it, and no
    process on the KFD proc table. ``warn``, never ``fail``: nothing here is
    broken in hal0, and the signature is a suspicion, not proof, because the GTT
    and KFD counters are host-wide while the slot list is one guest's. A sibling
    guest sharing the GPU looks the same, and the message says so.

    ``slots`` is the ``GET /api/slots`` body the roll-up already fetched. A box
    running only Vulkan slots looks identical to a leak without it (Vulkan never
    appears on the KFD table), so a missing slot list skips the check instead of
    guessing; so does an unreadable KFD process table. ``sample`` (a
    ``GPUMemorySample``) and ``sys_root`` are the test seams; by default the live
    amdgpu counters and ``/sys`` are read.
    """
    from hal0.providers._gpu import kfd_proc_count
    from hal0.slots.gtt_guard import gtt_leak_message, slot_may_hold_gpu_memory

    name, title = "gtt_leak", "GPU memory leak"
    if sample is None:
        try:
            from hal0.hardware import gpu_view

            sample = gpu_view.sample()
        except Exception:  # a read-only row must never raise
            sample = None
    gtt_used_mb = getattr(sample, "gtt_used_mb", None)
    if gtt_used_mb is None:
        return Check(name, title, _PASS, "no amdgpu counters")
    in_use = f"{gtt_used_mb / 1024.0:.1f} GiB of GPU memory in use"
    if not isinstance(slots, list):
        return Check(name, title, _PASS, f"{in_use}; slot list unavailable, leak check skipped")
    kfd_procs = kfd_proc_count(sys_root)
    holders = [s for s in slots if isinstance(s, dict) and slot_may_hold_gpu_memory(s)]
    # ``resident_gpu_mb=0.0`` is exact whenever it matters: a leak needs zero
    # holders, and with any holder the rule returns None whatever the figure.
    message = gtt_leak_message(
        gtt_used_mb=gtt_used_mb,
        resident_gpu_mb=0.0,
        resident_gpu_slots=len(holders),
        kfd_procs=kfd_procs,
    )
    if message is not None:
        return Check(name, title, _WARN, message)
    if kfd_procs is None:
        return Check(
            name, title, _PASS, f"{in_use}; KFD process table unreadable, leak check skipped"
        )
    return Check(name, title, _PASS, f"{in_use}, none unexplained")


def check_fabric_clock(slots: Any = None, *, sys_root: str = "/sys") -> Check:
    """Strix Halo NPU+GPU fabric-clock hazard (ROCm/TheRock#8709).

    PASS when no configured slot uses the NPU, or no NPU+GPU pairing is
    possible, or the clock is held. WARN when an NPU slot and a GPU slot are
    both configured (regardless of current load state — the hazard is about
    what CAN run together, not just what is up right now) and the fabric
    clock is readable but not held: the detail names the exact host-side
    commands. An unreadable sysfs state PASSes as 'unreadable' — expected
    inside hal0's own container, since the hold can only be written on the
    Proxmox host; this is advisory, never a fail.
    """
    from hal0.slots.fabric_clock_guard import (
        fabric_clock_message,
        read_fabric_clock,
        slot_uses_gpu,
        slot_uses_npu,
    )

    name, title = "fabric_clock", "NPU/GPU fabric-clock guard"
    if not isinstance(slots, list):
        return Check(name, title, _PASS, "slot list unavailable, fabric-clock check skipped")
    # review P2-5: the API always folds in a synthetic composite row (the
    # `hal0` "all slots" pseudo-slot, assigned backend='vulkan' by
    # slot_view synthesis) so it reads as a real, individually-configured
    # GPU slot. Counting it here turns every box with any GPU slot
    # configured into a false WARN naming `hal0` as the offending slot —
    # exclude synthetic/non-local rows and only pair real slot configs.
    real_slots = [
        s
        for s in slots
        if isinstance(s, dict) and not s.get("_synthetic") and s.get("name") != "hal0"
    ]
    npu_slots = [s for s in real_slots if slot_uses_npu(s)]
    gpu_slots = [s for s in real_slots if slot_uses_gpu(s)]
    if not npu_slots or not gpu_slots:
        return Check(name, title, _PASS, "no NPU+GPU slot pairing configured")
    state = read_fabric_clock(sys_root)
    if not state.readable:
        return Check(
            name,
            title,
            _PASS,
            "fabric-clock state unreadable (expected inside hal0's container; the hold is "
            "written on the Proxmox host) — "
            + fabric_clock_message(state, npu_slots[0].get("name"), []),
        )
    if state.held:
        return Check(name, title, _PASS, f"held ({state.perf_level})")
    message = fabric_clock_message(
        state,
        npu_slots[0].get("name"),
        [str(s.get("name")) for s in gpu_slots if s.get("name")],
    )
    return Check(name, title, _WARN, message)


#: What ``xrt-smi`` needs to lock for its device query (one 64 MiB mapping).
_XRT_SMI_MEMLOCK_BYTES = 64 * 1024 * 1024


def _memlock_limit_bytes() -> int | None:
    """This process's soft ``RLIMIT_MEMLOCK`` in bytes; ``None`` when unlimited."""
    import resource

    soft, _hard = resource.getrlimit(resource.RLIMIT_MEMLOCK)
    return None if soft == resource.RLIM_INFINITY else int(soft)


def _npu_responds_now() -> bool | None:
    """The active query: ``True``/``False`` for a host ``xrt-smi`` answer, ``None`` if no tool."""
    import asyncio

    from hal0.providers.npu_columns import host_npu_responds

    return asyncio.run(host_npu_responds())


def check_npu_liveness(
    slots: Any = None,
    *,
    sys_root: str = "/sys",
    dev_root: str = "/dev",
    responds: Callable[[], bool | None] | None = None,
    memlock: Callable[[], int | None] | None = None,
) -> Check:
    """The NPU is on the bus and, when it can be asked, answers (#3935).

    The device node alone proves nothing: a device that left the bus keeps a
    stale ``/dev/accel/accel0`` in the guest, and one that cannot power up keeps
    its node and sysfs entry while every slot start fails. Two steps:

    1. Passive: the node needs its backing sysfs device. Node without one is a
       stale node.
    2. Active, here only because ``hal0 doctor`` is operator-invoked: the host
       ``xrt-smi`` query the AIE-column probe uses. It reaches the driver, so it
       is skipped while an NPU slot is serving (evidently alive) and a missing
       ``xrt-smi`` is not a failure. Nothing polled may call it.

    ``warn`` (advisory), never ``fail``: a box with no NPU slot is unaffected.
    """
    from pathlib import Path

    from hal0.hardware.npu_host import STALE_NODE_REASON, accel_device_backed
    from hal0.slots.fabric_clock_guard import slot_uses_npu
    from hal0.slots.state import is_dispatchable_state

    key, label = "npu", "NPU liveness"
    node = Path(dev_root) / "accel" / "accel0"
    if not node.exists():
        return Check(key, label, _PASS, "no NPU device node, nothing to check")
    backed = accel_device_backed(Path(sys_root) / "class" / "accel" / "accel0")
    if backed is False:
        return Check(key, label, _WARN, f"{node} present but {STALE_NODE_REASON}")
    if isinstance(slots, list) and any(
        isinstance(s, dict)
        and not s.get("_synthetic")
        and slot_uses_npu(s)
        and is_dispatchable_state(s.get("state") or "")
        for s in slots
    ):
        return Check(key, label, _PASS, f"{node} present (AMD XDNA); an NPU slot is serving")
    # xrt-smi maps a 64 MiB locked buffer. Under a lower memlock limit (an
    # unprivileged container's default is 8 MiB) the query fails although the
    # NPU is fine, so a failure there says nothing about the device: do not ask.
    try:
        limit = (memlock or _memlock_limit_bytes)()
    except Exception:
        limit = None
    if limit is not None and limit < _XRT_SMI_MEMLOCK_BYTES:
        return Check(
            key,
            label,
            _PASS,
            f"{node} present (AMD XDNA); not asked: this process's memlock limit "
            f"({limit // (1024 * 1024)} MiB) is too low for xrt-smi",
        )
    try:
        answered = (responds or _npu_responds_now)()
    except Exception:
        answered = None
    if answered is False:
        return Check(
            key,
            label,
            _WARN,
            f"{node} present but the NPU is not responding to xrt-smi; no NPU slot can start "
            "until the host is fixed (driver reload or reboot)",
        )
    if answered is None:
        return Check(key, label, _PASS, f"{node} present (AMD XDNA); xrt-smi not available to ask")
    return Check(key, label, _PASS, f"{node} present (AMD XDNA) and answering xrt-smi")


def check_seed_context_envelope(*, slots_dir: Path | None = None) -> Check:
    """A slot profile's ``ctx_size`` must fit this box's memory envelope (#1868).

    ``static_seeds``/``hal0 setup --auto`` clamp freshly-seeded slots at
    install time (by pointing them at a clamped profile clone), but an
    operator-edited profile window, or a box downgraded in RAM since install
    (a VM resize, a moved LXC), is never revisited. Reads each slot's window
    through its profile (ADR-0029, :func:`hal0.agents.anchor_window.
    read_slot_ceiling`) and flags any slot whose window exceeds what
    :func:`hal0.hardware.memory_envelope.max_affordable_context_tokens` says
    this box can spend on a model + KV cache — advisory (the slot may still
    run fine if the model itself is small), never a fail.
    """
    from hal0.agents.anchor_window import SLOTS_DIR, read_slot_ceiling_detail
    from hal0.hardware.freshness import resolve_fresh_hardware_info
    from hal0.hardware.memory_envelope import max_affordable_context_tokens

    name, title = "seed_context_envelope", "Slot profile ctx_size vs. memory envelope"
    directory = slots_dir if slots_dir is not None else SLOTS_DIR
    try:
        names = sorted(p.stem for p in directory.glob("*.toml"))
    except OSError as exc:
        return Check(name, title, _WARN, f"could not list {directory}: {exc}")
    if not names:
        return Check(name, title, _PASS, f"no slot TOMLs found in {directory}")

    try:
        hw, _stale = resolve_fresh_hardware_info()
    except Exception as exc:
        return Check(name, title, _WARN, f"hardware envelope unreadable: {exc}")
    affordable = max_affordable_context_tokens(hw)

    offenders: list[str] = []
    overrides: list[str] = []
    for slot_name in names:
        ceiling, owner = read_slot_ceiling_detail(slot_name, slots_dir=directory)
        if ceiling is not None and ceiling > affordable:
            if owner == "slot":
                overrides.append(f"{slot_name} ({ceiling:,} > {affordable:,})")
            else:
                offenders.append(f"{slot_name} ({ceiling:,} > {affordable:,})")
    if offenders or overrides:
        parts: list[str] = []
        if offenders:
            parts.append(
                "profile ctx_size above this box's memory envelope: "
                + ", ".join(offenders)
                + " — lower the slot profile's ctx_size (duplicate a seed profile and point "
                "the slot at the copy), or add memory"
            )
        if overrides:
            parts.append(
                "slot [tune] ctx_size above this box's memory envelope: "
                + ", ".join(overrides)
                + " — lower the slot's [tune].ctx_size (Tune block in the slot drawer) or "
                "clear the override"
            )
        return Check(name, title, _WARN, "; ".join(parts))
    return Check(
        name, title, _PASS, f"every slot profile ctx_size fits the {affordable:,}-token envelope"
    )


@_report_unreadable("profile_removed_flags", "Profile flags llama-server removed")
def check_profile_removed_flags(*, profiles_path: Path | None = None) -> Check:
    """A stored profile that carries a flag llama-server removed (#4064).

    A profile save refuses these spellings (#4063,
    :data:`hal0.slots.argv.REMOVED_FLAGS`), but a profile stored before that
    screen existed, or edited on disk, still carries them, and every slot on
    it exits at start with ``invalid argument`` in the slot log and nothing
    else. This row names each such profile, the flag and its replacement from
    that table. It never rewrites the profile: the flag text is the
    operator's.

    Only llama-server profiles (and runner-less ones, which launch on it) are
    held to the table, as on save. A ``profiles.toml`` that does not parse, an
    entry set aside as invalid, or flags that are not valid shell text are
    named as not checked, so the row never passes on what it could not read.
    """
    import shlex

    from hal0.config.loader import ConfigParseError
    from hal0.errors import UnprocessableEntity
    from hal0.profiles import ProfileCatalog, QuarantinedProfile
    from hal0.slots.argv import deny_removed_flags

    name, title = "profile_removed_flags", "Profile flags llama-server removed"
    try:
        items = ProfileCatalog(path=profiles_path).list(include_quarantined=True)
    except ConfigParseError as exc:
        return Check(
            name,
            title,
            _WARN,
            f"profiles.toml could not be read, so no profile was checked: {exc.message}",
        )

    findings: list[str] = []
    unchecked: list[str] = []
    for item in items:
        if isinstance(item, QuarantinedProfile):
            unchecked.append(f"{item.name!r} (set aside as invalid)")
            continue
        if item.runtime_family != "llama-server":
            continue
        try:
            tokens = shlex.split(item.flags or "")
        except ValueError:
            unchecked.append(f"{item.name!r} (flags are not valid shell text)")
            continue
        try:
            deny_removed_flags(tokens, segment="profile flags")
        except UnprocessableEntity as exc:
            replacements: dict[str, str] = exc.details.get("replacements", {})
            advice = "; ".join(f"replace {f!r} with {r}" for f, r in replacements.items())
            used = f", used by slot {', '.join(item.used_by)}" if item.used_by else ""
            findings.append(f"profile {item.name!r}{used}: {advice}")

    parts: list[str] = []
    if findings:
        parts.append(
            "llama-server no longer accepts these flags and a slot on the profile exits at "
            "start with 'invalid argument': "
            + " | ".join(findings)
            + " — edit the flags on the Profiles page or with "
            "`hal0 profile edit <name> --flags '...'`; doctor does not rewrite them"
        )
    if unchecked:
        parts.append("not checked: " + ", ".join(unchecked))
    if parts:
        return Check(name, title, _WARN, "; ".join(parts))
    return Check(name, title, _PASS, "no stored profile carries a flag llama-server removed")


#: The API unit, and the agent template whose instances carry the bundled agent.
_API_UNIT = "hal0-api.service"
_AGENT_UNIT_GLOB = "hal0-agent@*.service"


def _unit_user(unit: str) -> str | None:
    """``systemctl show -p User --value <unit>`` → the effective ``User=``.

    ``None`` means the question could not be asked (no ``systemctl``, unit
    unknown); an empty ``User=`` means the unit runs as ``root``, which
    systemd reports as the empty string, so that is normalised here.
    """
    if shutil.which("systemctl") is None:
        return None
    try:
        result = subprocess.run(  # nosec B603 B607
            ["systemctl", "show", "-p", "User", "--value", unit],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or "root"


def _agent_units() -> list[str] | None:
    """Provisioned ``hal0-agent@<instance>.service`` units, or ``None`` if unknown.

    Two sources, unioned, because neither alone answers "is a bundled agent
    installed on this box":

    * ``systemctl list-units --all`` only lists units currently *in memory* —
      ``--all`` adds inactive-but-loaded ones, not an instance that was stopped
      and unloaded. That instance is still installed and still the boundary
      this row exists to report on.
    * the persistent artifacts an instance leaves on disk (enable symlink,
      drop-in dir, per-agent config/env) survive both an unload and a
      ``hal0 agent disable`` — see :func:`_provisioned_agent_units`.

    ``None`` is *unknown*, distinct from ``[]`` (definitively no agent): no
    ``systemctl`` on PATH, or the manager failed to answer. Collapsing the two
    would turn a transient systemd error into a clean row.
    """
    if shutil.which("systemctl") is None:
        return None
    try:
        result = subprocess.run(  # nosec B603 B607
            [
                "systemctl",
                "list-units",
                "--all",
                "--plain",
                "--no-legend",
                "--no-pager",
                "--type=service",
                _AGENT_UNIT_GLOB,
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    units: set[str] = set()
    for line in result.stdout.splitlines():
        fields = line.split()
        name = fields[0] if fields else ""
        if name.startswith("hal0-agent@") and name.endswith(".service"):
            units.add(name)
    units |= set(_provisioned_agent_units())
    return sorted(units)


def _provisioned_agent_units(unit_dir: Path | None = None) -> list[str]:
    """Agent instances that exist on disk, whatever systemd currently has loaded.

    ``systemctl list-units`` reports units *in memory*, and the ``.wants``
    symlinks only cover *enabled* instances — but ``hal0 agent disable`` stops
    and disables an instance without removing its env file or its config, and
    ``hal0 agent start`` brings it straight back. That instance is still the
    boundary this row reports on, so discovery also reads the install-state
    artifacts:

    * ``<unit_dir>/*.target.wants/hal0-agent@*.service`` — enable symlinks
    * ``/etc/hal0/agents/<i>.{toml,env}`` — per-instance config / env, written
      by provisioning

    Deliberately **not** the ``hal0-agent@<i>.service.d/`` drop-in dirs:
    ``installer/install.sh`` lays down ``hal0-agent@hermes.service.d/`` on every
    install "whether or not bootstrap has been run", so a box installed with the
    documented ``HAL0_SKIP_HERMES=1`` escape hatch has the drop-in and no agent.
    Counting it would warn about an agent the operator deliberately declined.

    Best effort: an unreadable directory contributes nothing rather than
    raising. Callers treat "found nothing anywhere" as no agent only when the
    systemd probe *also* answered cleanly.
    """
    root = unit_dir if unit_dir is not None else Path("/etc/systemd/system")
    names: set[str] = set()
    with contextlib.suppress(OSError):
        for wants in sorted(root.glob("*.target.wants")):
            names.update(p.name for p in wants.glob(_AGENT_UNIT_GLOB))
    with contextlib.suppress(OSError):
        for cfg in paths.agents_config_dir().iterdir():
            if cfg.suffix in (".toml", ".env") and cfg.stem:
                names.add(f"hal0-agent@{cfg.stem}.service")
    return sorted(names)


def _resolve_uid(user: str) -> int | None:
    """``User=`` value → numeric uid. Accepts a name or a numeric literal."""
    if user.isdigit():
        return int(user)
    try:
        return pwd.getpwnam(user).pw_uid
    except KeyError:
        return None


def check_agent_uid_isolation(
    *,
    unit_user: Callable[[str], str | None] | None = None,
    agent_units: Callable[[], list[str] | None] | None = None,
    resolve_uid: Callable[[str], int | None] | None = None,
) -> Check:
    """Does the bundled agent share ``hal0-api``'s UID? (ADR-0002, advisory.)

    ``hal0-api.service`` and ``hal0-agent@<instance>.service`` both ship with
    ``User=hal0``. Same UID means the agent — which is provisioned with
    ``terminal.backend = local`` and can therefore run shell commands — passes
    ``PTRACE_MODE_READ_FSCREDS`` against the API process and can read
    ``/proc/<pid>/environ``, i.e. every credential the API holds. Yama's
    ``ptrace_scope`` does not stop this; it gates ``PTRACE_MODE_ATTACH``, not
    same-UID reads. The ``hal0`` account additionally holds the sudo grants
    that author rootful podman slot specs, so it is root-equivalent by design
    (``installer/wrappers/hal0-systemctl``'s HONEST BOUNDARY block).

    This is the **shipped 1.0 default** and an accepted, documented risk, so
    the row is a ``warn``, never a ``fail``: it exists to make sure an operator
    reading ``hal0 doctor`` learns where the boundary is rather than inferring
    a boundary that is not there. ADR-0002 tracks the agent-UID split for 1.1.

    All three probes (unit discovery, ``User=`` lookup, uid resolution) are
    injectable so the classification is testable without systemd or a real
    passwd database (mirrors :func:`check_hal0_target`). Every "could not tell"
    answer warns rather than passing: a row whose failure mode is a silent
    all-clear would be worse than no row.
    """
    probe_user = unit_user if unit_user is not None else _unit_user
    probe_units = agent_units if agent_units is not None else _agent_units
    probe_uid = resolve_uid if resolve_uid is not None else _resolve_uid

    units = probe_units()
    if units is None:
        return Check(
            "agent-uid",
            "Agent UID split",
            _WARN,
            "could not enumerate hal0-agent@* units (systemd unavailable or not answering) — "
            "agent/API UID split unknown; see SECURITY.md 'Bundled agent trust boundary'",
        )
    if not units:
        return Check(
            "agent-uid",
            "Agent UID split",
            _PASS,
            "no bundled agent: no hal0-agent@* unit is installed on this box",
        )
    api_user = probe_user(_API_UNIT)
    if api_user is None:
        return Check(
            "agent-uid",
            "Agent UID split",
            _WARN,
            f"could not read User= for {_API_UNIT} — agent/API UID split unknown "
            "(see SECURITY.md 'Bundled agent trust boundary')",
        )
    api_uid = probe_uid(api_user)

    shared: list[str] = []
    unknown: list[str] = []
    for unit in units:
        agent_user = probe_user(unit)
        if agent_user is None:
            unknown.append(unit)
            continue
        # Compare resolved UIDs when both sides resolve: a drop-in may spell one
        # side numerically or via an alias account, and the kernel check this row
        # audits is on the UID, not on the string in the unit file. Fall back to
        # the strings only when a name does not resolve (e.g. a unit naming an
        # account that does not exist on this box).
        agent_uid = probe_uid(agent_user)
        same = (
            api_uid == agent_uid
            if (api_uid is not None and agent_uid is not None)
            else agent_user == api_user
        )
        if same:
            shared.append(unit)
    if shared:
        who = f"{api_user} (uid {api_uid})" if api_uid is not None else api_user
        return Check(
            "agent-uid",
            "Agent UID split",
            _WARN,
            f"{', '.join(shared)} runs as the same user as {_API_UNIT} — {who} — so the "
            "bundled agent's shell can read the API's /proc/<pid>/environ and every credential "
            "in it — accepted, documented 1.0 posture; see SECURITY.md 'Bundled agent trust "
            "boundary' (ADR-0002)",
        )
    if unknown:
        return Check(
            "agent-uid",
            "Agent UID split",
            _WARN,
            f"could not read User= for {', '.join(unknown)} — cannot claim the agent runs "
            "under its own UID; see SECURITY.md 'Bundled agent trust boundary'",
        )
    return Check(
        "agent-uid",
        "Agent UID split",
        _PASS,
        f"agent unit(s) run as a different user than {_API_UNIT} ({api_user})",
    )


#: The group that grants journal read; hal0-api.service carries it as
#: ``SupplementaryGroups=`` (installer/install.sh, #2435).
_JOURNAL_GROUP = "systemd-journal"


def _api_process_ids(proc_root: Path | None = None) -> tuple[int, set[int]] | None:
    """Real uid + supplementary gids of the running hal0-api process.

    Reads ``MainPID`` from systemd and then ``/proc/<pid>/status`` (world
    readable), so the answer reflects what the running process holds — a unit
    file rewritten without a restart, or an old unit, shows up as it is.
    ``None`` when it can't be told: no ``systemctl``, unit not running, or the
    status file unreadable.
    """
    if shutil.which("systemctl") is None:
        return None
    try:
        result = subprocess.run(  # nosec B603 B607
            ["systemctl", "show", "-p", "MainPID", "--value", _API_UNIT],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    pid = result.stdout.strip()
    if result.returncode != 0 or not pid.isdigit() or int(pid) == 0:
        return None
    root = proc_root if proc_root is not None else Path("/proc")
    try:
        status = (root / pid / "status").read_text(encoding="utf-8")
    except OSError:
        return None
    uid: int | None = None
    gids: set[int] = set()
    for line in status.splitlines():
        key, _, value = line.partition(":")
        if key == "Uid":
            fields = value.split()
            uid = int(fields[0]) if fields and fields[0].isdigit() else None
        elif key == "Groups":
            gids = {int(g) for g in value.split() if g.isdigit()}
    if uid is None:
        return None
    return uid, gids


def _journal_group_gid() -> int | None:
    """gid of ``systemd-journal`` on this host, or ``None`` if it has none."""
    try:
        return grp.getgrnam(_JOURNAL_GROUP).gr_gid
    except KeyError:
        return None


#: `hal0 update` is no remedy here: with no newer release it stops before activation.
_API_UNIT_REMEDY = (
    "run `sudo /usr/lib/hal0/bin/hal0-update refresh-api-unit`, "
    "then `sudo systemctl restart hal0-api`"
)


def check_api_journal_access(
    *,
    process_ids: Callable[[], tuple[int, set[int]] | None] | None = None,
    journal_gid: Callable[[], int | None] | None = None,
) -> Check:
    """Can hal0-api read the journal behind ``/api/logs`` and ``logs_tail``? (#2435)

    hal0-api runs ``User=hal0`` and gets journal read from
    ``SupplementaryGroups=systemd-journal`` on its own unit, written by the
    installer and refreshed whenever an update or rollback activates a release
    (#3160). A unit that still lacks it leaves the API's log views silently empty
    until it is refreshed and ``hal0-api`` restarts. Advisory (``warn``): nothing
    else breaks. Both probes are injectable for tests.
    """
    probe_ids = process_ids if process_ids is not None else _api_process_ids
    probe_gid = journal_gid if journal_gid is not None else _journal_group_gid
    key, title = "api-journal", "API journal read"

    ids = probe_ids()
    if ids is not None and ids[0] == 0:
        return Check(
            key,
            title,
            _WARN,
            f"{_API_UNIT} is unexpectedly running as root; it should run as the "
            f"hal0 user with the {_JOURNAL_GROUP} group",
        )
    gid = probe_gid()
    if gid is None:
        return Check(
            key,
            title,
            _WARN,
            f"this host has no {_JOURNAL_GROUP} group, so hal0-api cannot be granted "
            "journal read — /api/logs and MCP logs_tail return no lines",
        )
    if ids is None:
        return Check(
            key,
            title,
            _WARN,
            f"could not inspect the running {_API_UNIT} process (systemctl unavailable or "
            "unit not running) — journal read for /api/logs unknown",
        )
    _uid, gids = ids
    if gid in gids:
        return Check(key, title, _PASS, f"{_API_UNIT} can read the journal ({_JOURNAL_GROUP})")
    return Check(
        key,
        title,
        _WARN,
        f"{_API_UNIT} is not running with the {_JOURNAL_GROUP} group, so /api/logs and "
        f"MCP logs_tail return no lines — {_API_UNIT_REMEDY}, or re-run the installer "
        "(curl -fsSL https://hal0.dev/install.sh | sudo bash)",
    )


def check_api_unit_current(
    *,
    installed: Callable[[], str | None] | None = None,
    template: Callable[[], str | None] | None = None,
    venv_dir: str | None = None,
    current_link: str | None = None,
) -> Check:
    """Does the installed ``hal0-api.service`` match the release's template? (#3160)

    Activating a release re-renders the unit from
    ``installer/systemd/hal0-api.service.in`` with the per-box values recovered
    from the installed unit. This row renders
    the same way and compares, so a unit that predates a template change (stop
    budget, journal group, env files) shows up as a ``warn`` with the fix.
    Advisory: the daemon runs fine on the old unit. Probes are injectable.
    """
    import sys

    from hal0.install.api_unit import (
        TEMPLATE_RELPATH,
        desired_api_unit,
        foreign_user,
        loses_bind_host,
    )

    key, title = "api-unit", "API unit current"
    unit_path = Path("/etc/systemd/system") / _API_UNIT

    def _read_installed() -> str | None:
        try:
            return unit_path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return None

    link = current_link if current_link is not None else str(paths.usr_lib())

    def _read_template() -> str | None:
        try:
            return (Path(link) / TEMPLATE_RELPATH).read_text(encoding="utf-8")
        except OSError:
            return None

    unit_text = (installed or _read_installed)()
    if unit_text is None:
        return Check(key, title, _PASS, f"{_API_UNIT} is not installed system-wide (dev checkout)")
    tmpl = (template or _read_template)()
    if tmpl is None:
        return Check(
            key,
            title,
            _WARN,
            f"release template {TEMPLATE_RELPATH} not found under {link} — cannot compare "
            f"{_API_UNIT}",
        )
    try:
        want = desired_api_unit(
            tmpl,
            installed=unit_text,
            venv_dir=venv_dir if venv_dir is not None else sys.prefix,
            current_link=link,
        )
    except ValueError as exc:
        return Check(key, title, _WARN, f"could not render {_API_UNIT} template: {exc}")
    if want == unit_text:
        return Check(key, title, _PASS, f"{_API_UNIT} matches the release template")
    user = foreign_user(unit_text)
    if user is not None:
        return Check(
            key,
            title,
            _WARN,
            f"{_API_UNIT} runs as User={user}, not hal0, so a refresh is held (it would move "
            f"the API to hal0 on the next restart) — re-run the installer "
            f"(curl -fsSL https://hal0.dev/install.sh | sudo bash) or fix ownership so the "
            f"unit runs as hal0, then {_API_UNIT_REMEDY}",
        )
    if loses_bind_host(unit_text):
        return Check(
            key,
            title,
            _WARN,
            f"{_API_UNIT} passes --host but api.env does not set HAL0_BIND_HOST, so a refresh "
            f"is held to keep the API on its address — set HAL0_BIND_HOST in api.env, then "
            f"{_API_UNIT_REMEDY}",
        )
    return Check(
        key,
        title,
        _WARN,
        f"{_API_UNIT} differs from this release's template (an earlier refresh failed, or "
        f"it was edited by hand) — {_API_UNIT_REMEDY}; drop-ins in hal0-api.service.d/ are kept",
    )


class _NeedsSudo(str):
    """A backup probe that cannot judge hal0's access from this uid."""


def _hal0_ids() -> tuple[int, int] | None:
    try:
        return pwd.getpwnam("hal0").pw_uid, grp.getgrnam("hal0").gr_gid
    except KeyError:
        return None


def _backup_probe(db: Path, backups: Path) -> str | None:
    """Why hal0 could not write migration 015's snapshot, or ``None``.

    Judges *hal0's* access, not the caller's: as root from the directory's
    owner/group/mode bits, as a hal0 member with ``os.access``, and otherwise
    returns :class:`_NeedsSudo` rather than guessing.
    """
    try:
        if backups.exists() and not backups.is_dir():
            return f"{backups} exists but is not a directory"
        target = backups if backups.exists() else backups.parent
        st = target.stat()
    except OSError as exc:
        return f"{backups} cannot be inspected ({exc})"
    ids = _hal0_ids()
    need = db.stat().st_size if db.exists() else 0
    euid = os.geteuid()
    if ids is not None and euid == 0:
        uid, gid = ids
        if st.st_uid == uid:
            bits = stat.S_IWUSR | stat.S_IXUSR
        elif st.st_gid == gid:
            bits = stat.S_IWGRP | stat.S_IXGRP
        else:
            bits = stat.S_IWOTH | stat.S_IXOTH
        if (st.st_mode & bits) != bits:
            return f"{backups} is not writable by hal0"
    else:
        if ids is not None and euid != ids[0] and ids[1] not in os.getgroups():
            return _NeedsSudo("re-run with sudo for the backup check")
        if not os.access(target, os.W_OK | os.X_OK):
            return f"{backups} is not writable by this user"
    try:
        free = shutil.disk_usage(target).free
    except OSError:
        return None
    if free < need:
        return f"{target} has {free // 2**20} MiB free, the database is {need // 2**20} MiB"
    return None


@_report_unreadable("migration-015", "Model-tuning migration (015)")
def check_migration_015(
    *,
    db_path: Path | None = None,
    backup_problem: Callable[[], str | None] | None = None,
) -> Check:
    """Is migration 015 (drops retired model tuning) held by a failed backup? (#3297)

    015 snapshots the database to ``backups/`` before it drops the tuning, and
    stays unapplied when that write fails, which leaves ``/api/models``
    answering 503 ``db.migration_backup_failed``. Read-only: opens the
    database read-only and never migrates. ``fail`` when 015 is pending, would
    destroy tuning, and the backups directory cannot take the snapshot;
    ``warn`` when it is pending for another reason. Probes are injectable.
    """
    from hal0.db.migrate import _has_retired_tuning

    key, title = "migration-015", "Model-tuning migration (015)"
    db = db_path if db_path is not None else paths.db_path()
    if not db.exists():
        return Check(key, title, _PASS, "no database yet (a new install migrates on first start)")
    try:
        conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
        try:
            rows = conn.execute("SELECT version FROM schema_migrations").fetchall()
            applied = 15 in {int(r[0]) for r in rows}
            needs_backup = not applied and _has_retired_tuning(conn)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return Check(key, title, _WARN, f"could not read {db}: {exc}")
    if applied:
        return Check(key, title, _PASS, "migration 015 applied")

    problem = None
    if needs_backup:
        problem = (backup_problem or (lambda: _backup_probe(db, paths.var_lib() / "backups")))()
    if isinstance(problem, _NeedsSudo):
        return Check(key, title, _WARN, f"migration 015 is pending; {problem}")
    if problem is not None:
        return Check(
            key,
            title,
            _FAIL,
            f"migration 015 is pending and its backup cannot be written ({problem}); "
            "/api/models answers 503 db.migration_backup_failed until it is — free disk "
            "space there, or run `sudo hal0 doctor perms --fix`, then restart hal0-api",
        )
    return Check(
        key,
        title,
        _WARN,
        "migration 015 is pending (it applies when hal0-api starts) — restart hal0-api and "
        "check `journalctl -u hal0-api` if /api/models still fails",
    )


def _manager_use_uv() -> Path | None:
    """The ComfyUI-Manager config path when it sets ``use_uv`` true, else ``None`` (#3321).

    Tolerant by design: a missing or unreadable file, a missing section or a
    malformed ini all answer ``None``. Manager keeps the key in ``[default]``;
    any section is accepted.
    """
    import configparser

    from hal0.comfyui import paths as comfyui_paths

    try:
        config = comfyui_paths.user_dir() / "__manager" / "config.ini"
        parser = configparser.ConfigParser(strict=False, interpolation=None)
        parser.read_string(config.read_text())
        for section in parser.sections():
            if parser.getboolean(section, "use_uv", fallback=False):
                return config
    except (OSError, ValueError, configparser.Error):
        return None
    return None


@_report_unreadable("img-custom-nodes", "Image custom nodes")
def check_img_custom_nodes() -> Check:
    """Report ComfyUI startup failures from this unit invocation only (#3132)."""
    from rich.text import Text

    from hal0.slots.layout import resolve_slot_stem, slot_toml_path
    from hal0.slots.naming import slot_instance_token, slot_unit_name

    key, label = "img-custom-nodes", "Image custom nodes"

    def skipped(reason: str) -> Check:
        return Check(key, label, _PASS, f"not checked: {reason}")

    directory = paths.slots_config_dir()
    stem = resolve_slot_stem(directory, "img")
    if stem is None:
        return Check(key, label, _PASS, "no img slot configured")
    try:
        cfg = tomllib.loads(slot_toml_path(directory, stem).read_text())
    except ValueError:
        return skipped("img slot config could not be parsed")
    unit = slot_unit_name(slot_instance_token(cfg) or stem)
    try:
        start = subprocess.run(  # nosec B603 B607
            ["systemctl", "show", unit, "-p", "InvocationID", "--value"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        invocation = start.stdout.strip()
        if start.returncode or not re.fullmatch(r"[0-9a-fA-F]{32}", invocation):
            return skipped(f"{unit} has no readable current start")
        journal = subprocess.run(  # nosec B603 B607
            [
                "journalctl",
                "-b",
                "-u",
                unit,
                f"_SYSTEMD_INVOCATION_ID={invocation}",
                "-o",
                "cat",
                "--no-pager",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except subprocess.SubprocessError:
        return skipped("systemd/journal query timed out or failed")
    if journal.returncode or journal.stderr.strip() or not journal.stdout.strip():
        return skipped("current-start journal unavailable or empty; try `sudo hal0 doctor all`")
    failures: set[str] = set()
    env_failure = ""
    no_installer = False
    for line in Text.from_ansi(journal.stdout).plain.splitlines():
        if re.search(r"Neither `?python -m pip`? nor `?uv`? are available", line):
            no_installer = True
        # hal0_python_env.py's one line: nodes are then back on the read-only image.
        if "comfyui.python_env_failed" in line:
            env_failure = line.partition("comfyui.python_env_failed")[2].strip()
        match = re.search(
            r"(?:IMPORT FAILED|PRESTARTUP FAILED)\)\s*:\s*(.+)$"
            r"|Cannot import (.+?) module for custom nodes(?:\s*:|$)",
            line,
        )
        if match:
            failures.add(Path((match.group(1) or match.group(2)).strip()).name)
    guide = "https://hal0.dev/docs/guides/manage-runner-images#comfyui-custom-node-dependencies"
    problems = []
    if env_failure:
        problems.append(
            f"the writable Python environment could not be prepared ({env_failure}), "
            "so nodes cannot install packages"
        )
    uv_config = _manager_use_uv() if no_installer else None
    if uv_config is not None:
        problems.append(
            f"ComfyUI-Manager has use_uv = True in {uv_config}, but the image has no uv and "
            "Manager then skips pip, so it cannot install anything; set use_uv = False in that "
            "file, then run `hal0 slot restart img`"
        )
    if failures:
        problems.append(
            "custom nodes failed in the current img start: " + ", ".join(sorted(failures))
        )
    if problems:
        return Check(key, label, _WARN, "; ".join(problems) + f" — see {guide}")
    return Check(key, label, _PASS, "no custom-node startup failures in the current img start")


def _moonshine_slots() -> tuple[dict[str, str], list[str]]:
    """Slots the launch path would run on the moonshine engine.

    Returns ``(users, unreadable)``: ``users`` maps slot name to the profile
    whose weights that slot's spawn enforces; ``unreadable`` lists slots whose
    config could not be loaded (usage is then unknown, not absent).

    Whether a slot uses moonshine is decided by the container dispatch
    authority (:func:`hal0.providers.container._spec_provider_for`), not a
    parallel heuristic: that covers profile-less ``type=transcription`` slots
    on cpu and custom profiles with ``runtime_family = "moonshine"``, and
    ignores the UI-only ``provider`` label (an npu slot routes to FLM
    whatever it says). The profile is the one ``MoonshineProvider`` itself
    resolves: the slot's ``profile``, else its default.
    """
    from hal0.config.loader import list_slots, load_slot_config
    from hal0.providers.container import _spec_provider_for
    from hal0.providers.moonshine import _DEFAULT_PROFILE, MoonshineProvider

    users: dict[str, str] = {}
    unreadable: list[str] = []
    for name in list_slots():
        try:
            cfg = load_slot_config(name).model_dump()
        except Exception:
            unreadable.append(name)
            continue
        try:
            provider = _spec_provider_for(cfg)
        except Exception:
            continue  # unknown family: not a moonshine launch
        if isinstance(provider, MoonshineProvider):
            users[name] = str(cfg.get("profile") or _DEFAULT_PROFILE)
    return users, unreadable


def _moonshine_profile_check(profile_name: str, slots: list[str]) -> Check:
    """Weights preflight for one moonshine profile used by ``slots``."""
    import shlex

    from hal0.errors import Hal0Error
    from hal0.profiles import ProfileCatalog
    from hal0.providers.moonshine import check_moonshine_weights

    label = f"profile {profile_name!r} (slot {', '.join(slots)})"
    try:
        profile = ProfileCatalog().resolve(profile_name)
    except Exception:
        return Check(
            "stt-weights",
            "Moonshine weights",
            _WARN,
            f"{label} cannot be resolved — slot start will fail until it exists",
        )
    tokens = shlex.split(profile.resolved_flags or "")
    model_path = ""
    for i, tok in enumerate(tokens[:-1]):
        if tok == "--model_path":
            model_path = tokens[i + 1]
    if not model_path:
        return Check(
            "stt-weights",
            "Moonshine weights",
            _WARN,
            f"no --model_path in {label} — first slot start will "
            "auto-download from HuggingFace inside the container (slow, needs egress)",
        )
    try:
        check_moonshine_weights(model_path)
    except Hal0Error as exc:
        return Check("stt-weights", "Moonshine weights", _FAIL, f"{label}: {exc}")
    return Check(
        "stt-weights",
        "Moonshine weights",
        _PASS,
        f"staged bundle present at {model_path}",
    )


@_report_unreadable("stt-weights", "Moonshine weights")
def check_voice_stt_weights() -> Check:
    """Moonshine STT weights preflight — the same rule slot spawn enforces.

    Only runs when a slot actually uses moonshine (#2437): the seeded
    ``moonshine`` profile exists on every install, so keying off the profile
    alone put a red FAIL on every fresh box that never enabled local STT.
    Usage is decided by the container dispatch authority and the profile
    checked is the one the provider would resolve (see
    :func:`_moonshine_slots`).

    The moonshine ONNX bundle is operator-staged (multi-file, not registry-
    pulled), so a fresh box can configure the stt slot and only find out the
    weights are missing when the container 500s. This row runs
    :func:`hal0.providers.moonshine.check_moonshine_weights` against the
    profile-baked ``--model_path`` so the gap is named here first. An empty
    ``--model_path`` is the in-container HuggingFace auto-download path —
    legitimate but slow on first start, so it warns rather than fails.
    A slot config the doctor cannot read leaves usage unknown, which warns.
    """
    try:
        users, unreadable = _moonshine_slots()
    except OSError:
        raise
    except Exception:
        users, unreadable = {}, []
    by_profile: dict[str, list[str]] = {}
    for slot, profile_name in users.items():
        by_profile.setdefault(profile_name, []).append(slot)
    results = [_moonshine_profile_check(p, s) for p, s in by_profile.items()]
    rank = {_PASS: 0, _WARN: 1, _FAIL: 2}
    if unreadable:
        results.append(
            Check(
                "stt-weights",
                "Moonshine weights",
                _WARN,
                f"could not read slot config for {', '.join(unreadable)} — cannot tell "
                "whether a slot uses the moonshine STT engine",
            )
        )
    if not results:
        return Check(
            "stt-weights",
            "Moonshine weights",
            _PASS,
            "no slot uses the moonshine STT engine — nothing to preflight",
        )
    worst = max(results, key=lambda c: rank.get(c.status, 0))
    if worst.status == _PASS:
        return results[0]
    flagged = [c.detail for c in results if c.status == worst.status]
    return Check("stt-weights", "Moonshine weights", worst.status, "; ".join(flagged))


@_report_unreadable("models", "Model store")
def check_model_store(
    models: Any,
    *,
    exists: Any = None,
) -> Check:
    """Registry entries whose file is gone → a non-critical fail.

    Mirrors ``doctor models`` step 1 (registry → file existence) but as a
    single roll-up row. ``exists`` is an injectable seam (defaults to
    ``Path.exists``) so the classifier is testable without touching disk.
    """
    _exists = exists if exists is not None else (lambda p: Path(p).exists())
    if models is None:
        return Check("models", "Model store", _WARN, "models endpoint unreachable")
    rows = models.get("models", models) if isinstance(models, dict) else models
    if not isinstance(rows, list):
        return Check("models", "Model store", _WARN, "unexpected models payload")
    local = [m for m in rows if isinstance(m, dict) and m.get("path")]
    dangling = [m for m in local if not _exists(str(m["path"]))]
    if dangling:
        names = ", ".join(str(m.get("id") or m.get("path")) for m in dangling[:3])
        more = f" (+{len(dangling) - 3} more)" if len(dangling) > 3 else ""
        return Check(
            "models",
            "Model store",
            _FAIL,
            f"{len(dangling)} registry entr(y/ies) point at missing files: {names}{more} "
            "— run `hal0 doctor models` to triage",
        )
    return Check("models", "Model store", _PASS, f"{len(local)} registered file(s) present")


def check_leftover_registry_toml(toml_file: Path | None = None) -> Check:
    """A TOML-era ``registry.toml`` the migrations could not retire (warn).

    Nothing reads the file any more, so it is never fatal — but a file the
    daemon cannot back up or rename (a root-owned ``0600`` one, say) would
    otherwise sit there silently. See :mod:`hal0.registry.toml_retirement`.
    """
    from hal0.registry.toml_retirement import registry_toml_path, retirement_blocker

    path = toml_file if toml_file is not None else registry_toml_path()
    reason = retirement_blocker(path)
    if reason is None:
        return Check("registry-toml", "Leftover registry.toml", _PASS, "none")
    return Check(
        "registry-toml",
        "Leftover registry.toml",
        _WARN,
        f"leftover registry.toml could not be retired: {reason} — nothing reads it; "
        f"remove it manually (`sudo rm {path}`)",
    )


def _read_env_value(
    env_path: Path, key: str, *, read_text: Callable[[Path], str] | None = None
) -> str | None:
    """Best-effort ``KEY=value`` read from an ``EnvironmentFile``-style file.

    Mirrors the line convention :mod:`hal0.api._env_store` writes (a plain
    or double-quoted ``KEY=value``, one per line — see ``_line_targets_key``).
    A commented-out line (``# KEY=value``) does not count as set. Returns
    ``None`` when the file, or the key inside it, is absent. Other filesystem
    errors propagate to the caller's doctor row guard.
    """
    _read = read_text if read_text is not None else (lambda p: p.read_text(encoding="utf-8"))
    try:
        text = _read(env_path)
    except FileNotFoundError:
        return None
    prefix = f"{key}="
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(prefix):
            value = stripped[len(prefix) :]
            if len(value) >= 2 and value[0] == value[-1] == '"':
                value = value[1:-1]
            return value
    return None


@_report_unreadable("ui-dist", "Dashboard bundle")
def check_ui_dist(
    *, api_env_path: Path | None = None, current_ui_dist: Path | None = None
) -> Check:
    """Compare the effective dashboard bundle against the current release.

    ``HAL0_UI_DIST`` in ``api.env`` is installer-owned wiring, not operator
    config — on an FHS box its only correct value is ``<current>/ui/dist``
    (see :func:`hal0.config.paths.usr_lib`). The installer only *writes* that
    line when ``api.env`` doesn't exist yet (fresh install); on every
    subsequent run it preserves whatever sits outside the marker-delimited
    network block, by design, so an operator edit elsewhere in the file
    survives. That same preservation means a box that ever had
    ``HAL0_UI_DIST`` pointed at an older layout (e.g. a pre-FHS git-deploy
    tree) silently stops receiving UI updates on every future upgrade: the
    updater stages a fresh bundle under the new release, and the dashboard
    keeps serving the stale one against the new API (#1589).

    No override at all is the common, healthy case (the FastAPI mount falls
    through to ``<current>/ui/dist`` on its own — see
    ``hal0.api._mount_dashboard``) and passes silently.
    """
    api_env_path = api_env_path if api_env_path is not None else paths.api_env()
    expected = current_ui_dist if current_ui_dist is not None else (paths.usr_lib() / "ui" / "dist")

    override = _read_env_value(api_env_path, "HAL0_UI_DIST")
    if not override:
        return Check(
            "ui-dist",
            "Dashboard bundle",
            _PASS,
            "no HAL0_UI_DIST override in api.env — tracks the current release bundle",
        )

    override_path = Path(override)
    matches = override_path.resolve() == expected.resolve()
    if matches:
        return Check(
            "ui-dist",
            "Dashboard bundle",
            _PASS,
            f"HAL0_UI_DIST={override} matches the current release bundle",
        )
    return Check(
        "ui-dist",
        "Dashboard bundle",
        _WARN,
        f"HAL0_UI_DIST={override} in api.env does not resolve inside {expected} (the current "
        "release bundle) — the dashboard may be serving a stale UI against the new API. Remove "
        f"the override (or point it at {expected}) in api.env, then restart hal0-api.",
    )


@_report_unreadable("hermes-session-token-pin", "Stale Hermes session token pin")
def check_stale_hermes_session_token(api_env: Path | None = None) -> Check:
    """Warn when the retired ``HERMES_SESSION_TOKEN`` pin is still in ``api.env``.

    hal0-api reads the dashboard token from the shim's token file since 1.8.0;
    the env pin is ignored. The value is never printed.
    """
    api_env = api_env if api_env is not None else paths.api_env()
    if _read_env_value(api_env, "HERMES_SESSION_TOKEN") is None:
        return Check(
            "hermes-session-token-pin",
            "Stale Hermes session token pin",
            _PASS,
            "no HERMES_SESSION_TOKEN in api.env",
        )
    return Check(
        "hermes-session-token-pin",
        "Stale Hermes session token pin",
        _WARN,
        f"HERMES_SESSION_TOKEN in {api_env} is ignored since 1.8.0; "
        "remove it, then restart hal0-api",
    )


def _env_file_entries(text: str) -> list[tuple[str, str]]:
    """``(key, value)`` for every uncommented ``KEY=value`` line, in file order.

    Undoes the quoting :func:`hal0.api._env_store.upsert_env_value` writes (a
    double-quoted value with ``\\`` and ``\"`` escaped). The values are only
    handed to checks that never repeat them.
    """
    entries: list[tuple[str, str]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, sep, value = stripped.partition("=")
        key = key.strip()
        if not sep or not key:
            continue
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = re.sub(r"\\(.)", r"\1", value[1:-1])
        entries.append((key, value))
    return entries


@_report_unreadable("api-env-entries", "api.env entries")
def check_api_env_entries(
    *, api_env_path: Path | None = None, read_text: Callable[[Path], str] | None = None
) -> Check:
    """Flag ``api.env`` entries hal0 now refuses to write (#2942).

    The secrets and credentials routes refuse loader, interpreter, TLS,
    configuration and proxy variables (#2936, #2997-#3000, #3006) and accept a
    TLS trust variable only as a root-owned path hal0 cannot write (#2941).
    An entry written before those guards, or planted by hand, stays in the
    file, and hal0-api and every child keep inheriting it. This row names the
    keys, never the values. Proxy variables are worded apart: a box behind a
    corporate proxy sets them in this file as root on purpose.

    Advisory (WARN): the row cannot tell a planted entry from one the operator
    added deliberately.
    """
    from hal0.config.env_guard import is_process_control_env, is_proxy_env, tls_trust_violation

    key, label = "api-env-entries", "api.env entries"
    path = api_env_path if api_env_path is not None else paths.api_env()
    _read = read_text if read_text is not None else (lambda p: p.read_text(encoding="utf-8"))
    try:
        text = _read(path)
    except FileNotFoundError:
        return Check(key, label, _PASS, f"no {path} yet")
    except UnicodeDecodeError as exc:
        return Check(key, label, _WARN, f"cannot read {path}: {exc}")

    control: list[str] = []
    proxies: list[str] = []
    tls: list[str] = []
    for name, value in _env_file_entries(text):
        if is_proxy_env(name):
            proxies.append(name)
        elif is_process_control_env(name):
            control.append(name)
        else:
            reason = tls_trust_violation(name, value)
            if reason is not None:
                tls.append(f"{name} ({reason})")
    control, proxies, tls = (sorted(set(group)) for group in (control, proxies, tls))
    if not (control or proxies or tls):
        return Check(key, label, _PASS, "no loader, interpreter, TLS or proxy overrides")

    findings: list[str] = []
    if control:
        findings.append(
            f"{', '.join(control)} change how hal0-api and every process it starts load "
            "code, handle TLS or find their configuration"
        )
    if tls:
        findings.append(
            f"{', '.join(tls)} point outbound TLS at a CA bundle that is not a root-owned "
            "path hal0 cannot write"
        )
    if proxies:
        findings.append(
            f"{', '.join(proxies)} route hal0-api's outbound traffic through a proxy; keep "
            "them only if you set them as root for your network"
        )
    return Check(
        key,
        label,
        _WARN,
        f"{path} sets entries hal0 no longer writes: "
        + "; ".join(findings)
        + ". Unless you added one on purpose, remove it in Settings → Secrets or delete "
        "the line as root, then sudo systemctl restart hal0-api.",
    )


def _hal0_target_enabled_probe() -> bool | None:
    """Real ``systemctl is-enabled --quiet hal0.target`` probe.

    Returns ``True``/``False`` for a definitive answer, ``None`` when the
    question can't be asked at all (no ``systemctl`` on PATH, e.g. a
    container/CI box) — the caller degrades that to an advisory warn rather
    than a fail. Kept as a free function (not inlined) so tests can swap it
    out via the ``is_enabled`` seam without touching subprocess.
    """
    if shutil.which("systemctl") is None:
        return None
    try:
        result = subprocess.run(  # nosec B603 B607
            ["systemctl", "is-enabled", "--quiet", "hal0.target"],
            check=False,
            timeout=5,
        )
    except OSError:
        return None
    return result.returncode == 0


@_report_unreadable("hal0_target", "hal0.target")
def check_hal0_target(
    *,
    unit_dir: Path | None = None,
    exists: Callable[[Path], bool] | None = None,
    is_enabled: Callable[[], bool | None] | None = None,
) -> Check:
    """``hal0.target`` — the boot-enable anchor every slot Quadlet depends on.

    Every rendered per-slot Quadlet declares
    ``[Install] WantedBy=hal0.target`` (``providers/container.py``); if the
    target unit is missing, or installed but not enabled, slots that looked
    healthy before a reboot silently stay down after one
    (r5-sync-assessment §6.1, launch-blocker #1). ``exists``/``is_enabled``
    are injectable seams (mirrors ``check_model_store``'s ``exists`` param)
    so this is testable without a real systemd or filesystem.
    """
    _unit_dir = unit_dir if unit_dir is not None else Path("/etc/systemd/system")
    _exists = exists if exists is not None else (lambda p: p.exists())
    unit_path = _unit_dir / "hal0.target"
    if not _exists(unit_path):
        return Check(
            "hal0_target",
            "hal0.target",
            _FAIL,
            f"{unit_path} not installed — slots will not autostart after reboot; "
            "re-run the installer (sudo bash install.sh) to ship it",
        )
    _is_enabled = is_enabled if is_enabled is not None else _hal0_target_enabled_probe
    enabled = _is_enabled()
    if enabled is False:
        return Check(
            "hal0_target",
            "hal0.target",
            _FAIL,
            "hal0.target installed but not enabled — run `sudo systemctl enable --now hal0.target`",
        )
    if enabled is None:
        return Check(
            "hal0_target",
            "hal0.target",
            _WARN,
            "hal0.target installed — enabled state unknown (systemctl unavailable)",
        )
    return Check("hal0_target", "hal0.target", _PASS, "installed and enabled")


def check_seams(statuses: list[SeamStatus] | None = None) -> Check:
    """The privileged sudo seams every slot op and self-update runs through (#1465).

    ``install.sh`` installs each wrapper + ``/etc/sudoers.d`` grant best-effort:
    a ``visudo -cf`` failure or a missing source produced only a mid-log warn,
    and *nothing* verified the result afterwards — so a box where that warn
    fired reported all-green from every doctor surface while every slot start,
    unit write and daemon-reload failed undiagnosably. This row is that missing
    verification.

    Required seams (``hal0-systemctl``, ``hal0-update``) failing is a non-critical
    ``fail``; an optional seam, or a grant we could not test from this account,
    is an advisory ``warn``. ``statuses`` is injectable so the classification is
    testable without root or a provisioned box (mirrors ``check_hal0_target``).
    """
    rows = probe_seams() if statuses is None else statuses
    if not rows:
        return Check("seams", "Privileged seams", _WARN, "no seams to check")

    broken_required = [s for s in rows if s.spec.required and not s.ok]
    if broken_required:
        problems = "; ".join(p for s in broken_required for p in s.problems)
        roles = ", ".join(s.spec.role for s in broken_required)
        return Check(
            "seams",
            "Privileged seams",
            _FAIL,
            f"{problems} — {roles} cannot work; {REMEDIATION}",
        )

    broken_optional = [s for s in rows if not s.spec.required and not s.ok]
    if broken_optional:
        problems = "; ".join(p for s in broken_optional for p in s.problems)
        return Check("seams", "Privileged seams", _WARN, f"{problems} — {REMEDIATION}")

    untested = [s for s in rows if s.spec.probe is not None and s.grant_ok is None]
    if untested:
        names = ", ".join(s.spec.name for s in untested)
        return Check(
            "seams",
            "Privileged seams",
            _WARN,
            f"{len(rows)} seam(s) installed; grant not exercised for {names} "
            "(re-run as root to prove it end-to-end)",
        )

    proved = [s for s in rows if s.grant_ok is True]
    return Check(
        "seams",
        "Privileged seams",
        _PASS,
        f"{len(rows)} installed root:root; {len(proved)} grant(s) verified via sudo -n",
    )


def check_ports(slots: Any) -> Check:
    """Bound slot ports (informational evidence, always advisory-clean).

    Surfaces the ports hal0's slots currently occupy so a port-collision
    diagnosis has the evidence in the same report. Never fails — a box with no
    slots yet is legal.

    Two distinct non-answers are kept apart (#1501). ``None`` means the fetch
    itself produced nothing — which covers a genuinely down API *and* a healthy
    one that simply outran the request budget, so the copy must not assert
    unreachability. A non-list body means the route answered with a shape this
    check doesn't understand, which is a contract fault, not a connectivity
    one. Collapsing both into "unreachable" is what made this row cry wolf on a
    box serving all 18 slots.
    """
    if slots is None:
        return Check(
            "ports",
            "Slot ports",
            _WARN,
            "no answer from the slots endpoint (down, or slower than the probe budget) "
            "— run `hal0 doctor ports`",
        )
    if not isinstance(slots, list):
        return Check(
            "ports",
            "Slot ports",
            _WARN,
            f"unexpected slots payload: {type(slots).__name__}, expected a list "
            "— run `hal0 doctor ports`",
        )
    bound = sorted({int(s["port"]) for s in slots if isinstance(s, dict) and s.get("port")})
    if not bound:
        return Check("ports", "Slot ports", _PASS, "no slot ports bound yet")
    return Check("ports", "Slot ports", _PASS, f"{len(bound)} bound: {', '.join(map(str, bound))}")


def check_port_dnat(slots: Any, reader: Callable[[], Any] | None = None) -> Check:
    """Netavark DNAT rules behind every published port (#1814, #3724).

    Backend-aware: reads the ``inet netavark`` nftables table or, on netavark
    1.4 (Ubuntu 24.04), the iptables-nft ``nat`` chains (#3237). Three
    heuristic-free signals, each a ``fail``:

    * **missing** — a running container publishes host port N but no DNAT rule
      for N reaches its IP. Healthy container, dead port (#3724).
    * **duplicate** — more than one DNAT rule for a port.
    * **dead first match** — the winning rule targets an IP no running
      container holds; it shadows the live rule (#1814).

    ``warn`` when the audit can't run (no netavark rules on either backend, no
    ``podman``, or the slots payload never arrived): absence of evidence is not
    evidence of corruption. Every ``fail`` names ``hal0 doctor ports --fix``.
    """
    label = "Port DNAT rules"
    if not isinstance(slots, list):
        return Check("port_dnat", label, _WARN, "no slots payload — run `hal0 doctor ports`")
    ports = sorted({int(s["port"]) for s in slots if isinstance(s, dict) and s.get("port")})

    from hal0.system import netavark

    try:
        snapshot = (reader or netavark.read_snapshot)()
    except (netavark.NetavarkUnavailable, OSError, subprocess.SubprocessError) as exc:
        if not ports:
            return Check("port_dnat", label, _PASS, "no slot ports bound yet")
        return Check("port_dnat", label, _WARN, f"audit unavailable: {exc}")

    verdicts = netavark.audit_snapshot(snapshot, ports)
    missing = [v for v in verdicts if v.missing]
    stale = [v for v in verdicts if v.corrupt]
    backend = f"netavark {snapshot.backend} backend"
    if not missing and not stale:
        if not verdicts:
            return Check("port_dnat", label, _PASS, f"no published ports ({backend})")
        return Check("port_dnat", label, _PASS, f"{len(verdicts)} port(s) clean ({backend})")
    parts: list[str] = []
    if missing:
        names = ", ".join(f"{v.owner.name}:{v.port}" for v in missing if v.owner)
        parts.append(f"no DNAT rule for {names}")
    if stale:
        count = sum(len(v.stale) for v in stale)
        names = ", ".join(str(v.port) for v in stale)
        parts.append(f"{count} stale DNAT rule(s) black-holing port(s) {names}")
    return Check(
        "port_dnat",
        label,
        _FAIL,
        f"{'; '.join(parts)} ({backend}) — repair with `hal0 doctor ports --fix`",
    )


def check_netns_durability(probe: Callable[[], Any] | None = None) -> Check:
    """Can container network namespaces survive a root login/logout cycle? (#1814)

    This is the *source* of the stale-DNAT leak the row above detects. podman
    keeps each container's netns as a bind mount under ``/run/user/0/netns``,
    which logind unmounts when root's last session ends unless root lingers.
    Every container running at that moment is then unrepairable: its teardown
    fails and leaks a DNAT rule that black-holes the port.

    ``fail`` when a netns is ALREADY dangling (the leak is guaranteed on the
    next stop), ``warn`` when linger is merely off but nothing is stranded yet,
    ``pass`` otherwise.
    """
    label = "Container netns"
    from hal0.system import netavark

    try:
        state = (probe or netavark.read_netns_durability)()
    except (netavark.NetavarkUnavailable, OSError, subprocess.SubprocessError) as exc:
        return Check("netns", label, _WARN, f"probe unavailable: {exc}")

    if not state.sandbox_keys:
        return Check("netns", label, _PASS, "no running containers to check")
    dangling = state.dangling
    if dangling:
        return Check(
            "netns",
            label,
            _FAIL,
            f"{len(dangling)} running container(s) have a stranded netns — their next stop "
            "WILL leak a DNAT rule. Fix: `loginctl enable-linger root`, then restart the slots",
        )
    if state.volatile:
        return Check(
            "netns",
            label,
            _WARN,
            "netns live under /run/user/0 and root linger is off — a root logout will "
            "strand them. Fix: `loginctl enable-linger root`",
        )
    return Check("netns", label, _PASS, f"{len(state.sandbox_keys)} netns durable")


#: Ports the podman box forwards to the host: hal0-api, Open WebUI, ComfyUI.
_BOX_FORWARDED_PORTS: tuple[int, ...] = (8080, 3001, 8188)
_BOX_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", ""})


def _box_publish_hosts() -> dict[str, str]:
    """Slot name -> effective ``[slots].publish_host`` for slots whose port the box does not forward.

    ``publish_host`` is one global setting (:class:`hal0.config.schema.SlotsConfig`),
    applied to every slot. A slot already on a forwarded port (ComfyUI's 8188) is
    omitted. A slot whose config cannot be read keeps its entry: unknown is not
    proof that it is reachable. Fail-soft to ``{}``.
    """
    from hal0.config import loader

    try:
        host = (loader.load_hal0_config().slots.publish_host or "").strip()
        layout = loader.list_slot_layout()
    except Exception:
        return {}
    out: dict[str, str] = {}
    for stem, kind in layout.items():
        name, port = stem, None
        try:
            cfg = (
                loader.load_slot_config_by_id(int(stem))
                if kind == "id"
                else loader.load_slot_config(stem)
            )
            name, port = cfg.name or stem, cfg.port
        except Exception:
            pass
        if port in _BOX_FORWARDED_PORTS:
            continue
        out[name] = host
    return out


def check_box_boundary(
    in_box: Callable[[], bool] | None = None,
    publish_hosts: Callable[[], dict[str, str]] | None = None,
    api_port: Callable[[], int] | None = None,
) -> Check:
    """What crosses the podman box boundary? (box install, opt-in)

    Inside the box only :data:`_BOX_FORWARDED_PORTS` reach the host. ``warn`` when
    a slot's ``publish_host`` is not loopback (the operator expects that slot
    port on the LAN, but it is published inside the box and never forwarded),
    or when ``HAL0_PORT`` moved the API off 8080 (the forward is fixed). ``pass``
    off-box and when nothing is stranded.
    """
    label = "Box boundary"
    from hal0.config import network
    from hal0.system import box

    forwarded = ", ".join(str(p) for p in _BOX_FORWARDED_PORTS)
    try:
        inside = (in_box or box.in_box)()
    except OSError as exc:
        return Check("box", label, _WARN, f"cannot tell whether this is the box: {exc}")
    if not inside:
        return Check("box", label, _PASS, "not running in the hal0 box")

    problems: list[str] = []
    try:
        hosts = (publish_hosts or _box_publish_hosts)()
    except Exception as exc:
        hosts = {}
        problems.append(f"slot publish hosts unreadable: {exc}")
    exposed = sorted(
        name for name, host in hosts.items() if host.strip().lower() not in _BOX_LOOPBACK_HOSTS
    )
    if exposed:
        problems.append(
            f"slot(s) {', '.join(exposed)} publish on a non-loopback publish_host, but slot "
            f"ports are not forwarded out of the box (forwarded: {forwarded})"
        )
    port = (api_port or network.api_port)()
    if port != _BOX_FORWARDED_PORTS[0]:
        problems.append(
            f"API port is {port}, but the box forwards {_BOX_FORWARDED_PORTS[0]}; "
            "the API is unreachable from the host"
        )
    if problems:
        return Check("box", label, _WARN, "; ".join(problems))
    return Check("box", label, _PASS, f"forwarded ports: {forwarded}")


def _default_mcp_probe_targets() -> tuple[tuple[str, str], ...]:
    """(name, mount-root URL) pairs for hal0's two bundled MCP servers."""
    return (
        ("hal0-admin", "http://127.0.0.1:8080/mcp/admin"),
        ("hal0-memory", "http://127.0.0.1:8080/mcp/memory"),
    )


def probe_builtin_mcp_mounts(
    probe: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Run the real MCP ``initialize`` → ``tools/list`` handshake against
    both bundled mounts, using the box service key the same way a
    provisioned Hermes config.yaml does.

    Reuses :func:`hal0.agents.hermes_provision._probe_mcp_server` — the same
    initialize/notifications/tools-list sequence + bearer resolution a real
    provision run already exercises — rather than re-implementing MCP
    transport here. Late import keeps a bad import in the (much larger)
    provisioning module from taking down `hal0 doctor`.
    """
    if probe is None:
        from hal0.agents.hermes_provision import _probe_mcp_server as probe

    return {
        name: probe(url, agent_id="hal0-doctor", private=(name == "hal0-memory"))
        for name, url in _default_mcp_probe_targets()
    }


def check_mcp_mounts(results: dict[str, dict[str, Any]] | None = None) -> Check:
    """Live regression guard for the silent-401 class (§ MCP bearer wiring).

    A provisioned box can look completely healthy — config.yaml has the
    right shape, the daemon is up — and still have every hermes-issued MCP
    call silently 401 (bearer never resolved at provision time, a key
    rotated since, or the ADR-0013 allow-list quietly filtering the builtins
    out). This is the row that actually dials both mounts and proves the
    handshake completes under the box's CURRENT auth posture, instead of
    trusting that a static config implies a working connection.

    ``results`` is injectable (mirrors ``check_hal0_target``/``check_seams``)
    so the classifier is testable without a live API. PASS requires BOTH
    mounts to answer ``tools/list`` with a non-empty tool list; a 401/403 is
    called out by name with the exact repair command, other transport
    failures (connection refused, timeout, 5xx) get their raw error text.
    """
    rows = results if results is not None else probe_builtin_mcp_mounts()
    failures: list[str] = []
    for name, probe in rows.items():
        if not probe.get("ok"):
            err = str(probe.get("error") or "unreachable")
            if any(marker in err for marker in ("401", "403", "Unauthorized", "Forbidden")):
                failures.append(
                    f"{name}: {err} — agent token missing/stale: "
                    "run `hal0 agent reprovision hermes --repair`"
                )
            else:
                failures.append(f"{name}: {err}")
        elif not probe.get("tools"):
            failures.append(f"{name}: reachable but advertised zero tools")
    if failures:
        return Check("mcp_mounts", "MCP mounts (admin/memory)", _FAIL, "; ".join(failures))
    tool_counts = ", ".join(f"{n}={len(p.get('tools') or [])}" for n, p in rows.items())
    return Check(
        "mcp_mounts",
        "MCP mounts (admin/memory)",
        _PASS,
        f"both mounts completed initialize -> tools/list ({tool_counts})",
    )


@_report_unreadable("hermes_mcp_auth", "Hermes MCP config auth")
def check_hermes_mcp_config_auth(
    *,
    auth: dict[str, Any] | None,
    config_path: Path | None = None,
    read_text: Callable[[Path], str] | None = None,
) -> Check:
    """Hermes' rendered ``config.yaml`` must carry ``Authorization`` on both
    ``mcp_servers`` entries whenever the box requires auth.

    Static counterpart to :func:`check_mcp_mounts`: that row proves the LIVE
    handshake works right now (as the box's own service key, from wherever
    `hal0 doctor` runs); this one proves the specific artifact
    ``hal0 agent reprovision hermes`` renders is what actually carries the
    bearer forward into every Hermes-issued call — the drift class where
    ``HAL0_ADMIN_KEY`` was set or rotated *after* the last provision/repair
    pass, so the live config.yaml is stale even though the box's current key
    would probe clean.

    A missing ``config.yaml`` (hermes never provisioned) passes — nothing to
    check yet. An auth-open box passes unconditionally — a tokenless
    config.yaml is exactly the expected shape (see
    ``test_overlay_omits_bearer_when_no_key_discoverable``).
    """
    from hal0.agents import agent_files
    from hal0.agents.hermes_provision import HERMES_HOME_DEFAULT

    path = config_path if config_path is not None else (HERMES_HOME_DEFAULT / "config.yaml")
    _read = read_text if read_text is not None else agent_files.read_untrusted_text
    if not agent_files.lexists(path):
        return Check(
            "hermes_mcp_auth",
            "Hermes MCP config auth",
            _PASS,
            "hermes not provisioned — nothing to check",
        )
    if not bool((auth or {}).get("auth_required")):
        return Check(
            "hermes_mcp_auth",
            "Hermes MCP config auth",
            _PASS,
            "auth not required — a tokenless config.yaml is expected",
        )
    import yaml

    try:
        text = _read(path)
    except agent_files.RefusedFile as exc:
        return Check(
            "hermes_mcp_auth",
            "Hermes MCP config auth",
            _WARN,
            f"{path} is refused ({agent_files.refusal_reason(exc)}); see hermes_config_files",
        )
    try:
        data = agent_files.load_yaml_mapping(text)
    except agent_files.UntrustedYAMLError as exc:
        return Check(
            "hermes_mcp_auth",
            "Hermes MCP config auth",
            _WARN,
            f"{path} is refused ({agent_files.refusal_reason(exc)}); see hermes_config_files",
        )
    except yaml.YAMLError as exc:
        return Check(
            "hermes_mcp_auth",
            "Hermes MCP config auth",
            _WARN,
            f"could not parse {path}: {_file_problem(exc)}",
        )
    servers = data.get("mcp_servers") if isinstance(data, dict) else None
    servers = servers if isinstance(servers, dict) else {}
    missing = [
        name
        for name in ("hal0-admin", "hal0-memory")
        if isinstance(servers.get(name), dict)
        and not ((servers[name].get("headers") or {}).get("Authorization"))
    ]
    if missing:
        return Check(
            "hermes_mcp_auth",
            "Hermes MCP config auth",
            _FAIL,
            f"auth is required but {', '.join(missing)} carries no Authorization header in "
            f"{path} — run `hal0 agent reprovision hermes --repair`",
        )
    return Check(
        "hermes_mcp_auth",
        "Hermes MCP config auth",
        _PASS,
        "config.yaml carries Authorization for both bundled mounts",
    )


def _header(server: dict[str, Any], name: str) -> Any:
    """``server.headers[name]`` when ``headers`` is a mapping, else ``None``."""
    headers = server.get("headers")
    return headers.get(name) if isinstance(headers, dict) else None


@_report_unreadable("hermes_default_memory", "Hermes default profile memory")
def check_hermes_default_memory(*, home: Path | None = None) -> Check:
    """The default Hermes profile's memory headers match its ``memory_private`` opt-in.

    ``check_hermes_profiles_mcp`` walks named profiles only. The default
    profile's root ``config.yaml`` carries ``X-hal0-Private`` on hal0-admin and
    hal0-memory; both must be ``"0"`` (shared, the default) unless the file
    has ``hal0: {memory_private: true}``, then ``"1"``. ``hal0 update`` and
    ``reprovision --repair`` converge them; nothing converges the default
    profile periodically, so an opt-in added by hand needs one of those (the
    row flags it until then). ``hal0: {wire_mcp: false}`` on the root means
    hands off: the row passes and says so. A non-boolean ``memory_private``
    (``"true"``, ``1``) is read by the one rule in
    ``hermes_provision.profile_memory_private`` and reported as a warning.
    ADVISORY (never critical).
    """
    from hal0.agents import hermes_api as ha

    root = home if home is not None else ha.hermes_home()
    return _memory_headers_check(
        "hermes_default_memory",
        "Hermes default profile memory",
        root / "config.yaml",
        subject="default profile",
    )


@_report_unreadable("hermes_brain_memory", "Hermes hal0-brain profile memory")
def check_hermes_brain_memory(*, home: Path | None = None) -> Check:
    """The ``hal0-brain`` profile's memory headers match its ``memory_private`` opt-in.

    ``check_hermes_profiles_mcp`` skips ``hal0-brain`` (its own provisioning
    phase). The dashboard steward reads the same opt-in from this file, so the
    row reports it: shared unless ``hal0: {memory_private: true}``. A profile
    that is not there passes. ADVISORY (never critical).
    """
    from hal0.agents import agent_files
    from hal0.agents import hermes_api as ha

    root = home if home is not None else ha.hermes_home()
    brain_dir = root / "profiles" / "hal0-brain"
    if agent_files.is_link(root):
        return Check(
            "hermes_brain_memory",
            "Hermes hal0-brain profile memory",
            _WARN,
            f"{root} is refused (a link), so hal0 reads nothing through it; make it a "
            "real directory, then run `sudo hal0 agent reprovision hermes --repair`",
        )
    if agent_files.is_link(brain_dir):
        return Check(
            "hermes_brain_memory",
            "Hermes hal0-brain profile memory",
            _WARN,
            f"{brain_dir} is refused (a link), so hal0 reads nothing through it; make it a "
            "real directory, then run `sudo hal0 agent reprovision hermes --repair`",
        )
    return _memory_headers_check(
        "hermes_brain_memory",
        "Hermes hal0-brain profile memory",
        root / "profiles" / "hal0-brain" / "config.yaml",
        subject="hal0-brain profile",
    )


def _memory_headers_check(key: str, label: str, path: Path, *, subject: str) -> Check:
    """Compare a profile config's hal0 MCP memory headers with its ``memory_private`` opt-in."""
    from hal0.agents import agent_files
    from hal0.agents import hermes_provision as hp

    try:
        text = agent_files.read_untrusted_text(path)
    except FileNotFoundError:
        return Check(key, label, _PASS, "not provisioned - nothing to check")
    except (agent_files.RefusedFile, UnicodeDecodeError) as exc:
        return Check(key, label, _WARN, f"cannot read {path}: {_file_problem(exc)}")
    import yaml

    try:
        data = agent_files.load_yaml_mapping(text)
    except yaml.YAMLError as exc:
        return Check(key, label, _WARN, f"cannot parse {path}: {_file_problem(exc)}")
    if not isinstance(data, dict):
        return Check(key, label, _WARN, f"{path} is not a mapping")
    if hp._wire_mcp_opted_out(data):
        return Check(
            key,
            label,
            _PASS,
            f"{subject} opted out with hal0: {{wire_mcp: false}}; hal0 leaves its memory headers alone",
        )
    private = hp.profile_memory_private(data)
    want = "1" if private else "0"
    servers = data.get("mcp_servers")
    servers = servers if isinstance(servers, dict) else {}
    wrong = [
        n
        for n in hp._MEMORY_REACHING_SERVERS
        if isinstance(servers.get(n), dict) and _header(servers[n], "X-hal0-Private") != want
    ]
    mode = "private (opt-in)" if private else "shared"
    parts: list[str] = []
    if not hp.memory_private_is_boolean(data):
        parts.append(
            "hal0.memory_private is not a boolean; it is read as "
            f"{'private' if private else 'shared'} (use true or false)"
        )
    if wrong:
        parts.append(
            f"{subject} memory is {mode} but {', '.join(wrong)} carries "
            f'X-hal0-Private other than "{want}"; run `sudo hal0 agent reprovision hermes '
            "--repair` (or `sudo hal0 update`) to converge it; nothing converges this "
            "profile periodically"
        )
    if parts:
        return Check(key, label, _WARN, "; ".join(parts))
    return Check(key, label, _PASS, f"{subject} memory: {mode}")


@_report_unreadable("hermes_profiles_mcp", "Hermes profile MCP wiring")
def check_hermes_profiles_mcp(
    *,
    auth: dict[str, Any] | None,
    home: Path | None = None,
) -> Check:
    """Every named Hermes profile carries hal0's MCP servers, with a bearer when
    the box requires auth (#2891, ADR-0035).

    A profile cloned by the operator starts with no ``mcp_servers``; hal0-api
    wires hal0-admin + hal0-memory into it on every reconcile sweep
    (``hermes_upstreams.sync_hermes_upstreams``), so a profile still unwired is
    a WARN naming the sweep. An entry without ``Authorization`` on an auth-on
    box is a FAIL like the default profile's row: Hermes would hang on the
    401 at every discovery pass. ``hal0: {wire_mcp: false}`` opts a profile
    out and is reported as such. ADVISORY (never critical).
    """
    from hal0.agents import hermes_api as ha
    from hal0.agents import hermes_provision as hp
    from hal0.agents.hermes_provision import PROFILE_MCP_OPT_OUT_KEY

    key, label = "hermes_profiles_mcp", "Hermes profile MCP wiring"
    root = home if home is not None else ha.hermes_home()
    profiles = root / "profiles"
    # Hermes chmods its home 0700: a non-hal0 operator cannot see the profiles
    # (``is_dir()`` is simply False then). Say so instead of a green "no
    # profiles" (same posture as the hermes-api row).
    unreadable_msg = f"cannot read {profiles}; run hal0 doctor as hal0 or root"
    from hal0.agents import agent_files

    root_linked = agent_files.is_link(root)
    if root_linked or agent_files.is_link(profiles):
        return Check(
            key,
            label,
            _WARN,
            f"{root if root_linked else profiles} is a symlink; hal0 wires profiles "
            "only through a real Hermes home",
        )
    if agent_files.lexists(root) and not _can_list(root):
        return Check(key, label, _WARN, unreadable_msg)
    if agent_files.lexists(profiles) and not _can_list(profiles):
        return Check(key, label, _WARN, unreadable_msg)
    linked: list[str] = []
    try:
        listed = agent_files.list_dir(profiles)
    except OSError as exc:  # enumeration itself failed: never a green "no profiles"
        return Check(key, label, _WARN, f"cannot list {profiles}: {exc}")
    real_dirs = set(agent_files.subdirs(profiles))
    entries = [n for n in listed if n in real_dirs]
    for n in listed:
        # A link is never followed by the writer: unmanaged, say so.
        if (
            agent_files.is_link(profiles / n)
            and n != "hal0-brain"
            and hp.HERMES_PROFILE_ID_RE.match(n)
        ):
            linked.append(n)
    names = [n for n in entries if n != "hal0-brain" and hp.HERMES_PROFILE_ID_RE.match(n)]
    if not names and not linked:
        return Check(key, label, _PASS, "no named Hermes profiles")
    auth_required = bool((auth or {}).get("auth_required"))

    import yaml

    unwired: list[str] = []
    no_config: list[str] = []
    unauthed: list[str] = []
    drifted: list[str] = []
    stale_private: list[str] = []
    non_boolean: list[str] = []
    private_opt_in: list[str] = []
    opted_out: list[str] = []
    unreadable: list[str] = []
    wired: list[str] = []
    for name in names:
        cfg = root / "profiles" / name / "config.yaml"
        # Read the way the writer reads it (agent_files: by descriptor, no
        # link followed, one link, capped) and parsed with the same bound.
        try:
            data = agent_files.load_yaml_mapping(agent_files.read_untrusted_text(cfg))
        except FileNotFoundError:
            no_config.append(name)  # the writer skips it too: Hermes owns creation
            continue
        except PermissionError:
            raise  # this account cannot read it: the row's sudo hint
        except agent_files.REFUSED_ERRORS as exc:
            unreadable.append(f"{name} (refused: {agent_files.refusal_reason(exc)})")
            continue
        except (OSError, UnicodeDecodeError, yaml.YAMLError, RecursionError):
            unreadable.append(f"{name} (not valid YAML)")
            continue
        if data is None:  # an empty file is an empty mapping
            data = {}
        if not isinstance(data, dict):  # ``[]`` / ``false``: the writer refuses these too
            unreadable.append(f"{name} (not a mapping)")
            continue
        servers = data.get("mcp_servers")
        servers = servers if isinstance(servers, dict) else {}
        block = data.get("hal0")
        if isinstance(block, dict) and block.get(PROFILE_MCP_OPT_OUT_KEY) is False:
            # Opt-out means hands off: hal0 neither adds nor removes. Say what
            # the profile still carries, so a revoke is a deliberate hand edit.
            kept = [n for n in ("hal0-admin", "hal0-memory") if isinstance(servers.get(n), dict)]
            opted_out.append(f"{name} (still carries {', '.join(kept)})" if kept else name)
            continue
        missing = [n for n in ("hal0-admin", "hal0-memory") if not isinstance(servers.get(n), dict)]
        if missing:
            unwired.append(name)
            continue
        # The identity and target must be the ones hal0 wires: a copied
        # X-hal0-Agent would read another profile's private memory, a wrong
        # X-hal0-Private would write to the wrong (shared vs private) bank.
        # The bearer must be the box's current service key when one is
        # discoverable (a rotated key leaves a stale one behind), else at
        # least a ``Bearer …`` string.
        private = hp.profile_memory_private(data)
        if not hp.memory_private_is_boolean(data):
            non_boolean.append(f"{name} (read as {'private' if private else 'shared'})")
        desired = hp._profile_wire_desired(hp.profile_agent_id(name), private=private)
        # A "1" left over from before shared-by-default, on a profile that has
        # not opted in: reported on its own, since converge removes it.
        stale_private_header = (
            not private and _header(servers["hal0-memory"], "X-hal0-Private") == "1"
        )
        if auth_required and any(
            not _bearer_ok(
                _header(servers[n], "Authorization"), want["headers"].get("Authorization")
            )
            for n, want in desired["mcp_servers"].items()
        ):
            unauthed.append(name)
            continue
        memory = data.get("memory")
        provider = memory.get("provider") if isinstance(memory, dict) else None
        if provider != desired["memory"]["provider"] or any(
            servers[n].get("type") != want["type"]
            or servers[n].get("url") != want["url"]
            or servers[n].get("timeout") != want["timeout"]
            or any(
                _header(servers[n], h) != v
                for h, v in want["headers"].items()
                if h != "Authorization" and not (stale_private_header and h == "X-hal0-Private")
            )
            for n, want in desired["mcp_servers"].items()
        ):
            drifted.append(name)
            continue
        if stale_private_header:
            stale_private.append(name)
            continue
        wired.append(name)
        if private:
            private_opt_in.append(name)

    parts: list[str] = []
    if unauthed:
        parts.append(
            f"hal0 MCP entries in profile(s) {', '.join(unauthed)} carry no usable or a stale "
            "Authorization bearer; Hermes fails the 401 at discovery; run "
            "POST /api/agents/hermes/reconcile-upstreams or sudo hal0 agent reprovision hermes --repair"
        )
    if unwired:
        parts.append(
            f"profile(s) {', '.join(unwired)} not wired to hal0-admin/hal0-memory yet; "
            "hal0-api wires them within 120 s, or POST /api/agents/hermes/reconcile-upstreams"
        )
    if drifted:
        parts.append(
            f"profile(s) {', '.join(drifted)} carry hal0 MCP entries that differ from hal0's "
            "wiring (identity, target or memory provider); the next hal0-api sweep rewrites them"
        )
    if non_boolean:
        parts.append(
            f"hal0.memory_private is not a boolean in profile(s) {', '.join(non_boolean)}; "
            "use true or false"
        )
    if stale_private:
        parts.append(
            f"profile(s) {', '.join(stale_private)} carry a stale private header "
            "(X-hal0-Private: 1) without a hal0.memory_private opt-in; converge will remove it"
        )
    if unreadable:
        parts.append(
            f"hal0 does not read the config.yaml of profile(s) {', '.join(unreadable)}; "
            "hal0 leaves it alone, fix it by hand"
        )
    if no_config:
        parts.append(
            f"profile(s) {', '.join(no_config)} have no config.yaml; hal0 wires a profile once "
            "Hermes creates its config"
        )
    if linked:
        parts.append(
            f"profile(s) {', '.join(linked)} are symlinks; hal0 never wires or repairs a linked "
            "profile, replace the link with a real directory"
        )
    if unauthed:
        return Check(key, label, _FAIL, "; ".join(parts))
    if unwired or drifted or stale_private or non_boolean or unreadable or linked:
        return Check(key, label, _WARN, "; ".join(parts))
    detail = f"wired: {', '.join(wired)}" if wired else "no profile wired"
    if private_opt_in:
        detail += f"; memory: private (opt-in): {', '.join(private_opt_in)}"
    if opted_out:
        detail += f"; opted out: {', '.join(opted_out)}"
    if parts:  # only the informational no-config note is left
        detail += "; " + "; ".join(parts)
    return Check(key, label, _PASS, detail)


def _bearer_ok(value: Any, wanted: Any) -> bool:
    """``value`` is the bearer hal0 would write (``wanted``), or a ``Bearer …`` string when
    no service key is discoverable from where doctor runs."""
    if not isinstance(value, str) or not value.startswith("Bearer ") or len(value) <= 7:
        return False
    return value == wanted if isinstance(wanted, str) else True


#: The account that owns ``bridge.db``: ``install/perms.py`` gives every state
#: file under ``/var/lib/hal0`` to ``hal0``, root-era tables included.
_BRIDGE_DB_OWNER = "hal0"


def _bridge_config_enabled() -> bool:
    """``[bridge].enabled`` from hal0.toml; the default (on) when it cannot be read.

    A hal0.toml that fails to parse is another row's finding, and one the
    doctor's user may not open at all (it is ``0600``, so ``load_hal0_config``
    raises ``PermissionError`` for anyone but the service user and root). This
    row falls back to the shipped default in both cases instead of hiding the
    store behind it, and instead of taking the whole report down.
    """
    from hal0.config.loader import ConfigError, load_hal0_config

    try:
        return load_hal0_config().bridge.enabled
    except (ConfigError, OSError):
        return True


def _bridge_schema_latest() -> int:
    """The highest migration version this build ships for ``bridge.db``.

    Read through :func:`hal0.db.migrate.available_versions`, the runner's own
    discovery, so "current" here is what hal0-api applies at start.
    """
    from hal0.bridge.store import MIGRATIONS_DIR
    from hal0.db.migrate import available_versions

    return max(available_versions(MIGRATIONS_DIR), default=0)


#: scope -> the ``info.id`` of the MCP connection ``openwebui.env`` renders for it
#: (mirrors ``hal0.openwebui.env_writer._MCP_MOUNTS``, the one writer).
_OWUI_MCP_IDS: dict[str, str] = {
    "memory": "hal0-memory",
    "agents": "hal0-agents",
    "admin": "hal0-admin",
}

_OWUI_ADD_HOST = "--add-host=host.docker.internal:host-gateway"


def _read_openwebui_client(db: Path) -> tuple[str, dict[str, Any] | None]:
    """``("ok", row)``, ``("absent", None)`` or ``("unreadable", None)`` for client ``openwebui``.

    Opened ``mode=ro`` like :func:`check_bridge_store`: a doctor run must not create
    ``bridge.db`` or apply a migration. The row carries the key's sha256 digest (never the
    key, which hal0 does not store) so :func:`check_openwebui_mcp` can compare it with the
    rendered key without verifying it, which would stamp ``last_seen_at``.
    """
    if not db.exists():
        return "absent", None
    if not os.access(db, os.R_OK):
        return "unreadable", None
    try:
        conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
        try:
            row = conn.execute(
                "SELECT created_by, revoked_at, scopes, key_hash FROM clients WHERE name = ?",
                ("openwebui",),
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return "unreadable", None
    if row is None:
        return "absent", None
    created_by, revoked_at, scopes, key_hash = row
    return "ok", {
        "created_by": created_by,
        "revoked": revoked_at is not None,
        "scopes": frozenset(s for s in str(scopes or "").split(",") if s),
        "key_hash": key_hash,
    }


@_report_unreadable("openwebui_memory_filter", "Open WebUI memory filter")
def check_openwebui_memory_filter(
    *,
    unit_path: Path | None = None,
    api_env: Path | None = None,
    inspect: Callable[..., dict[str, Any]] | None = None,
) -> Check:
    """Whether the bundled filter that recalls shared memory into Open WebUI
    chats is installed (#4066, ADR-0049).

    Read-only: it lists Open WebUI's Functions with the admin token from
    ``api.env`` and compares the stored source with the bundled one. It never
    installs or updates the filter; ``hal0 update component openwebui`` does.

    * Open WebUI unit not installed: PASS, nothing to report.
    * No ``HAL0_OPENWEBUI_ADMIN_TOKEN``: PASS. Giving hal0 a token is an
      operator choice (ADR-0049), so this is information, not a fault; the
      detail says hal0 is not managing the filter and cannot see a hand import.
    * Installed and current, active and global: PASS.
    * Installed but switched off or not global, out of date, absent with a
      token set, a token Open WebUI rejects, the ID taken by a Function hal0
      does not manage, or Open WebUI not answering: WARN with the next step.

    ADVISORY (never critical): chat works without recalled memory.
    """
    from hal0.openwebui import image_pin

    key, label = "openwebui_memory_filter", "Open WebUI memory filter"
    unit = unit_path if unit_path is not None else image_pin.installed_unit_path()
    if not unit.exists():
        return Check(key, label, _PASS, "Open WebUI is not installed")
    env_path = api_env if api_env is not None else paths.api_env()
    token = (_read_env_value(env_path, "HAL0_OPENWEBUI_ADMIN_TOKEN") or "").strip()
    if not token:
        return Check(
            key,
            label,
            _PASS,
            "not managed by hal0: no HAL0_OPENWEBUI_ADMIN_TOKEN in api.env, so memory is "
            "recalled into chat only if the filter was imported by hand "
            "(docs: guides/open-webui)",
        )
    if inspect is None:
        from hal0.openwebui.function_sync import inspect_hindsight_rag_function as inspect
    from hal0.openwebui.function_sync import DEFAULT_BASE_URL

    # api.env or the default, never this shell's environment: the token goes
    # where hal0-api would send it and nowhere an exported variable points.
    base_url = (
        _read_env_value(env_path, "HAL0_OPENWEBUI_INTERNAL_URL") or ""
    ).strip() or DEFAULT_BASE_URL
    state = inspect(token=token, base_url=base_url)
    status = state.get("status")
    converge = "run `hal0 update component openwebui`"
    # The converge runs inside hal0-api, which reads the token from its own
    # environment: a token added to api.env reaches it only after a restart,
    # and without one the converge installs nothing and says nothing.
    restart_then_converge = (
        "restart hal0-api so it reads the token (`sudo systemctl restart hal0-api`), "
        f"then {converge}"
    )
    if status == "converged":
        off = [
            n
            for n, on in (("active", state.get("active")), ("global", state.get("global")))
            if not on
        ]
        if off:
            return Check(
                key,
                label,
                _WARN,
                f"installed but not {' or '.join(off)}: it recalls nothing until both are "
                "switched on under Admin > Functions in Open WebUI",
            )
        return Check(key, label, _PASS, "installed, current, active and global")
    if status == "outdated":
        return Check(key, label, _WARN, f"installed but older than this release; {converge}")
    if status == "absent":
        return Check(
            key, label, _WARN, f"not installed although a token is set; {restart_then_converge}"
        )
    if status == "auth_rejected":
        return Check(
            key,
            label,
            _WARN,
            "Open WebUI rejected HAL0_OPENWEBUI_ADMIN_TOKEN: replace it in api.env with a "
            "current admin token and restart hal0-api",
        )
    if status == "conflict":
        return Check(
            key,
            label,
            _WARN,
            "a Function with the ID hal0_hindsight_rag exists that hal0 does not manage; "
            "hal0 will not overwrite it: rename or remove it in Open WebUI, then " + converge,
        )
    http_status = state.get("http_status")
    if state.get("reason") == "unexpected_body":
        return Check(
            key,
            label,
            _WARN,
            f"Open WebUI answered{f' HTTP {http_status}' if http_status else ''} with a body "
            "hal0 does not understand; "
            "its Functions API may have changed in this Open WebUI version",
        )
    if http_status:
        return Check(
            key,
            label,
            _WARN,
            f"Open WebUI answered HTTP {http_status} to the Functions request at {base_url}; "
            "see its log (`journalctl -u hal0-openwebui -n 40`)",
        )
    why = f" ({state['reason']})" if state.get("reason") else ""
    return Check(
        key,
        label,
        _WARN,
        f"Open WebUI did not answer at {base_url}{why}; start it and re-run hal0 doctor",
    )


@_report_unreadable("openwebui_mcp", "Open WebUI MCP tools")
def check_openwebui_mcp(
    *,
    enabled: bool | None = None,
    db_path: Path | None = None,
    env_path: Path | None = None,
    unit_path: Path | None = None,
) -> Check:
    """Open WebUI reaches hal0's MCP servers with the ``openwebui`` bridge key.

    The chain is: ``[bridge].enabled`` -> a bridge client ``openwebui`` that hal0
    minted (``created_by`` ``system:openwebui``) and has not been revoked -> a
    ``TOOL_SERVER_CONNECTIONS`` line in ``openwebui.env`` with one connection per
    scope the client holds, each keyed with a ``hal0bk_openwebui.`` key -> an
    installed unit that passes ``--add-host=host.docker.internal:host-gateway`` so
    the container can reach hal0 at all. The row reads files only and never prints a
    key. It compares the rendered key's sha256 with the client's stored digest (read-only)
    rather than verifying it, which would stamp ``last_seen_at``.

    * Open WebUI unit not installed: PASS, nothing to wire.
    * Bridge disabled, no client yet, a foreign or revoked client, an unreadable
      store, a unit without ``--add-host`` (upgraded boxes keep their first-install
      unit, #3160): WARN with the repair.
    * The client exists but the env has no block, its connections differ from the
      client's scopes, a connection sends the key to a host other than this box, or
      the rendered key is not the client's current one: FAIL. Open WebUI has no hal0
      tools (or hands the key to the wrong place) although the bridge says it should;
      ``hal0 bridge rotate openwebui`` re-renders it.

    ADVISORY (never critical): Open WebUI keeps working without its tools.
    """
    from urllib.parse import urlsplit

    from hal0.bridge import keys as bridge_keys
    from hal0.openwebui import env_writer, image_pin

    key, label = "openwebui_mcp", "Open WebUI MCP tools"
    hal0_origin = env_writer._HAL0_V1_URL.rstrip("/").removesuffix("/v1")
    unit = unit_path if unit_path is not None else image_pin.installed_unit_path()
    if not unit.exists():
        return Check(key, label, _PASS, "Open WebUI is not installed")
    if enabled is None:
        enabled = _bridge_config_enabled()
    if not enabled:
        return Check(
            key,
            label,
            _WARN,
            "bridge disabled ([bridge].enabled = false): Open WebUI has no hal0 tools; "
            "enable it and restart hal0-api",
        )
    db = db_path if db_path is not None else paths.bridge_db()
    state, client = _read_openwebui_client(db)
    if state == "unreadable":
        return Check(key, label, _WARN, f"cannot read {db}; run hal0 doctor as hal0 or root")
    if client is None:
        return Check(
            key,
            label,
            _WARN,
            "no openwebui bridge client yet: hal0-api mints it at its next start; restart hal0-api",
        )
    if client["created_by"] != "system:openwebui":
        return Check(
            key,
            label,
            _WARN,
            f"bridge client 'openwebui' was created by {client['created_by']!r}, not by hal0: "
            "hal0 does not adopt or replace it and renders nothing from it, so Open WebUI has no "
            "hal0 tools. Revoking it does not hand the name to hal0 (a revoked name stays taken, "
            "ADR-0043)",
        )
    if client["revoked"]:
        return Check(
            key,
            label,
            _WARN,
            "bridge client 'openwebui' is revoked: Open WebUI has no hal0 tools, and hal0 does "
            "not re-mint a revoked client (the name stays taken, ADR-0043)",
        )
    env = env_path if env_path is not None else paths.openwebui_env()
    raw = env_writer._read_existing_env(env).get("TOOL_SERVER_CONNECTIONS", "")
    # In render order (memory, agents, admin), not the order of a set of scopes: the row's
    # message must read the same on every run.
    want = {ident: scope for scope, ident in _OWUI_MCP_IDS.items() if scope in client["scopes"]}
    rotate = "run `hal0 bridge rotate openwebui` to re-render it"
    if not raw:
        return Check(
            key,
            label,
            _FAIL,
            f"client 'openwebui' exists but {env.name} has no TOOL_SERVER_CONNECTIONS: "
            f"Open WebUI has no hal0 tools; {rotate}",
        )
    try:
        entries = jsonlib.loads(raw)
        have = {
            e["info"]["id"]: e
            for e in entries
            if isinstance(e, dict) and isinstance(e.get("info"), dict)
        }
    except (ValueError, KeyError, TypeError):
        return Check(
            key, label, _FAIL, f"TOOL_SERVER_CONNECTIONS in {env.name} is not valid JSON; {rotate}"
        )
    problems: list[str] = []
    if missing := sorted(set(want) - set(have)):
        problems.append(f"missing connection(s) {', '.join(missing)}")
    if extra := sorted(set(have) - set(want)):
        problems.append(f"connection(s) {', '.join(extra)} are no longer in the client's scopes")
    for ident, scope in want.items():
        entry = have.get(ident)
        if entry is None:
            continue
        url = str(entry.get("url", ""))
        expected = f"{hal0_origin}/mcp/{scope}/mcp"
        if url != expected:
            # The bearer key goes wherever the URL does. The render only ever writes hal0's
            # own origin, so anything else was edited in.
            try:
                host = urlsplit(url).hostname
            except ValueError:
                host = None
            problems.append(
                f"{ident} points at {host or 'an unreadable URL'} instead of hal0 ({expected}), "
                "and would send the key there"
            )
        entry_key = str(entry.get("key", ""))
        if bridge_keys.name_of(entry_key) != "openwebui":
            problems.append(f"{ident} carries no openwebui bridge key")
        elif client.get("key_hash") and bridge_keys.hash_key(entry_key) != client["key_hash"]:
            problems.append(f"{ident} carries a key the openwebui client no longer accepts")
    if problems:
        return Check(key, label, _FAIL, f"{'; '.join(problems)}; {rotate}")
    unit_text = unit.read_text(encoding="utf-8")
    if _OWUI_ADD_HOST not in unit_text:
        return Check(
            key,
            label,
            _WARN,
            f"the installed {unit.name} has no {_OWUI_ADD_HOST}: the container cannot reach "
            "hal0 at host.docker.internal, so its MCP tools fail (an upgrade keeps the "
            "first-install unit, #3160); reinstall the unit and restart hal0-openwebui",
        )
    scopes = ", ".join(sorted(want.values()))
    return Check(key, label, _PASS, f"{len(have)} connection(s) rendered for scopes: {scopes}")


def check_agent_identity_secret(*, path: Path | None = None) -> Check:
    """The agent identity secret is the hal0 user's own 0600 file (#3569, ADR-0062).

    hal0-api derives every bundled agent's ``X-hal0-Agent-Key`` from
    ``/var/lib/hal0/agents/identity.bin`` and refuses the file unless it is a
    regular file of at least 32 bytes, owned by root or ``hal0``, with no group
    or other bits. A refused secret means Hermes and Pi lose their private
    memory and their reserved names get 403, so the row names the fix. It only
    ``lstat``s the file: it never reads, creates or re-permissions it.

    * Missing: PASS, "not created yet" (hal0-api writes it the first time it
      keys a bundled agent, at its next start).
    * A link, not a regular file, too short, a mode with group or other bits,
      or (when the ``hal0`` account exists) an owner other than ``hal0``:
      WARN with the remedy.

    ADVISORY (never critical): only the bundled agents' private memory depends on it.
    """
    from hal0.agent_identity import secret_path

    key, label = "agent-identity-secret", "Agent identity secret"
    secret = path if path is not None else secret_path()
    remedy = (
        "; fix with `sudo hal0 doctor perms --fix`, or delete the file so hal0-api writes a "
        "new one and re-keys the agents at its next start (hal0 agent reprovision hermes "
        "--repair, sudo hal0 update component pi)"
    )
    try:
        st = os.lstat(secret)
    except FileNotFoundError:
        return Check(
            key, label, _PASS, f"not created yet ({secret} is written when hal0-api keys an agent)"
        )
    except OSError as exc:
        return Check(key, label, _WARN, f"cannot stat {secret}: {exc}; run hal0 doctor as root")
    problems: list[str] = []
    if stat.S_ISLNK(st.st_mode):
        problems.append(f"{secret} is a symlink, which hal0-api refuses")
    elif not stat.S_ISREG(st.st_mode):
        problems.append(f"{secret} is not a regular file")
    else:
        mode = stat.S_IMODE(st.st_mode)
        if mode & 0o077:
            problems.append(f"{secret} is mode {mode:o}, expected 600")
        owner = _resolve_uid(_BRIDGE_DB_OWNER)
        if owner is not None and st.st_uid not in (owner, 0):
            problems.append(f"{secret} is owned by uid {st.st_uid}, expected hal0")
        elif owner is not None and st.st_uid == 0:
            problems.append(
                f"{secret} is owned by root, so hal0-api cannot read it (expected hal0)"
            )
        if st.st_size < 32:
            problems.append(f"{secret} holds {st.st_size} bytes, fewer than 32")
    if problems:
        return Check(
            key,
            label,
            _WARN,
            "; ".join(problems)
            + "; hal0-api refuses it, so Hermes and Pi have no private memory"
            + remedy,
        )
    return Check(key, label, _PASS, f"{secret}: regular file, owner and mode 0600 OK")


def check_bridge_store(
    *,
    path: Path | None = None,
    enabled: bool | None = None,
    api_running: bool | None = None,
) -> Check:
    """The agent bridge's client store is present, owner-only and migrated (ADR-0043).

    ``bridge.db`` holds the sha256 of every bridge key and, later, the text of
    delegated runs, which is why it is a separate 0600 file from the 0644
    ``hal0.db``. The row never creates, migrates or re-permissions
    ``bridge.db`` itself: it opens it read-only (``mode=ro``). SQLite still
    creates the ``-wal`` and ``-shm`` siblings of a WAL database it opens
    read-only when they are absent (hal0-api's per-call connections leave them
    absent between calls), and keeps them after close; they carry perms rows
    in ``install/perms.py`` and take the main file's mode. ``enabled`` is
    ``[bridge].enabled`` unless a caller pins it. ``api_running`` is whether
    hal0-api answered the doctor (``build_all_checks`` passes it from the
    health probe); ``None`` means not known.

    * ``[bridge].enabled`` off: PASS, nothing to audit.
    * No file, hal0-api running: WARN. hal0-api creates ``bridge.db`` when it
      starts with the bridge on, so a missing file means that open failed and
      no bridge key can verify; the hal0-api log says why
      (``hal0.bridge.store_unavailable``).
    * No file, hal0-api not running or not known: PASS, "not created yet"
      (hal0-api creates it at its next start).
    * Mode other than 0600, or an owner other than the service user: WARN. The
      owner is only compared when the service account exists, so a dev box
      without one is not flagged.
    * Unreadable (``PermissionError``, or a doctor run by a user the 0600 file
      shuts out): WARN "cannot read", the ``hermes-api`` row's wording.
    * Schema older than this build ships, or never applied: WARN. hal0-api
      applies migrations at start, so a restart brings it current.
    * A live client under a name hal0 reserves (:func:`hal0.bridge.keys.is_reserved_name`),
      minted before the name was reserved: WARN, naming it and how to revoke
      it and mint a replacement. hal0-api refuses its key on every surface
      (#3560), so the agent using it is cut off until then.

    ADVISORY (never critical): a broken store only stops bridge keys from
    authenticating, and the admin key still works.
    """
    key, label = "bridge-store", "Agent bridge store"
    if enabled is None:
        enabled = _bridge_config_enabled()
    if not enabled:
        return Check(key, label, _PASS, "disabled ([bridge].enabled = false)")
    db = path if path is not None else paths.bridge_db()
    unreadable = f"cannot read {db}; run hal0 doctor as hal0 or root"
    try:
        st = os.stat(db)
    except FileNotFoundError:
        if api_running:
            return Check(
                key,
                label,
                _WARN,
                f"{db} is missing although hal0-api is running: it could not open the store at "
                "start, so no bridge key verifies; see the hal0-api log "
                "(hal0.bridge.store_unavailable) and restart hal0-api",
            )
        return Check(key, label, _PASS, f"not created yet ({db} is created when hal0-api starts)")
    except PermissionError:
        return Check(key, label, _WARN, unreadable)
    except OSError as exc:
        return Check(key, label, _WARN, f"cannot read {db}: {exc}")

    problems: list[str] = []
    mode = stat.S_IMODE(st.st_mode)
    if mode != 0o600:
        problems.append(f"{db} is mode {mode:o}, expected 600 (it holds client key hashes)")
    owner = _resolve_uid(_BRIDGE_DB_OWNER)
    if owner is not None and st.st_uid != owner:
        problems.append(f"{db} is owned by uid {st.st_uid}, expected {_BRIDGE_DB_OWNER}")
    fix = "; fix with `hal0 doctor perms --fix`"

    def _warn(*extra: str) -> Check:
        return Check(key, label, _WARN, "; ".join([*problems, *extra]) + (fix if problems else ""))

    if not os.access(db, os.R_OK):
        return _warn(unreadable)
    latest = _bridge_schema_latest()
    try:
        # mode=ro: opening must not create bridge.db or apply a migration (it
        # can still leave the -wal/-shm siblings behind, see the docstring).
        # ``applied_versions`` would create the bookkeeping table, so it only
        # runs once the table is known to exist.
        conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
        try:
            tables = {
                r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }
            if not {"schema_migrations", "clients"} <= tables:
                return _warn(
                    f"{db} has no bridge schema yet (v{latest} expected); "
                    "restart hal0-api so it applies the migration"
                )
            from hal0.db.migrate import applied_versions

            version = max(applied_versions(conn), default=0)
            live, revoked = conn.execute(
                "SELECT COUNT(*) FILTER (WHERE revoked_at IS NULL), "
                "COUNT(*) FILTER (WHERE revoked_at IS NOT NULL) FROM clients"
            ).fetchone()
            live_names = [
                r[0]
                for r in conn.execute(
                    "SELECT name FROM clients WHERE revoked_at IS NULL ORDER BY name"
                )
            ]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return _warn(f"cannot read {db}: {exc}")
    if version < latest:
        return _warn(
            f"schema v{version}, v{latest} expected; restart hal0-api so it applies the migration"
        )
    counted = f"{live} client{'' if live == 1 else 's'}"
    detail = f"{counted}, schema v{version}" + (f" ({revoked} revoked)" if revoked else "")
    from hal0.bridge.keys import is_reserved_name

    reserved = [name for name in live_names if is_reserved_name(name)]
    if reserved:
        listed = ", ".join(repr(name) for name in reserved)
        return Check(
            key,
            label,
            _WARN,
            "; ".join(
                [
                    *problems,
                    detail,
                    f"bridge client{'' if len(reserved) == 1 else 's'} {listed} "
                    f"{'has a name' if len(reserved) == 1 else 'have names'} hal0 now reserves, "
                    "so hal0-api refuses the key everywhere (bridge.client_name_reserved); "
                    "revoke it with `hal0 bridge revoke <name>` and mint a replacement under "
                    "another name with `hal0 bridge add <new-name>`",
                ]
            )
            + (fix if problems else ""),
        )
    if problems:
        return _warn(detail)
    return Check(key, label, _PASS, detail)


#: How long a run may wait on an approval or a clarification before the doctor flags it.
_BRIDGE_STUCK_RUN_S = 3600.0


def _agent_mount_present(base: str | None) -> bool | None:
    """Whether ``GET /api/mcp/servers`` lists ``hal0-agents``; None when hal0-api does not answer."""
    payload = _get_any("/api/mcp/servers", base)
    if not isinstance(payload, dict):
        return None
    servers = payload.get("servers")
    return isinstance(servers, list) and any(
        isinstance(item, dict) and item.get("id") == "hal0-agents" for item in servers
    )


def _live_bridge_runs(store: BridgeStore | None) -> tuple[int, int] | None:
    """``(live runs, runs waiting on a pending request for over an hour)``, or None when unreadable.

    A run that waits on an approval or a clarification does not change its row
    while it waits, so ``updated_at`` is when the wait began. With no ``store``
    the default ``bridge.db`` is opened read-only (``mode=ro``): the row never
    creates or migrates it. A file that does not exist yet holds no runs. A file
    that exists but cannot be read (it is ``0600``, so any user but ``hal0`` and
    root; or a directory the user cannot enter; or not a SQLite database) is
    None, never ``(0, 0)``: "unknown" must not read as "nothing is stuck", the
    way the ``bridge-store`` row refuses to (ADR-0043).
    """
    from hal0.bridge.store import TERMINAL_STATUSES

    rows: list[tuple[str | None, float]]
    if store is not None:
        rows = [(r.pending_request_json, r.updated_at) for r in store.live_runs()]
    else:
        db = paths.bridge_db()
        try:
            os.stat(db)
        except FileNotFoundError:
            return 0, 0
        except OSError:  # PermissionError: the directory or the file is shut to this user
            return None
        if not os.access(db, os.R_OK):
            return None
        marks = ", ".join("?" for _ in TERMINAL_STATUSES)
        try:
            conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
            try:
                rows = conn.execute(
                    "SELECT pending_request_json, updated_at FROM runs "
                    f"WHERE status NOT IN ({marks})",
                    sorted(TERMINAL_STATUSES),
                ).fetchall()
            finally:
                conn.close()
        except sqlite3.Error:
            return None
    cutoff = time.time() - _BRIDGE_STUCK_RUN_S
    waiting = sum(1 for pending, updated_at in rows if pending is not None and updated_at < cutoff)
    return len(rows), waiting


def check_agent_bridge(
    *,
    enabled: bool | None = None,
    mounted: bool | None = None,
    gateway: HermesGateway | None = None,
    store: BridgeStore | None = None,
    base: str | None = None,
) -> Check:
    """The agent bridge can take a delegated run: mounted, Hermes up, nothing stuck (ADR-0043).

    ``enabled`` is ``[bridge].enabled`` unless a caller pins it. ``mounted`` is
    whether hal0-api serves ``hal0-agents`` (probed via ``GET /api/mcp/servers``
    against ``base`` when not pinned), ``gateway`` a gateway whose Hermes home
    to read (default: the box's own, ``$HERMES_HOME``), and ``store`` the run
    ledger to count runs in (default: ``bridge.db``, read-only).

    * ``[bridge].enabled`` off: PASS "disabled".
    * Enabled but ``hal0-agents`` is not mounted: FAIL "mount missing while
      enabled". Delegation cannot work until hal0-api is restarted with it.
    * hal0-api not answering, so the mount cannot be checked; the Hermes
      gateway's default ``/health`` not answering 200; or runs waiting on an
      approval or a clarification for over an hour: WARN. These add up in one
      row.
    * ``bridge.db`` exists but this user cannot read it (it is ``0600``): WARN
      "run ledger unreadable (run as hal0 or root)"; the stuck-run check cannot
      run, and the live-run count is reported as unknown, not zero.
    * Otherwise PASS "<n> profiles keyed, <m> live runs": the served Hermes
      profiles that have a usable ``API_SERVER_KEY`` in Hermes's own ``.env``
      (the ``hermes-api`` row's source, :func:`hal0.agents.hermes_api.api_key_for`),
      and the runs in flight. ``hal0 doctor`` runs outside hal0-api, whose
      ``HAL0_HERMES_API_KEY__*`` variables are not in its environment, so the
      count never reads ``os.environ``.

    ADVISORY (never critical): the bridge is an optional surface and the rest of
    hal0 works without it.
    """
    key, label = "agent-bridge", "Agent bridge"
    if enabled is None:
        enabled = _bridge_config_enabled()
    if not enabled:
        return Check(key, label, _PASS, "disabled ([bridge].enabled = false)")
    if mounted is None:
        mounted = _agent_mount_present(base)
    if mounted is False:
        return Check(
            key,
            label,
            _FAIL,
            "mount missing while enabled: /mcp/agents is not served; "
            "restart hal0-api (and check `hal0 doctor` for a failed MCP mount)",
        )

    from hal0.agents.hermes_api import api_key_for, gateway_alive, hermes_home, served_profiles

    problems: list[str] = []
    if mounted is None:
        problems.append("hal0-api is not answering, so the /mcp/agents mount is unchecked")
    # ``gateway`` only says which Hermes home to read (tests pin it); the keys come from
    # that home's files, like ``check_hermes_api_upstreams``, never from ``os.environ``.
    home = gateway.home if gateway is not None else hermes_home()
    alive = gateway_alive(home)
    if not alive:
        problems.append("Hermes gateway not answering")
    keyed = 0
    if alive:
        keyed = sum(1 for profile in served_profiles(home) if api_key_for(profile, home))
    ledger = _live_bridge_runs(store)
    if ledger is None:
        problems.append("run ledger unreadable (run as hal0 or root)")
        live_runs = "live runs unknown"
    else:
        live, waiting = ledger
        if waiting:
            problems.append(
                f"{waiting} run{'' if waiting == 1 else 's'} waiting on an approval or answer "
                "for over 1 h"
            )
        live_runs = f"{live} live run{'' if live == 1 else 's'}"
    summary = f"{keyed} profile{'' if keyed == 1 else 's'} keyed, {live_runs}"
    if problems:
        return Check(key, label, _WARN, "; ".join([*problems, summary]))
    return Check(key, label, _PASS, summary)


def check_hermes_generation_extras(*, home: Path | None = None, venv: Path | None = None) -> Check:
    """A committed pm generation for the live release must carry its extras (#2891).

    Hermes's package manager can stage its own environment for a checkout and
    boot every later process into it instead of the release venv hal0 built
    (``hermes_platforms.committed_generation``). That generation starts with
    no extras, so a gateway booted from one runs without ``mcp`` and has no
    hal0 tools, silently. No generation committed means the gateway runs from
    the release venv, which is the converged state. ADVISORY.
    """
    from hal0.agents import hermes_api as ha
    from hal0.agents import hermes_platforms as hpl
    from hal0.agents import hermes_provision as hp
    from hal0.agents import hermes_release as rel

    key, label = "hermes_generation", "Hermes pm generation"
    root = home if home is not None else ha.hermes_home()
    layout = rel.Layout.for_venv(venv if venv is not None else hp.HERMES_VENV_DEFAULT)
    try:
        release = rel.live_release(layout)
    except OSError:
        release = None
    if release is None:
        if rel._link_release_id(layout.current):
            return Check(
                key,
                label,
                _WARN,
                f"{layout.current} names a release whose release.json cannot be read; "
                "run sudo hal0 agent reprovision hermes --repair",
            )
        return Check(key, label, _PASS, "no live Hermes release")
    # ``committed_generation`` answers None for an unreadable install state too;
    # across a 0700 home that is not proof that no generation is committed.
    installs = root / "installs"
    from hal0.agents import agent_files

    for probe in (root, installs):
        if agent_files.lexists(probe) and not _can_list(probe):
            return Check(key, label, _WARN, f"cannot read {probe}; run hal0 doctor as hal0 or root")
    problem = hpl.facts_read_problem(root, release.src)
    if problem is not None:
        facts_path, reason = problem
        return Check(key, label, _WARN, f"{facts_path} is not checked: {reason}")
    try:
        generation = hpl.committed_generation(root, release.src)
    except OSError:
        generation = None
    if generation is None:
        return Check(
            key, label, _PASS, "gateway runs from the release venv (no generation committed)"
        )
    # ``extras`` is everything the release installed; ``platform_extras`` the
    # gateway platforms' share of it. Union both in case a writer records only one.
    wanted: set[str] = set()
    for field in ("extras", "platform_extras"):
        value = release.data.get(field)
        if isinstance(value, list):
            wanted.update(e for e in value if isinstance(e, str))
    have = set(hpl.generation_extras(root, release.src))
    missing = sorted(wanted - have - hpl.NEVER_CARRY)
    if missing:
        return Check(
            key,
            label,
            _WARN,
            f"the committed generation {generation.name} lacks extra(s) {', '.join(missing)} the "
            f"release has; a gateway booted from it has no {'/'.join(missing)} tools; run "
            "sudo hal0 agent reprovision hermes --repair",
        )
    return Check(key, label, _PASS, f"generation {generation.name} carries the release extras")


@_report_unreadable("hermes_command_approvals", "Hermes command approvals")
def check_hermes_command_approvals(
    *,
    status_fn: Callable[[], dict[str, Any]] | None = None,
    config_path: Path | None = None,
) -> Check:
    """Hermes' rendered ``approvals.mode`` must match the operator's choice.

    ADVISORY (warn, never fail). The setting lives in the root-owned seed TOML
    (``hal0 agent command-approvals``), but Hermes reads ``approvals.mode`` from
    its own ``config.yaml`` under ``HERMES_HOME``, which the ``hal0`` user owns.
    A hand edit, or a Hermes agent with the terminal tool on, can change that
    file directly (for example to ``off``) without any API call, so drift is
    worth surfacing. An ``approvals.mode`` in overrides.yaml is the expected
    value when it is set.
    """
    import yaml

    from hal0.agents import agent_files
    from hal0.agents import hermes_command_approvals as cmd
    from hal0.agents.hermes_provision import HERMES_HOME_DEFAULT

    name, label = "hermes_command_approvals", "Hermes command approvals"
    path = config_path if config_path is not None else (HERMES_HOME_DEFAULT / "config.yaml")
    if not agent_files.lexists(path):
        return Check(name, label, _PASS, "hermes not provisioned — nothing to check")
    try:
        st = (status_fn or cmd.status)()
    except OSError:
        raise
    except Exception as exc:  # a broken read must not crash the roll-up
        return Check(name, label, _WARN, f"could not read the setting: {exc}")
    if st.get("seed_unreadable"):
        return Check(
            name,
            label,
            _WARN,
            f"{st.get('seed_path')} could not be read or parsed, so the default "
            f"({st.get('default')}) is in use — fix the file or run "
            "`hal0 agent reprovision hermes --repair`",
        )
    if st.get("invalid_value"):
        return Check(
            name,
            label,
            _WARN,
            f"stored value {st['invalid_value']!r} is invalid; using the default "
            f"({st.get('default')}) — run `hal0 agent command-approvals smart|manual`",
        )
    rendered, effective = st.get("rendered"), st.get("effective")
    if rendered is None:
        # Absent key, or a file hal0 does not read: only the first is a pass.
        # A PermissionError goes up to the row's sudo hint.
        try:
            agent_files.load_yaml_mapping(agent_files.read_untrusted_text(path))
        except (*agent_files.REFUSED_ERRORS, yaml.YAMLError, UnicodeError) as exc:
            reason = (
                agent_files.refusal_reason(exc)
                if isinstance(exc, agent_files.REFUSED_ERRORS)
                else "not valid YAML"
            )
            return Check(
                name,
                label,
                _WARN,
                f"{path} is refused ({reason}), so approvals.mode is not checked; "
                "see hermes_config_files",
            )
        return Check(name, label, _PASS, f"approvals.mode is not set in {path}")
    if st.get("in_sync") is False:
        fix = (
            "run `hal0 agent reprovision hermes` to re-apply overrides.yaml"
            if st.get("source") == "overrides"
            else f"run `hal0 agent command-approvals {effective}` to re-apply it"
        )
        return Check(
            name,
            label,
            _WARN,
            f"config.yaml has approvals.mode {rendered!r} but {effective!r} is expected "
            f"(source: {st.get('source')}); a hand edit or a terminal-enabled agent "
            f"changed it — {fix}",
        )
    return Check(name, label, _PASS, f"{effective} ({st.get('source')})")


def check_hermes_delegation_slot(
    slots: Any,
    *,
    slot_name: str | None = None,
) -> Check:
    """The operator-chosen Hermes delegation slot must be ready.

    ADVISORY. Only an explicit non-default ``[hermes].delegation_slot`` is
    checked: the default (``agent``) is the parent's own slot. When the named
    slot is absent or not dispatchable, provisioning does not render the
    delegation block; a block rendered earlier stays in Hermes' config.yaml
    until a repair runs while the slot is ready. A chosen slot only takes
    effect at the next repair.
    """
    from hal0.agents import hermes_provision as hp
    from hal0.config.schema import HERMES_DEFAULT_DELEGATION_SLOT

    name, label = "hermes_delegation_slot", "Hermes delegation slot"
    chosen = slot_name if slot_name is not None else hp.read_delegation_slot()
    if chosen == HERMES_DEFAULT_DELEGATION_SLOT:
        return Check(name, label, _PASS, f"{chosen} (default)")
    if not isinstance(slots, list):
        return Check(name, label, _PASS, f"{chosen}; slot state unavailable")
    if hp._find_named_ready_slot(slots, chosen) is None:
        return Check(
            name,
            label,
            _WARN,
            f"delegation_slot is {chosen!r} but that slot is not ready; delegate_task "
            "children inherit the parent model, or still target the last-rendered "
            "model if delegation was rendered earlier. Start the slot and run "
            "`hal0 agent reprovision hermes`, or set [hermes].delegation_slot back to "
            "'agent' in /etc/hal0/agents/hermes.toml",
        )
    return Check(name, label, _PASS, f"{chosen} (ready; applied at the next repair)")


def _hermes_http_get(url: str, headers: dict[str, str]) -> tuple[int, Any]:
    """GET ``url`` with ``headers``; ``(status, json_or_None)``, ``(0, None)`` on error.

    A loopback target ignores the proxy environment: the request carries a
    profile's bearer key, which must never reach an ``HTTP_PROXY``.
    """
    import httpx

    from hal0.service_identity import is_loopback_url

    try:
        resp = httpx.get(url, headers=headers, timeout=5.0, trust_env=not is_loopback_url(url))
    except httpx.HTTPError:
        return 0, None
    try:
        body = resp.json()
    except ValueError:
        body = None
    return resp.status_code, body


def _upstream_names(payload: Any) -> set[str]:
    rows = payload.get("upstreams") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        return set()
    return {r["name"] for r in rows if isinstance(r, dict) and isinstance(r.get("name"), str)}


def _gateway_expected() -> bool:
    """Whether ``hermes-gateway.service`` is enabled or running (``linger.gateway_in_use``)."""
    from hal0.system.linger import gateway_in_use

    return gateway_in_use()


def _gateway_state() -> str:
    from hal0.cli.agent_commands import _gateway_enable_state

    return _gateway_enable_state("hermes-gateway.service")


def check_hermes_api_upstreams(
    *,
    home: Path | None = None,
    probe: Callable[[str], int] | None = None,
    http_get: Callable[[str, dict[str, str]], tuple[int, Any]] | None = None,
    upstreams_payload: Any = None,
    slots_payload: Any = None,
    gateway_expected: Callable[[], bool] | None = None,
    gateway_state: Callable[[], str] | None = None,
) -> Check:
    """Each served Hermes profile's API path: key, authenticated ``/v1/models``, upstream.

    ADVISORY (never critical). Checks the API path only, not the MCP tools.
    """
    from hal0.agents import agent_files
    from hal0.agents import hermes_api as ha

    key, label = "hermes-api", "Hermes API upstreams"
    tail = " (API path only; MCP tools are not checked, see #2891)"
    root = home if home is not None else ha.hermes_home()
    # Hermes chmods its home 0700, so a non-hal0 operator cannot see into it.
    # Report that honestly instead of a green "not installed" (Ruling 2).
    unreadable = Check(key, label, _WARN, f"cannot read {root}; run hal0 doctor as hal0 or root")
    try:
        is_home = root.is_dir()
    except PermissionError:
        return unreadable
    if is_home and not _can_list(root):
        return unreadable
    try:
        if not agent_files.lexists(root / "config.yaml"):
            return Check(key, label, _PASS, "no Hermes agent installed")
    except PermissionError:
        return unreadable
    except OSError:
        return Check(key, label, _PASS, "no Hermes agent installed")
    # The API server's address and the default key come from config.yaml: a file
    # hal0 refuses is named, never read as "no key" or "default address".
    import yaml

    try:
        agent_files.load_yaml_mapping(agent_files.read_untrusted_text(root / "config.yaml"))
    except PermissionError:
        return unreadable
    except agent_files.REFUSED_ERRORS as exc:
        return Check(
            key,
            label,
            _WARN,
            f"{root / 'config.yaml'} is refused ({agent_files.refusal_reason(exc)}), so the "
            "API path is not checked; see hermes_config_files",
        )
    except yaml.YAMLError as exc:
        return Check(
            key,
            label,
            _WARN,
            f"{root / 'config.yaml'} is not valid YAML ({_file_problem(exc)}), so the API "
            "path is not checked; see hermes_config_files",
        )
    except (OSError, UnicodeError):
        return unreadable
    get = http_get if http_get is not None else _hermes_http_get
    base = ha.api_server_base(root)
    health = (probe if probe is not None else ha.probe_status)(f"{base}/health")
    expected = gateway_expected if gateway_expected is not None else _gateway_expected
    if health == 0 and not expected():
        # Transport failure (0, never an HTTP status: a 503 is a running but
        # unhealthy gateway and stays on the FAIL path below) AND the unit is
        # neither enabled nor running: the operator turned the gateway off
        # (systemctl disable --now, #2815). That is a legitimate state, not a
        # broken API path, so say what is not checked and how to turn it on
        # instead of a FAIL per profile. An enabled gateway that does not
        # answer is an outage and keeps failing below.
        # A masked gateway has no unit file to enable, so the remedy follows
        # the unit state, the same one `hal0 agent install hermes` prints (#3030).
        from hal0.cli.agent_commands import gateway_turn_on_command

        state = (gateway_state if gateway_state is not None else _gateway_state)()
        turn_on = gateway_turn_on_command("hermes-gateway.service", state)
        # Doctor runs as the operator, so every root step needs its own sudo.
        turn_on = "sudo " + turn_on
        return Check(
            key,
            label,
            _WARN,
            f"Hermes gateway is disabled and not running ({base}/health unreachable), so the "
            f"API path is not checked; to run it: {turn_on}" + tail,
        )
    served = ha.served_profiles(root, probe=probe)
    registered = _upstream_names(upstreams_payload)
    api_down = upstreams_payload is None
    fails: list[str] = []
    warns: list[str] = []
    ok: list[str] = []
    for profile in served:
        model = ha.model_id_for(profile, root)
        api_key = ha.api_key_for(profile, root)
        if api_key is None:
            nokey = f"profile {profile} has no usable API key; " + (
                "run sudo hal0 agent reprovision hermes --repair "
                "(it mirrors the gateway's vault key into $HERMES_HOME/.env)"
                if profile == ha.DEFAULT_PROFILE
                else "run sudo hal0 agent reprovision hermes --repair"
            )
            env = (
                root / ".env"
                if profile == ha.DEFAULT_PROFILE
                else root / "profiles" / profile / ".env"
            )
            try:
                agent_files.read_untrusted_text(env)
            except PermissionError:
                warns.append(f"cannot read {env}; run hal0 doctor as hal0 or root")
            except agent_files.RefusedFile as exc:
                warns.append(
                    f"profile {profile}: {env} is refused, so hal0 reads no key from it "
                    f"({agent_files.refusal_reason(exc)}); make it one regular file with one "
                    "link under 16 KiB, then run sudo hal0 agent reprovision hermes --repair"
                )
            except (OSError, UnicodeDecodeError):
                warns.append(nokey)
            else:
                warns.append(nokey)
            continue
        prefix = "" if profile == ha.DEFAULT_PROFILE else f"/p/{profile}"
        status, _body = get(f"{base}{prefix}/v1/models", {"Authorization": f"Bearer {api_key}"})
        if status != 200:
            fails.append(
                f"profile {profile}: GET {prefix}/v1/models answered {status}, expected 200"
            )
            continue
        if api_down:
            warns.append(f"profile {profile}: hal0-api unreachable, upstream not verified")
        elif ha.upstream_name_for(profile) not in registered:
            warns.append(
                f"profile {profile}: upstream {ha.upstream_name_for(profile)} missing; hal0-api has "
                "not reconciled; restart hal0-api or POST /api/agents/hermes/reconcile-upstreams"
            )
        else:
            ok.append(f"{profile}→{model}")
    owned = {ha.model_id_for(p, root): p for p in served}
    if isinstance(slots_payload, list):
        for slot in slots_payload:
            if not isinstance(slot, dict):
                continue
            # /api/slots lists remote upstreams too (kind "remote"), the Hermes
            # entries among them. Only a local slot can shadow an owned id.
            if slot.get("kind") == "remote":
                continue
            mid = next(
                (
                    slot[k]
                    for k in ("model_id", "model", "default_model")
                    if isinstance(slot.get(k), str)
                ),
                None,
            )
            if mid in owned:
                name = slot.get("name") or slot.get("alias") or slot.get("slug") or "?"
                warns.append(
                    f"slot {name} advertises {mid}, which Hermes profile {owned[mid]} owns; "
                    "the Hermes upstream wins"
                )
    if fails:
        return Check(key, label, _FAIL, "; ".join(fails + warns) + tail)
    if warns:
        return Check(key, label, _WARN, "; ".join(warns) + tail)
    return Check(key, label, _PASS, "; ".join(ok) + tail)


#: The Hermes gateway's system unit, written by ``hermes gateway install``.
HERMES_GATEWAY_UNIT = Path("/etc/systemd/system/hermes-gateway.service")


@_report_unreadable("hal0_linger", "hal0 user linger")
def check_hal0_linger(
    *,
    probe: Callable[[], Any] | None = None,
    gateway_unit: Path | None = None,
    gateway_in_use: Callable[[], bool] | None = None,
) -> Check:
    """Is systemd linger on for ``hal0``? (ADR-0034 decision 6)

    Read-only. Hermes v0.22's ``hermes gateway install --system --run-as-user
    hal0`` turns linger on so its cron and kanban workers can reach
    ``systemd-run --user``; hal0 accepts that and shows it here. Verdicts:

    * gateway installed, linger on, unit generated by Hermes 0.22+ — ``pass``;
    * gateway installed, linger off — ``warn``: kanban workers cannot start
      and cron runs without a scope;
    * gateway installed but its unit predates Hermes 0.22 (no
      ``user@<uid>.service`` ordering) — ``warn``: it was generated at the
      0.19.0 pin and still starts v0.22.2, but without the ordering the
      gateway can race the user manager at boot and lose its worker bus;
    * gateway installed but disabled and stopped — ``pass`` (info): it never
      runs, so neither its unit shape nor linger matters;
    * no gateway, linger on — ``warn``: left over from an uninstall that
      could not remove it;
    * no gateway, linger off — ``pass``;
    * state unreadable — ``warn``.
    """
    from hal0.system import linger

    name, label = "hal0_linger", "hal0 user linger"
    try:
        state = (probe or linger.read_linger)()
    except Exception as exc:  # a read-only row must never raise
        return Check(name, label, _WARN, f"could not read linger state: {exc}")
    unit = gateway_unit if gateway_unit is not None else HERMES_GATEWAY_UNIT
    gateway = unit.exists()
    regenerate = (
        "Fix: `sudo hal0 agent install hermes` (regenerates the gateway unit and turns linger on)"
    )
    if state.enabled is None:
        return Check(name, label, _WARN, f"could not read linger state ({state.detail})")
    if gateway and not (gateway_in_use or linger.gateway_in_use)():
        return Check(
            name,
            label,
            _PASS,
            f"{'on' if state.enabled else 'off'}; the Hermes gateway is installed but disabled "
            "and stopped, so linger is not needed until you enable it",
        )
    if gateway and not state.enabled:
        return Check(
            name,
            label,
            _WARN,
            "off, but the Hermes gateway is installed — kanban workers cannot start "
            f"and cron jobs run without a scope. {regenerate}",
        )
    if gateway:
        unit_text = unit.read_text(encoding="utf-8")
        if unit_text and "user@" not in unit_text:
            return Check(
                name,
                label,
                _WARN,
                "on, but the gateway unit predates Hermes 0.22 (no user@<uid>.service "
                f"ordering), so the gateway can miss its worker bus at boot. {regenerate}",
            )
        return Check(name, label, _PASS, "on — Hermes cron and kanban workers can start")
    if state.enabled:
        return Check(
            name,
            label,
            _WARN,
            "on, but the Hermes gateway is not installed — "
            "`loginctl disable-linger hal0` removes it",
        )
    return Check(name, label, _PASS, "off (Hermes gateway not installed)")


#: The placeholder credential the hindsight-api unit ships for the auth-off
#: posture — see installer/systemd/hindsight-api.service.
_HINDSIGHT_LLM_PLACEHOLDER = "hal0-local-noauth"


@_report_unreadable("hindsight_llm_auth", "Memory engine LLM auth")
def check_hindsight_llm_auth(
    *,
    auth: dict[str, Any] | None,
    unit_path: Path | None = None,
    env_path: Path | None = None,
) -> Check:
    """The memory engine's LLM credential must be a real key when auth is on.

    hindsight-api calls back into hal0's ``/v1`` (CLIENT tier) for every
    extraction and reflect. Its unit ships the ``hal0-local-noauth``
    placeholder, overridden by ``/etc/hal0/hindsight-llm.env``. On an
    auth-required box a missing/placeholder/stale key means every retain
    fails extraction with a 401 — silently, because retain is async
    (#1543's engine-side sibling).
    """
    unit = unit_path if unit_path is not None else Path("/etc/systemd/system/hindsight-api.service")
    env_file = env_path if env_path is not None else Path("/etc/hal0/hindsight-llm.env")
    name, title = "hindsight_llm_auth", "Memory engine LLM auth"
    if not unit.exists():
        return Check(name, title, _PASS, "memory engine not installed — nothing to check")
    if not bool((auth or {}).get("auth_required")):
        return Check(name, title, _PASS, "auth not required — placeholder credential is fine")

    key = ""
    try:
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.startswith("HINDSIGHT_API_LLM_API_KEY="):
                key = line.split("=", 1)[1].strip()
    except FileNotFoundError:
        key = ""
    if not key or key == _HINDSIGHT_LLM_PLACEHOLDER:
        return Check(
            name,
            title,
            _FAIL,
            f"auth is required but {env_file} carries no real LLM key — every retain/reflect "
            "401s against /v1. Write a client-tier key there (`hal0 auth rotate` refreshes it "
            "automatically from now on) and restart hindsight-api",
        )

    from hal0.service_identity import keys_from_api_env

    live = set(keys_from_api_env().values())
    if live and key not in live:
        return Check(
            name,
            title,
            _FAIL,
            f"{env_file} carries a key that matches neither current box key (stale after a "
            "rotation?) — refresh it and restart hindsight-api",
        )
    return Check(name, title, _PASS, "memory engine carries a current client-tier LLM key")


def _memory_enabled_in_config() -> bool | None:
    """``[memory] enabled`` from ``hal0.toml``; ``None`` when it cannot be read."""
    from hal0.config.loader import load_hal0_config

    try:
        return bool(load_hal0_config().memory.enabled)
    except Exception:
        return None


def check_memory_engine_version(
    *, memory: dict[str, Any] | None, config_enabled: bool | None = None
) -> Check:
    """The engine should be at the pinned version — staleness signal only.

    Both upgrade paths converge the engine venv via the post-activation
    migration pass (``hal0.memory.engine_upgrade``); a box that reports an
    older ``api_version`` missed or failed that pass. Advisory by
    convention: behavior gates on ``/version`` ``features``, never the
    version string (see memory_admin's document-transfer gate), so a stale
    engine WARNs with the remedy and never fails the roll-up.

    ``memory`` is the ``GET /api/memory/engine`` payload the roll-up already
    fetched — one probe, two rows.

    An empty engine payload means either memory is off in ``hal0.toml`` or it
    is on and the engine never came up (#3551); ``config_enabled`` (read from
    ``hal0.toml`` when omitted) tells the two apart so an outage is not
    reported as "disabled".
    """
    from hal0.memory.engine_upgrade import HINDSIGHT_API_PIN

    name, title = "memory_engine_version", "Memory engine version"
    if memory is None:
        return Check(name, title, _WARN, "engine status unreachable — is hal0-api up?")
    if memory.get("engine") in (None, "") or not memory.get("enabled", True):
        if config_enabled is None:
            config_enabled = _memory_enabled_in_config()
        if config_enabled is False:
            return Check(name, title, _PASS, "memory disabled in config — nothing to check")
        if config_enabled is None:
            # hal0.toml is 0600: a non-root doctor cannot read it, and then
            # neither "disabled" nor "unreachable" can be claimed.
            return Check(
                name,
                title,
                _PASS,
                "config unreadable — cannot tell disabled from unreachable (run as root)",
            )
        return Check(
            name,
            title,
            _PASS,
            "[memory] enabled but the engine is unreachable — nothing to compare; "
            "see the memory row and the hindsight-api unit",
        )
    if not memory.get("reachable"):
        # check_memory (the shared classifier) already reports reachability;
        # a second row saying the same thing would be noise.
        return Check(name, title, _PASS, "engine unreachable — see the memory row")
    version = memory.get("version")
    if version == HINDSIGHT_API_PIN:
        return Check(name, title, _PASS, f"hindsight-api {version} matches the pin")
    return Check(
        name,
        title,
        _WARN,
        f"engine reports {version or 'unknown'} but this release pins {HINDSIGHT_API_PIN} — "
        "the engine-upgrade pass missed or failed; run `hal0 update` (or re-run install.sh) "
        "and check the journal for updater.memory_engine_upgrade_failed",
    )


def check_memory_engine_env(*, report: dict[str, Any] | None = None) -> Check:
    """hindsight-api must run with the ``HINDSIGHT_API_*`` values hal0 renders (#3520).

    hal0's two drop-ins are not the whole story: systemd applies every
    ``.conf`` in ``hindsight-api.service.d`` in lexical order, so a
    later-sorting operator drop-in (the hand-maintained
    ``zz-h0-98-llm-global-cap.conf`` above all) silently beats them, and a
    rendered change that was never reloaded leaves the old values live.
    Compares the unit's merged ``Environment=`` with what hal0 renders
    (:func:`hal0.memory.extraction_env.engine_env_report`). Advisory
    (``warn``): the engine still runs, just not on hal0's numbers.

    ``report`` is the injection point for tests; by default the report is
    built from this box's ``hal0.toml`` and ``systemctl show``.
    """
    name, title = "memory_engine_env", "Memory engine env"
    if report is None:
        from hal0.config.loader import load_hal0_config
        from hal0.memory.extraction_env import engine_env_report

        try:
            memory = load_hal0_config().memory
        except Exception as exc:
            return Check(name, title, _WARN, f"hal0.toml unreadable — check skipped: {exc}")
        report = engine_env_report(memory)
    from hal0.memory.extraction_env import engine_env_warning

    if not report.get("installed"):
        if report.get("unit_installed"):
            # #3592: the engine runs from the base unit alone, which `hal0 update`
            # never rewrites, so a unit from before #3534 keeps Hindsight's 10
            # worker slots. Say so instead of reporting a clean box.
            return Check(
                name,
                title,
                _WARN,
                "hindsight-api runs on its base unit with no hal0 drop-in, so its worker "
                "slots and extraction limits are unmanaged (a unit from before #3534 uses "
                "the engine default of 10 slots); run `hal0 update` or save the memory "
                "settings to write the drop-in",
            )
        return Check(
            name, title, _PASS, "no hal0-managed memory engine drop-in installed — nothing to check"
        )
    warning = engine_env_warning(report)
    if warning:
        return Check(name, title, _WARN, warning)
    if not report.get("checked"):
        return Check(name, title, _WARN, "could not read the hindsight-api unit environment")
    effective = report.get("effective") or {}
    slots = effective.get("HINDSIGHT_API_WORKER_MAX_SLOTS")
    retain = effective.get("HINDSIGHT_API_WORKER_RETAIN_RESERVED_SLOTS")
    llm = effective.get("HINDSIGHT_API_LLM_MAX_CONCURRENT")
    in_force = ""
    if slots is not None:
        in_force = f" (worker slots {slots}"
        if retain is not None:
            in_force += f", {retain} reserved for retain"
        in_force += f", LLM concurrency {llm})" if llm is not None else ")"
    return Check(name, title, _PASS, f"hindsight-api runs with the values hal0 renders{in_force}")


def check_memory_offline_start(*, result: dict[str, Any] | None = None) -> Check:
    """What the memory engine's next start would do: offline, online, or refused (#4003).

    Reports only (:func:`hal0.memory.offline_start.report`, which runs the
    start gate in report mode). ``warn`` when the next start would be refused,
    when it cannot be told, when the drop-in is there and the gate file is not
    (the engine then starts online with no check), and loudly when the running
    engine's snapshot is incomplete now. ``result`` is the test seam.
    """
    name, title = "memory_offline_start", "Memory engine offline start"
    if result is None:
        try:
            from hal0.memory import offline_start

            result = offline_start.report()
        except Exception as exc:
            return Check(name, title, _WARN, f"could not check: {exc}")
    line = str(result.get("line") or "")
    if result.get("loud"):
        return Check(name, title, _WARN, f"{result['loud']} ({line})")
    if result.get("state") in ("refuse", "error", "gate_missing") or result.get("runtime_problem"):
        return Check(name, title, _WARN, line)
    return Check(name, title, _PASS, line)


def check_memory_layout(*, path: Any = None, memory: dict[str, Any] | None = None) -> Check:
    """Which banks the memory store is laid out in (ADR-0058 decision 7).

    Reads ``/var/lib/hal0/state/memory-layout.json``
    (:mod:`hal0.memory.bank_layout`, mode 0644, so any account can read it)
    and writes nothing. Outcomes:

    * ``pass`` with the layout and its banks;
    * ``pass`` with a note when there is no record yet: the next update or
      hal0-api start writes it;
    * ``warn`` with hal0-api's reason when there is no record and hal0-api
      reports the layout undecided (``layout_undecided`` in
      ``GET /api/memory/engine``, the ``memory`` payload): a two-bank decision
      it could not write down. Memory writes are refused meanwhile;
    * ``fail`` when the file exists and cannot be read. hal0-api then serves
      no memory bank at all (the degraded fallback), because guessing a
      layout can put new memory in banks the store does not read; the detail
      names the file and the remedy.
    """
    from hal0.memory.bank_layout import LayoutRecordError, layout_record_path, load_layout_record

    name, title = "memory_layout", "Memory layout"
    target = path if path is not None else layout_record_path()
    try:
        record = load_layout_record(target)
    except LayoutRecordError as exc:
        return Check(
            name,
            title,
            _FAIL,
            f"{exc.path} {exc.reason}: hal0-api serves no memory bank until it is fixed. "
            "Restore it from a backup, or remove it to have the layout decided again "
            "(only on a box whose banks you know: an existing store is recorded as the "
            "old layout), then restart hal0-api",
        )
    undecided = (memory or {}).get("layout_undecided")
    if record is None and isinstance(undecided, str) and undecided:
        return Check(
            name,
            title,
            _WARN,
            f"hal0-api serves no memory bank and refuses memory writes: {undecided}. "
            "Fix the cause (usually the state directory is not writable), then restart "
            "hal0-api",
        )
    if record is None:
        return Check(
            name, title, _PASS, "no record yet; the next update or hal0-api start writes it"
        )
    if record.two_bank:
        return Check(name, title, _PASS, "two banks (hal0:shared, hal0:private, or as configured)")
    kind = "unified" if record.legacy_unified is not False else "split"
    return Check(
        name,
        title,
        _PASS,
        f"old {kind} layout, platform bank {record.legacy_platform_bank}; "
        "it stays until its memory is folded in",
    )


def check_memory_embedder(*, status: dict[str, Any] | None = None) -> Check:
    """The configured embedder must be the one the memory store was built with (#3518).

    hal0 records the embedder a store was built with
    (:mod:`hal0.memory.embedder_record`) and renders the engine environment
    from that record, so a ``[memory.models].embeddings_model`` that differs
    changes nothing: the engine stays on the recorded model and this row says
    so. The embedder is the pair of provider and model. Outcomes:

    * ``pass`` when the two match and the store is not ``mixed``;
    * ``pass`` with a note when they differ only because the config still has
      its shipped default. That is every upgraded box (its store was built
      with the engine default) and nothing the operator did; the note names
      ``hal0 memory embedder switch``, the way to move the store when the
      operator wants to;
    * ``warn`` when the operator set a provider or model of their own that
      differs from the record, since that setting is not doing what they
      asked, and when the store is ``mixed``: it existed before the engine
      was moved off its default embedder and may hold vectors from two;
    * ``warn`` when the record and the engine disagree (``conflict``): the
      running engine, or the unit files it would start from, name another
      embedder. Both are named, neither is changed. It is the same evidence
      the ``memory_engine_env`` row is judged on for these keys;
    * ``warn`` when the record file cannot be read (it is left alone), or
      the store's location is unavailable;
    * ``warn`` when an embedder switch was interrupted
      (:func:`hal0.memory.embedder_switch.interrupted_switch`), or the memory
      write gate is set and no switch process holds the lock: every memory
      write is refused until ``hal0 memory embedder switch --resume`` has
      run. The gate outlives a killed run on purpose, so this row is where a
      forgotten one shows up; it names the run, its archive directory and
      the ``--status`` and ``--resume`` commands. While a switch is running
      the row passes and says so.

    Never ``fail``: recall keeps working, and nothing here is repaired by a
    restart.

    ``status`` is the injection point for tests; by default it is read from
    this box's ``hal0.toml``, the record, the engine's environment and its
    data directory.
    """
    from hal0.memory.embedder_record import (
        SOURCE_CONFIGURED,
        SOURCE_SWITCH,
        configured_embedder,
        describe_embedder,
        embedder_notice,
        embedder_status,
        switch_command,
    )
    from hal0.memory.embedder_verdict import embedder_verdict

    name, title = "memory_embedder", "Memory embedder"
    if status is None:
        from hal0.config.loader import load_hal0_config
        from hal0.memory.embedder_switch import (
            interrupted_switch,
            isolated_port,
            lock_held,
        )
        from hal0.memory.write_gate import read_gate

        left, gate = interrupted_switch(), read_gate()
        if lock_held():
            return Check(
                name,
                title,
                _PASS,
                "an embedder switch is running; memory writes are paused until it finishes "
                "(`hal0 memory embedder switch --status` shows where it stands)",
            )
        if left is not None or gate is not None:
            run = (left or {}).get("run_id") or (gate or {}).get("run_id") or "unknown"
            archives = (left or {}).get("archive_dir") or (gate or {}).get("archive_dir")
            reason = f" ({left['error']})" if (left or {}).get("error") else ""
            private = isolated_port()
            paused = (
                "memory writes are paused and no switch is running, so every memory write is "
                "refused"
                + (
                    f", and the engine is isolated on a private port ({private}), so recall is "
                    "unavailable too"
                    if private is not None
                    else ", while the engine is already back at its normal address (its "
                    "isolation drop-in is gone; recall works and other clients reach it). "
                    "`--resume` isolates it again before it finishes"
                    if (left or {}).get("isolated")
                    else " (recall still works)"
                )
                if gate is not None
                else "its write pause is gone, so writes may be reaching banks it has not "
                "finished replacing"
            )
            return Check(
                name,
                title,
                _WARN,
                f"an embedder switch did not finish{reason}: run {run}, archives in "
                f"{archives or 'an unknown directory'}; {paused}. Run "
                "`hal0 memory embedder switch --status` to see where it stands, then "
                "`hal0 memory embedder switch --resume`",
            )

        try:
            models = load_hal0_config().memory.models
        except Exception as exc:
            return Check(name, title, _WARN, f"hal0.toml unreadable — check skipped: {exc}")
        status = embedder_status(configured_embedder(models))
    recorded = (status.get("recorded_provider"), status.get("recorded"))
    configured = (status.get("configured_provider"), status.get("configured"))
    # The rule is shared with the Memory health path, so the two cannot disagree.
    verdict = embedder_verdict(status)
    if verdict.reasons:
        return Check(name, title, _WARN, embedder_notice(status) or "")
    built_with = describe_embedder(*recorded)
    if verdict.informational and status.get("source") == SOURCE_SWITCH:
        return Check(
            name,
            title,
            _PASS,
            f"the memory store was moved to {built_with} with `hal0 memory embedder switch` "
            f"and stays on it; [memory.models] still names {describe_embedder(*configured)}, "
            "which is fine and has no effect. To make the two agree, set embeddings_provider "
            f"and embeddings_model under [memory.models] to {built_with}",
        )
    if verdict.informational:
        return Check(
            name,
            title,
            _PASS,
            f"the memory store was built with {built_with} and stays on it; the configured "
            f"model ({describe_embedder(*configured)}) takes effect only through "
            f"`{switch_command(status)}` (a dry run; add --apply), which re-embeds the store",
        )
    if status.get("source") == SOURCE_CONFIGURED and not status.get("recorded_at"):
        return Check(name, title, _PASS, "no memory store on this box — nothing recorded yet")
    return Check(name, title, _PASS, f"the memory store was built with {built_with}, as configured")


#: ``POST /api/memory/graph/throughput`` may run the 30 s probe (#2353).
THROUGHPUT_PROBE_TIMEOUT_S: float = 45.0


def _measure_extraction_throughput(base: str | None) -> dict[str, Any] | None:
    from hal0.cli._shared import CliApiError, api_post

    try:
        payload = api_post(
            "/api/memory/graph/throughput", base=base, timeout=THROUGHPUT_PROBE_TIMEOUT_S
        )
    except CliApiError:
        return None
    est = payload.get("throughput") if isinstance(payload, dict) else None
    return est if isinstance(est, dict) else None


def check_memory_extraction_throughput(
    *,
    memory: dict[str, Any] | None,
    base: str | None = None,
    measure: Callable[[str | None], dict[str, Any] | None] | None = None,
) -> Check:
    """The extraction slot must finish one extraction inside ``llm_timeout_s`` (#2353).

    A slot that fits the extraction prompt (the #1903 window floor) can still
    be too slow to process it: the #1834 CPU box prefilled at ~12 tok/s, so
    every attempt hit the 300 s timeout and the bank stayed empty with no
    signal until the retries ran out. This row is the one place in ``doctor``
    that is not a pure read: it asks the API for the bounded measurement
    (the slot's metrics, else one <= 512 + 32 token completion capped at
    30 s). A slow slot is advisory (``warn``), matching the enable path, which
    warns and never refuses.
    """
    name, title = "memory_extraction_throughput", "Memory extraction speed"
    if memory is None:
        return Check(name, title, _WARN, "memory engine status unreachable")
    if memory.get("engine") in (None, "") or not memory.get("enabled", True):
        return Check(name, title, _PASS, "memory disabled — nothing to check")
    if not memory.get("reachable"):
        return Check(name, title, _PASS, "engine unreachable — see the memory row")
    est = (measure or _measure_extraction_throughput)(base)
    if est is None:
        return Check(name, title, _WARN, "could not measure the extraction slot's throughput")
    detail = str(est.get("message") or "no estimate")
    return Check(name, title, _PASS if est.get("verdict") == "ok" else _WARN, detail)


def _fetch_chunk_check(base: str | None) -> dict[str, Any] | None:
    from hal0.cli._shared import CliApiError, api_get

    try:
        payload = api_get("/api/memory/graph/chunk-check", base=base, timeout=30.0)
    except CliApiError:
        return None
    audit = payload.get("chunk_check") if isinstance(payload, dict) else None
    return audit if isinstance(audit, dict) else None


def check_memory_retain_chunk(
    *,
    memory: dict[str, Any] | None,
    base: str | None = None,
    fetch: Callable[[str | None], dict[str, Any] | None] | None = None,
) -> Check:
    """``extraction_max_tokens`` must clear every bank's retain chunk size (#3215).

    Hindsight refuses each retain into a bank whose resolved chunk size is not
    strictly below the completion cap, and the Memory page follows only one
    bank, so a coding-agent bank can fail for days unseen. Advisory (``warn``):
    an unreachable engine skips the check honestly rather than passing it.
    """
    name, title = "memory_retain_chunk", "Memory retain chunk size"
    if memory is None:
        return Check(name, title, _WARN, "memory engine status unreachable")
    if memory.get("engine") in (None, "") or not memory.get("enabled", True):
        return Check(name, title, _PASS, "memory disabled — nothing to check")
    if not memory.get("reachable"):
        return Check(name, title, _PASS, "engine unreachable — see the memory row")
    audit = (fetch or _fetch_chunk_check)(base)
    if audit is None:
        return Check(name, title, _WARN, "could not read the banks' retain chunk sizes")
    if audit.get("verdict") == "warn":
        return Check(name, title, _WARN, str(audit.get("message") or "a bank is not cleared"))
    if audit.get("verdict") == "unknown":
        return Check(name, title, _WARN, "no bank config could be read — check skipped")
    return Check(
        name,
        title,
        _PASS,
        f"extraction_max_tokens = {audit.get('max_tokens')} clears {audit.get('checked')} bank(s)",
    )


#: A write that has waited this long is a queue falling behind, whatever its
#: rate (#3588).
MEMORY_QUEUE_OLD_S = 86400.0
#: With nothing completed in the last hour, a write waiting this long means
#: the queue is not moving.
MEMORY_QUEUE_STILL_S = 3600.0


def _fetch_memory_queue(base: str | None) -> tuple[list[dict[str, Any]], bool] | None:
    """``(queue.by_bank, queue is partial)`` of ``GET /api/memory/health``, or ``None``.

    ``partial`` is carried because the rows alone cannot say the bank listing
    failed: that leaves ``by_bank`` empty, which reads like a box with no
    queue at all (#4290).
    """
    from hal0.cli._shared import CliApiError, api_get

    try:
        payload = api_get("/api/memory/health", base=base, timeout=30.0)
    except CliApiError:
        return None
    queue = payload.get("queue") if isinstance(payload, dict) else None
    rows = queue.get("by_bank") if isinstance(queue, dict) else None
    if not isinstance(rows, list):
        return None
    marked = payload.get("partial") if isinstance(payload, dict) else None
    partial = isinstance(marked, list) and "queue" in marked
    return [r for r in rows if isinstance(r, dict)], partial


def _span(seconds: float) -> str:
    """``90 min``, ``5 h``, ``6 d``: a duration an operator reads at a glance."""
    if seconds < 2 * 3600:
        return f"{max(1, round(seconds / 60))} min"
    if seconds < 2 * 86400:
        return f"{round(seconds / 3600)} h"
    return f"{round(seconds / 86400)} d"


def check_memory_queue(
    *,
    memory: dict[str, Any] | None,
    base: str | None = None,
    fetch: Callable[[str | None], tuple[list[dict[str, Any]], bool] | None] | None = None,
) -> Check:
    """Is a bank's write queue falling behind? (#3588)

    A queue can grow for days with nothing failing: 1,478 writes waited, the
    oldest for six days, at about one completion an hour, and every other row
    read green. ``warn`` when a bank's oldest waiting write is older than
    :data:`MEMORY_QUEUE_OLD_S`, or older than :data:`MEMORY_QUEUE_STILL_S`
    with no write completed in the last hour. The detail gives, per such
    bank, how many wait, how old the oldest is, the completions in the last
    hour and the last 24, and the time to drain at the last hour's rate.

    A zero that is only a lower bound (``completed_is_floor``: the collector
    reads the newest completed operations only) still warns, but says the
    queue *may* be stalled (#4291). A queue the collector could not read
    (a bank with no ``waiting`` count, or ``queue`` partial) warns and is
    never counted as empty (#4290). Advisory, read-only, from
    ``GET /api/memory/health``.
    """
    name, title = "memory_queue", "Memory queue"
    if memory is None:
        return Check(name, title, _WARN, "memory engine status unreachable")
    if memory.get("engine") in (None, "") or not memory.get("enabled", True):
        return Check(name, title, _PASS, "memory disabled — nothing to check")
    if not memory.get("reachable"):
        return Check(name, title, _PASS, "engine unreachable — see the memory row")
    fetched = (fetch or _fetch_memory_queue)(base)
    if fetched is None:
        return Check(name, title, _WARN, "could not read the memory queue")
    rows, partial = fetched
    behind: list[str] = []
    maybe: list[str] = []
    unread: list[str] = []
    waiting_total = 0
    for row in rows:
        waiting = row.get("waiting")
        oldest = row.get("oldest_waiting_s")
        if not isinstance(waiting, int) or isinstance(waiting, bool):
            # Not read in the collector's budget: an unknown backlog, not an
            # empty one (#4290). A null oldest beside an integer count is
            # different: only refreshes wait.
            unread.append(str(row.get("bank_id")))
            continue
        waiting_total += waiting
        if not isinstance(oldest, int | float) or isinstance(oldest, bool):
            continue
        last_hour, last_day = row.get("completed_1h"), row.get("completed_24h")
        is_floor = bool(row.get("completed_is_floor"))
        still = last_hour == 0 and oldest > MEMORY_QUEUE_STILL_S
        if oldest <= MEMORY_QUEUE_OLD_S and not still:
            continue
        head = f"{row.get('bank_id')}: {waiting} waiting, oldest {_span(oldest)}"
        if oldest <= MEMORY_QUEUE_OLD_S and is_floor:
            # Only the hour rule fired, on a zero that is a lower bound: an
            # older-created write that just finished can be outside the sample
            # read (#4291). Still a warning, in words that do not claim more.
            maybe.append(f"{head}; no completion among the newest completed operations read")
            continue
        floor = "at least " if is_floor else ""
        if last_hour is None:
            rate = "completions unknown"
        elif is_floor and last_hour == 0:
            # Only the most recent completed operations were read: say what
            # was looked at, not that nothing completed.
            rate = "none among the most recent completed operations read"
        else:
            rate = f"{floor}{last_hour} completed in the last hour, {floor}{last_day} in 24 h"
        eta = row.get("drain_eta_s")
        drain = (
            f", about {_span(eta)} to drain at that rate"
            if isinstance(eta, int | float) and not isinstance(eta, bool)
            else ", nothing completed in the last hour"
            if last_hour == 0 and not is_floor
            else ""
        )
        behind.append(f"{head}; {rate}{drain}")
    parts: list[str] = []
    if behind:
        parts.append("the write queue is falling behind — " + "; ".join(behind))
    if maybe:
        parts.append("the write queue may be stalled — " + "; ".join(maybe))
    read = len(rows) - len(unread)
    if unread or (partial and not rows):
        what = (
            f"bank(s) {', '.join(unread)}" if unread else "the banks (the bank list did not load)"
        )
        parts.append(
            f"could not read the write queue of {what}; "
            f"{waiting_total} waiting on the {read} bank(s) that were read"
        )
    elif partial:
        # Every count came back, but a figure the queue section is built from
        # (a failed list, a bank's stats) did not: say so rather than pass.
        parts.append(
            f"the memory queue figures are partial; {waiting_total} waiting on {read} bank(s)"
        )
    if parts:
        tail = (
            ". `hal0 memory ops list` shows the operations; see the Memory page's Operations tab"
            if behind or maybe
            else ". Re-run `hal0 doctor all`, or see the Memory page"
        )
        return Check(name, title, _WARN, ". ".join(parts) + tail)
    return Check(name, title, _PASS, f"{waiting_total} write(s) waiting on {len(rows)} bank(s)")


def _fetch_platform_bank_config(base: str | None) -> dict[str, Any] | None:
    """``{"bank": id, "strategies": {...}}`` for this box's platform bank, or ``None``.

    The bank is the one ``hal0 memory bank seed`` names for the shared manifest;
    its config is read through hal0-api's admin route. A bank the engine has
    not created yet (404) comes back with ``"missing": True``; any other
    failure is ``None``.
    """
    from urllib.parse import quote

    from hal0.cli._shared import CliApiError, api_get
    from hal0.config.loader import load_hal0_config
    from hal0.memory.bank_seed import engine_bank_for, existing_strategies

    try:
        bank = engine_bank_for("shared", load_hal0_config().memory)
    except Exception:
        return None
    if not bank:
        return None
    try:
        payload = api_get(
            f"/api/memory/banks/{quote(bank, safe='')}/config", base=base, timeout=15.0
        )
    except CliApiError as exc:
        if exc.status == 404:
            # Not created yet: the first write or the seed creates it with its
            # strategies, so there is nothing to warn about.
            return {"bank": bank, "strategies": {}, "missing": True}
        return None
    if not isinstance(payload, dict):
        return None
    return {"bank": bank, "strategies": existing_strategies(payload)}


def check_memory_retain_strategies(
    *,
    memory: dict[str, Any] | None,
    base: str | None = None,
    fetch: Callable[[str | None], dict[str, Any] | None] | None = None,
) -> Check:
    """The platform bank should define retain strategies (#3760).

    Coding agents name a strategy (``conversation``, ``document``, ``git``,
    ``gitlog``, ``survey``) on every write, and the engine drops a name the
    bank does not define: those writes then run on its default 3000-token
    chunk and generic extraction mode. New boxes seed the strategies; a box
    whose bank was created before that, or whose strategies a migration lost,
    has none. Advisory (``warn``), never a failure, and an unreachable engine
    skips the check, and a platform bank that does not exist yet passes (it is
    seeded with them when first written). ``hal0 memory bank seed
    --strategies-only --apply`` writes just the strategies, nothing else.
    """
    name, title = "memory_retain_strategies", "Memory retain strategies"
    if memory is None:
        return Check(name, title, _WARN, "memory engine status unreachable")
    if memory.get("engine") in (None, "") or not memory.get("enabled", True):
        return Check(name, title, _PASS, "memory disabled — nothing to check")
    if not memory.get("reachable"):
        return Check(name, title, _PASS, "engine unreachable — see the memory row")
    found = (fetch or _fetch_platform_bank_config)(base)
    if found is None:
        return Check(name, title, _WARN, "could not read the platform bank's configuration")
    bank, strategies = found.get("bank"), found.get("strategies") or {}
    if found.get("missing"):
        return Check(
            name,
            title,
            _PASS,
            f"platform bank {bank} does not exist yet; it is seeded when created",
        )
    if not strategies:
        return Check(
            name,
            title,
            _WARN,
            f"platform bank {bank} has no retain strategies: coding-agent writes use the "
            "engine's default chunk size and extraction mode. "
            "`hal0 memory bank seed --strategies-only` shows the change, "
            "`hal0 memory bank seed --strategies-only --apply` writes only the strategies",
        )
    return Check(
        name,
        title,
        _PASS,
        f"platform bank {bank} defines {len(strategies)} retain strategies",
    )


#: ``memory_projects`` warns past this many project slugs in use that the
#: registry does not know. A handful is what a box looks like before its
#: operator has confirmed anything; more means the registry is not being kept.
PROJECTS_UNREGISTERED_WARN_ABOVE: int = 5

#: How many unregistered slugs the row names.
PROJECTS_UNREGISTERED_LISTED: int = 10

#: Budget for each page of the tags listing, and the listing's page size and
#: page cap (5,000 distinct ``project:`` tags is far past any real bank).
PROJECT_TAGS_TIMEOUT_S: float = 10.0
_PROJECT_TAGS_PAGE: int = 500
_PROJECT_TAGS_MAX_PAGES: int = 10


def _fetch_project_tags(base: str | None, bank: str) -> list[dict[str, Any]] | None:
    """The bank's ``project:*`` tags with their fact counts, or ``None``.

    One existing call, ``GET /api/memory/banks/{bank}/tags`` with the engine's
    own wildcard filter, read page by page.
    """
    from hal0.cli._shared import CliApiError, api_get

    items: list[dict[str, Any]] = []
    for page in range(_PROJECT_TAGS_MAX_PAGES):
        try:
            payload = api_get(
                f"/api/memory/banks/{bank}/tags",
                base=base,
                timeout=PROJECT_TAGS_TIMEOUT_S,
                params={
                    "q": "project:*",
                    "limit": _PROJECT_TAGS_PAGE,
                    "offset": page * _PROJECT_TAGS_PAGE,
                },
            )
        except CliApiError:
            return None
        batch = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(batch, list):
            return None
        items.extend(row for row in batch if isinstance(row, dict))
        total = payload.get("total")
        if len(batch) < _PROJECT_TAGS_PAGE or (isinstance(total, int) and len(items) >= total):
            break
    return items


def _projects_config() -> tuple[str, Any, bool]:
    """``(the platform bank, the project registry, read_ok)`` from hal0.toml.

    The platform bank is the one hal0-api reads: ``[memory] bank`` on a
    two-bank store, the recorded bank on one still on its old layout
    (:func:`hal0.memory.bank_layout.platform_bank`, which writes nothing).
    hal0.toml is ``0600``, so for anyone but the service user and root the
    read fails; the row then counts against the shipped defaults (the
    layout record's bank, which any account can read, and an empty
    registry) and says so.
    """
    from hal0.config.loader import ConfigError, load_hal0_config
    from hal0.config.schema import MemoryConfig
    from hal0.memory.bank_layout import platform_bank
    from hal0.memory.projects import ProjectRegistry, registry_from_config

    # Raises LayoutUndecided when the layout cannot be told here (an
    # unreadable record; no record and no api.env to read): the caller says so.
    try:
        memory = load_hal0_config().memory
    except (ConfigError, OSError):
        return platform_bank(MemoryConfig()), ProjectRegistry(), False
    return platform_bank(memory), registry_from_config(memory.projects), True


def check_memory_projects(
    *,
    memory: dict[str, Any] | None,
    base: str | None = None,
    fetch: Callable[[str | None, str], list[dict[str, Any]] | None] | None = None,
    config: tuple[str, Any, bool] | None = None,
) -> Check:
    """How much project-tagged memory names a project the operator knows (ADR-0058 4a).

    Read from the platform bank's tag counts: the facts carrying each
    ``project:<slug>`` tag. Reports the share of those facts whose slug is in
    ``[memory.projects]`` (``registered``, an alias, or the target of one),
    the ``project:unresolved`` count, and up to
    :data:`PROJECTS_UNREGISTERED_LISTED` slugs in use that the registry does
    not know. A fact with two ``project:`` tags is counted once per tag.

    ``warn`` in two cases only: ``project:unresolved`` is non-zero (a coding
    client is writing without naming its project), or more than
    :data:`PROJECTS_UNREGISTERED_WARN_ABOVE` unregistered slugs are in use.
    Everything else passes with the figures. An engine that is off or
    unreachable, and a listing that cannot be read (a fresh box has no
    platform bank yet), pass with a note: this row measures, and has nothing
    to measure.

    ``fetch`` and ``config`` are the injection points for tests.
    """
    from hal0.memory.projects import PROJECT_TAG_PREFIX, UNRESOLVED_SLUG

    name, title = "memory_projects", "Memory projects"
    if memory is None:
        return Check(name, title, _PASS, "memory engine status unreachable — nothing counted")
    if memory.get("engine") in (None, "") or not memory.get("enabled", True):
        return Check(name, title, _PASS, "memory disabled — nothing to check")
    if not memory.get("reachable"):
        return Check(name, title, _PASS, "engine unreachable — nothing counted; see the memory row")
    from hal0.memory.bank_layout import LayoutUndecided

    try:
        bank, registry, read_ok = config if config is not None else _projects_config()
    except LayoutUndecided as exc:
        return Check(
            name, title, _PASS, f"the memory bank layout is undecided ({exc}) — nothing counted"
        )
    rows = (fetch or _fetch_project_tags)(base, bank)
    if rows is None:
        return Check(
            name, title, _PASS, f"could not list the tags of bank {bank} — nothing counted"
        )

    counts: dict[str, int] = {}
    for row in rows:
        tag, count = row.get("tag"), row.get("count")
        if not isinstance(tag, str) or not tag.startswith(PROJECT_TAG_PREFIX):
            continue
        slug = tag[len(PROJECT_TAG_PREFIX) :]
        if slug and isinstance(count, int) and not isinstance(count, bool) and count > 0:
            counts[slug] = counts.get(slug, 0) + count
    total = sum(counts.values())
    if total == 0:
        return Check(name, title, _PASS, f"no project-tagged facts in bank {bank} yet")

    unresolved = counts.pop(UNRESOLVED_SLUG, 0)
    known = sum(count for slug, count in counts.items() if registry.is_known(slug))
    unregistered = sorted(
        (slug for slug in counts if not registry.is_known(slug)),
        key=lambda slug: (-counts[slug], slug),
    )
    detail = (
        f"{known} of {total} project-tagged facts ({known * 100 // total}%) name a "
        f"registered or aliased project; project:unresolved: {unresolved}"
    )
    if unregistered:
        listed = ", ".join(unregistered[:PROJECTS_UNREGISTERED_LISTED])
        more = len(unregistered) - PROJECTS_UNREGISTERED_LISTED
        detail += f"; not in the registry ({len(unregistered)}): {listed}"
        if more > 0:
            detail += f" and {more} more"
    if not read_ok:
        detail += "; hal0.toml unreadable, so counted against an empty registry and bank shared"
    if unresolved or len(unregistered) > PROJECTS_UNREGISTERED_WARN_ABOVE:
        remedies = []
        if unresolved:
            remedies.append(
                "a coding client is writing without a project: it named none, or one "
                "that [memory.projects].deny refuses"
            )
        if len(unregistered) > PROJECTS_UNREGISTERED_WARN_ABOVE:
            remedies.append(
                "list the real projects under [memory.projects].registered, map other "
                "spellings under aliases, and put names that are not projects in deny"
            )
        return Check(name, title, _WARN, f"{detail}. {'; '.join(remedies)}")
    return Check(name, title, _PASS, detail)


def _decision_config() -> tuple[Any, bool]:
    """``[memory.decision]`` from hal0.toml, else the shipped default.

    Returns ``(config, read_ok)``. hal0.toml is ``0600``, so for anyone but the
    service user and root the read fails; the row then judges the shipped
    default (``provider = "off"``) and says so.
    """
    from hal0.config.loader import ConfigError, load_hal0_config
    from hal0.config.schema import MemoryDecisionConfig

    try:
        return load_hal0_config().memory.decision, True
    except (ConfigError, OSError):
        return MemoryDecisionConfig(), False


def _decision_health_ok(url: str) -> bool:
    """GET ``<url>/health`` on the decision server; True on a 2xx."""
    import httpx

    from hal0.service_identity import is_loopback_url

    try:
        resp = httpx.get(
            f"{url}/health",
            timeout=httpx.Timeout(5.0, connect=2.0),
            trust_env=not is_loopback_url(url),
        )
    except httpx.HTTPError:
        return False
    return resp.is_success


#: Total budget of the ``memory_model_owners`` survey, which runs on every
#: ``doctor all``. Past it the row warns that the survey is incomplete.
MODEL_OWNERS_BUDGET_S: float = 20.0


#: Empty models the doctor row names one by one; the rest are counted.
_EMPTY_MODELS_NAMED = 3


def _survey_model_owners(base: str | None) -> Any:
    """The banks' mental models that lack the owner flag, or ``None``.

    Only banks holding private memory are listed (no model elsewhere can be
    hidden), at the engine's metadata detail, within
    :data:`MODEL_OWNERS_BUDGET_S`.
    """
    import time

    from hal0.cli._shared import CliApiError, api_get
    from hal0.memory import model_owner_repair

    def request(method: str, path: str, *, params: Any = None, json: Any = None) -> Any:
        if method != "GET":  # pragma: no cover - the survey only reads
            raise ValueError("doctor reads only")
        return api_get(path, base=base, timeout=PROJECT_TAGS_TIMEOUT_S, params=params)

    try:
        return model_owner_repair.survey(
            request,
            private_banks_only=True,
            deadline=time.monotonic() + MODEL_OWNERS_BUDGET_S,
        )
    except CliApiError:
        return None


def check_memory_model_owners(
    *,
    memory: dict[str, Any] | None,
    base: str | None = None,
    fetch: Callable[[str | None], Any] | None = None,
) -> Check:
    """Mental models hidden from the agent that owns them (#3576).

    Since #3575 an agent reads its own mental model (or knowledge page) while
    the bank holds another agent's private memory only when the model's
    trigger sets ``exclude_mental_models``. A model made before that, or
    written straight to the engine, is 404 to its own agent on every route.
    ``warn`` counts those and names ``hal0 memory mm repair``; models that
    lack the flag but are readable for now (no other agent's private memory
    in their bank) pass with a note. Models the repair skips, a survey cut
    short by :data:`MODEL_OWNERS_BUDGET_S` and an unreadable bank warn. Reads
    only, through hal0-api's admin memory routes
    (:func:`hal0.memory.model_owner_repair.survey`), and only banks that hold
    private memory.
    """
    from hal0.memory.model_owner_repair import REFRESH_COMMAND, REPAIR_COMMAND

    name, title = "memory_model_owners", "Memory model owners"
    if memory is None:
        return Check(name, title, _WARN, "memory engine status unreachable")
    if memory.get("engine") in (None, "") or not memory.get("enabled", True):
        return Check(name, title, _PASS, "memory disabled — nothing to check")
    if not memory.get("reachable"):
        return Check(name, title, _PASS, "engine unreachable — see the memory row")
    report = (fetch or _survey_model_owners)(base)
    if report is None:
        return Check(name, title, _WARN, "could not list the banks' mental models")
    unread = ""
    if report.errors:
        unread = "; could not read bank(s) " + ", ".join(bank for bank, _ in report.errors)
    if report.incomplete:
        unread += f"; survey incomplete after {MODEL_OWNERS_BUDGET_S:g} s"
    if report.skipped:
        unread += (
            f"; {len(report.skipped)} mental model(s) the repair cannot repair (another "
            f"agent's private memory carries the owner's tag): `{REPAIR_COMMAND}` names them"
        )
    if report.empty:
        # #3598: a repair's queued refresh failed and left the model empty.
        named = ", ".join(
            f"`{REFRESH_COMMAND} {f.bank} {f.model_id}`" for f in report.empty[:_EMPTY_MODELS_NAMED]
        )
        more = len(report.empty) - _EMPTY_MODELS_NAMED
        unread += (
            f"; {len(report.empty)} agent-owned mental model(s) are empty after a failed "
            f"refresh: run {named}"
            + (f" and {more} more (`{REPAIR_COMMAND}` lists them)" if more > 0 else "")
        )
    if report.hidden:
        return Check(
            name,
            title,
            _WARN,
            f"{report.hidden} mental model(s) are hidden from the agent that owns them "
            f"(no exclude_mental_models while the bank holds another agent's private "
            f"memory); `{REPAIR_COMMAND}` lists them, `{REPAIR_COMMAND} --apply` "
            f"repairs them{unread}",
        )
    if unread:
        return Check(name, title, _WARN, unread.removeprefix("; "))
    if report.findings:
        return Check(
            name,
            title,
            _PASS,
            f"{len(report.findings)} agent-owned mental model(s) in banks holding private "
            "memory lack exclude_mental_models and will be hidden from their owner once the "
            f"bank holds another agent's private memory; `{REPAIR_COMMAND} --apply` sets it",
        )
    return Check(
        name, title, _PASS, f"every agent's own mental models are readable ({report.banks} bank(s))"
    )


def check_memory_decision_lane(
    *,
    memory: dict[str, Any] | None,
    decision: Any = None,
    unit_installed: bool | None = None,
    probe: Callable[[str], bool] | None = None,
) -> Check:
    """An enabled ``[memory.decision]`` lane must have a server that answers (#3519).

    Four states, all advisory (the engine works without a decision model,
    only more expensively): the lane is off (PASS); on and answering
    ``/health`` (PASS); ``provider = "local"`` but the opt-in
    ``memory-decision`` component is not installed (WARN, names
    ``hal0 memory decision install``); installed but not answering (WARN,
    names the unit). ``unit_installed`` overrides the component probe
    (:func:`hal0.memory.decision_component.component_installed`). The hosted
    API (``hindsight-cloud``) is not probed.
    """
    from hal0.memory.decision_component import INSTALL_COMMAND, component_installed
    from hal0.memory.extraction_env import HINDSIGHT_CLOUD_DECISION_URL, decision_engine_base_url

    name, title = "memory_decision_lane", "Memory decision lane"
    if memory is not None and (
        memory.get("engine") in (None, "") or not memory.get("enabled", True)
    ):
        return Check(name, title, _PASS, "memory disabled — nothing to check")
    read_ok = True
    if decision is None:
        decision, read_ok = _decision_config()
    note = "" if read_ok else " (hal0.toml unreadable as this user; judged the shipped default)"
    if not decision.enabled or decision.provider == "off":
        return Check(name, title, _PASS, f"decision lane off — the engine uses its LLM lane{note}")
    # install_state (via component_installed) keys on the unit file, the same
    # fact the engine drop-in and /api/memory/models use, so a hand install
    # (unmanaged) counts as installed everywhere.
    installed = component_installed() if unit_installed is None else unit_installed
    url = decision_engine_base_url(decision, unit_installed=installed)
    if url is None and decision.base_url:
        return Check(
            name,
            title,
            _WARN,
            f"[memory.decision].base_url {decision.base_url} is not a loopback "
            "http://127.0.0.1:<port> URL, which is all the engine drop-in accepts, so "
            "hindsight-api runs without a decision model and decision-gated calls go to "
            "the LLM lane — point base_url at a loopback port or unset it",
        )
    if url is None:
        return Check(
            name,
            title,
            _WARN,
            "decision lane is on (provider local) but the memory-decision component "
            "(the hal0-hs-decide server) is not installed, so hindsight-api runs without "
            f"a decision model and decision-gated calls go to the LLM lane — run: "
            f"{INSTALL_COMMAND}, or turn the lane off with `hal0 memory decision disable` "
            f'(provider = "off"){note}',
        )
    if url == HINDSIGHT_CLOUD_DECISION_URL:
        return Check(name, title, _PASS, f"hosted decision model at {url} (not probed){note}")
    if (probe or _decision_health_ok)(url):
        return Check(name, title, _PASS, f"on and answering: decision server at {url}{note}")
    hint = (
        "installed but not answering: check `systemctl status hal0-hs-decide` and its "
        "journal, or re-run `hal0 memory decision install`"
        if not decision.base_url
        else "check the server behind [memory.decision].base_url"
    )
    return Check(
        name,
        title,
        _WARN,
        f"decision server at {url} did not answer /health, so decision calls fail and "
        f"fall back to the LLM lane — {hint}{note}",
    )


def check_hermes_gateway_unit(
    *,
    home: Path | None = None,
    unit_path: Path | None = None,
    proc: Path = Path("/proc"),
) -> Check:
    """Hermes installed means the gateway unit file exists and no unmanaged gateway runs.

    The check lives in :func:`hal0.agents.hermes_doctor.check_hermes_gateway_unit`
    (the API's agent overview runs it too); this wraps its row as a report-card
    ``Check``. Never critical: the row names the fix, it does not block setup.
    """
    from hal0.agents import hermes_doctor

    row = hermes_doctor.check_hermes_gateway_unit(home=home, unit_path=unit_path, proc=proc)
    status = {"ok": _PASS, "warn": _WARN, "unreadable": _WARN, "fail": _FAIL}[row["status"]]
    return Check("hermes-gateway-unit", "Hermes gateway unit", status, row["detail"])


@_report_unreadable("hermes-dashboard-token", "Hermes dashboard token")
def check_hermes_dashboard_token(*, path: Path | None = None) -> Check:
    """Hermes dashboard token file present (see :mod:`hal0.agents.hermes_doctor`)."""
    from hal0.agents import hermes_doctor

    row = hermes_doctor.check_hermes_dashboard_token(path=path)
    status = {"ok": _PASS, "warn": _WARN}[row["status"]]
    return Check("hermes-dashboard-token", "Hermes dashboard token", status, row["detail"])


@_report_unreadable("hermes-kanban", "Hermes kanban reachable")
def check_hermes_kanban_reachable(*, client: Any | None = None) -> Check:
    """Hermes kanban plugin answers ``GET /boards`` (see :mod:`hal0.agents.hermes_doctor`)."""
    from hal0.agents import hermes_doctor

    row = hermes_doctor.check_hermes_kanban_reachable(client=client)
    status = {"ok": _PASS, "warn": _WARN}[row["status"]]
    return Check("hermes-kanban", "Hermes kanban reachable", status, row["detail"])


@_report_unreadable("hermes_anchor_window", "Hermes anchor context window")
def check_hermes_anchor_window(
    *,
    base: str | None = None,
    config_path: Path | None = None,
    fetch: Callable[..., tuple[dict[str, Any] | None, list[dict[str, Any]]]] | None = None,
    slots_dir: Path | None = None,
    venv_python: Path | None = None,
) -> Check:
    """The window behind Hermes' anchor must clear Hermes' hard floor (#1867).

    Hermes raises below ``agent/model_metadata.py::MINIMUM_CONTEXT_LENGTH``
    instead of degrading, so a box whose anchor resolves under it refuses EVERY
    turn with an opaque upstream error that names neither the slot nor the
    profile window behind it.

    This row exists because the smoke probe alone cannot cover the shape the
    defect actually lives in: ``installer/install.sh`` calls
    ``install_hermes`` only when the hermes venv is ABSENT ("covers the upgrade
    path where no provision ran"), so on an in-place upgrade — the one case
    where a slot profile with a small ``ctx_size`` survives — no smoke test
    ever runs. ``hal0 doctor`` is what an operator runs when the
    agent misbehaves, so the check has to be here too.

    Verdicts: below the floor is a ``fail`` with the repair; a window
    that cannot be read is a ``warn`` (never a pass — see #1831); an
    unprovisioned Hermes passes with nothing to check.
    """
    from hal0.agents import agent_files
    from hal0.agents.anchor_window import read_hermes_minimum_context, resolve_anchor_window
    from hal0.agents.hermes_provision import (
        HERMES_HOME_DEFAULT,
        HERMES_VENV_DEFAULT,
        _fetch_anchor_models,
        _venv_python,
    )

    name, title = "hermes_anchor_window", "Hermes anchor context window"
    path = config_path if config_path is not None else (HERMES_HOME_DEFAULT / "config.yaml")
    if not agent_files.lexists(path):
        return Check(name, title, _PASS, "hermes not provisioned — nothing to check")

    import yaml

    from hal0.agents import agent_files

    try:
        data = agent_files.load_yaml_mapping(agent_files.read_untrusted_text(path))
    except (agent_files.RefusedFile, yaml.YAMLError, RecursionError, UnicodeError) as exc:
        # The whole refused/unparsable family, the node budget and the depth
        # limit (UntrustedYAMLError is a YAMLError) included.
        return Check(name, title, _WARN, f"could not read {path}: {_file_problem(exc)}")
    model_cfg = (data.get("model") or {}) if isinstance(data, dict) else {}
    model_name = str(model_cfg.get("default") or "").strip()
    if not model_name:
        return Check(name, title, _WARN, f"model.default is unset in {path}")
    base_url = str(model_cfg.get("base_url", "") or "")

    python = venv_python if venv_python is not None else _venv_python(HERMES_VENV_DEFAULT)
    floor, floor_source = read_hermes_minimum_context(python if python.exists() else None)
    fetcher = fetch if fetch is not None else _fetch_anchor_models
    try:
        entry, catalog = fetcher(model_name, base_url, base or "")
    except Exception as exc:  # a read-only row must never raise
        return Check(name, title, _WARN, f"could not read the advertised window: {exc}")

    window = resolve_anchor_window(
        model_name,
        entry=entry,
        catalog=catalog,
        floor=floor,
        floor_source=floor_source,
        slots_dir=slots_dir if slots_dir is not None else Path("/etc/hal0/slots"),
        endpoint=base_url,
    )
    if window.verdict == "below_floor":
        return Check(name, title, _FAIL, window.message())
    if window.verdict == "unknown":
        return Check(name, title, _WARN, window.message())
    return Check(name, title, _PASS, window.message())


@_report_unreadable("persona_store", "Persona store move")
def check_persona_store(
    *,
    old_root: Path | None = None,
    new_root: Path | None = None,
    service_uid: int | None = None,
) -> Check:
    """Whether the personas reached ``/var/lib/hal0/personas`` (#4179).

    hal0-api copies the store an older release kept in
    ``HERMES_HOME/personas`` at start. This row re-checks that without
    writing: ``fail`` when the new store cannot be opened or a file is still
    to be copied, ``warn`` naming each old entry the move refuses, ``pass``
    otherwise. The service account is the owner of the state root."""
    from hal0.agents import personas
    from hal0.config import paths
    from hal0.security import nofollow

    name, title = "persona_store", "Persona store move"
    uid = service_uid if service_uid is not None else nofollow.dir_owner(paths.var_lib())[0]
    summary = personas.check_migration(service_uid=uid, old_root=old_root, new_root=new_root)
    store = new_root if new_root is not None else personas.personas_root()
    old = old_root if old_root is not None else personas.legacy_personas_root()
    restart = "sudo systemctl restart hal0-api"
    if summary.status == "failed":
        reason = summary.refused[0]["reason"] if summary.refused else "cannot be opened"
        return Check(
            name,
            title,
            _FAIL,
            f"{store}: {reason}; personas cannot be moved there. To fix: make {store} a "
            f"directory (not a link) owned by hal0, then {restart}",
        )
    if summary.pending:
        return Check(
            name,
            title,
            _FAIL,
            f"not yet in {store}: {', '.join(summary.pending)}. hal0-api copies them when it "
            f"starts: {restart}",
        )
    if summary.status == "refused":
        reason = summary.refused[0]["reason"] if summary.refused else "refused"
        return Check(
            name,
            title,
            _WARN,
            f"the old store {old} is left alone: {reason}. To fix: make it a directory (not a "
            f"link) owned by hal0, or move it aside if its personas are not needed, then {restart}",
        )
    if summary.refused:
        listed = "; ".join(f"{r['name']}: {r['reason']}" for r in summary.refused)
        return Check(
            name,
            title,
            _WARN,
            f"not moved to {store}, left where they are in {old}: {listed}. To fix: remove or "
            "rename each stray file there (for example a .bak or an editor's backup), or make "
            f"it a regular file with one link owned by hal0, then {restart}",
        )
    if summary.status == "no-old-store":
        return Check(name, title, _PASS, f"personas live in {store}; nothing to move")
    return Check(name, title, _PASS, f"personas live in {store}; every old file is there")


#: The repair a refused Hermes ``config.yaml`` names (hermes_config_files).
def _config_refused_fix() -> str:
    from hal0.agents.hermes_provision import CONFIG_REFUSED_FIX

    return CONFIG_REFUSED_FIX


@_report_unreadable("hermes_config_files", "Hermes config files hal0 reads")
def check_hermes_config_files(*, hermes_home: Path | None = None) -> Check:
    """Name every Hermes ``config.yaml`` hal0 refuses to read (#4179).

    hal0 reads the root and each profile's ``config.yaml`` through
    :mod:`hal0.agents.agent_files`: a regular file with one link, at most 256
    KiB, YAML within the node budget and depth limit. A refused file is left as
    it is and its keys are not merged, which an activation or provision does
    not fail on, so this row is where it shows. Read-only."""
    import yaml

    from hal0.agents import agent_files
    from hal0.agents import hermes_api as ha
    from hal0.agents import hermes_provision as hp

    name, title = "hermes_config_files", "Hermes config files hal0 reads"
    home = hermes_home if hermes_home is not None else hp.HERMES_HOME_DEFAULT
    if agent_files.is_link(home):
        return Check(
            name,
            title,
            _WARN,
            f"{home} is refused (a link): hal0 reads nothing through it. To fix: make it a "
            "real directory, then run `sudo hal0 agent reprovision hermes --repair`",
        )
    for directory in (home, home / "profiles"):
        if agent_files.lexists(directory) and not _can_list(directory):
            raise PermissionError(13, "Permission denied", str(directory))
    refused: list[str] = []
    unreadable: list[str] = []
    seen = 0
    paths = [home / "config.yaml"]
    for profile in ha.profile_dirs(home):
        directory = home / "profiles" / profile
        if agent_files.is_link(directory):
            seen += 1
            refused.append(f"{directory}: a link")
            continue
        paths.append(directory / "config.yaml")
    for path in paths:
        try:
            data = agent_files.load_yaml_mapping(agent_files.read_untrusted_text(path))
            # What hal0 writes back is held to the same cap (capped, so cheap).
            agent_files.dump_yaml(data)
        except FileNotFoundError:
            continue
        except PermissionError:
            seen += 1
            unreadable.append(str(path))
            continue
        except (*agent_files.REFUSED_ERRORS, yaml.YAMLError, RecursionError, UnicodeError) as exc:
            seen += 1
            reason = (
                agent_files.refusal_reason(exc)
                if isinstance(exc, agent_files.REFUSED_ERRORS)
                else "not valid YAML"
            )
            refused.append(f"{path}: {reason}")
            continue
        except OSError as exc:
            seen += 1
            refused.append(f"{path}: {_file_problem(exc)}")
            continue
        seen += 1
    if unreadable and not refused:
        return Check(
            name,
            title,
            _WARN,
            "not readable by this account: "
            + "; ".join(unreadable)
            + " — re-run with `sudo hal0 doctor all`",
        )
    if not seen:
        return Check(name, title, _PASS, "hermes not provisioned — nothing to check")
    if refused:
        tail = (
            "; not readable by this account: "
            + "; ".join(unreadable)
            + " — re-run with `sudo hal0 doctor all`"
            if unreadable
            else ""
        )
        return Check(
            name,
            title,
            _WARN,
            "hal0 does not read, and leaves as they are: "
            + "; ".join(refused)
            + f". To fix: {_config_refused_fix()}"
            + tail,
        )
    return Check(name, title, _PASS, f"{seen} config.yaml file(s) read")


@_report_unreadable("hermes_model_choice", "Hermes model choice")
def check_hermes_model_choice(
    *,
    config_path: Path | None = None,
    route_ready: Callable[[str, str], bool | None] | None = None,
) -> Check:
    """Surface a Hermes model pick hal0 kept through reprovision (#3325).

    ``hermes reprovision --repair`` keeps a model the operator picked in Hermes
    (#3309) and says so once, on the terminal. This row keeps that fact visible
    afterwards: it names the kept model, its provider and the way back. It warns
    when the pick points at a hal0 endpoint that affirmatively does not route
    the model (the agent would fail every turn). Read-only: it never writes the
    Hermes config, and only probes a loopback ``base_url`` (never a third-party
    provider).
    """
    from urllib.parse import urlparse

    from hal0.agents import agent_files
    from hal0.agents import hermes_provision as hp

    name, title = "hermes_model_choice", "Hermes model choice"
    path = config_path if config_path is not None else (hp.HERMES_HOME_DEFAULT / "config.yaml")
    if not agent_files.lexists(path):
        return Check(name, title, _PASS, "hermes not provisioned — nothing to check")
    import yaml

    from hal0.agents import agent_files

    errors = (agent_files.RefusedFile, yaml.YAMLError, RecursionError, UnicodeError)
    try:
        text = agent_files.read_untrusted_text(path)
        agent_files.load_yaml_mapping(text)  # refused or not a mapping: a warn
        kept = hp._operator_model_choice(
            text,
            primary_model_id="",
            live_resolve=hp._live_resolve_enabled(),
            route_ready=lambda _m, _b: None,
        )
        block = hp._model_block(text) if kept is not None else None
    except errors as exc:
        return Check(name, title, _WARN, f"could not read {path}: {_file_problem(exc)}")
    if kept is None:
        return Check(name, title, _PASS, "hal0 manages the Hermes model (no operator pick kept)")
    provider, base_url = (block[1], block[2]) if block else ("", "")
    where = f"provider {provider or 'custom'}" + (f", {base_url}" if base_url else "")
    notice = f"{hp.kept_model_notice(kept)} [{where}]"
    if not base_url or (urlparse(base_url).hostname or "") in hp._LOOPBACK_HOSTS:
        probe = route_ready if route_ready is not None else hp._fetch_model_route_ready
        try:
            ready = probe(kept, base_url)
        except Exception:  # a read-only row must never raise
            ready = None
        if ready is False:
            target = base_url or "the hal0 gateway"
            return Check(name, title, _WARN, f"'{kept}' is not answering on {target}. {notice}")
    return Check(name, title, _PASS, notice)


# ── orchestration ──────────────────────────────────────────────────────────────

# GET /api/slots is the slowest read-only route hal0 serves: the aggregator
# merges SlotManager-backed entries with upstream-backed ones and container-
# probes each, so cost scales with slot count. Measured on lxc105 (18 slots,
# main @ 5be7f2a5): 11.2-14.6s, against the 10.0s default every other doctor
# fetch uses — which is exactly how a healthy box got reported unreachable
# (#1501). The budget is generous because this is a diagnostic: waiting is
# strictly better than a false negative on the operator's first-line tool.
#
# NOTE: this makes `doctor` honest about a slow endpoint; it does not make the
# endpoint fast. The underlying /api/slots latency is tracked separately — the
# dashboard polls that same route.
SLOTS_PROBE_TIMEOUT_S: float = 30.0


def _get_any(path: str, base: str | None, *, timeout: float = 10.0) -> Any:
    """Best-effort GET returning the raw parsed body (dict OR list), else None.

    ``timeout`` is per-call so a slow-but-legitimate route can be given room
    without loosening the budget for every other probe in the roll-up.
    """
    from hal0.cli._shared import CliApiError, api_get

    try:
        return api_get(path, base=base, timeout=timeout)
    except CliApiError:
        return None


def _row(check: Callable[..., Check], *args: Any, **kwargs: Any) -> Check:
    """Run one doctor row; an exception it raises becomes that row's ``fail``
    with the error, and never ends ``hal0 doctor all``."""
    try:
        return check(*args, **kwargs)
    except Exception as exc:  # one row's bug (RecursionError included) must not hide the others
        name = getattr(check, "__name__", "check").removeprefix("check_")
        return Check(name, name, _FAIL, f"this check raised {type(exc).__name__}: {exc}")


def build_all_checks(base: str | None = None) -> list[Check]:
    """Fetch every read-only source and compose the full ordered check list."""
    payloads = gather_payloads(base)
    verify_rows = build_checks(
        health=payloads["health"],
        urls=payloads["urls"],
        system=payloads["system"],
        capabilities=payloads["capabilities"],
        memory=payloads["memory"],
        services=payloads["services"],
    )

    auth_payload = _get_any("/api/auth/status", base)
    # One fetch, two rows: /api/slots container-probes every slot, so paying for
    # it twice would double the roll-up's slowest leg.
    slots_payload = _get_any("/api/slots", base, timeout=SLOTS_PROBE_TIMEOUT_S)
    # One ADMIN read for the four local-caller rows (#4184); None without the admin tier.
    local_callers = _get_any("/api/auth/local-callers", base) if auth_payload is not None else None
    extra_rows = [
        _row(check_auth_posture, auth_payload),
        _row(check_local_attribution, local_callers, auth=auth_payload),
        _row(check_loopback_keyless, local_callers, auth=auth_payload),
        _row(check_forwarded_allow_ips, local_callers, auth=auth_payload),
        _row(check_forwarded_for_agreement, local_callers, auth=auth_payload),
        _row(check_model_store, _get_any("/api/models", base)),
        _row(check_leftover_registry_toml),
        _row(check_ui_dist),
        _row(check_stale_hermes_session_token),
        _row(check_api_env_entries),
        _row(check_ports, slots_payload),
        _row(check_port_dnat, slots_payload),
        _row(check_netns_durability),
        _row(check_box_boundary),
        _row(check_hal0_target),
        _row(check_secret_file_modes),
        _row(check_hardware_freshness),
        _row(check_gtt_leak, slots_payload),
        _row(check_fabric_clock, slots_payload),
        _row(check_npu_liveness, slots_payload),
        _row(check_seed_context_envelope),
        _row(check_profile_removed_flags),
        _row(check_agent_uid_isolation),
        _row(check_api_journal_access),
        _row(check_img_custom_nodes),
        _row(check_api_unit_current),
        _row(check_migration_015),
        _row(check_voice_stt_weights),
        _row(check_seams),
        _row(check_mcp_mounts),
        _row(
            check_hermes_api_upstreams,
            upstreams_payload=_get_any("/api/upstreams", base),
            slots_payload=slots_payload,
        ),
        _row(check_hermes_mcp_config_auth, auth=auth_payload),
        _row(check_hermes_profiles_mcp, auth=auth_payload),
        _row(check_hermes_default_memory),
        _row(check_hermes_brain_memory),
        _row(check_agent_identity_secret),
        _row(check_bridge_store, api_running=payloads["health"] is not None),
        _row(check_agent_bridge, base=base),
        _row(check_openwebui_mcp),
        _row(check_openwebui_memory_filter),
        _row(check_openwebui_task_model, slots_payload),
        _row(check_hermes_generation_extras),
        _row(check_hermes_command_approvals),
        _row(check_hermes_delegation_slot, slots_payload),
        _row(check_hermes_gateway_unit),
        _row(check_hermes_dashboard_token),
        _row(check_hermes_kanban_reachable),
        _row(check_hermes_config_files),
        _row(check_persona_store),
        _row(check_hermes_anchor_window, base=base),
        _row(check_hermes_model_choice),
        _row(check_hal0_linger),
        _row(check_hindsight_llm_auth, auth=auth_payload),
        _row(check_memory_engine_version, memory=payloads["memory"]),
        _row(check_memory_engine_env),
        _row(check_memory_offline_start),
        _row(check_memory_layout, memory=payloads["memory"]),
        _row(check_memory_embedder),
        _row(check_memory_extraction_throughput, memory=payloads["memory"], base=base),
        _row(check_memory_retain_chunk, memory=payloads["memory"], base=base),
        _row(check_memory_queue, memory=payloads["memory"], base=base),
        _row(check_memory_retain_strategies, memory=payloads["memory"], base=base),
        _row(check_memory_decision_lane, memory=payloads["memory"]),
        _row(check_memory_projects, memory=payloads["memory"], base=base),
        _row(check_memory_model_owners, memory=payloads["memory"], base=base),
    ]
    return verify_rows + extra_rows


def overall_verdict(checks: list[Check]) -> str:
    """Roll the rows up to ``ok`` | ``fail`` | ``critical``.

    ``critical`` iff any critical row failed; ``fail`` iff any non-critical
    ``fail`` is present; else ``ok`` (advisory ``warn`` rows do not block).
    """
    if any(c.status == _FAIL and c.critical for c in checks):
        return "critical"
    if any(c.status == _FAIL for c in checks):
        return "fail"
    return "ok"


_BADGE = {
    _PASS: "[green]✔ PASS[/green]",
    _WARN: "[yellow]▲ WARN[/yellow]",
    _FAIL: "[red]✖ FAIL[/red]",
}
_CRIT_BADGE = "[bold red]✖ FAIL[/bold red]"


def render_all(con: Console, checks: list[Check]) -> None:
    """Print the aggregate evidence table."""
    table = Table(title="hal0 doctor — evidence roll-up")
    table.add_column("Status", width=9)
    table.add_column("Check", style="bold", width=18)
    table.add_column("Detail")
    for c in checks:
        badge = _CRIT_BADGE if (c.status == _FAIL and c.critical) else _BADGE[c.status]
        # Plain text, not markup: keeps `[memory.models]`-style table names.
        table.add_row(badge, Text(c.label), Text(c.detail))
    con.print(table)


def _exit_code(checks: list[Check]) -> int:
    verdict = overall_verdict(checks)
    return {"ok": 0, "fail": 1, "critical": 2}[verdict]


def doctor_all_cmd(
    json_output: bool = typer.Option(
        False,
        "--json",
        help="Emit the check rows as JSON instead of the human table.",
    ),
) -> None:
    """Run every read-only doctor check in one pass and roll up a verdict.

    Composes the ``doctor verify`` report card (API, runners, DNS, capability
    slots, memory, OpenWebUI, Hermes) with auth posture, model-store integrity,
    bound slot ports, the ``hal0.target`` boot-enable
    anchor, and the privileged sudo seams. Read-only — use the per-surface subcommands (``perms``/``models``)
    for ``--fix``.

    Exit codes: 0 clean, 1 an actionable fail, 2 a critical failure (API
    unreachable / zero healthy runners).
    """
    checks = build_all_checks()
    if json_output:
        rows = [
            {
                "key": c.key,
                "label": c.label,
                "status": c.status,
                "detail": c.detail,
                "critical": c.critical,
            }
            for c in checks
        ]
        console.print_json(jsonlib.dumps(rows))
    else:
        render_all(console, checks)
    raise typer.Exit(_exit_code(checks))


__all__ = [
    "SLOTS_PROBE_TIMEOUT_S",
    "build_all_checks",
    "check_agent_bridge",
    "check_auth_posture",
    "check_forwarded_allow_ips",
    "check_forwarded_for_agreement",
    "check_hal0_target",
    "check_hermes_anchor_window",
    "check_hermes_config_files",
    "check_hermes_dashboard_token",
    "check_hermes_kanban_reachable",
    "check_hermes_mcp_config_auth",
    "check_hermes_model_choice",
    "check_hindsight_llm_auth",
    "check_local_attribution",
    "check_loopback_keyless",
    "check_mcp_mounts",
    "check_memory_decision_lane",
    "check_memory_embedder",
    "check_memory_engine_env",
    "check_memory_engine_version",
    "check_memory_extraction_throughput",
    "check_memory_layout",
    "check_memory_offline_start",
    "check_memory_projects",
    "check_memory_queue",
    "check_memory_retain_chunk",
    "check_memory_retain_strategies",
    "check_model_store",
    "check_persona_store",
    "check_ports",
    "check_seams",
    "check_stale_hermes_session_token",
    "check_ui_dist",
    "doctor_all_cmd",
    "overall_verdict",
    "probe_builtin_mcp_mounts",
    "render_all",
]
