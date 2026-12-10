"""Hermes-Agent provisioner — one linear, convergent :func:`install_hermes` pass.

The public entry point is :func:`install_hermes`: resolve a supported Python →
build the pinned-SDK venv → dir-drop the plugin trees → apply hal0's config keys
(``hermes config set`` + a targeted YAML deep-merge; never a wholesale
config.yaml rewrite) → render the Jinja context files → write the install
artifacts → wire the gateway secrets drop-in + API key → smoke test. Each step
converges its slice of host state and reports whether it changed anything, so a
second run over an already-provisioned box mutates nothing (``report.converged``).
Idempotency comes from every write being a converging write, NOT from stored
checkpoints — the old resumable ``provision.json`` / ``PHASES`` / ``PhaseContext``
machinery is gone.

The brain/persona/memory-identity steps (persona_seed, namespace_register,
brain_profile_seed, brain_profile_mcp_wire, self_report) still run here but are
marked ``# RELOCATE(brain-lane):`` — a concurrent lane moves them into the
hal0-api lifespan; they stay functioning until it lands.

A last-run report is written to ``/var/lib/hal0/state/agents/hermes/provision.json``
(outside ``$HERMES_HOME`` so a ``hermes reset`` can't trample it) purely for
``hal0 agent status`` / ``log`` to render — it is a snapshot, not a checkpoint.

Born-owned contract (§7.4 F.7): every ``$HERMES_HOME`` write here is born
``hal0:hal0`` because the CLI drops provisioning to the hal0 service user before
running this module (``cli/agent_commands._provision_hermes``: a root-only prelude
installs the ``/usr/local/bin`` wrapper + ensures the setgid hal0-owned skeleton,
then re-execs ``hal0 agent reprovision hermes`` as hal0). Root:root artifacts (seed
TOML, driver env, gateway drop-in) go through the ``hal0-agentenv`` /
``hal0-systemctl`` sudo seams. ``--repair`` (root) additionally reconciles a
root-clobbered tree via :func:`reconcile_ownership_on_repair` before the
converging writes.
"""

from __future__ import annotations

import contextlib
import copy
import datetime
import errno
import fnmatch
import grp
import hashlib
import json
import os
import pwd
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess  # nosec B404 — needed to spawn python -m venv + pip
import sys
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, NamedTuple

import structlog

from hal0.agents import agent_files, chat_formats, hermes_cli_runner
from hal0.agents import hermes_default_wire as _default_wire
from hal0.agents.anchor_window import (
    AnchorWindow,
    read_hermes_minimum_context,
    resolve_anchor_window,
)
from hal0.agents.hermes_layout import (
    HERMES_HOME_PATH,
    HERMES_PYTHON_ROOT,
    HERMES_UV_CACHE,
    HERMES_VENV_PATH,
    SQLITE_MIN,
    release_root_for,
)
from hal0.agents.role_slots import (
    candidate_from_slot_mapping,
    resolve_helper_slot,
    resolve_role_slots,
)
from hal0.install.perms import SECRETS_DIR_MODE, ensure_shared_dir, state_root_owner
from hal0.normalize.output_cap import MAX_TOKENS_HEADER
from hal0.security import nofollow
from hal0.slot_lifecycle_budget import STACK_APPLY_SLOT_ALLOWANCE, slot_lifecycle_timeout_s
from hal0.slots.state import SlotState, is_dispatchable_state, provider_requires_model
from hal0.system import seam as _seam

log = structlog.get_logger(__name__)

#: Per-server MCP client timeout for ``hal0-admin``. The catalog exposes the
#: blocking slot lifecycle tools (slot_load / slot_restart / model_swap /
#: npu_backend_load / capability_set / stack_apply), so a 60s client cap aborted
#: an agent-driven load long before the server gave up — the outer half of
#: #1832. It must cover the WORST tool in that catalog, not a representative
#: one: derived from the restart shape, this outer client still truncated
#: stack_apply, whose fan-out budget is several times larger.
#: Computed from the same shape ``hal0.mcp.admin`` budgets its widest tool
#: (stack_apply) with. It is NOT imported from that table: hal0.mcp.admin
#: imports this module's package, so reaching into it here is a circular
#: import that silently breaks MCP mounting. ``test_hal0_admin_mcp_timeout_
#: covers_the_widest_bridge_tool`` pins the two against drift.
_HAL0_ADMIN_MCP_TIMEOUT_S = (
    int(slot_lifecycle_timeout_s(loads=1, unloads=1, slots=STACK_APPLY_SLOT_ALLOWANCE)) + 1
)

# Canonical last-run-report location. Lives outside $HERMES_HOME — Hermes owns
# its own tree, and the report must survive a `hermes reset`. This is no longer
# a resumable checkpoint (the linear installer has none), just a snapshot of the
# most recent run for `hal0 agent status` to render.
_DEFAULT_STATE_ROOT = Path("/var/lib/hal0/state/agents/hermes")
_STATE_FILE_NAME = "provision.json"


class PhaseStatus(StrEnum):
    """Per-step outcome.

    ``ok``   — step completed cleanly.
    ``warn`` — step completed but recorded non-fatal failures the operator
               should see (e.g. smoke_tests with one or more failed probes).
               Does NOT fail the overall install (:attr:`InstallReport.ok`
               only looks at ``fail``) — a warn phase converged, it just has
               something worth surfacing (#1793).
    ``skip`` — step didn't apply for this env (e.g. voice_wire with no slots).
    ``fail`` — step ran and failed.

    String-valued so JSON round-trips cleanly without a custom encoder.
    """

    OK = "ok"
    WARN = "warn"
    SKIP = "skip"
    FAIL = "fail"


@dataclass
class PhaseResult:
    """The return of one install-step body.

    ``details`` is a free-form dict the step stashes; ``install_hermes`` reads
    ``details["changed"]`` for the convergence signal and folds the rest into
    the :class:`InstallReport` / last-run report.
    """

    status: PhaseStatus
    details: dict[str, Any] = field(default_factory=dict)
    hash: str | None = None
    reason: str | None = None


@dataclass
class BootstrapState:
    """The resolved install target: where the venv + HERMES_HOME live + agent id.

    Formerly the in-memory mirror of the (retired) ``provision.json`` checkpoint;
    now a plain config holder threaded through the step bodies. Kept importable
    (``BootstrapState().agent_id``) for the CLI's memory-uninstall path.
    """

    hermes_home: str = "/var/lib/hal0/.hermes"
    venv: str = "/var/lib/hal0/venvs/hermes"
    agent_id: str = "hermes"
    #: The terminal decision config_write APPLIED this run (env, marker, config,
    #: default), so later phases gate profiles on it rather than on a marker a
    #: non-root run may have failed to replace (#2878).
    terminal_enabled: bool | None = None
    #: The Hermes model the operator picked, kept by config_write (#3309); the
    #: smoke probes read it so a kept pick is not reported as drift.
    operator_model_kept: str | None = None


def _utcnow() -> str:
    return datetime.datetime.now(tz=datetime.UTC).isoformat().replace("+00:00", "Z")


def content_hash(*pieces: str | bytes) -> str:
    """Stable content hash steps use to detect "inputs unchanged".

    Steps that produce on-disk outputs (config.yaml, HERMES.md) hash the rendered
    content; a re-run computes the hash again and skips the write on a match.
    """
    h = hashlib.sha256()
    for piece in pieces:
        if isinstance(piece, str):
            piece = piece.encode("utf-8")
        h.update(piece)
    return h.hexdigest()


# ── Install-step implementations ─────────────────────────────────────────────
#
# Each step body has signature ``(ctx: _StepCtx) -> PhaseResult`` and converges
# one slice of host state. :func:`install_hermes` (bottom of file) runs them in
# order and folds each ``PhaseResult`` into an :class:`InstallReport`.


# Pinned constants — keep these in sync with installer/agents/hermes/
# requirements.txt and the wrapper script. The constants are exposed
# at module scope so tests can monkey-patch them onto a tmp path.
# The Hermes venv runs on exactly one Python minor, chosen per vetted ref
# (ADR-0032 decision 9, ADR-0034 amendment): the newest minor in
# SUPPORTED_HERMES_MINORS that the ref's ``requires-python`` admits. From
# v0.21.6 every core hermes-agent dependency carries a
# `python_version >= '3.14'` marker, so those refs need 3.14; 3ef6bbd2 caps
# ``requires-python`` below 3.14 and stays on 3.12, under its own lock.
# PYTHON_MIN/PYTHON_MAX_EXCLUSIVE bracket the newest supported minor (the
# default target for a ref hal0 has no record of).
PYTHON_MIN = (3, 14)
PYTHON_MAX_EXCLUSIVE = (3, 15)

#: Minors hal0 can build the Hermes venv on, newest first.
SUPPORTED_HERMES_MINORS: tuple[str, ...] = ("3.14", "3.12")

MIN_FREE_GIB = 4
DAEMON_HEALTH_URL = "http://127.0.0.1:8080/api/health"
WRAPPER_INSTALL_PATH = Path("/usr/local/bin/hal0-hermes")
# Canonical CLI entry point on PATH (locked decision #3). The thin
# ``hermes`` wrapper injects HAL0_AGENT_ID and execs the venv hermes
# WITHOUT pinning HERMES_HOME (the hermes default ~/.hermes resolves to
# /var/lib/hal0/.hermes for the hal0 user). ``hal0-hermes`` stays as a
# back-compat symlink to this.
HERMES_CLI_INSTALL_PATH = Path("/usr/local/bin/hermes")


def _resolve_installer_root(*, module_file: Path | None = None, prefix: str | None = None) -> Path:
    """Locate the tree that contains ``installer/agents`` for both layouts.

    **Dev / editable:** the repo root is an ancestor of this module
    (``…/src/hal0/agents/hermes_provision.py`` → repo root at
    ``parents[3]``), and the top-level ``installer/`` lives there.

    **Prod / non-editable FHS install:** ``install.sh`` pip-installs hal0
    non-editable, so the hal0 package is a *copy* under the venv's
    site-packages and ``parents[3]`` lands inside the venv
    (``…/venv/lib/pythonX.Y``) — where the top-level ``installer/`` is
    absent (it is NOT shipped in the wheel). The versioned source tree
    that ``install.sh`` lays down sits next to the venv:
    ``…/hal0/venv`` (``sys.prefix``) ↔ ``…/hal0/current/installer``.

    We probe candidates in order and return the first that actually
    holds ``installer/agents``; falling back to the editable heuristic so
    a downstream "file missing" error names a concrete path rather than
    crashing here. ``module_file`` / ``prefix`` are injectable for tests.
    """
    mod = (module_file or Path(__file__)).resolve()
    pfx = Path(prefix if prefix is not None else sys.prefix)
    candidates = [
        mod.parents[3],  # editable repo root
        pfx.parent / "current",  # FHS: …/hal0/current (symlink)
        pfx.parent,  # FHS without the `current` symlink
    ]
    for cand in candidates:
        if (cand / "installer" / "agents").is_dir():
            return cand
    return candidates[0]


REPO_ROOT_FOR_INSTALLER = _resolve_installer_root()

# ── Install artifacts (issue #432) ───────────────────────────────────────────
#
# ``hal0 agent reprovision hermes`` is a separate install path from
# ``AgentManager.install``; the provision pipeline writes data/state but
# never wrote the two artifacts downstream components key off, each of
# which falsely assumed "some other step writes it":
#
#   * the manager seed at /etc/hal0/agents/hermes.toml — without it
#     ``AgentManager._read_record`` short-circuits to ``broken`` before it
#     ever consults driver health;
#   * the driver env file at /etc/hal0/agents/hermes.env — the path the
#     Hermes driver sources (NOT the outbound secrets vault at
#     HERMES_SECRETS_ENV, a different file).
#
# Both constants live at module scope so tests can monkey-patch them
# onto a tmp path, same posture as HERMES_SECRETS_ENV / AGENT_ALLOWLIST_PATH.
# INSTALL_SEED_PATH is the SAME file as AGENT_ALLOWLIST_PATH — the seed
# write merges, never clobbers, any operator ``[mcp.servers.*]`` blocks.
INSTALL_SEED_PATH = Path("/etc/hal0/agents/hermes.toml")
DRIVER_ENV_PATH = Path("/etc/hal0/agents/hermes.env")

#: Comment lines that open :data:`DRIVER_ENV_PATH`. hal0 rewrites the whole
#: file on every reprovision and OAuth connect/disconnect, so an operator line
#: added here is lost (#2373); overrides go in a systemd drop-in instead.
#:
#: systemd lets ``EnvironmentFile=`` beat ``Environment=``, so a plain
#: ``Environment=`` in the drop-in only wins for keys this file does not set.
#: A key this file does set needs a *later* operator-owned ``EnvironmentFile=``.
DRIVER_ENV_HEADER: tuple[str, ...] = (
    "# hal0 — Hermes-Agent env (managed by hal0; do not edit — it is rewritten on reprovision)",
    "# Overrides: `systemctl edit hal0-agent@hermes`, then add Environment=KEY=value under [Service] (keys not set below)",
    "# To override a key set below, EnvironmentFile= beats Environment=: add EnvironmentFile=-/etc/hal0/agents/hermes.override.env under [Service] and put KEY=value in that file",
)


# ── Phase A: preflight ──────────────────────────────────────────────────────


def _http_get(url: str, *, timeout: float = 3.0) -> int:
    """Cheap stdlib reachability check — returns HTTP status or 0 on error.

    Used by preflight to confirm the hal0 daemon is up before we start
    spawning subprocesses. Stdlib-only (no requests / httpx) keeps the
    bootstrap importable on minimal install paths.
    """
    from urllib.error import URLError
    from urllib.request import Request

    from hal0.service_identity import open_url

    try:
        req = Request(url, headers={"Accept": "application/json"})
        with open_url(req, timeout=timeout) as resp:
            return int(resp.status)
    except (URLError, OSError, TimeoutError):
        return 0


def _release_link_target(target: Path, release_root: Path) -> Path | None:
    """Where the release-layout venv link at ``target`` really points.

    Only the known link qualifies: ``target`` is a symlink whose fully
    resolved destination is a directory inside ``release_root``. Anything
    else (a link pointing elsewhere, dangling, to a file, looping) answers
    ``None`` and keeps the no-follow refusal (#4214).
    """
    try:
        if not target.is_symlink():
            return None
        resolved = Path(os.path.realpath(target, strict=True))
        root = Path(os.path.realpath(release_root, strict=True))
    except (OSError, RuntimeError, ValueError):
        return None
    if resolved == root or root not in resolved.parents or not resolved.is_dir():
        return None
    return resolved


def _not_writable_hint(var_lib: Path) -> str:
    """The fix to suggest when preflight finds an unwritable path."""
    if os.geteuid() == 0:
        return f"run `sudo install -d -o hal0 -g hal0 -m 0755 {var_lib}`"
    try:
        import pwd

        if pwd.getpwnam("hal0").pw_uid == os.geteuid():
            return f"fix the ownership of {var_lib} so the hal0 account can write there"
    except (ImportError, KeyError):
        pass
    return "re-run as root: `sudo hal0 agent install hermes`"


def path_is_writable(target: str | Path, *, release_root: str | Path | None = None) -> bool:
    """Whether we can actually create a file at (or under) ``target``.

    Walks up to ``target``'s nearest existing ancestor — the directory the
    bootstrap will start creating things in — and attempts a real
    ``touch``/``unlink`` there. We probe rather than calling
    :func:`os.access` because ``os.access`` reports stale answers under
    SELinux, POSIX ACLs and NFS root-squash, and because it can't see that an
    *existing* root-owned ``$HERMES_HOME`` (created by the root daemon before
    ``agent install`` runs) is unwritable to a non-root installer — exactly
    the case that detonated several phases deep on a Fedora install.
    """
    anchor = Path(target)
    if release_root is not None:
        # The release-layout venv link: probe what it points at, inside the
        # release tree only. The probe itself still opens with no-follow.
        resolved = _release_link_target(anchor, Path(release_root))
        if resolved is not None:
            anchor = resolved
    while not agent_files.lexists(anchor):
        parent = anchor.parent
        if parent == anchor:  # reached the filesystem root with nothing existing
            return False
        anchor = parent
    # The probe is a random name created O_EXCL|O_NOFOLLOW relative to the
    # directory's descriptor and removed the same way: no link is followed.
    probe = f".hal0-writeprobe-{secrets.token_hex(8)}"
    try:
        dfd = nofollow.open_dir(anchor)
    except OSError:
        return False
    try:
        try:
            fd = os.open(
                probe,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=dfd,
            )
        except OSError:
            return False
        os.close(fd)
        with contextlib.suppress(OSError):  # created but cleanup may fail — still writable
            os.unlink(probe, dir_fd=dfd)
        return True
    finally:
        os.close(dfd)


def _phase_preflight(ctx: _StepCtx) -> PhaseResult:
    """Hard-fail when the host can't host Hermes.

    Documented blockers (plan §4):

    * A Python 3.14 the venv can be built on: a system ``python3.14`` that
      links SQLite >= 3.51.3, or the uv that ships in hal0's venv, which
      fetches a managed 3.14 in the install phase (ADR-0034 decision 2).
      Preflight only checks availability; it never downloads.
    * ``hal0`` daemon reachable at ``/api/health`` — agents that can't
      reach hal0 are useless. Catch it now instead of during config_write.
      Probes the OPEN shallow-liveness endpoint (spec-kb1-auth exposure
      allowlist), NOT the admin-scoped ``/api/status`` which 401s even when
      ``auth_enabled`` is false and would fail every provision (#kb1).
    * venv tree + ``$HERMES_HOME`` write-probed — we create both in later
      phases; a real touch/unlink catches a root-owned ``$HERMES_HOME`` (or
      SELinux/ACL block) that an ``os.access`` check on ``/var/lib/hal0`` misses.
    * ≥ 4 GiB free under ``/var/lib/hal0/`` (:data:`MIN_FREE_GIB`). The
      release layout keeps two releases (a 3.14 venv of ~143 MB plus a
      ~182 MB checkout each, measured at v0.22.2), the blobless bare mirror
      (~200 MB at 3ef6bbd2, more as later pins add blobs) and the uv cache
      (~143 MB), and a build adds a third release before the prune: about
      1.5 GB at peak with a managed interpreter. The v0.22.2 dashboard build
      adds upstream's pinned Node v26.7.0 under ``hermes/tools`` (shared by
      every release; 364 MB measured on a test box) and the
      build's ``node_modules`` in each release checkout. 4 GiB still leaves
      room for those, the memory cache and HERMES_HOME.
    """
    state = ctx.state
    failures: list[str] = []
    details: dict[str, Any] = {}

    py_version = sys.version_info[:3]
    details["python_version"] = ".".join(str(p) for p in py_version)
    # What matters is the VENV interpreter, not the running one — resolve it
    # the same way the install phase will, so a host with no usable 3.14 and
    # no uv fails here with a real explanation instead of deep in the build.
    minor = pinned_target_minor()
    details["target_minor"] = minor
    # uv-managed comes first (ADR-0034 decision 2): uv being available is
    # enough, since preflight only checks availability and never downloads.
    # Without uv, a qualifying system python<minor> must exist.
    uv = _uv_available()
    details["uv_python_fallback"] = uv is not None
    venv_python = None if uv is not None else _resolve_supported_python(minor=minor)
    details["venv_python"] = venv_python
    if uv is None and venv_python is None:
        failures.append(_python_range_error(minor))

    rc = ctx.io.http_get(DAEMON_HEALTH_URL)
    details["daemon_http_status"] = rc
    if rc != 200:
        failures.append(
            f"hal0 daemon unreachable at {DAEMON_HEALTH_URL} (status={rc or 'no-response'}) "
            "— run `systemctl start hal0`",
        )

    var_lib = Path(state.venv).parent.parent  # /var/lib/hal0/
    details["var_lib_path"] = str(var_lib)

    # Write-probe the ACTUAL targets — the venv tree and $HERMES_HOME — not
    # just os.access() on /var/lib/hal0. A root-owned $HERMES_HOME created by
    # the (root) daemon before `agent install` sails past a var_lib-only check,
    # then env_probe detonates with a raw EACCES several phases deep (observed
    # on Fedora: hermes provisioned as a non-root login user against root-owned
    # /var/lib/hal0). os.access() also lies under SELinux / ACLs / NFS.
    release_root = release_root_for(Path(state.venv))
    blocked = sorted(
        str(p)
        for p in (Path(state.venv), release_root, Path(state.hermes_home))
        if not path_is_writable(p, release_root=release_root)
    )
    details["write_blocked"] = blocked
    if blocked:
        hint = _not_writable_hint(var_lib)
        failures.append(f"not writable: {', '.join(blocked)} — {hint}")
    else:
        # var_lib's nearest existing ancestor (it exists if the probe passed).
        anchor = var_lib
        while not anchor.exists():
            anchor = anchor.parent
        st = os.statvfs(anchor)
        free_gib = st.f_bavail * st.f_frsize / (1024**3)
        details["free_gib"] = round(free_gib, 2)
        if free_gib < MIN_FREE_GIB:
            failures.append(
                f"{var_lib} has {free_gib:.1f} GiB free; need >= {MIN_FREE_GIB} — clear space",
            )

    if failures:
        return PhaseResult(
            status=PhaseStatus.FAIL,
            details=details,
            reason="; ".join(failures),
        )
    return PhaseResult(status=PhaseStatus.OK, details=details)


# ── Phase B: install ────────────────────────────────────────────────────────


def _python_range_error(minor: str | None = None) -> str:
    """Actionable failure text for hosts with no hermes-compatible Python."""
    minor = minor or UV_PYTHON_FALLBACK
    sqlite = ".".join(str(p) for p in SQLITE_MIN)
    return (
        f"no usable Python {minor} was found — the Hermes venv for this ref is built "
        f"on exactly {minor}. Let the uv that ships in hal0's venv fetch a managed "
        f"Python {minor} under {UV_PYTHON_INSTALL_DIR} (needs the network; reinstall "
        f"hal0 if its venv has no uv), or install a python{minor} that links SQLite "
        f">= {sqlite}"
    )


#: The newest supported minor: the target for a ref hal0 has no
#: ``requires-python`` record of, and the resolver's default.
#: Keep inside [PYTHON_MIN, PYTHON_MAX_EXCLUSIVE).
UV_PYTHON_FALLBACK = "3.14"

#: Where uv-managed interpreters land. uv's default (~/.local/share/uv) is
#: under /root with mode 0700 when provisioning runs as root — but the hermes
#: venv executes as the ``hal0`` user via a symlinked base interpreter, which
#: would then be unreachable. A world-readable tree under /var/lib/hal0 keeps
#: the interpreter usable by the service and survives root-homedir cleanups.
#: It sits inside the hal0-owned release tree (/var/lib/hal0/hermes/python),
#: not the older /var/lib/hal0/python, which is root-owned on existing hosts
#: and which a build running as hal0 could not write (ADR-0034, decision 2
#: amendment).
UV_PYTHON_INSTALL_DIR = HERMES_PYTHON_ROOT

#: The hal0 service state root — the fallback HOME for provisioning subprocesses
#: (see :func:`_hal0_subprocess_env`). install.sh chowns ``.cache``/``.config``
#: under here to hal0, so tools that write dot-dirs land in a hal0-owned tree.
_HAL0_STATE_ROOT = Path("/var/lib/hal0")
#: uv cache home, pinned inside the hal0-owned release tree (never ~/.cache →
#: /root, and not /var/lib/hal0/.cache/uv, which an earlier root-run uv can
#: have left root-owned).
UV_CACHE_DIR = HERMES_UV_CACHE
HERMES_PYTHON_ENV = Path("/etc/hal0/hermes-python.env")


def _validate_hermes_python(
    path: str, *, runner: Any = subprocess, minor: str | None = None
) -> tuple[int, int]:
    """Execute *path* and require exactly the Hermes target minor (default 3.14)."""
    want = minor or UV_PYTHON_FALLBACK
    if not path or not Path(path).is_absolute() or any(c in path for c in "\n\r\\\"';&|$"):
        raise ValueError(f"invalid HAL0_HERMES_PYTHON path: {path!r}")
    try:
        result = runner.run(
            [path, "-c", "import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}')"],
            check=True,
            capture_output=True,
            text=True,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        raise ValueError(f"Hermes Python override is not executable: {path}") from exc
    version = (getattr(result, "stdout", "") or "").strip()
    if version != want:
        raise ValueError(
            f"Hermes Python must be exactly {want}: {path} reports {version or 'unknown'}"
        )
    major, _, mnr = want.partition(".")
    return (int(major), int(mnr))


def _interpreter_sqlite(path: str, *, runner: Any = subprocess) -> tuple[int, ...] | None:
    """The SQLite version ``path`` links (``sqlite3.sqlite_version``), or ``None``."""
    try:
        result = runner.run(
            [path, "-I", "-c", "import sqlite3; print(sqlite3.sqlite_version)"],
            check=True,
            capture_output=True,
            text=True,
        )
    except (subprocess.SubprocessError, OSError):
        return None
    m = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", (getattr(result, "stdout", "") or "").strip())
    return tuple(int(g) for g in m.groups()) if m else None


def _sqlite_ok(path: str, *, runner: Any = subprocess) -> bool:
    """Whether ``path`` links an SQLite Hermes does not work around (>= 3.51.3)."""
    version = _interpreter_sqlite(path, runner=runner)
    return version is not None and version >= SQLITE_MIN


def _read_hermes_python_env(path: Path = HERMES_PYTHON_ENV) -> str | None:
    """Read the persisted single-variable Hermes interpreter contract."""
    if not path.exists():
        return None
    lines = path.read_text(encoding="utf-8").splitlines()
    values = [
        line.removeprefix("HAL0_HERMES_PYTHON=")
        for line in lines
        if line.startswith("HAL0_HERMES_PYTHON=")
    ]
    if len(lines) != 1 or len(values) != 1 or not values[0]:
        raise ValueError(f"invalid Hermes Python environment file: {path}")
    return values[0]


def _persist_hermes_python(
    path: str,
    env_path: Path = HERMES_PYTHON_ENV,
    *,
    runner: Any = subprocess,
    minor: str | None = None,
) -> None:
    """Atomically persist a validated Hermes interpreter path."""
    _validate_hermes_python(path, runner=runner, minor=minor)
    content = f"HAL0_HERMES_PYTHON={path}\n"
    # The root prelude writes this into /etc/hal0, which the hal0 account owns
    # (#2975): no pathname step, and no predictable temp name.
    with contextlib.suppress(nofollow.UnsafePathError, UnicodeDecodeError):
        if nofollow.read_text(env_path) == content:
            return
    nofollow.write_file(env_path, content, mode=0o644)


def _check_configured_hermes_python(
    environ: Mapping[str, str],
    env_path: Path,
    *,
    runner: Any,
    minor: str | None = None,
) -> tuple[str | None, str, tuple[str, str, str] | None]:
    """Look up an operator or persisted ``HAL0_HERMES_PYTHON`` and validate it.

    Returns ``(value, source, discard)``. ``value`` is the validated path, or
    ``None`` when nothing is configured or the configured value is unusable.
    ``discard`` is ``(source, value, reason)`` for an unusable value, covering a
    bad environment value, a bad persisted value, and a file the parser rejects
    (ADR-0032 decision 9: discarded with a warning, never refused).
    """
    source = "environment"
    candidate = environ.get("HAL0_HERMES_PYTHON")
    if candidate is None:
        source = "persisted"
        try:
            candidate = _read_hermes_python_env(env_path)
        except (ValueError, OSError, UnicodeDecodeError) as exc:
            try:
                raw = env_path.read_text(encoding="utf-8", errors="replace")[:200]
            except OSError:
                raw = ""
            return None, source, (source, repr(raw), str(exc))
    if candidate is None:
        return None, source, None
    try:
        _validate_hermes_python(candidate, runner=runner, minor=minor)
    except ValueError as exc:
        return None, source, (source, candidate, str(exc))
    if not _sqlite_ok(candidate, runner=runner):
        # ADR-0034 decision 2: an override is still honoured, but Hermes will
        # force DELETE journal mode and warn for every database it opens.
        log.warning(
            "hermes-python-old-sqlite",
            source=source,
            path=candidate,
            sqlite=".".join(map(str, _interpreter_sqlite(candidate, runner=runner) or ())) or None,
            minimum=".".join(map(str, SQLITE_MIN)),
        )
    return candidate, source, None


def _adopt_reprobed_hermes_python(
    chosen: str | None,
    discard: tuple[str, str, str],
    *,
    environ: Any,
    env_path: Path,
    runner: Any,
    minor: str | None = None,
) -> None:
    """Warn about a discarded value and pin the re-probed interpreter.

    Sets ``HAL0_HERMES_PYTHON`` in *environ* so later calls in the same process
    agree, and persists it when the file is writable. An unwritable file (the
    ``hal0`` user against a root-owned ``/etc/hal0``) is left alone: the
    re-probed interpreter serves this build only.
    """
    source, value, reason = discard
    log.warning(
        "hermes-python-discarded",
        source=source,
        value=value,
        reason=reason,
        chosen=chosen,
    )
    if chosen is None:
        return
    try:
        _persist_hermes_python(chosen, env_path, runner=runner, minor=minor)
    except OSError as exc:
        environ["HAL0_HERMES_PYTHON"] = chosen
        log.info(
            "hermes-python-persist-skipped",
            path=str(env_path),
            chosen=chosen,
            error=str(exc),
        )
        return
    except ValueError as exc:
        log.info("hermes-python-persist-skipped", path=str(env_path), chosen=chosen, error=str(exc))
        return
    environ["HAL0_HERMES_PYTHON"] = chosen
    log.info("hermes-python-persisted", path=str(env_path), chosen=chosen)


def _probe_hermes_python(
    prober: Callable[[str], str | None],
    runner: Any,
    *,
    fallback_bin: Path | None,
    minor: str,
) -> tuple[str | None, str]:
    """ADR-0034 decision 2 order after an override: uv-managed, then a system
    ``python<minor>`` that links SQLite >= 3.51.3. Returns ``(path, source)``.
    """
    found = _provision_python_via_uv(prober, runner, fallback_bin=fallback_bin, minor=minor)
    if found is not None:
        return found, "uv-managed"
    found = _resolve_supported_python(prober, runner=runner, minor=minor)
    return found, "system"


def resolve_hermes_python(
    *,
    env: dict[str, str] | None = None,
    env_path: Path = HERMES_PYTHON_ENV,
    prober: Callable[[str], str | None] = shutil.which,
    runner: Any = subprocess,
    fallback_bin: Path | None = None,
    minor: str | None = None,
) -> str:
    """Resolve the Hermes interpreter for ``minor`` (default 3.14), or raise.

    Order (ADR-0034 decision 2): a valid ``HAL0_HERMES_PYTHON`` override
    (environment, then the persisted file; one that links an old SQLite is
    used with a warning); then a uv-managed CPython under
    ``UV_PYTHON_INSTALL_DIR``; then a system ``python<minor>`` that links
    SQLite >= 3.51.3. hal0's own venv interpreter is never used. A configured
    value that fails validation is discarded with a warning and the
    interpreter re-probed; the new value is persisted when *env_path* is
    writable. ``fallback_bin`` passes through to :func:`_provision_python_via_uv`.
    """
    minor = minor or UV_PYTHON_FALLBACK
    environ = os.environ if env is None else env
    candidate, source, discard = _check_configured_hermes_python(
        environ, env_path, runner=runner, minor=minor
    )
    if candidate is None:
        candidate, source = _probe_hermes_python(
            prober, runner, fallback_bin=fallback_bin, minor=minor
        )
        if candidate is None:
            if discard is not None:
                _adopt_reprobed_hermes_python(
                    None, discard, environ=environ, env_path=env_path, runner=runner, minor=minor
                )
            raise RuntimeError(_python_range_error(minor))
        _validate_hermes_python(candidate, runner=runner, minor=minor)
        if discard is not None:
            _adopt_reprobed_hermes_python(
                candidate, discard, environ=environ, env_path=env_path, runner=runner, minor=minor
            )
    log.info("hermes-python-resolved", source=source, path=candidate, version=minor)
    return candidate


def _hal0_service_home() -> str:
    """The hal0 service account's home dir, for subprocess HOME sanitization.

    Provisioning runs as the ``hal0`` service user (the CLI drops privileges
    before this module runs), but the *inherited* environment can still carry
    the root caller's ``HOME=/root`` (O15): the drop-to-hal0 seam sets HOME, yet
    a caller that bypasses it — or a stale env — leaves ``HOME`` pointing at
    root's 0700 home. uv/pip then reach into ``/root`` (``uv.toml`` /
    ``.cache``) and fail with ``Permission denied`` as hal0. Resolve the real
    hal0 home from passwd, falling back to the state root.
    """
    try:
        home = pwd.getpwnam("hal0").pw_dir
    except (KeyError, OSError):
        home = None
    return home or str(_HAL0_STATE_ROOT)


def _hal0_subprocess_env(**overrides: str) -> dict[str, str]:
    """os.environ with HOME pinned to the hal0 home + caller ``overrides`` (O15).

    Every provisioning subprocess spawned *after* the drop to hal0 (uv, venv,
    pip, hermes-cli) inherits this so a leaked ``HOME=/root`` can never send a
    tool reaching for ``~/uv.toml`` / ``~/.cache`` into root's unwritable home.
    HOME is forced (not defaulted) precisely because the leak is that HOME is
    already set to the wrong value.
    """
    env = {**os.environ, "HOME": _hal0_service_home()}
    env.update(overrides)
    return env


def _uv_available(
    prober: Callable[[str], str | None] = shutil.which,
    *,
    fallback_bin: Path | None = None,
) -> str | None:
    """The uv shipped in hal0's own venv, then uv on PATH (ADR-0034 decision 2).

    uv is a pinned dependency of hal0 (``pyproject.toml``), so every hal0
    install and every ``hal0 update`` puts it next to the running interpreter:
    ``Path(sys.executable).parent / "uv"``. That location is checked first, so
    a privilege drop that carries a deficient PATH (#2124) cannot hide it.
    ``fallback_bin`` overrides that location (tests point it at a path that
    does not exist to simulate a uv-less venv). ``prober`` is the PATH lookup
    for a dev checkout running from a venv without uv.
    """
    sibling = fallback_bin if fallback_bin is not None else Path(sys.executable).parent / "uv"
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return str(sibling)
    return prober("uv")


def _provision_python_via_uv(
    prober: Callable[[str], str | None] = shutil.which,
    runner: Any = subprocess,
    *,
    fallback_bin: Path | None = None,
    minor: str | None = None,
) -> str | None:
    """Fetch a uv-managed Python as the last resort (#1250).

    ``uv python install`` is idempotent (a no-op when the version is already
    present), and ``uv python find`` returns a stable path under
    ``UV_PYTHON_INSTALL_DIR`` — so repeat runs and ``--repair`` deterministically
    reuse the interpreter from the first provisioning instead of hunting anew.
    Returns ``None`` when uv is absent or the fetch fails (offline) — callers
    fall through to the actionable range error. ``fallback_bin`` passes
    through to :func:`_uv_available` (see there).
    """
    minor = minor or UV_PYTHON_FALLBACK
    uv = _uv_available(prober, fallback_bin=fallback_bin)
    if uv is None:
        return None
    # Pin HOME and uv's cache to hal0-owned paths (O15) so uv never reaches into
    # /root. HOME is not what made uv open /root/uv.toml, though: uv discovers
    # uv.toml from its *cwd* upward (#2883). The hal0 builder child is started
    # with cwd="/" (hermes_release._ensure_as_hal0) so that discovery is safe.
    env = _hal0_subprocess_env(
        UV_PYTHON_INSTALL_DIR=str(UV_PYTHON_INSTALL_DIR),
        UV_CACHE_DIR=str(UV_CACHE_DIR),
    )
    # Create the install dir world-traversable BEFORE uv writes into it.
    # uv inherits root's umask, so on a restrictive-umask host (e.g. 077) the
    # tree lands 0700 and the hal0 service user can't traverse to the symlinked
    # base interpreter — silently reproducing the very "gateway venv python
    # won't start" failure this /var/lib/hal0 move was meant to fix. chmod the
    # leaf to 0o2775 (setgid, world-traversable) to guarantee traversal; idempotent under --repair, and
    # mirrors the other hal0-reachable dirs (gateway drop-in .chmod(0o755)).
    # Best-effort: a perms hiccup (e.g. unprivileged
    # caller) must not abort an otherwise-working provision, so log and
    # continue rather than fall through to the None/range-error path.
    try:
        # setgid hal0 group, traversable by everyone: the same 2775 the perms
        # table (hal0.install.perms) declares for this directory. By descriptor
        # (#2975): the dir sits in hal0-owned /var/lib/hal0, so a root caller
        # must not mkdir or chmod through a link swapped in on the way.
        os.close(nofollow.open_dir(UV_PYTHON_INSTALL_DIR, create=True))
        nofollow.chmod(UV_PYTHON_INSTALL_DIR, 0o2775)
    except OSError as exc:
        log.warning(
            "uv-install-dir-perms-failed",
            path=str(UV_PYTHON_INSTALL_DIR),
            error=str(exc),
        )
    try:
        runner.run(  # nosec B603 — argv is a constant uv invocation
            # --no-bin: no python3.14 link in ~/.local/bin. hal0's HOME is
            # /var/lib/hal0, where that dir may not be writable, and nothing
            # needs the interpreter on PATH.
            # --managed-python: never "install" by finding a system Python.
            [uv, "python", "install", minor, "--managed-python", "--no-bin"],
            check=True,
            env=env,
        )
        found = runner.run(  # nosec B603
            [uv, "python", "find", minor, "--managed-python"],
            check=True,
            env=env,
            capture_output=True,
            text=True,
        )
    except (subprocess.SubprocessError, OSError):
        return None
    path = (getattr(found, "stdout", "") or "").strip()
    if not path:
        return None
    if not _sqlite_ok(path, runner=runner):
        # A managed CPython links a current SQLite; one that does not is not
        # what ADR-0034 decision 2 asked for, so the caller falls through.
        log.warning("hermes-python-uv-old-sqlite", path=path)
        return None
    return path


def _ensure_supported_python(
    prober: Callable[[str], str | None] = shutil.which,
    *,
    runner: Any = subprocess,
    fallback_bin: Path | None = None,
    env_path: Path | None = None,
    minor: str | None = None,
) -> str | None:
    """Resolve the Hermes interpreter for ``minor`` (default 3.14), or ``None``.

    Same order as :func:`resolve_hermes_python`: a valid override, then a
    uv-managed CPython, then a system ``python<minor>`` that links SQLite
    >= 3.51.3. A value that fails validation is discarded with a warning and
    the re-probed one persisted when the file is writable.
    """
    minor = minor or UV_PYTHON_FALLBACK
    env_path = HERMES_PYTHON_ENV if env_path is None else env_path
    configured, _source, discard = _check_configured_hermes_python(
        os.environ, env_path, runner=runner, minor=minor
    )
    if configured is not None:
        return configured
    found, _source = _probe_hermes_python(prober, runner, fallback_bin=fallback_bin, minor=minor)
    if discard is not None:
        _adopt_reprobed_hermes_python(
            found, discard, environ=os.environ, env_path=env_path, runner=runner, minor=minor
        )
    return found


def _resolve_supported_python(
    prober: Callable[[str], str | None] = shutil.which,
    *,
    runner: Any = subprocess,
    minor: str | None = None,
) -> str | None:
    """A system ``python<minor>`` Hermes can use as is (SQLite >= 3.51.3), or ``None``.

    The last fallback after a uv-managed interpreter (ADR-0034 decision 2).
    hal0's own running interpreter is never considered: that would couple the
    Hermes venv to hal0's venv.
    """
    minor = minor or UV_PYTHON_FALLBACK
    explicit = prober(f"python{minor}")
    if explicit and _sqlite_ok(explicit, runner=runner):
        return explicit
    return None


def _venv_python(venv: Path) -> Path:
    return venv / "bin" / "python"


#: Default managed-venv + requirements + HERMES_HOME. Mirrors the
#: BootstrapState defaults. The venv path is a symlink through the release
#: layout once a host has migrated (``hal0.agents.hermes_layout``).
HERMES_VENV_DEFAULT = HERMES_VENV_PATH
HERMES_HOME_DEFAULT = HERMES_HOME_PATH
HERMES_REQUIREMENTS = (
    REPO_ROOT_FOR_INSTALLER / "installer" / "agents" / "hermes" / "requirements.txt"
)


# ── Vetted Hermes production refs (compatibility allowlist) ──────────────────
#
# Production bundles pin hermes-agent to a REVIEWED upstream commit/tag — not a
# moving branch or an open version range (design doc §"Compatibility posture" +
# docs/rework/hermes-official-integration-research.md). A git ref carries no PEP
# 440 version, so the broken-build floor guard (#1247: hermes-agent 0.15.2's
# wheel imports ``hermes_cli.dashboard_auth``, a module it never ships) cannot
# reason about a pin numerically. A pinned ref is therefore acceptable ONLY when
# it is in this reviewed allowlist — an unreviewed VCS pin is rejected exactly
# like a broken published version. Lifting the pin to a new upstream ref means
# adding it here AND refreshing the contract fixtures under
# ``tests/fixtures/hermes/contracts/`` +
# ``tests/agents/hermes/test_contract_compatibility.py``.
# v0.23.3 (``caafe538``) is the pin; v0.22.4 (``4d043038``) and v0.22.2
# (``d923a5eb``, ADR-0034 decision 8) stay vetted so a flip-back to the previous
# release and a box still on one of them keep building. A pre-release tag
# (``rc.*`` / ``+canary.*``) is never vetted.
VETTED_HERMES_REFS: frozenset[str] = frozenset(
    {
        "caafe5389ae585ef77387a962aee05b1bcf17029",
        "4d04303818b61bf3aa09278af48356315515965b",
        "d923a5eb487a17c0a68801bba9ef0f56c81040a8",
    }
)

#: The upstream release each vetted ref is, for ordering two vetted refs.
#: ``hal0 update component hermes --target`` refuses to build an older one over a
#: newer one's ``state.db``: upstream's own ``hermes update`` refuses that
#: downgrade, and hal0's release switch snapshots only ``config.yaml``, so the
#: persisted gateway runtime state (session guards, policy receipts) would run
#: under a release that predates it (upstream #140060; manual rollback is
#: deferred to #2805). v0.23.3 moves ``state.db`` to schema 33 and
#: ``config.yaml`` to ``_config_version`` 54, and neither stamp ever goes back
#: (``persistence/sqlite/_schema_ddl.py:74``, ``hermes_cli/config_defaults.py:2666``
#: at ``caafe538``). The automatic flip-back after a failed activation is
#: not a build and is unaffected.
VETTED_HERMES_VERSIONS: dict[str, tuple[int, int, int]] = {
    "caafe5389ae585ef77387a962aee05b1bcf17029": (0, 23, 3),
    "4d04303818b61bf3aa09278af48356315515965b": (0, 22, 4),
    "d923a5eb487a17c0a68801bba9ef0f56c81040a8": (0, 22, 2),
}

#: The ``requires-python`` each vetted ref declares in its pyproject.toml,
#: recorded at review time so the target minor is known before a checkout
#: exists (the build trigger, the root prelude). The build re-reads it from
#: the checkout and fails on a mismatch.
VETTED_HERMES_REQUIRES_PYTHON: dict[str, str] = {
    # NousResearch/hermes-agent caafe538 (v0.23.3), pyproject.toml:15.
    "caafe5389ae585ef77387a962aee05b1bcf17029": ">=3.11,<3.15",
    # NousResearch/hermes-agent 4d043038 (v0.22.4), pyproject.toml:15.
    "4d04303818b61bf3aa09278af48356315515965b": ">=3.11,<3.15",
    # NousResearch/hermes-agent d923a5eb (v0.22.2), pyproject.toml:15.
    "d923a5eb487a17c0a68801bba9ef0f56c81040a8": ">=3.11,<3.15",
}


def hermes_target_minor(ref: str | None, requires_python: str | None = None) -> str:
    """The newest supported minor ``ref``'s ``requires-python`` admits.

    ``requires_python`` (read from a checkout) wins over the vetted record. A
    ref with neither targets :data:`UV_PYTHON_FALLBACK`. Raises ``ValueError``
    when the spec admits no supported minor.
    """
    from packaging.specifiers import InvalidSpecifier, SpecifierSet

    spec = requires_python or (VETTED_HERMES_REQUIRES_PYTHON.get(ref) if ref else None)
    if not spec:
        return UV_PYTHON_FALLBACK
    try:
        specifier = SpecifierSet(spec)
    except InvalidSpecifier as exc:
        raise ValueError(f"unparsable requires-python {spec!r}") from exc
    for minor in SUPPORTED_HERMES_MINORS:
        if specifier.contains(f"{minor}.0", prereleases=True):
            return minor
    raise ValueError(
        f"requires-python {spec!r} admits none of {', '.join(SUPPORTED_HERMES_MINORS)}"
    )


def pinned_target_minor() -> str:
    """The target minor of the pinned ref in requirements.txt."""
    try:
        ref = hermes_pinned_ref(_hermes_requirement_line(HERMES_REQUIREMENTS.read_text()))
    except (OSError, ValueError):
        ref = None
    try:
        return hermes_target_minor(ref)
    except ValueError:
        return UV_PYTHON_FALLBACK


_HERMES_FLOOR_RE = re.compile(r">=\s*(\d+)\.(\d+)\.(\d+)")
_HERMES_GIT_REF_RE = re.compile(r"git\+https?://\S+?@([0-9A-Za-z._+-]+)")
_HERMES_SHA_RE = re.compile(r"[0-9a-f]{40}")


def _hermes_requirement_line(text: str) -> str:
    """The single active ``hermes-agent`` requirement line (comments skipped)."""
    for raw in text.splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and line.startswith("hermes-agent"):
            return line
    raise ValueError("no hermes-agent requirement line found")


def hermes_requirement_floor(line: str) -> tuple[int, int, int] | None:
    """The ``>=X.Y.Z`` version floor of a requirement line, or ``None``.

    Display only (:func:`_hermes_version_pin`). ``None`` for a git-commit pin.
    """
    m = _HERMES_FLOOR_RE.search(line)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def hermes_pinned_ref(line: str) -> str | None:
    """The git commit/tag a requirement pins to, or ``None`` for a version spec."""
    m = _HERMES_GIT_REF_RE.search(line)
    return m.group(1) if m else None


def hermes_requirement_is_vetted(text: str) -> bool:
    """Whether the shipped requirement pins a commit in :data:`VETTED_HERMES_REFS`.

    The builder checks the pinned commit out of a hal0-owned mirror (ADR-0032
    decision 3), so only a full 40-hex commit that passed the contract
    compatibility review is acceptable. A version floor cannot name a commit
    to check out, and upstream reports its package version as ``0.0.0``, so
    the old ``>= HERMES_MIN_VERSION`` floor path is gone.
    """
    line = _hermes_requirement_line(text)
    ref = hermes_pinned_ref(line)
    return (
        ref is not None and _HERMES_SHA_RE.fullmatch(ref) is not None and ref in VETTED_HERMES_REFS
    )


def _copy_wrapper(wrapper_src: Path, wrapper_dst: Path) -> None:
    """Copy + chmod the wrapper into ``wrapper_dst`` — euid-aware (§7.4).

    ``/usr/local/bin/hermes`` is root-only install infra. On a system install
    ``install.sh``'s root prelude lays it down BEFORE dropping the provisioner to
    the hal0 user, so root (euid==0) installs it here directly; a non-root (hal0)
    caller finds it already present (prelude-installed) and skips — it cannot
    write ``/usr/local/bin``. A plain overwrite (no foreign backup — the
    adopt/capture path is retired).
    """
    if os.geteuid() != 0:
        if not wrapper_dst.exists():
            log.warning("hermes_provision.wrapper_absent_nonroot", dst=str(wrapper_dst))
        return
    wrapper_dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(wrapper_src, wrapper_dst)
    wrapper_dst.chmod(0o755)


def _install_cli_wrapper(wrapper_src: Path) -> dict[str, Any]:
    """Install the root-only ``/usr/local/bin/hermes`` wrapper (§7.4 split).

    The canonical entry point lives in root-owned ``/usr/local/bin``. When the
    provisioner runs as hal0 (§7.4 drop-to-hal0), install.sh's root prelude has
    already laid it down, so ``_copy_wrapper`` detects non-root and skips.

    Raises ``OSError`` on a genuine root-context write failure so the caller can
    surface a sudo hint.
    """
    _copy_wrapper(wrapper_src, HERMES_CLI_INSTALL_PATH)
    return {"hermes_cli": str(HERMES_CLI_INSTALL_PATH)}


def _copy_plugin_tree(src: Path, dst: Path) -> bool:
    """Mirror a plugin directory; convergent (skips when already identical).

    Returns True iff ``dst`` was (re)written. A byte-identical existing tree is
    left untouched so a converged re-run reports no change.
    """
    if dst.exists() and _dirs_identical(src, dst):
        return False
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst)
    return True


def _dirs_identical(a: Path, b: Path) -> bool:
    """Shallow-recursive content compare of two directory trees."""
    import filecmp

    cmp = filecmp.dircmp(a, b)
    if cmp.left_only or cmp.right_only or cmp.diff_files or cmp.funny_files:
        return False
    return all(_dirs_identical(a / sub, b / sub) for sub in cmp.common_dirs)


def _truthy_env(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on", "y"}


def _print_builder_wait(holder: dict[str, Any]) -> None:
    """CLI callers wait for the builder lock and say who holds it (decision 6)."""
    from hal0.agents.hermes_release import describe_holder

    print(f"waiting for the Hermes builder lock, held by {describe_holder(holder)} …", flush=True)


def _ensure_release(**kwargs: Any) -> Any:
    """Default :attr:`InstallIO.ensure_release`: the real release builder."""
    from hal0.agents.hermes_release import ensure_release

    return ensure_release(**kwargs)


def _mirror_plugins(
    plugin_src_root: Path, hermes_home: Path
) -> tuple[bool, dict[str, Any], PhaseResult | None]:
    """Mirror the shipped plugin trees into ``$HERMES_HOME/plugins``.

    Runs BEFORE the release build (#2884): a failed build returns ``FAIL`` early
    and used to skip the mirror, so a host whose release build kept failing
    never converged its plugin manifests. The order is deliberate: if the
    build fails, the new plugin trees sit next to the old, still-active Hermes
    release (they are small manifests the old release has always loaded; a
    future plugin that needs a newer Hermes pin must gate itself). hal0-memory is the shipped
    MemoryProvider tree; hal0-provider is the model-provider tree (an absent
    source is a skipped-step report line, not a failure).

    Returns ``(changed, details, failure)``; ``failure`` is a ``FAIL`` result.
    """
    plugin_targets = {
        "hal0-memory": hermes_home / "plugins" / "hal0-memory",
        "hal0-provider": hermes_home / "plugins" / "model-providers" / "hal0",
    }
    optional_plugins = {"hal0-provider"}
    changed = False
    plugins_written: list[str] = []
    plugins_skipped: list[str] = []
    for src_name in ("hal0-memory", "hal0-provider"):
        dst = plugin_targets[src_name]
        src = plugin_src_root / src_name
        if not src.exists():
            if src_name not in optional_plugins:
                return (
                    changed,
                    {},
                    PhaseResult(status=PhaseStatus.FAIL, reason=f"plugin source missing at {src}"),
                )
            plugins_skipped.append(f"{src_name}: source dir {src} absent")
            continue
        try:
            if _copy_plugin_tree(src, dst):
                changed = True
            plugins_written.append(str(dst))
        except OSError as exc:
            return (
                changed,
                {},
                PhaseResult(
                    status=PhaseStatus.FAIL,
                    reason=f"plugin copy {src} -> {dst} failed: {exc}",
                ),
            )
    out: dict[str, Any] = {"plugins": plugins_written}
    if plugins_skipped:
        out["plugins_skipped"] = plugins_skipped
    return changed, out, None


def _phase_install(ctx: _StepCtx) -> PhaseResult:
    """Provision the managed Hermes venv + ``/usr/local/bin/hermes`` + plugins.

    The plugin package at ``installer/agents/hermes/plugins/hal0-memory/`` (a
    byte-identical seed mirrored from the canonical ``MemoryProvider`` source
    at ``src/hal0/agents/hermes/plugins/memory_hindsight/`` — the two are
    locked together by ``tests/agents/hermes_plugins/test_seed_parity.py``;
    see ``tests/agents/test_hal0_memory_client.py`` for the provider's own
    contract tests) is copied into ``$HERMES_HOME/plugins/hal0-memory/``. A
    concurrent lane ships
    the ``hal0-provider`` model-provider tree, dir-dropped alongside it into
    ``$HERMES_HOME/plugins/model-providers/hal0/`` — the copy tolerates a missing
    source dir (skipped-step report line) until that lane lands.

    Converges: the release builder (:mod:`hal0.agents.hermes_release`) builds
    only when the binary is missing, under ``--repair``, when the MCP client
    cannot import, or on one of its own triggers (pre-layout venv, live ref or
    interpreter differs from the target). Each plugin tree copy hash-skips
    when already identical. ``details["changed"]`` is the convergence signal.
    """
    state = ctx.state
    details: dict[str, Any] = {}
    changed = False
    venv = Path(state.venv)
    requirements = REPO_ROOT_FOR_INSTALLER / "installer" / "agents" / "hermes" / "requirements.txt"
    hermes_wrapper_src = REPO_ROOT_FOR_INSTALLER / "installer" / "wrappers" / "hermes"
    plugin_src_root = REPO_ROOT_FOR_INSTALLER / "installer" / "agents" / "hermes" / "plugins"
    hermes_home = Path(state.hermes_home)

    if not requirements.is_file():
        return PhaseResult(
            status=PhaseStatus.FAIL,
            reason=f"requirements.txt missing at {requirements}",
        )
    if not hermes_wrapper_src.is_file():
        return PhaseResult(
            status=PhaseStatus.FAIL,
            reason=f"wrapper source missing at {hermes_wrapper_src}",
        )

    # ── root-only CLI infra (§7.4 privilege split) ──────────────────────────
    # /usr/local/bin/hermes lives in root-owned /usr/local/bin and is euid-guarded:
    # root installs it, a hal0-run provisioner finds it prelude-installed + skips.
    try:
        details.update(_install_cli_wrapper(hermes_wrapper_src))
    except OSError as exc:
        return PhaseResult(
            status=PhaseStatus.FAIL,
            reason=f"wrapper install to {HERMES_CLI_INSTALL_PATH} failed: {exc}",
            details=details,
        )

    # ── hal0-owned artifacts (born hal0:hal0 when the provisioner runs as hal0) ─
    hermes_bin = _venv_python(venv).parent / "hermes"
    # #2102: `bin/hermes` existing is not proof the venv is USABLE. A venv that
    # drifted off the vetted pin keeps the binary and loses the `mcp` package
    # (the residual population of #2021), and the old existence gate skipped
    # the install over it — recording `install: ok` immediately before
    # `mcp_wire` hard-failed on the same venv, with no remedy named and plain
    # `reprovision` unable to fix what only `--repair` could. Ask the venv
    # whether it can import the client hermes actually uses (the same
    # assertion `mcp_wire` makes, no URL, no server round-trip) and rebuild it
    # when it cannot. The provisioner already holds both the diagnosis and the
    # cure; this just stops it walking past one to fail on the other.
    reinstall_reason: str | None = None
    if not hermes_bin.exists():
        reinstall_reason = "hermes binary missing"
    elif ctx.repair:
        reinstall_reason = "--repair"
    else:
        try:
            probe = ctx.io.probe_mcp_client(_venv_python(venv), None, agent_id=state.agent_id)
        except Exception as exc:  # a probe that cannot run is not a verdict
            log.warning("hermes_provision.mcp_client_probe_failed", error=str(exc))
            probe = {"ok": True}
        if not probe.get("ok"):
            reinstall_reason = "mcp client import failed"
            details["mcp_client_before_reinstall"] = probe

    # Mirror the plugin trees first (#2884): a release-build FAIL below must not
    # skip them, or a stale manifest survives every update.
    # A copy failure does not skip the build either (neither step may starve the
    # other); the two failures are merged into one FAIL below.
    plug_changed, plug_details, plug_failure = _mirror_plugins(plugin_src_root, hermes_home)
    changed = changed or plug_changed
    details.update(plug_details)
    details["changed"] = changed

    def _fail(reason: str) -> PhaseResult:
        # Keep the mutation record on a failed step (``_step_changed`` reads it).
        details["changed"] = changed
        if plug_failure is not None:
            reason = f"{reason}; {plug_failure.reason}"
        return PhaseResult(status=PhaseStatus.FAIL, reason=reason, details=details)

    # Every build goes through the release builder (ADR-0032 decision 6): it
    # takes the builder lock, applies the layout / ref / interpreter triggers on
    # top of the reasons above, builds a fresh release, activates it with a
    # flip-back on failure, writes the venv.pin stamp and prunes. A host that
    # needs nothing returns ``converged`` without building.
    offline = _truthy_env("HAL0_HERMES_OFFLINE")
    # A `hal0 update component hermes --target` override is what this box runs:
    # a repair or reprovision rebuilds that commit, never the pin over it.
    from hal0.components.hermes_arm import override_build_ref

    override_ref, override_error = override_build_ref()
    if override_error is not None:
        return PhaseResult(status=PhaseStatus.FAIL, reason=override_error, details=details)
    try:
        outcome = ctx.io.ensure_release(
            caller="provision",
            venv=venv,
            requirements=requirements,
            ref=override_ref,
            force=reinstall_reason is not None,
            reason=reinstall_reason,
            wait=True,
            on_wait=_print_builder_wait,
            offline=offline,
            hermes_home=hermes_home,
        )
    except Exception as exc:  # a builder bug must fail the step, not the pipeline
        log.warning("hermes_provision.release_builder_crashed", error=str(exc))
        return _fail(f"hermes release builder crashed: {exc}")
    details["release_status"] = outcome.status
    if reinstall_reason is not None:
        details["venv_reinstalled_reason"] = reinstall_reason
    if outcome.release_id:
        details["release"] = outcome.release_id
    if outcome.warnings:
        details["release_warnings"] = list(outcome.warnings)
    if not outcome.ok:
        reason = outcome.error or outcome.status
        if outcome.remedy:
            reason = f"{reason} — {outcome.remedy}"
        return _fail(f"hermes release {outcome.status}: {reason}")
    changed = changed or outcome.changed
    details["venv"] = str(venv)
    details["hermes_bin"] = str(hermes_bin)
    details["changed"] = changed
    if plug_failure is not None:
        return _fail(plug_failure.reason or "plugin mirror failed")

    # No chown-back (§7.4 F.7): provisioning runs as hal0, so the release tree
    # under /var/lib/hal0/hermes is born hal0:hal0.
    return PhaseResult(status=PhaseStatus.OK, details=details)


# ── Phase D: home_init ──────────────────────────────────────────────────────


#: The ``.hal0-managed`` stamp. Its foreign-home-DETECTION role died with the
#: adopt/capture path, but one contract is still live: the agent manager's
#: uninstall gate (``manager._safe_to_remove_data_dir``) refuses to ``rmtree``
#: a converged home that lacks this marker, so a user's pre-existing
#: ``~/.hermes``-style tree is never nuked. Every hal0 write path into
#: HERMES_HOME must therefore keep stamping it, or uninstall goes inert.
_HAL0_MANAGED_MARKER = ".hal0-managed"


def mark_home_managed_if_owned(hermes_home: Path) -> bool:
    """Ensure ``hermes_home`` exists and stamp it hal0-managed.

    The adopt/capture path is gone (hal0 owns HERMES_HOME by construction), so
    this no longer distinguishes a "foreign" tree — it makes the directory and
    stamps :data:`_HAL0_MANAGED_MARKER` so the manager's uninstall gate keeps
    recognising the home as hal0's to remove. Kept as an importable seam for
    the hal0-api lifespan, which calls it before seeding default personas.
    """
    agent_files.ensure_dir(hermes_home)
    marker = hermes_home / _HAL0_MANAGED_MARKER
    if not agent_files.lexists(marker):
        nofollow.write_file(marker, b"", create_dirs=False)
    return True


def _phase_home_init(ctx: _StepCtx) -> PhaseResult:
    """Make the ``$HERMES_HOME`` layout canonical — ``mkdir`` the standard tree.

    Convergent: ``mkdir(exist_ok=True)`` for each subdir; ``details["changed"]``
    is True only when a directory was actually created.
    """
    hermes_home = Path(ctx.state.hermes_home)

    standard_subdirs = (
        "memories",
        "skills",
        "plugins",
        "plugins/memory",
        "plugins/model-providers",
        "logs",
        "sessions",
        "profiles",
        "mcp-tokens",
        # scratch/: terminal.cwd target (RATIFIED 2026-07-18). Hermes' local
        # terminal backend spawns shells here instead of the read-only,
        # secret-bearing /etc/hal0. Born hal0:hal0 under the setgid state root.
        "scratch",
    )
    created = False
    for sub in standard_subdirs:
        d = hermes_home / sub
        if not agent_files.lexists(d):
            created = True
        agent_files.ensure_dir(d)

    # Stamp the managed marker (uninstall-gate contract — see
    # _HAL0_MANAGED_MARKER). Convergent: only counts as a change once.
    marker = hermes_home / _HAL0_MANAGED_MARKER
    if not agent_files.lexists(marker):
        nofollow.write_file(marker, b"", create_dirs=False)
        created = True

    # No chown-back (§7.4 F.7): the tree is created as hal0 (the CLI drops
    # provisioning to hal0 before this pipeline) under the setgid /var/lib/hal0,
    # so the whole $HERMES_HOME layout is born hal0:hal0.
    return PhaseResult(
        status=PhaseStatus.OK,
        details={"hermes_home": str(hermes_home), "changed": created},
    )


# ── Phase D2: kanban_db_init ─────────────────────────────────────────────────
#
# O20 (docs/rework/r4-stage-validation.md): the Hermes gateway's kanban-board
# WATCHER opens ``$HERMES_HOME/kanban.db`` via a raw sqlite path — never
# through ``hermes_cli.kanban_db.connect()``. ``connect()``'s first-call
# auto-init is the ONLY thing that has ever created the schema, and today that
# only fires when something else on the box touches the kanban DB first. A box
# where nothing does therefore has a watcher that hits ``no such table: tasks`` /
# ``kanban_notify_subs`` every tick. Operator-validated fix (both live boxes):
# calling ``init_db(<kanban.db>)`` creates all the tables and the watcher
# errors go to zero. The watcher is PINNED UPSTREAM Hermes
# (:data:`VETTED_HERMES_REFS`) and cannot be patched here — the fix is
# hal0-side: guarantee the schema exists before any watcher tick, independent
# of executor registration.
#
# We invoke the HERMES VENV's own ``hermes_cli.kanban_db.init_db`` via
# ``python -c`` rather than replicating ``SCHEMA_SQL`` in hal0 — duplicating
# the schema here would drift against the pin the moment upstream adds a
# column. The convergent pre-check reads ``sqlite_master`` with hal0's own
# stdlib ``sqlite3`` (read-only — safe, no schema knowledge required); only
# the CREATE path goes through hermes's code.

KANBAN_DB_NAME = "kanban.db"

# The table set hermes's own SCHEMA_SQL creates (hermes_cli/kanban_db.py:776-983
# at the pinned ref caafe538 / v0.23.3; the same seven tables since 0.18.2).
# ``init_db`` itself lives in hermes_cli/kanban_db_connect.py:803 and is
# re-exported from hermes_cli.kanban_db (kanban_db.py:4208-4212), so the import
# below is unchanged.
# Used ONLY as a cheap existence probe for the convergent skip — never as a
# CREATE statement source, so a future upstream migration can add columns or
# tables without hal0 drifting out of sync.
KANBAN_DB_EXPECTED_TABLES: frozenset[str] = frozenset(
    {
        "tasks",
        "task_links",
        "task_comments",
        "task_events",
        "task_runs",
        "task_attachments",
        "kanban_notify_subs",
    }
)


def _kanban_db_tables(db_path: Path) -> set[str]:
    """Read ``sqlite_master`` for the table names present at ``db_path``.

    Read-only, hal0's own stdlib ``sqlite3`` — the CHECK may read the file;
    only the CREATE must come from hermes's ``init_db`` (no schema
    duplication against the pin). A missing file, an empty/zero-byte file, or
    any read error is treated as "no tables" so the step falls through to
    invoking hermes's init_db rather than raising out of a provision run.
    """
    if not agent_files.lexists(db_path):
        return set()
    try:
        with contextlib.closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as conn:
            rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        return {row[0] for row in rows}
    except sqlite3.Error:
        return set()


def _phase_kanban_db_init(ctx: _StepCtx) -> PhaseResult:
    """Guarantee the kanban board DB schema exists, independent of executor
    registration (O20).

    Convergent: when every expected table is already present the step is a
    no-op (``details["changed"]`` False) — the common case once a box has
    either registered the HP-executor or had this step run before. Tolerates
    a hermes-venv-absent fresh/partial install with an honest ``skip`` — this
    step must never fail the bootstrap just because ``install`` hasn't run
    yet (e.g. a preflight-only dry pass, or install itself failing upstream).
    """
    state = ctx.state
    hermes_home = Path(state.hermes_home)
    db_path = hermes_home / KANBAN_DB_NAME
    details: dict[str, Any] = {"db_path": str(db_path)}

    hermes_python = _venv_python(Path(state.venv))
    if not hermes_python.exists():
        details["hermes_python"] = str(hermes_python)
        return PhaseResult(
            status=PhaseStatus.SKIP,
            details=details,
            reason=(
                f"hermes venv absent at {hermes_python} — kanban DB init deferred to the next run"
            ),
        )

    existing = _kanban_db_tables(db_path)
    missing = sorted(KANBAN_DB_EXPECTED_TABLES - existing)
    details["tables_before"] = sorted(existing)
    if not missing:
        details["changed"] = False
        return PhaseResult(status=PhaseStatus.OK, details=details)

    # HERMES_HOME must exist before sqlite creates the file under it —
    # home_init runs earlier in the pipeline, but this step is also callable
    # standalone (tests, --repair re-entry), so make it self-sufficient.
    agent_files.ensure_dir(hermes_home)
    details["missing_before"] = missing

    # HOME-sanitized (O15): the venv python runs as hal0; a leaked HOME=/root
    # would send its own dot-dirs into root's unwritable home. HERMES_HOME is
    # set explicitly, matching every other hermes-venv subprocess call here.
    env = _hal0_subprocess_env(HERMES_HOME=str(hermes_home))
    script = f"from pathlib import Path as _P; from hermes_cli.kanban_db import init_db; init_db(_P({str(db_path)!r}))"
    try:
        ctx.io.run(
            [str(hermes_python), "-c", script],
            check=True,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )  # nosec B603 — argv from local config, no untrusted input
    except (subprocess.SubprocessError, OSError) as exc:
        return PhaseResult(
            status=PhaseStatus.FAIL,
            details=details,
            reason=f"kanban init_db failed: {exc}",
        )

    details["changed"] = True
    return PhaseResult(status=PhaseStatus.OK, details=details)


# ── Phase C: env_probe ──────────────────────────────────────────────────────
#
# Walks the hal0-admin MCP probe tools (#237) and stashes a snapshot
# under ``$HERMES_HOME/`` so config_write + context_link can render
# from the same point-in-time view. We call the probe functions
# directly rather than HTTP-roundtripping the local MCP — same data,
# zero dispatcher hop, easier to test.


def _read_env_probe() -> dict[str, Any]:
    """Compose the env_report snapshot. Late-imports keep the bootstrap
    importable when the MCP probes module shifts location."""
    from hal0.mcp import probes  # local import for late binding

    return {
        "env_report": probes.env_report(),
        "gpu_target_version": probes.gpu_target_version(),
        "npu_status": probes.npu_status(),
        "ai_models": probes.model_store_probe("/mnt/ai-models"),
    }


ENV_SNAPSHOT_NAME = "env.json"
#: Cap on an environment snapshot read back from ``HERMES_HOME``.
ENV_SNAPSHOT_CAP = 1024 * 1024


def _phase_env_probe(ctx: _StepCtx) -> PhaseResult:
    """Capture a host-environment snapshot for context_link to render from.

    Writes a STABLE ``$HERMES_HOME/env.json`` (content-gated: a byte-identical
    snapshot is left untouched) so a converged re-run reports no change — the
    old ``env-<ts>.json`` timestamped writes mutated the tree on every run.
    """
    snapshot = ctx.io.read_env_probe()
    hermes_home = Path(ctx.state.hermes_home)
    agent_files.ensure_dir(hermes_home)
    snapshot_path = hermes_home / ENV_SNAPSHOT_NAME
    body = json.dumps(snapshot, indent=2, sort_keys=True)
    _h, changed = _atomic_write_if_changed(snapshot_path, body)
    return PhaseResult(
        status=PhaseStatus.OK,
        details={
            "snapshot_path": str(snapshot_path),
            "changed": changed,
            "strix_halo": snapshot["env_report"].get("cpu", {}).get("strix_halo"),
            "gfx": snapshot["gpu_target_version"].get("gfx"),
            "npu_present": snapshot["npu_status"].get("present"),
        },
    )


# ── Phase E: config_write ───────────────────────────────────────────────────


def _resolve_primary_slot(
    *,
    slots_fetcher: Callable[[], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Pick the live primary chat slot from the local hal0 daemon.

    Reads ``/api/slots`` (the canonical source post-embed migration) and selects
    the entry named ``primary`` (or the first ready ``type=='llm'``
    slot when no name matches). Returns the keys the config template
    needs, plus the selected slot's ``alias``/``backend`` so the STATE.md
    and HERMES.md renderers consume the SAME selection (one selection,
    one answer — #1892). Falls back to a safe-but-unwired placeholder when
    no slot is loaded — self_report surfaces that in the bootstrap summary.

    Until v0.2 this read the inference daemon's ``/v1/health`` and looked
    for ``loaded``/``slots`` keys, which post-embed migration are absent
    (the payload uses ``all_models_loaded``). The result was a silent
    fall-through to a placeholder URL on port 8000 — a daemon-less
    address that never wired Hermes to anything real.
    """
    # ``placeholder`` marks the safe-but-unwired fallback so consumers can
    # record it in details["fallbacks"] (#702 fallback observability)
    # instead of inferring it from the model name.
    fallback = {
        "model": _PLACEHOLDER_PRIMARY_MODEL,
        "base_url": _DEFAULT_PRIMARY_BACKEND_URL,
        "context_length": 32768,
        "placeholder": True,
        "alias": None,
        "backend": None,
    }
    fetch = slots_fetcher or _fetch_slots
    slots = fetch() or []

    def _chat(s: dict[str, Any]) -> bool:
        # `type` is the canonical key post-embed migration (llm/embedding/...);
        # `kind` survives from the pre-migration schema.
        kind = str(s.get("type") or s.get("kind") or "").lower()
        return kind in {"llm", "chat"}

    candidates = [s for s in slots if isinstance(s, dict) and _chat(s)]
    # A candidate only counts as "wired" once it is both dispatchable AND
    # carries a bound model — an `agent` seed slot that hasn't been loaded
    # yet is neither (#1892: picking it by name alone, unconditionally,
    # shadowed genuinely serving llm slots under other names and produced
    # the "primary" sentinel forever).
    wired = [s for s in candidates if _is_ready(s) and _slot_model_id(s)]
    # Display residency is WIDER than request-safe dispatchability: a
    # `warming` slot with a bound model is resident — the model is loading
    # right now, and `model_aliases.<slot>` for it is already written by
    # _collect_chat_slots (the gateway cold-loads/queues on demand). The
    # #1892 register entry requires the "Chat model:" line to never deny a
    # resident model for the whole duration of a large load, so warming
    # slots with a bound model are a second-tier fallback here. Delegation
    # and the capability rollup keep the strict dispatchable predicate —
    # residency is a display question, dispatchability a routing one.
    warming = [s for s in candidates if _slot_state(s) == SlotState.WARMING and _slot_model_id(s)]

    def _pick(pool: list[dict[str, Any]]) -> dict[str, Any] | None:
        # ADR-0023: the canonical primary is the `agent` slot; prefer it, but
        # only within a residency tier — never let the name match override
        # readiness.
        named = next((s for s in pool if s.get("name") == "agent"), None)
        if named is not None:
            return named
        chosen = next(iter(pool), None)
        if chosen is not None:
            # No ready `agent` slot: first ready llm slot in pool order, the
            # same fallback role_slots._main_candidate uses (#2635).
            log.warning(
                "hermes.primary_slot_fallback",
                chosen=chosen.get("name"),
                candidates=[s.get("name") for s in pool],
            )
        return chosen

    primary = _pick(wired) or _pick(warming)
    if primary is None:
        return fallback

    model = _slot_model_id(primary) or fallback["model"]
    base_url = _slot_backend_url(primary)
    # The slot's `backend_url` points at the upstream llama-server
    # (e.g. http://127.0.0.1:8001/v1). Hermes should talk to hal0's
    # OpenAI-compat router instead so caching/dispatch stays intact.
    # hal0-api mounts the OpenAI surface at `/v1` (NOT `/api/v1` —
    # the legacy daemon's native prefix was dropped at the wrapper layer).
    if not base_url or "127.0.0.1:8001" in base_url:
        base_url = f"{HAL0_API_URL}/v1"
    # ``ctx_effective`` is the slot view's window from the one resolver
    # (providers.container.slot_effective_context: the slot profile's ctx_size,
    # else the model's native window capped at 32768, else 8192).
    ctx = (
        primary.get("ctx_effective")
        or primary.get("context_length")
        or primary.get("ctx_size")
        or fallback["context_length"]
    )
    try:
        ctx = int(ctx)
    except (TypeError, ValueError):
        ctx = fallback["context_length"]
    return {
        "model": model,
        "base_url": base_url,
        "context_length": ctx,
        "placeholder": False,
        # Renderers must consume the SAME selection: re-deriving the
        # "primary slot" by bare name match let an unwired `agent` seed
        # relabel a serving slot's model with an alias that is never
        # written to `model_aliases` (#1892 review finding 1). One
        # selection, one answer — alias + backend travel with the model.
        "alias": _slot_alias(primary),
        "backend": primary.get("backend"),
    }


def _default_mcp_servers() -> list[dict[str, Any]]:
    """Builtin MCP server inventory (matches PR-1's allowlist + auto-register).

    Phase 6 (PR-3): the template loops over this list rather than
    hard-coding two entries. Adding a server is now an installer-side
    edit to the allowlist + a probe — no template change required.
    """
    return [
        {
            "name": "hal0-admin",
            "url": "http://127.0.0.1:8080/mcp/admin/mcp",
            "type": "http",
            "private": False,
            "timeout": _HAL0_ADMIN_MCP_TIMEOUT_S,
            "usage_hint": (
                "query/manage hal0 platform state (slots, services, models, hardware). "
                "Use when the operator asks about system state or wants to inspect a slot."
            ),
        },
        {
            "name": "hal0-memory",
            "url": "http://127.0.0.1:8080/mcp/memory/mcp",
            "type": "http",
            # Shared by default; a Hermes profile opts into a private bank with
            # ``hal0: {memory_private: true}`` (:func:`profile_memory_private`).
            "private": False,
            # memory_reflect is an agentic LLM loop on the engine side — on the
            # reference box a single reflect legitimately runs 5-9 minutes, so a
            # short per-server timeout guarantees a spurious client-side failure
            # while the engine finishes the job anyway (matches the client-side
            # HAL0_MEMORY_REFLECT_TIMEOUT_S=900 default in memory/hindsight_client).
            "timeout": 900,
            "usage_hint": (
                "read/write persistent context across sessions. Use when the operator "
                "references prior conversations or asks you to remember a fact."
            ),
        },
    ]


def _model_default_id(model_id: str, live_resolve: bool) -> str:
    """The ``model.default`` id: ``hal0/agent`` under live-resolve, else ``model_id``.

    One rule shared by the config.yaml overlay and the HERMES.md render, so the
    ``hermes_md_contains_primary`` smoke probe compares two outputs of the same
    computation and only drift in the files themselves can fail it.
    """
    return "hal0/agent" if live_resolve else model_id


def _live_resolve_enabled() -> bool:
    """Single source of truth for live-resolve mode.

    Live-resolve is the hal0 default: ``model.default`` → the virtual
    ``hal0/agent`` and ``providers.custom`` → the hal0-api gateway
    (:8080/v1) with ``discover_models`` + an api_key, so Hermes' model picker
    live-discovers every loaded slot (responsive, auto-updating, context-aware)
    instead of pinning one physical backend. hal0-api always serves
    ``/v1/models`` with the ``hal0/*`` virtuals + ``context_length``, so this is
    correct even before a model is pulled. Set ``HAL0_HERMES_LIVE_RESOLVE=0`` to
    opt back into single-backend pinning.

    BOTH config_write (Phase 5) and model_automap (Phase 9) must read this so
    their renders stay byte-identical (#245 idempotency) — otherwise the
    automap re-render silently clobbers config_write's live-resolve output.
    """
    return os.environ.get("HAL0_HERMES_LIVE_RESOLVE", "1") == "1"


# ── HAL0 config overlay (config-set + targeted YAML merge) ───────────────────
#
# Hermes owns + migrates its own config.yaml (``hermes config migrate``);
# hal0 layers ONLY its integration keys on top instead of rendering the whole
# file (the old Jinja whole-file ownership forced an exact Hermes pin —
# issues #240 / #934). Two appliers, split by what hermes's CLI can express:
#
#   * scalars + nested-scalars → hermes's OWN ``config set`` (idempotent,
#     exercises hermes's own coercion and key checks). At v0.22.2 ``config
#     set`` refuses only a known key given under the wrong prefix and writes
#     any other unknown key with a warning (hermes_cli/config.py:3577-3633);
#     every key in :func:`_build_config_overlay` applies. Even ``mcp_servers``
#     goes here: ``hermes mcp add`` is interactive (prompts "Save anyway?"
#     on a connect probe and hangs with no TTY), so the nested-scalar
#     ``mcp_servers.<name>.{type,url,headers.*,timeout}`` form is the
#     headless-safe path.
#   * the two irreducible LIST values config set can't express (it stores a
#     list as the literal string ``'["a","b"]'``) → a targeted PyYAML
#     deep-merge that preserves every hermes-owned key.

# Static list-valued hal0 keys layered by :func:`_merge_config_yaml_layers`
# (config set stringifies lists, so these can't go through the CLI).
SKILLS_EXTERNAL_DIRS: list[str] = ["/etc/hal0/agent-skills", "/var/lib/hal0/skills"]
#: The live-state hook (``inject-system-state.sh`` prints ``{"context": <STATE.md>}``
#: on a session's first turn). It rides ``pre_llm_call`` because that is the one
#: hook event whose return the pinned Hermes injects (into the user message,
#: agent/turn_context.py ``_collect_pre_llm_call_context``). hal0 used to wire it
#: under ``on_session_start``, an observer whose return Hermes v0.22.4 ignores
#: (agent/conversation_loop.py), so the block never reached a session (#3853).
#: :func:`_retire_hal0_session_start_hook` removes that old entry.
#:
#: The command runs the script from the active release tree (``current``), not
#: the installer-written copy under ``/usr/lib/hal0/hermes-hooks``: ``hal0
#: update`` never re-runs the installer and cannot write that root-owned copy,
#: so an upgraded box would keep running whatever script it was installed with.
#: The release tree always ships the hook that matches this wiring.
STATE_HOOK_EVENT = "pre_llm_call"
STATE_HOOK: dict[str, Any] = {
    "command": "/usr/lib/hal0/current/installer/agents/hermes/hooks/inject-system-state.sh",
    "timeout": 2,
}
#: Commands hal0 has wired for the live-state hook, current and retired.
_HAL0_STATE_HOOK_COMMANDS: frozenset[str] = frozenset(
    {STATE_HOOK["command"], "/usr/lib/hal0/hermes-hooks/inject-system-state.sh"}
)
#: Hermes session pruning switch; hal0 writes it false (ADR-0034 decision 7).
SESSIONS_AUTO_PRUNE_CONFIG_KEY = "sessions.auto_prune"

#: Hermes config key that carries the active persona's prompt (#2839). See
#: :func:`_build_config_overlay`; the contract suite pins it to the key
#: ``hermes_cli/personality.py`` reads.
PERSONA_PROMPT_CONFIG_KEY = "agent.system_prompt"

HAL0_CONFIG_LIST_KEYS: dict[str, Any] = {
    "skills": {"external_dirs": SKILLS_EXTERNAL_DIRS},
    "hooks": {STATE_HOOK_EVENT: [STATE_HOOK]},
}


# ── Terminal tool: explicit opt-in, DEFAULTS OFF (#1863) ────────────────────
#
# Hermes' `local` terminal backend executes shell commands as the `hal0`
# service user, which on a hal0 box is root-equivalent (rootful podman +
# the hal0-systemctl / hal0-agentenv sudoers wrappers). The agent also
# ingests untrusted content (web pages, memories, MCP tool output), so
# shipping command execution ON by default hands a prompt-injectable LLM a
# root-equivalent shell without ever asking the operator. It is therefore an
# explicit opt-in now (default OFF).
#
# There is no sandboxed middle ground on this appliance: the pinned Hermes'
# other backends are `docker | modal | daytona | vercel_sandbox | ssh`
# (tools/terminal_tool_backends.py:276-278; singularity is a catalog plugin
# from v0.23.0) — the box ships podman (no docker), the hosted ones are paid
# cloud services, and a containerised shell could not reach the host or
# 127.0.0.1:8080, which is precisely what the bundled host-management skills
# need. So the choice is on/off, not local/sandboxed.
#
# HOW "off" IS EXPRESSED (re-verified against the pinned v0.23.3, caafe538):
# dropping ``terminal.backend`` does NOT disable anything — DEFAULT_CONFIG
# still carries ``terminal.backend: local`` (hermes_cli/config_defaults.py:286)
# and ``config set`` bridges terminal keys to TERMINAL_ENV. What removes the
# tool from the model-facing schema is ``agent.disabled_toolsets``:
# model_tools._select_tool_names subtracts it LAST, after toolset resolution
# (model_tools.py:333-355), so a composite bundle (``toolsets: [hermes-cli]``,
# the default hal0 runs with) cannot re-add a disabled toolset's tools, and
# the API server's per-platform toolsets apply it as a global suppression
# list too (hermes_cli/tools_config.py:640-646). ``terminal`` resolves to
# ``terminal`` + ``process_manage`` (toolsets.py:98); ``code_execution``
# resolves to ``execute_code`` (toolsets.py:151), which runs arbitrary Python
# as the same user — disabling one without the other would leave the shell
# reachable by another name. From v0.23.0 the ten ``browser_*`` tools are gone
# and ``browser_exec`` (host Python over CDP) is the one browser tool; Hermes
# offers it only to a session that has the ``terminal`` tool
# (model_tools.py:395-399), so it follows the same posture.
#
# WHY THE SUBTRACTION IS NOT ENOUGH (#2878, v0.22.3+, still so at v0.23.3): the
# gateway-owned preview-restart side agent is built with
# ``enabled_toolsets=['terminal', 'file'], disabled_toolsets=None``
# (gateway/session_tui_side.py:292-293 at caafe538), so
# ``agent.disabled_toolsets`` never reaches it. What every agent
# in the process shares is the terminal tool's ``check_fn``
# (``check_terminal_requirements``, tools/terminal_tool.py:1707): an unknown
# ``terminal.backend`` fails it (tools/terminal_tool_backends.py:413-422) and
# ``terminal`` + ``process_manage`` are dropped from every model-facing schema,
# side agents included. A served profile gets its own ``terminal:`` section
# through the profile's terminal scope (``_profile_runtime_scope``,
# gateway/run.py:1782-1795; ``tools/terminal_scope.py:169``), so
# the sentinel lands in every profile hal0 writes. Hermes logs the rejection at
# ERROR ("Unknown TERMINAL_ENV 'hal0-terminal-off' …", TTL-cached 30 s), which
# is the price of a gate upstream gives no switch for; the name says who set it.
HERMES_TERMINAL_ENV = "HAL0_HERMES_TERMINAL"
#: ``terminal.backend`` hal0 writes while the terminal is OFF. Not a Hermes
#: backend and never a plugin name, so ``check_terminal_requirements`` rejects
#: it for every agent in the process (see above). OFF means off for every
#: backend: an operator's docker/ssh/… value is set aside under
#: :data:`TERMINAL_SAVED_BACKEND_KEY` and put back when the operator opts in;
#: with nothing saved, opting in restores ``local``.
TERMINAL_OFF_BACKEND = "hal0-terminal-off"
#: ``hal0.<key>`` in config.yaml: the backend the sentinel replaced, so an
#: opt-in restores the operator's choice. Cleared (``""``) on restore.
TERMINAL_SAVED_BACKEND_KEY = "terminal_backend_saved"
#: ``hal0.<key>`` in a PROFILE config.yaml: the ``agent.disabled_toolsets``
#: entries hal0 itself appended while gating, so an opt-in removes exactly
#: those and never an entry the profile's operator disabled by hand.
TERMINAL_ADDED_TOOLSETS_KEY = "terminal_disabled_added"
# The two DIRECT execution toolsets, kept named because they are what the
# ``terminal`` opt-in is about; :data:`TERMINAL_OFF_TOOLSETS` is what hal0
# actually writes and reads back.
TERMINAL_TOOLSETS: list[str] = ["terminal", "code_execution"]
# What hal0 SUBTRACTS when the terminal is off — the execution pair plus
# ``delegation`` (#1882 review, finding 3).
#
# ``delegate_task`` builds a child agent from the toolsets named in the CALL.
# hermes-agent 0.18.2 constructed that child from ``enabled_toolsets`` alone
# and never forwarded the parent's ``disabled_toolsets``, so on a terminal-OFF
# box a prompt-injected agent could call ``delegate_task(toolsets=["terminal"])``
# and have the child run the very commands the operator declined. v0.22.2
# closes that upstream: the child inherits the parent's ``disabled_toolsets``
# and may only narrow the parent's toolsets
# (tools/delegate_tool_toolsets.py:78-123). hal0 still subtracts
# ``delegation`` so the posture does not rest on that one upstream guarantee:
# a shell reachable under another name is still a shell.
#
# ``delegation`` is a plain toolset in hermes' registry (tools: ``delegate_task``,
# no ``posture`` key, not a ``hermes-*`` bundle), so ``disabled_toolsets``
# applies the same strict subtraction it already applies to the other two.
#
# The cost is parallel fan-out for pure-MCP subagent work; hal0 ships no skill
# or persona that asks for it (the bundled skills using ``delegate_task`` are
# all shell workflows that are already off), the kanban board spawns its
# workers through its own dispatcher rather than ``delegate_task``, and hal0's
# own cross-slot ``route_to_chat`` delegation is untouched. Opting the terminal
# IN returns delegation with it.
#
# Only the TOOLSET goes. The ``delegation.{model,provider,base_url}`` config
# block that routes subagents to the ``agent`` role slot is still written, so
# the posture stays a pure toolset decision.
TERMINAL_OFF_TOOLSETS: list[str] = [*TERMINAL_TOOLSETS, "delegation"]
# hal0's own record of the decision. It exists because config.yaml alone cannot
# tell "the operator opted in before this change" from "hermes config migrate
# just materialised its own terminal.backend default on a half-finished fresh
# provision" — and getting that wrong the permissive way would hand out a
# root-equivalent shell nobody asked for.
#
# It lives in /etc/hal0/agents/ (root:root 0755 — verified on a live box), NOT
# under $HERMES_HOME: that tree is owned by the same `hal0` user the agent runs
# as and is a ReadWritePath of the agent unit, so a marker there would be
# agent-writable and a prompt-injected agent could launder its own "1" into
# operator consent at the next re-provision. Root writes it (the CLI's root
# prelude, before the §7.4 privilege drop); the unprivileged provisioner only
# reads it.
#
# NOT a containment boundary against an already-compromised agent — one with
# write_file can edit its own config.yaml directly and get the tools back at the
# next restart. What this closes is the laundering path: agent-controlled state
# can never present itself to a later provision as the operator's decision.
TERMINAL_STATE_PATH = Path("/etc/hal0/agents/hermes-terminal-tool")

# Hermes' OWN default ``terminal.cwd``, as materialised by `hermes config
# migrate`. A config carrying only this is upstream's default, never hal0's
# overlay, so it can never be read as operator consent.
HERMES_DEFAULT_TERMINAL_CWDS: frozenset[str] = frozenset({".", "./"})
# Every literal ``terminal.cwd`` hal0 itself has written in a released tag, from
# `git log -S'terminal.cwd' -- src/hal0/agents/hermes_provision.py`:
#
#   ce4f9ded (v0.7.3-nightly.20260621 … v0.9.8) → "/etc/hal0"
#   cda957c3 (v0.9.8-nightly.20260720084155 …)  → "$HERMES_HOME/scratch"
#
# The scratch shape is $HERMES_HOME-relative and so is matched dynamically in
# _existing_terminal_choice; only the fixed literals live here. Boxes carrying
# either shape have a working terminal today and keep it across an update.
HAL0_WRITTEN_TERMINAL_CWDS: frozenset[str] = frozenset({"/etc/hal0"})
_TRUTHY = {"1", "true", "yes", "on", "y"}
_FALSEY = {"0", "false", "no", "off", "n"}


def _parse_yaml_config(config_text: str | None) -> dict[str, Any] | None:
    """Parse a config.yaml body, or ``None`` if absent/unusable (over the
    node budget or the depth limit included: :func:`agent_files.load_yaml`)."""
    if not config_text:
        return None
    try:
        data = agent_files.load_yaml(config_text) or {}
    except Exception:  # a corrupt config must never decide the security posture
        return None
    return data if isinstance(data, dict) else None


def _disabled_toolsets(data: dict[str, Any] | None) -> list[str]:
    """``agent.disabled_toolsets`` as a list of strings (empty when unset)."""
    agent = (data or {}).get("agent")
    raw = agent.get("disabled_toolsets") if isinstance(agent, dict) else None
    return [str(t) for t in raw] if isinstance(raw, list) else []


def terminal_enabled_in_config(config_text: str | None) -> bool:
    """Whether a config body as written leaves command execution reachable.

    The EFFECTIVE reading — what hermes will actually load — so it stays correct
    after ``overrides.yaml`` has merged on top. The question it answers is "can
    this agent still reach command execution?", so EVERY route must be gone
    (:data:`TERMINAL_OFF_TOOLSETS`) before it reports off:

    * ``execute_code`` alone still runs arbitrary Python as the same
      root-equivalent user — a shell under another name;
    * ``delegate_task`` alone still builds a child agent from toolsets named at
      call time, which the pinned build grants without inheriting this config's
      subtraction — a shell one hop away.

    An ``overrides.yaml`` handing either of them back is the reachable way to
    land in that shape, and calling it a clean "off" would be exactly the
    mistake the execution pair already refuses to make.
    """
    disabled = set(_disabled_toolsets(_parse_yaml_config(config_text)))
    return not set(TERMINAL_OFF_TOOLSETS).issubset(disabled)


def _terminal_backend_in_config(config_text: str | None) -> str | None:
    """The configured ``terminal.backend``, or ``None`` when unset."""
    terminal = (_parse_yaml_config(config_text) or {}).get("terminal")
    if not isinstance(terminal, dict):
        return None
    backend = str(terminal.get("backend") or "").strip()
    return backend or None


def _saved_terminal_backend(config_text: str | None) -> str | None:
    """The backend the sentinel replaced (``hal0.terminal_backend_saved``), or None."""
    block = (_parse_yaml_config(config_text) or {}).get("hal0")
    if not isinstance(block, dict):
        return None
    saved = str(block.get(TERMINAL_SAVED_BACKEND_KEY) or "").strip()
    return saved or None


def _terminal_saved_layer(
    *,
    terminal_enabled: bool,
    before_backend: str | None,
    after_backend: str | None,
    saved_backend: str | None,
) -> dict[str, Any]:
    """The ``hal0.terminal_backend_saved`` YAML layer the posture change needs.

    OFF over an operator's backend (``before_backend``) remembers it. ON clears
    the memory only once ``after_backend`` (read back after the overlay's
    ``config set`` ran) shows the remembered backend in place: a failed restore
    must keep the memory, or the next run would fall back to ``local``.
    """
    if not terminal_enabled and before_backend not in (None, "", "local", TERMINAL_OFF_BACKEND):
        return {"hal0": {TERMINAL_SAVED_BACKEND_KEY: before_backend}}
    if terminal_enabled and saved_backend and after_backend == saved_backend:
        return {"hal0": {TERMINAL_SAVED_BACKEND_KEY: ""}}
    return {}


def try_restart_hermes_consumers(
    *, run: Callable[..., Any] | None = None, which: Callable[[str], str | None] = shutil.which
) -> list[str]:
    """``try-restart`` the agent unit and the gateway so a config change takes hold.

    Both consumers load ``config.yaml`` in their own process; ``try-restart`` is
    a no-op on an inactive unit, so a gateway the operator stopped stays
    stopped. Root uses ``systemctl``; anyone else goes through the
    ``hal0-systemctl`` seam with ``sudo -n`` (never a prompt). Best effort:
    returns the units that failed to bounce, and never raises.
    """
    from hal0.system.seam import SEAM_BIN, agent_unit_argv

    if which("systemctl") is None:
        return []
    runner = run if run is not None else subprocess.run
    root = os.geteuid() == 0
    plans: list[tuple[str, list[str]]] = [
        ("hal0-agent@hermes.service", agent_unit_argv("try-restart", "hermes")),
        (
            "hermes-gateway.service",
            ["systemctl", "try-restart", "hermes-gateway.service"]
            if root
            else ["sudo", "-n", SEAM_BIN, "svc-try-restart", "hermes-gateway"],
        ),
    ]
    failed: list[str] = []
    for unit, argv in plans:
        try:
            proc = runner(argv, check=False, capture_output=True, text=True, timeout=120)  # nosec B603
        except (OSError, subprocess.SubprocessError) as exc:
            log.warning("hermes.consumer_restart_failed", unit=unit, error=str(exc))
            failed.append(unit)
            continue
        if getattr(proc, "returncode", 1) != 0:
            log.warning(
                "hermes.consumer_restart_failed",
                unit=unit,
                rc=proc.returncode,
                stderr=(getattr(proc, "stderr", "") or "")[-200:],
            )
            failed.append(unit)
    return failed


class TerminalGateError(RuntimeError):
    """A terminal-off box has profiles that could not take the terminal gate (#2878)."""


#: The repair for a Hermes ``config.yaml`` hal0 refuses to read; the terminal
#: gate's error and the ``hermes_config_files`` doctor row both name it.
CONFIG_REFUSED_FIX = (
    "fix or move the file aside, then `sudo hal0 agent reprovision hermes --repair`"
)


def profile_backends(hermes_home: Path | str) -> dict[str, str | None]:
    """``terminal.backend`` per ``profiles/<name>/config.yaml`` (None when unreadable)."""
    out: dict[str, str | None] = {}
    profiles = Path(hermes_home) / "profiles"
    for name in agent_files.subdirs(profiles):
        path = profiles / name / "config.yaml"
        if not agent_files.lexists(path):
            continue
        try:
            out[path.parent.name] = _terminal_backend_in_config(
                agent_files.read_untrusted_text(path)
            )
        except (OSError, UnicodeDecodeError):
            out[path.parent.name] = None
    return out


def apply_terminal_gate_to_profiles(hermes_home: Path | str, *, terminal_enabled: bool) -> bool:
    """Merge the terminal gate alone (no MCP keys) into every profile's config.yaml.

    Descriptor-anchored like the MCP sweep (symlinked profiles are refused, not
    followed). Returns True when any profile changed. On an OFF box a profile
    that could not take the gate raises :class:`TerminalGateError`: its side
    agents would keep the terminal tool.
    """
    from hal0.agents import hermes_api as ha

    home = Path(hermes_home)
    changed = False
    failed: dict[str, str] = {}
    for name in ha.profile_dirs(home):  # profile ids only (#4141)
        result = _merge_profile_config(
            home / "profiles" / name / "config.yaml",
            lambda base: _terminal_profile_keys(base, terminal_enabled=terminal_enabled),
        )
        if result.get("error"):
            failed[name] = str(result["error"])
        changed = changed or bool(result.get("changed"))
    if failed and terminal_enabled is False:
        # Fail closed: a release activation rolls back when an invariant
        # raises, which beats restarting the gateway with a served profile
        # whose side agents still see the terminal tool.
        raise TerminalGateError(
            "the terminal is off and these Hermes profiles did not receive the terminal gate: "
            + "; ".join(
                f"{home / 'profiles' / n / 'config.yaml'} ({e})" for n, e in sorted(failed.items())
            )
            + f". To fix: {CONFIG_REFUSED_FIX}"
        )
    return changed


def _read_text_or_none(path: Path) -> str | None:
    try:
        return agent_files.read_untrusted_text(path)
    except (OSError, UnicodeDecodeError):
        return None


def box_terminal_decision(hermes_home: Path | str) -> bool | None:
    """The terminal decision for a caller that applied none (a reconcile, an update).

    The recorded marker, except that a root ``config.yaml`` carrying
    :data:`TERMINAL_OFF_BACKEND` is OFF whatever the marker says: hal0 wrote
    that sentinel deliberately, and a non-root opt-out may have applied it
    without being able to replace a root-owned marker (#2878 review). An
    opt-in rewrites the root config first, so the sentinel's absence lets the
    marker speak. With no usable marker, :func:`terminal_tool_enabled`'s
    existing-config / default-off rule applies. ``None`` only with no config.
    """
    try:
        text = agent_files.read_untrusted_text(Path(hermes_home) / "config.yaml")
    except (OSError, UnicodeDecodeError):
        text = None
    if text is not None and _terminal_backend_in_config(text) == TERMINAL_OFF_BACKEND:
        return False
    recorded = read_terminal_state()
    if recorded is not None or text is None:
        return recorded
    # No marker (absent, unreadable, corrupt) but a config: the provisioner's
    # own rule decides, so a pre-sentinel box whose disabled_toolsets record
    # the off posture, or a fresh box (default off), is gated by an update
    # instead of left as it was.
    return terminal_tool_enabled(config_text=text, recorded=None, hermes_home=hermes_home, env={})[
        0
    ]


def _existing_terminal_choice(config_text: str | None, hermes_home: Path | str) -> bool | None:
    """Read an EXISTING ``config.yaml``'s terminal posture, or ``None``.

    ``None`` means "the file says nothing that can be read as an operator
    decision" — the fresh-install case, which defaults OFF.

    Two shapes count as an operator decision:

    * hal0's own :data:`TERMINAL_OFF_BACKEND` sentinel — written by a terminal-OFF
      provision, so it reads as OFF;
    * any other backend than ``local`` — hermes' own default is ``local``, so a
      docker/ssh/modal value cannot have been materialised by a migration and
      is necessarily someone's choice, whatever ``cwd`` it carries;
    * ``local`` together with ANY ``terminal.cwd`` that is not hermes' own
      default (:data:`HERMES_DEFAULT_TERMINAL_CWDS` — ``"."`` or unset).

    The cwd evidence on the ``local`` branch is load-bearing: ``hermes config
    migrate`` materialises ``terminal.backend: local``, so "a backend is set" on
    its own would read a half-provisioned FRESH box as consent. Consent is never
    inferred from a file hal0 has not finished writing.

    Any non-default cwd counts, rather than only today's
    ``$HERMES_HOME/scratch``, because hal0 has written more than one shape over
    its releases (:data:`HAL0_WRITTEN_TERMINAL_CWDS`) and an operator may have
    pointed it somewhere of their own. Every one of those boxes has a working
    shell right now, and matching only the newest shape would silently disable
    it on update (#1882 review, finding 1).
    """
    data = _parse_yaml_config(config_text)
    if data is None:
        return None
    if "terminal" in _disabled_toolsets(data):
        return False
    terminal = data.get("terminal")
    if not isinstance(terminal, dict):
        return None
    backend = str(terminal.get("backend") or "").strip()
    if not backend:
        return None
    if backend == TERMINAL_OFF_BACKEND:
        return False
    if backend != "local":
        return True
    cwd = str(terminal.get("cwd") or "").strip()
    if cwd in HAL0_WRITTEN_TERMINAL_CWDS or cwd == str(Path(hermes_home) / "scratch"):
        return True
    if not cwd or cwd in HERMES_DEFAULT_TERMINAL_CWDS:
        return None
    return True


def read_terminal_state() -> bool | None:
    """hal0's recorded terminal decision for this box, or ``None`` if unrecorded."""
    try:
        raw = TERMINAL_STATE_PATH.read_text(encoding="utf-8").strip().lower()
    except (OSError, UnicodeDecodeError):
        # Unreadable OR undecodable both mean "no usable record" — a corrupt
        # marker must degrade to the default-off/explicit-answer path, never
        # abort provisioning and leave the operator unable to repair it.
        return None
    if raw in _TRUTHY:
        return True
    if raw in _FALSEY:
        return False
    return None


def write_terminal_state(enabled: bool) -> bool:
    """Record the decision; return whether it landed.

    Only root can write :data:`TERMINAL_STATE_PATH` (that is the point), so this
    is a no-op-with-False under the unprivileged provisioner. The caller decides
    what an unrecordable decision means; a FRESH opt-in fails closed rather than
    being honoured unrecorded, while an already-working box is left alone.
    """
    try:
        # Explicit 0644: a root umask of 077 would leave the marker 0600 —
        # unreadable to the `hal0` user the provisioner drops to, which would
        # then see no record and fail an operator's opt-in closed. The value is
        # a posture, not a secret; root-owned + world-readable is exactly right.
        # mkdir, write and mode all go by descriptor, into a directory root
        # must own alone (#2975): /etc/hal0 is hal0-owned, so agents/ could be
        # swapped for a link or a tree that account owns.
        nofollow.write_file(
            TERMINAL_STATE_PATH,
            "1\n" if enabled else "0\n",
            mode=0o644,
            mkdir_mode=0o755,
            require_trusted_dir=True,
        )
        return True
    except OSError as exc:
        log.warning("hermes_provision.terminal_state_write_failed", error=str(exc))
        return False


def persist_terminal_decision(
    hermes_home: Path | str, *, env: Mapping[str, str] | None = None
) -> tuple[bool, str, bool]:
    """Resolve the posture and record it. Returns ``(enabled, why, recorded)``.

    Called from the CLI's ROOT prelude — the one point in the flow that can
    write :data:`TERMINAL_STATE_PATH` — so that a fresh answer and a box whose
    pre-#1863 configuration already enabled the tool both end up recorded once,
    out of the agent's reach, before provisioning drops to the ``hal0`` user.
    """
    config_path = Path(hermes_home) / "config.yaml"
    try:
        config_text: str | None = agent_files.read_untrusted_text(config_path)
    except (OSError, UnicodeDecodeError):
        config_text = None
    enabled, why = terminal_tool_enabled(
        config_text=config_text,
        recorded=read_terminal_state(),
        hermes_home=hermes_home,
        env=env,
    )
    return enabled, why, write_terminal_state(enabled)


def terminal_tool_enabled(
    *,
    config_text: str | None = None,
    recorded: bool | None = None,
    hermes_home: Path | str = HERMES_HOME_DEFAULT,
    env: Mapping[str, str] | None = None,
) -> tuple[bool, str]:
    """Decide whether Hermes gets the terminal tool. Returns ``(enabled, why)``.

    Precedence:

    1. ``HAL0_HERMES_TERMINAL`` — the explicit operator answer, set by the
       installer prompt / ``hal0 agent install hermes --terminal-tool``.
    2. hal0's recorded decision for this box (:data:`TERMINAL_STATE_FILE`).
    3. A pre-#1863 hal0-provisioned ``config.yaml`` that already enables it.
    4. OFF — the default, including every non-interactive/silent install.
    """
    environ = os.environ if env is None else env
    raw = str(environ.get(HERMES_TERMINAL_ENV) or "").strip().lower()
    if raw in _TRUTHY:
        return True, "opt-in"
    if raw in _FALSEY:
        return False, "opt-out"
    if recorded is not None:
        return recorded, "recorded"
    existing = _existing_terminal_choice(config_text, hermes_home)
    if existing is not None:
        return existing, "existing-config"
    return False, "default-off"


# Default hal0 writes for ``approvals.mode`` (see _build_config_overlay). The
# operator's choice lives in ``[hermes].command_approvals`` of the seed TOML
# (hal0.agents.hermes_command_approvals); this constant is what an unset or
# unreadable setting falls back to.
HAL0_APPROVALS_MODE = "smart"

#: Most tokens one Hermes model call may generate through the hal0 gateway
#: (#3804). Sent as ``X-hal0-Max-Tokens``; an operator changes it with
#: ``providers.custom.extra_headers.X-hal0-Max-Tokens`` in overrides.yaml.
HERMES_MAX_OUTPUT_TOKENS = 8192


#: hal0's own MCP servers that can write memory for the caller: hal0-memory,
#: and hal0-admin whose catalog carries ``memory_add``. A profile's
#: ``memory_private`` opt-in must put the private header on both.
_MEMORY_REACHING_SERVERS: tuple[str, ...] = ("hal0-admin", "hal0-memory")


def _config_list_keys(
    *,
    terminal_enabled: bool,
    existing_disabled: list[str] | None = None,
    mcp_servers: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """The list-valued overlay, with the terminal posture folded in.

    The ``X-hal0-Private`` header it renders for :data:`_MEMORY_REACHING_SERVERS`
    is only a base: :func:`_merge_config_yaml_layers` (``memory_servers=``)
    recomputes it from the root's merged ``hal0: {memory_private: ...}`` opt-in.

    ``agent.disabled_toolsets`` is written in BOTH directions so the posture is
    convergent: opting in later clears the subtraction instead of leaving a
    stale one behind. Only hal0's OWN entries (:data:`TERMINAL_OFF_TOOLSETS`)
    are added/removed — anything else the operator disabled (``browser``,
    ``cronjob``, …) is preserved in place, since a list value replaces rather
    than merges (:func:`_deep_merge`). ``overrides.yaml`` still deep-merges on
    top last, so a hand override wins.
    """
    keys = {k: dict(v) for k, v in HAL0_CONFIG_LIST_KEYS.items()}
    disabled = [t for t in (existing_disabled or []) if t not in TERMINAL_OFF_TOOLSETS]
    if not terminal_enabled:
        disabled += TERMINAL_OFF_TOOLSETS
    keys["agent"] = {"disabled_toolsets": disabled}
    # X-hal0-Private must reach config.yaml as a STRING, "1" or "0" (#2085):
    # the config-set path can't express a numeric-looking string (hermes
    # coerces it to the YAML int, which wedges hermes' MCP client
    # post-initialize), so the header is written here, where safe_dump quotes
    # it. Shared servers render "0" so converge overwrites a stale "1".
    # The nested-dict merge preserves the sibling headers config set wrote
    # (X-hal0-Agent, Authorization) and overlay-wins repairs poisoned boxes.
    private_headers = {
        srv["name"]: {"headers": {"X-hal0-Private": "1" if srv.get("private") else "0"}}
        for srv in (mcp_servers or [])
    }
    if private_headers:
        keys["mcp_servers"] = private_headers
    return keys


def _hermes_bin(venv: Path) -> Path:
    """Path to the ``hermes`` console script in the managed venv."""
    return _venv_python(venv).parent / "hermes"


def _fmt_config_value(value: Any) -> str:
    """Render a value as the positional argv for ``hermes config set``.

    hermes coerces ``true``/``false`` → bool and bare integers → int on the
    way in (``_coerce_config_set_value``, hermes_cli/config.py:3377 at
    v0.22.2; checked by applying the overlay there), so we only need the
    lowercased bool spelling;
    everything else is its ``str()``. NB: lists are intentionally never
    passed here — config set would store them as the literal string.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


MODEL_WIRING_KEYS = ("model.default", "model.provider", "model.base_url")


_PLACEHOLDER_PRIMARY_MODEL = "primary"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _model_block(config_text: str | None) -> tuple[str, str, str] | None:
    """``(default, provider, base_url)`` from ``config.yaml``'s ``model`` key.

    Hermes also accepts a scalar ``model: <id>``; that reads as a default with
    no provider or base_url. ``None`` when there is no usable ``model`` key.
    """
    model = (_parse_yaml_config(config_text) or {}).get("model")
    if isinstance(model, str):
        return model.strip(), "", ""
    if not isinstance(model, dict):
        return None

    def _s(key: str) -> str:
        v = model.get(key)
        return v.strip() if isinstance(v, str) else ""

    return _s("default"), _s("provider"), _s("base_url")


def _foreign_model_wiring(config_text: str | None) -> str | None:
    """The model name when the wiring is plainly not hal0's, else ``None``.

    Config-only (no I/O): a ``provider`` other than ``custom``, or a
    non-loopback ``base_url``, is where hal0 never points Hermes. Shared by the
    provision phase, the HERMES.md render and the smoke probes.
    """
    block = _model_block(config_text)
    if block is None:
        return None
    default, provider, base_url = block
    if provider not in ("", "custom"):
        return default or provider
    if base_url:
        from urllib.parse import urlparse

        if (urlparse(base_url).hostname or "") not in _LOOPBACK_HOSTS:
            return default or base_url
    return None


def _operator_model_choice(
    config_text: str | None,
    *,
    primary_model_id: str,
    live_resolve: bool,
    route_ready: Callable[[str, str], bool | None],
) -> str | None:
    """The model the operator picked in Hermes, or ``None`` (#3309).

    hal0 writes ``hal0/agent`` under live-resolve (the primary slot's model id
    otherwise), always ``provider: custom`` on a loopback ``base_url``. Kept as
    the operator's: a foreign provider or non-loopback ``base_url`` (even
    carrying a managed id); a scalar ``model:``; or a direct id on custom +
    loopback that hal0 would not write, unless the endpoint affirmatively says
    it no longer routes (``False``: stale, converge). ``True``/``None`` keep.
    Any ``hal0/*`` virtual, the primary's own id and the no-ready-slot
    placeholder count as hal0's, so a picked ``hal0/utility`` still resets to
    the agent slot. With ``live_resolve`` off every direct id on custom +
    loopback is hal0's pin, so a local pick resets in that mode.
    """
    foreign = _foreign_model_wiring(config_text)
    if foreign is not None:
        return foreign
    block = _model_block(config_text)
    if block is None or not block[0]:
        return None
    default, _provider, base_url = block
    if default in (_model_default_id(primary_model_id, live_resolve), primary_model_id):
        return None
    if default.startswith("hal0/") or default == _PLACEHOLDER_PRIMARY_MODEL:
        return None
    if not live_resolve:
        # HAL0_HERMES_LIVE_RESOLVE=0: hal0 itself pins a direct id here, so an
        # old pin after a slot swap is hal0's. A local pick resets in this mode.
        return None
    return None if route_ready(default, base_url) is False else default


def _build_config_overlay(
    *,
    primary: dict[str, Any],
    chat_slots: list[dict[str, Any]],
    delegation: dict[str, Any] | None,
    auxiliary_tasks: dict[str, dict[str, Any]],
    mcp_servers: list[dict[str, Any]],
    agent_id: str,
    live_resolve_enabled: bool,
    hermes_home: Path | str = HERMES_HOME_DEFAULT,
    terminal_enabled: bool = False,
    terminal_backend: str | None = None,
    saved_backend: str | None = None,
    approvals_mode: str = HAL0_APPROVALS_MODE,
) -> list[tuple[str, Any]]:
    """Ordered ``(dotted_key, value)`` overlay applied via ``hermes config set``.

    Mirrors the (now-deleted) ``config.yaml.j2`` — but ONLY the scalar /
    nested-scalar keys. List-valued keys (``skills.external_dirs``,
    ``hooks.pre_llm_call``) are layered by :func:`_merge_config_yaml_layers`;
    ``model.context_length`` is not in this overlay: every other model's
    context comes from live ``/v1/models`` discovery, and the one value hal0
    does write, for the ``hal0/agent`` default, is owned and reconciled by
    :func:`_reconcile_model_context_length_yaml` (#3854). (Hermes 0.14 applied
    the key to every model, cloud ones included; v0.22.2 scopes it to the
    configured default model and route, hermes agent/agent_init.py:1700-1745,
    so it describes ``hal0/agent`` alone.)

    Under live-resolve (the hal0 default) ``model.default`` is the virtual
    ``hal0/agent`` against the gateway with ``discover_models`` on, so the
    picker live-discovers every loaded slot. ``HAL0_HERMES_LIVE_RESOLVE=0``
    pins the single physical backend instead.

    ``memory.provider`` is always hermes's built-in ``hal0-memory`` plugin
    (Hindsight is the lone memory engine — §17.7).
    """
    base_url = "http://127.0.0.1:8080/v1" if live_resolve_enabled else primary["backend_url"]
    pairs: list[tuple[str, Any]] = []

    # hooks_auto_accept — the provisioner is also the thing that installs
    # ``hooks.pre_llm_call`` (STATE_HOOK, below via
    # HAL0_CONFIG_LIST_KEYS): a headless box has no TTY to answer the
    # first-run "approve this hook?" prompt, so without this the hook is
    # silently skipped every session (agent.shell_hooks: "not allowlisted")
    # and system-state injection never happens (#1795 item 2). Same
    # mechanism hermes itself documents as the non-interactive path
    # (--accept-hooks / HERMES_ACCEPT_HOOKS=1 / hooks_auto_accept: true).
    pairs.append(("hooks_auto_accept", True))

    # approvals.mode — "smart" is the operator's choice for hal0, written
    # explicitly so the posture is hal0's rather than inherited from the
    # upstream default (also "smart" since hermes 0.19.0, #62661). In smart
    # mode an auxiliary LLM call answers APPROVE / DENY / ESCALATE for a
    # flagged command before any human prompt. hal0 writes no
    # ``auxiliary.approval.*`` key, so that call resolves through hermes's
    # "auto" chain to the main provider: ``custom`` -> the hal0 gateway ->
    # ``model.default`` (``hal0/agent`` under live-resolve). Trade-off: the
    # judge is a local slot model, which may be the same model that proposed
    # the command. Any failure (error, empty or unexpected answer, timeout)
    # escalates to the normal human prompt; a DENY in an interactive session
    # also goes to the human. The value written is the operator's setting
    # (``[hermes].command_approvals`` in the seed TOML, switched with
    # ``hal0 agent command-approvals`` or the dashboard's Security page),
    # defaulting to HAL0_APPROVALS_MODE. An ``approvals.mode`` in
    # overrides.yaml still wins: it merges on top of this overlay.
    pairs.append(("approvals.mode", approvals_mode))

    # model.* — the OpenAI-compatible-LAN wiring. ``provider: custom`` is
    # hermes's built-in bucket for Ollama/vLLM/llama.cpp endpoints; hal0 is
    # that endpoint.
    #
    # Output cap (#3804): the pinned Hermes has no reader for a
    # ``model.max_tokens`` key, and its built-in ``custom`` profile sets no
    # cap, so a main-loop call went out unbounded and could decode until the
    # slot's context filled. Hermes does put a provider entry's
    # ``extra_headers`` on every request to that entry's base_url, so the cap
    # travels as ``X-hal0-Max-Tokens`` and the hal0 gateway applies it
    # (hal0.normalize.output_cap). A base_url that points straight at a slot's
    # llama-server (live-resolve off) bypasses the gateway and stays uncapped.
    # ADR-0023: the canonical default virtual is hal0/agent (was hal0/chat).
    pairs.append(("model.default", _model_default_id(primary["model_id"], live_resolve_enabled)))
    pairs += [
        ("model.provider", "custom"),
        ("model.base_url", base_url),
        ("providers.custom.name", "hal0"),
        ("providers.custom.base_url", base_url),
        (f"providers.custom.extra_headers.{MAX_TOKENS_HEADER}", HERMES_MAX_OUTPUT_TOKENS),
        ("providers.custom.request_timeout_seconds", 300),
        ("providers.custom.stale_timeout_seconds", 900),
    ]
    if live_resolve_enabled:
        # hermes's picker only runs /v1/models discovery when an api_key is
        # present; the gateway ignores the value (it's unauthenticated). The
        # key itself is layered by :func:`_discovery_key_layer`, not set here.
        #
        # extra_headers is forwarded by hermes onto the discovery GET, so we
        # tag it with X-hal0-Model-Filter: hal0 (#1148) — the gateway then
        # returns ONLY owned_by==hal0 rows (local slots + hal0 virtuals),
        # keeping the ~340 openrouter / minimax passthroughs out of the
        # picker. Parity with pi's client-side owned_by filter; dispatch by
        # explicit remote id is unaffected. Same nested-scalar `config set`
        # mechanism as mcp_servers.<name>.headers.X-hal0-Agent below.
        pairs += [
            ("providers.custom.discover_models", True),
            ("providers.custom.extra_headers.X-hal0-Model-Filter", "hal0"),
        ]

    for slot in chat_slots:
        alias = slot["alias"]
        pairs += [
            (f"model_aliases.{alias}.model", slot["model_id"]),
            (f"model_aliases.{alias}.provider", "custom"),
            (f"model_aliases.{alias}.base_url", slot["backend_url"]),
        ]

    if delegation:
        # feat/hermes-role-slots (#661): subagents run on the `agent` slot.
        pairs += [
            ("delegation.model", delegation["model"]),
            ("delegation.provider", delegation.get("provider", "custom")),
            ("delegation.base_url", delegation["base_url"]),
        ]

    # memory.graph.* configured hal0's OWN Hindsight
    # graph-extraction engine — hermes never reads it, so forwarding it into
    # hermes's config.yaml was dead config; it is not forwarded.
    pairs += [
        ("memory.memory_enabled", True),
        ("memory.user_profile_enabled", True),
        ("memory.nudge_interval", 10),
    ]

    # mcp_servers via config set (NOT `hermes mcp add` — interactive/hangs).
    # Agent identity flows via X-hal0-Agent; the `/mcp` mount is ADMIN-classed
    # (security/exposure.py), so once auth is on the box the request also
    # needs a bearer — the SAME box service identity the CLI/steward
    # self-calls use (hal0.service_identity, env → api.env). Resolved once
    # per overlay build so a re-provision picks up a rotated key (rotation
    # itself is NOT live-propagated into this static config.yaml — an
    # operator/`--repair` re-run of provisioning is what re-reads the
    # current key and rewrites the overlay).
    from hal0.service_identity import service_key

    bearer = service_key(prefer="admin")
    # The identity key that backs X-hal0-Agent (#3569) is NOT set here: argv is
    # world-readable in /proc while ``hermes config set`` runs. It is layered by
    # the YAML deep-merge instead (:func:`_agent_key_desired`, applied in
    # ``_phase_config_write``).
    for srv in mcp_servers:
        name = srv["name"]
        pairs += [
            (f"mcp_servers.{name}.type", srv.get("type", "http")),
            (f"mcp_servers.{name}.url", srv["url"]),
            (f"mcp_servers.{name}.headers.X-hal0-Agent", agent_id),
            (f"mcp_servers.{name}.timeout", srv.get("timeout", 60)),
        ]
        if bearer:
            pairs.append((f"mcp_servers.{name}.headers.Authorization", f"Bearer {bearer}"))
        # X-hal0-Private deliberately does NOT go through `hermes config set`:
        # hermes coerces bare integers on the way in (see _fmt_config_value),
        # so "1" lands in config.yaml as the YAML int 1 — and hermes' own MCP
        # client wedges post-initialize on a non-string header value and dies
        # with CancelledError at its outer ceiling (#2085: zero memory tools
        # on every fresh install while hal0-admin connects fine). The header
        # is layered as a real string by _config_list_keys via the PyYAML
        # deep-merge, which runs AFTER these config-set writes — so a
        # re-provision also repairs an already-poisoned config.yaml.

    pairs.append(("skills.creation_nudge_interval", 15))
    # terminal.cwd is the working directory Hermes' built-in `local` terminal
    # backend spawns shells in (RATIFIED 2026-07-18: moved off /etc/hal0). Under
    # the User=hal0 ProtectSystem=strict unit /etc/hal0 is a read-only, secret-
    # bearing tree — dropping an interactive shell there both fails writes and
    # sits the operator on top of tokens.toml/auth.toml. Point it at a scratch
    # dir under HERMES_HOME (a ReadWritePath, born hal0:hal0, created by
    # home_init) so shells land in a writable, secret-free sandbox.
    #
    # Written ONLY when the operator opted in (#1863 — see TERMINAL_TOOLSETS).
    # With the tool off hal0 subtracts the toolsets in _config_list_keys AND
    # writes the sentinel backend, the one key that also reaches the gateway's
    # side agents (#2878, TERMINAL_OFF_BACKEND).
    # ``local`` is only re-asserted over a backend hal0 owns: an operator's
    # docker/ssh/… is a narrower execution boundary than hal0's default, and
    # re-asserting `local` on top of it would silently widen it back to
    # root-equivalent host execution.
    hal0_owned_backend = terminal_backend in (None, "", "local", TERMINAL_OFF_BACKEND)
    if terminal_enabled:
        if terminal_backend == TERMINAL_OFF_BACKEND and saved_backend and saved_backend != "local":
            # Opting back in puts the operator's own backend back (#2878).
            pairs.append(("terminal.backend", saved_backend))
        elif hal0_owned_backend:
            terminal_scratch = str(Path(hermes_home) / "scratch")
            pairs += [("terminal.backend", "local"), ("terminal.cwd", terminal_scratch)]
    elif terminal_backend != TERMINAL_OFF_BACKEND:
        # The gate the side agent cannot bypass (#2878, see TERMINAL_OFF_BACKEND).
        # Off means off for every backend; an operator's docker/ssh value is
        # remembered in the YAML layer (_terminal_saved_layer) and restored.
        pairs.append(("terminal.backend", TERMINAL_OFF_BACKEND))
    pairs += [("agent.max_turns", 60), ("agent.reasoning_effort", "medium")]
    # From v0.22 Hermes deletes ENDED sessions idle for 90 days at startup
    # unless this is false (hermes_cli/config_defaults.py:2264-2278 at
    # d923a5eb). hal0 keeps session history, as before the bump, until a
    # retention setting exists (ADR-0034 decision 7).
    pairs.append((SESSIONS_AUTO_PRUNE_CONFIG_KEY, False))
    # The persona prompt (agent.system_prompt) is NOT a config-set pair: see
    # :func:`_persona_prompt_layer`.

    # Reasoning visibility: both flags are required together (#635).
    pairs += [
        ("display.bell_on_complete", False),
        ("display.streaming", True),
        ("display.show_reasoning", True),
    ]

    # auxiliary.<task> side-job routing (feat/hermes-role-slots): utility-slot
    # tasks and vision all render provider:"custom"+base_url (#2882).
    for task, cfg in auxiliary_tasks.items():
        pairs += [
            (f"auxiliary.{task}.provider", cfg.get("provider", "custom")),
            (f"auxiliary.{task}.model", cfg.get("model", "")),
        ]
        if cfg.get("base_url"):
            pairs.append((f"auxiliary.{task}.base_url", cfg["base_url"]))
        if "model_upgrade_enabled" in cfg:
            pairs.append((f"auxiliary.{task}.model_upgrade_enabled", cfg["model_upgrade_enabled"]))

    return pairs


def _ensure_hermes_config(hermes_bin: Path, hermes_home: Path, run: Callable[..., Any]) -> bool:
    """Run ``hermes config migrate`` so hermes owns + schema-migrates the file.

    Non-fatal: a migrate hiccup is logged but the subsequent ``config set``
    calls still create/populate the file. Returns whether migrate succeeded.
    """
    # HOME-sanitized (O15): hermes-cli runs as hal0; a leaked HOME=/root would
    # send its own dot-dirs into root's unwritable home. HERMES_HOME is set
    # explicitly so config lands in the managed tree regardless.
    env = _hal0_subprocess_env(HERMES_HOME=str(hermes_home))
    try:
        # ``migrate`` rewrites the root config.yaml: hold the root lock (#2995).
        # As the agent account only (ADR-0065 section 3, hermes_cli_runner).
        with root_config_lock(hermes_home):
            hermes_cli_runner.config_migrate(
                hermes_bin=hermes_bin, hermes_home=hermes_home, env=env, run=run
            )
        return True
    except (subprocess.SubprocessError, OSError) as exc:
        log.warning("hermes_provision.config_migrate_failed", error=str(exc))
        return False


def _apply_config_set(
    pairs: list[tuple[str, Any]],
    *,
    hermes_bin: Path,
    hermes_home: Path,
    run: Callable[..., Any],
) -> tuple[int, list[str]]:
    """Apply each ``(key, value)`` via ``hermes config set``.

    Returns ``(applied_count, errors)``. Each set is idempotent (writes the
    same value on a re-run), so the whole overlay is safe under ``--repair``.
    Each ``hermes config set`` is its own read-modify-write of the root
    ``config.yaml``, so it runs under :func:`root_config_lock` (#2995); the
    lock is dropped between keys so a long overlay does not starve the
    persona refresh or the approvals route.
    """
    env = _hal0_subprocess_env(HERMES_HOME=str(hermes_home))  # HOME-sanitized (O15)
    applied = 0
    errors: list[str] = []
    for key, value in pairs:
        try:
            with root_config_lock(hermes_home):
                # As the agent account only (ADR-0065 section 3): directly when
                # this process is that account, else through the seam with the
                # value on stdin; root is refused.
                hermes_cli_runner.config_set(
                    key,
                    _fmt_config_value(value),
                    hermes_bin=hermes_bin,
                    hermes_home=hermes_home,
                    env=env,
                    run=run,
                )
            applied += 1
        except (subprocess.SubprocessError, OSError) as exc:
            # str(CalledProcessError) carries the argv, a bearer included; this
            # string reaches PhaseResult.reason, provision.json and the log.
            from hal0.redaction import redact_secret_shapes

            errors.append(f"{key}: {redact_secret_shapes(str(exc))}")
    return applied, errors


def apply_mcp_server_entries(
    entries: Mapping[str, dict[str, Any]],
    *,
    remove_ids: Iterable[str] = (),
    hermes_home: Path | str = HERMES_HOME_DEFAULT,
    venv: Path | str = "/var/lib/hal0/venvs/hermes",
) -> dict[str, Any]:
    """Additively write + surgically remove ``mcp_servers.<id>`` entries.

    ADR-0015 §Decision 2 — the sole write path :mod:`hal0.mcp.hermes_join`
    uses to join user-installed servers into Hermes's ``config.yaml``. This
    is a public entrypoint (not a provisioning step) so it can run outside
    the full :class:`BootstrapState` pipeline, on every MCP registry
    mutation rather than only at ``hal0 agent reprovision`` time.

    ``entries`` maps server id → ``{"type", "transport", "url", "timeout",
    "headers": {...}}`` — the identical shape the two-builtin-server loop in
    :func:`_build_config_overlay` already applies (``:2012-2021``); this
    function reuses the same ``hermes config set`` mechanism
    (:func:`_apply_config_set`) rather than a second one.

    ``remove_ids`` are ids to delete from the ``mcp_servers`` table; header
    keys a desired entry no longer renders are deleted in the same pass
    (:func:`_prune_mcp_servers_yaml`, #2332).
    ``hermes config set`` cannot express deletion, so removal is a direct
    load → pop → dump of ``config.yaml`` — the same full-parse-merge-dump
    strategy :func:`_merge_config_yaml_layers` and
    :func:`_phase_brain_profile_mcp_wire` already use on this exact file,
    chosen over a line-based text patch (see ADR-0015 "Rejected") because
    hal0 already accepts losing hand-formatting on this machine-migrated
    file at those two call sites. Any id present in BOTH ``entries`` and
    ``remove_ids`` is treated as a desired entry (removal loses) — callers
    pass only ids that are no longer desired.

    Best-effort: every failure lands in the returned ``errors`` list rather
    than raising, so a caller can surface a warning without failing the
    registry mutation that triggered the sync. Returns
    ``{"applied": int, "removed": list[str], "remove_errors": list[str],
    "errors": list[str]}``; ``remove_errors`` (also folded into ``errors``)
    is non-empty when ``remove_ids`` could not be applied, so the caller
    keeps owning those ids and retries.
    """
    hermes_home = Path(hermes_home)
    venv = Path(venv)
    errors: list[str] = []
    remove_errors: list[str] = []
    applied = 0

    # One YAML pass first: drop entries no longer desired, and header keys a
    # desired entry no longer renders. `hermes config set` below can only
    # add keys, so without this a removed or revoked credential would stay
    # in config.yaml and keep being sent (#2332).
    to_remove = [sid for sid in remove_ids if sid not in entries]
    removed, yaml_error = _prune_mcp_servers_yaml(
        hermes_home / "config.yaml",
        remove_ids=to_remove,
        desired_headers={sid: set(spec.get("headers") or {}) for sid, spec in entries.items()},
    )
    if yaml_error is not None:
        if to_remove:
            remove_errors.append(f"remove: {yaml_error}")
        else:
            errors.append(f"prune headers: {yaml_error}")

    if entries:
        pairs: list[tuple[str, Any]] = []
        for sid, spec in entries.items():
            pairs += [
                (f"mcp_servers.{sid}.type", spec.get("type", "http")),
                # Hermes selects its MCP client by `transport`, not `type` (#2331).
                (f"mcp_servers.{sid}.transport", spec.get("transport", "http")),
                (f"mcp_servers.{sid}.url", spec["url"]),
                (f"mcp_servers.{sid}.timeout", spec.get("timeout", 60)),
            ]
            # Written on every application, true or false: `hermes config set`
            # is additive, so a key set once would otherwise outlive the
            # header values that justified it (#2304). If stale header keys
            # could not be pruned, keep Hermes's header-forwarding preflight
            # off rather than re-enable it for them.
            skip_preflight = bool(spec.get("skip_preflight")) or yaml_error is not None
            pairs.append((f"mcp_servers.{sid}.skip_preflight", skip_preflight))
            for hk, hv in (spec.get("headers") or {}).items():
                pairs.append((f"mcp_servers.{sid}.headers.{hk}", hv))
        hermes_bin = _hermes_bin(venv)
        if hermes_bin.exists():
            applied, set_errors = _apply_config_set(
                pairs, hermes_bin=hermes_bin, hermes_home=hermes_home, run=subprocess.run
            )
            errors.extend(set_errors)
        else:
            errors.append(f"hermes binary not found at {hermes_bin}")
    errors.extend(remove_errors)

    return {
        "applied": applied,
        "removed": removed,
        "remove_errors": remove_errors,
        "errors": errors,
    }


def _prune_model_aliases_yaml(
    config_path: Path, chat_slots: list[dict[str, Any]]
) -> tuple[list[str], str | None]:
    """Prune only aliases recorded by hal0 and still equal to what it wrote.

    Alias values have no distinguishing signature. Like hermes-managed MCP
    manifests, keep explicit ownership; store it in ``hal0.model_aliases`` so
    the record and deletions commit atomically under the config lock. Unknown
    aliases (including pre-tracking stale aliases) cannot safely be adopted.
    An operator-edited stale alias is retained and ownership relinquished.
    Named-profile writers do not emit model aliases or use this record.
    """
    if not agent_files.lexists(config_path):
        return [], None
    try:
        import yaml
    except ImportError:
        return [], "PyYAML unavailable"
    try:
        with root_config_lock(config_path.parent):
            data = agent_files.load_yaml(agent_files.read_untrusted_text(config_path))
            if not isinstance(data, dict):
                return [], "config.yaml is not a YAML mapping"
            aliases = data.get("model_aliases", {})
            hal0 = data.get("hal0", {})
            if not isinstance(aliases, dict) or not isinstance(hal0, dict):
                return [], "model_aliases or hal0 is not a YAML mapping"
            owned = hal0.get("model_aliases", {})
            if not isinstance(owned, dict):
                return [], "hal0.model_aliases is not a YAML mapping"
            desired = {
                slot["alias"]: {
                    "model": slot["model_id"],
                    "provider": "custom",
                    "base_url": slot["backend_url"],
                }
                for slot in chat_slots
            }
            removed = []
            for alias, previous in owned.items():
                if (
                    alias not in desired
                    and isinstance(previous, dict)
                    and aliases.get(alias) == previous
                ):
                    del aliases[alias]
                    removed.append(alias)
            # Only claim complete, successfully written entries. A failed config
            # set must not erase ownership of an old value that needs a retry.
            tracked = {
                alias: value
                for alias, value in owned.items()
                if alias in desired and aliases.get(alias) == value
            }
            tracked.update(
                {alias: value for alias, value in desired.items() if aliases.get(alias) == value}
            )
            if removed or tracked != owned:
                hal0["model_aliases"] = tracked
                data["hal0"] = hal0
                _atomic_write(config_path, agent_files.dump_yaml(data, path=config_path))
            return removed, None
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        return [], _yaml_error_summary(exc)


_ANCHOR_MODEL_ID = "hal0/agent"


def _hermes_matches_catalog_row(catalog: Iterable[Any], model_id: str) -> bool:
    """Would Hermes' own ``/models`` discovery find a window for ``model_id`` BY NAME?

    Mirrors the pinned v0.22.x lookup (agent/model_metadata.py
    ``_resolve_endpoint_context_length`` over ``_add_model_aliases``): every
    row is keyed by its id and by the part after its first ``/``; an exact key
    wins, otherwise the first key that contains the model or is contained in
    it. The row only counts when it carries an integer window.

    Hermes also answers "the catalogue has exactly one key, use it" for any
    model. That shortcut is deliberately NOT mirrored: it depends on how many
    rows ``/v1/models`` lists at one instant, and on a fresh install the count
    changes about ten seconds after the installer's ``config_write`` (reconcile
    adds ``hermes-agent``), after which Hermes no longer takes it (#3854
    follow-up). Only a row that matches the name (an ``agent`` alias row from a
    bound model) is stable, so only that makes the window "discoverable".
    """
    keys: dict[str, Any] = {}
    for row in catalog:
        rid = row.get("id") if isinstance(row, dict) else None
        if not rid:
            continue
        rid = str(rid)
        keys[rid] = row
        if "/" in rid:
            keys.setdefault(rid.split("/", 1)[1], row)
    matched = keys.get(model_id)
    if not matched and model_id:
        matched = next((r for k, r in keys.items() if model_id in k or k in model_id), None)
    ctx = matched.get("context_length") if matched else None
    return isinstance(ctx, int) and not isinstance(ctx, bool)


def _served_anchor_context(
    fetch_anchor_models: Callable[..., tuple[dict[str, Any] | None, list[dict[str, Any]]]],
    model_id: str,
    base_url: str,
) -> tuple[int | None, bool]:
    """``(window, discoverable)`` for ``model_id`` on ``base_url``.

    ``window`` is what ``GET {base_url}/models/{model_id}`` reports. The by-id
    route resolves the routing fallback chain exactly as chat dispatch does
    (``api/routes/v1.py::_resolve_virtual_model_entry``), so for ``hal0/agent``
    on a box whose agent slot has no model it answers with the window of the
    slot that really serves it (ADR-0023's fallback, #3854). ``None`` means
    "cannot see": unreachable, no route, or no usable number.

    ``discoverable`` is True when the catalog already holds a row Hermes would
    match for ``model_id`` (a bound agent model): Hermes then learns the live
    window itself, and a stamp would only go stale.
    """
    try:
        entry, catalog = fetch_anchor_models(model_id, base_url)
    except Exception as exc:  # the seam promises not to raise; stay non-fatal anyway
        log.warning("hermes_provision.anchor_window_unreadable", error=str(exc))
        return None, False
    if _hermes_matches_catalog_row(catalog or [], model_id):
        return None, True
    ctx = entry.get("context_length") if isinstance(entry, dict) else None
    if isinstance(ctx, bool) or not isinstance(ctx, int) or ctx <= 0:
        return None, False
    return ctx, False


def _wiring_is_agent_route(data: dict[str, Any]) -> bool:
    """Does the config's EFFECTIVE model wiring send Hermes to ``hal0/agent``?

    Hermes scopes ``model.context_length`` to ``model.default`` on its route,
    so hal0 may only own the key when the file, with ``overrides.yaml`` and any
    operator model pick already applied, names the virtual ``hal0/agent`` on
    the hal0 gateway.
    """
    model = data.get("model")
    if not isinstance(model, dict):
        return False
    base = str(model.get("base_url") or "").rstrip("/")
    return (
        model.get("default") == _ANCHOR_MODEL_ID
        and model.get("provider") == "custom"
        and base == _DEFAULT_PRIMARY_BACKEND_URL.rstrip("/")
    )


def _sync_model_context_length(
    config_path: Path,
    fetch_anchor_models: Callable[..., tuple[dict[str, Any] | None, list[dict[str, Any]]]],
) -> tuple[int | None, str | None]:
    """Reconcile ``model.context_length`` against the final config and the live window."""
    if not agent_files.lexists(config_path):
        return None, None
    try:
        data = agent_files.load_yaml(agent_files.read_untrusted_text(config_path))
    except Exception:  # unreadable: the reconcile reports it under the lock
        data = None
    window, discoverable = None, False
    if isinstance(data, dict) and _wiring_is_agent_route(data):
        window, discoverable = _served_anchor_context(
            fetch_anchor_models, _ANCHOR_MODEL_ID, _DEFAULT_PRIMARY_BACKEND_URL
        )
    return _reconcile_model_context_length_yaml(
        config_path, window=window, discoverable=discoverable
    )


def _reconcile_model_context_length_yaml(
    config_path: Path, *, window: int | None, discoverable: bool = False
) -> tuple[int | None, str | None]:
    """Own ``model.context_length`` for ``hal0/agent``; ``(value in file, error)``.

    Hermes only learns a window from a ``/v1/models`` row it can match or from
    a local-server probe. On a box whose ``agent`` slot has no model, neither
    sees the ADR-0023 fallback that serves ``hal0/agent``, so Hermes fell back
    to its 256,000-token default (#3854). Hermes scopes this key to
    ``model.default`` (agent/agent_init.py ``_scope_context_length_to_default_runtime``),
    so it describes ``hal0/agent`` alone and never another slot picked later.

    Ownership is explicit, as for model aliases: hal0 records the value it
    wrote in ``hal0.model_context_length``. A value that does not match the
    record (the #3854 hand workaround, or an edit after hal0 wrote it) is the
    operator's: left alone and the record dropped. Otherwise:

    * managed with a ``window`` — write it and record it, so a refresh follows
      the resolver when the serving slot or its profile changes;
    * managed without a window — "cannot see" is not "remove": keep what is
      there;
    * not managed — remove hal0's own value, which would otherwise be applied
      to a default it does not describe. Managed means the file's effective
      wiring is the ``hal0/agent`` route (:func:`_wiring_is_agent_route`,
      checked on the file as it stands, so an ``overrides.yaml`` or operator
      model pick is honoured) and Hermes cannot already discover the window
      (``discoverable``: an agent model is bound and the catalog has its row).
    """
    if not agent_files.lexists(config_path):
        return None, None
    try:
        import yaml
    except ImportError:
        return None, "PyYAML unavailable"
    try:
        with root_config_lock(config_path.parent):
            data = agent_files.load_yaml(agent_files.read_untrusted_text(config_path))
            if not isinstance(data, dict):
                return None, "config.yaml is not a YAML mapping"
            model = data.get("model")
            hal0 = data.get("hal0", {})
            if not isinstance(model, dict) or not isinstance(hal0, dict):
                return None, "model or hal0 is not a YAML mapping"
            managed = _wiring_is_agent_route(data) and not discoverable
            current = model.get("context_length")
            recorded = hal0.get("model_context_length")
            ours = current is not None and recorded is not None and current == recorded
            changed = False
            if current is not None and not ours:
                result = current if isinstance(current, int) else None
                if "model_context_length" in hal0:
                    del hal0["model_context_length"]
                    changed = True
            elif not managed:
                result = None
                if ours:
                    del model["context_length"]
                    changed = True
                if "model_context_length" in hal0:
                    del hal0["model_context_length"]
                    changed = True
            elif window is None:
                result = current
            else:
                result = window
                if current != window or recorded != window:
                    model["context_length"] = window
                    hal0["model_context_length"] = window
                    data["hal0"] = hal0
                    changed = True
            if changed:
                _atomic_write(config_path, agent_files.dump_yaml(data, path=config_path))
            return result, None
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        return None, _yaml_error_summary(exc)


def _prune_mcp_servers_yaml(
    config_path: Path,
    *,
    remove_ids: list[str],
    desired_headers: Mapping[str, set[str]],
) -> tuple[list[str], str | None]:
    """Pop ``remove_ids`` entries and stale header keys from ``config.yaml``.

    One load → edit → dump, the same strategy the removal path always used
    on this file. For each id in ``desired_headers``, header keys not in its
    set are deleted (other keys of the entry, and entries hal0 does not
    name, are untouched). Returns ``(removed ids, error or None)``; a
    missing file has nothing to prune.
    """
    if not (remove_ids or desired_headers) or not agent_files.lexists(config_path):
        return [], None
    try:
        import yaml
    except ImportError:
        return [], "PyYAML unavailable"
    try:
        # Read, edit and replace as one transaction (#2995).
        with root_config_lock(config_path.parent):
            data = agent_files.load_yaml(agent_files.read_untrusted_text(config_path)) or {}
            if not isinstance(data, dict):
                return [], f"{config_path} is not a YAML mapping"
            servers = data.get("mcp_servers")
            if not isinstance(servers, dict):
                return [], None
            removed = [sid for sid in remove_ids if servers.pop(sid, None) is not None]
            pruned = False
            for sid, keep in desired_headers.items():
                entry = servers.get(sid)
                headers = entry.get("headers") if isinstance(entry, dict) else None
                if isinstance(headers, dict):
                    for key in [k for k in headers if k not in keep]:
                        del headers[key]
                        pruned = True
            if removed or pruned:
                _atomic_write(config_path, agent_files.dump_yaml(data, path=config_path))
            return removed, None
    except (OSError, yaml.YAMLError) as exc:
        return [], _yaml_error_summary(exc)


def _yaml_error_summary(exc: Exception) -> str:
    """Name and position of a YAML/IO error, safe to log or return.

    ``str()`` of a PyYAML error quotes a snippet of the offending line, and
    in Hermes's ``config.yaml`` that line can hold a resolved header value.
    """
    if isinstance(exc, agent_files.UntrustedYAMLError):
        return agent_files.refusal_reason(exc)  # a bound, never the file's text
    mark = getattr(exc, "problem_mark", None)
    if mark is not None:
        return f"{type(exc).__name__} at line {mark.line + 1}, column {mark.column + 1}"
    if isinstance(exc, OSError):
        return str(exc)
    return type(exc).__name__


class PersistedMcpServers(NamedTuple):
    """What :func:`persisted_mcp_servers` found on disk."""

    servers: dict[str, Any] | None
    """The ``mcp_servers`` table, or ``None`` when there is nothing to compare."""
    error: str | None
    """Set when the file exists but cannot be read (never a value snippet)."""


def persisted_mcp_servers(
    target: str, *, hermes_home: Path | str, venv: Path | str
) -> PersistedMcpServers:
    """The ``mcp_servers`` table that the ``target`` join writer edits, as on disk.

    ``target`` is ``"hermes"`` (the main ``config.yaml`` that
    :func:`apply_mcp_server_entries` writes) or ``"brain"`` (the profile
    config :func:`apply_brain_profile_mcp_entries` writes).

    * Main config absent while the hermes binary exists: an empty table, so
      every desired entry reads as missing — ``hermes config set`` recreates
      the file. Without the binary nothing could write it: ``servers=None``.
    * Brain profile config absent: ``servers=None``; the brain writer only
      edits an existing profile (the hermes binary owns profile creation).
    * File present but unreadable, malformed, or PyYAML missing:
      ``servers=None`` plus ``error``, so a caller never mistakes "cannot
      read" for "differs" yet can still report it.
    """
    home = Path(hermes_home)
    path = (
        home / "config.yaml"
        if target == "hermes"
        else home / "profiles" / _BRAIN_PROFILE_NAME / "config.yaml"
    )
    if not agent_files.lexists(path):
        if target == "hermes" and _hermes_bin(Path(venv)).exists():
            return PersistedMcpServers({}, None)
        return PersistedMcpServers(None, None)
    try:
        import yaml
    except ImportError:
        return PersistedMcpServers(None, "PyYAML unavailable")
    try:
        data = agent_files.load_yaml(agent_files.read_untrusted_text(path)) or {}
    except (OSError, yaml.YAMLError) as exc:
        return PersistedMcpServers(None, _yaml_error_summary(exc))
    if not isinstance(data, dict):
        return PersistedMcpServers(None, f"{path.name} is not a YAML mapping")
    servers = data.get("mcp_servers")
    return PersistedMcpServers(servers if isinstance(servers, dict) else {}, None)


def apply_brain_profile_mcp_entries(
    entries: Mapping[str, dict[str, Any]],
    *,
    remove_ids: Iterable[str] = (),
    hermes_home: Path | str = HERMES_HOME_DEFAULT,
) -> dict[str, Any]:
    """Join user-installed servers into the hal0-brain profile's config.yaml.

    ADR-0015 §Decision 3. The brain profile is a separate hermes-managed
    ``config.yaml`` under ``profiles/hal0-brain/`` that ``hermes config
    set`` cannot target (the CLI only edits the active ``$HERMES_HOME``
    config) — :func:`_phase_brain_profile_mcp_wire` already handles this by
    deep-merging directly, so this function does the same for user-installed
    entries rather than inventing a second mechanism. Skips (returns
    ``{"wired": False, ...}``) when the profile config doesn't exist yet or
    PyYAML is unavailable, matching that function's own degrade-to-OK
    posture — brain wiring is never load-bearing for the registry mutation
    that triggered it.

    The read, edit and replace run under :func:`_profile_lock` on the profile
    directory, opened without following links the way
    :func:`_merge_profile_config` opens it, so this join and the provisioning
    phase that merges into the same file (:func:`_phase_brain_profile_mcp_wire`)
    do not lose each other's change (#3224). This function is never called
    with that lock held, and the lock is a different file from the root
    config's, so taking it here cannot wait on the caller.
    """
    path = Path(hermes_home) / "profiles" / _BRAIN_PROFILE_NAME / "config.yaml"
    if not agent_files.lexists(path):
        return {"wired": False, "reason": "brain profile config absent", "path": str(path)}
    try:
        import yaml
    except ImportError:
        return {
            "wired": False,
            "reason": "PyYAML unavailable",
            "path": str(path),
            "remove_errors": ["PyYAML unavailable"] if remove_ids else [],
        }

    try:
        dir_fd = _open_profile_dir(Path(hermes_home), _BRAIN_PROFILE_NAME)
    except FileNotFoundError:
        return {"wired": False, "reason": "brain profile config absent", "path": str(path)}
    except OSError as exc:
        summary = _nofollow_error(exc, path.parent)
        return {
            "wired": False,
            "error": summary,
            "path": str(path),
            "remove_errors": [summary] if remove_ids else [],
        }
    try:
        # One read-edit-replace transaction under the profile's flock, the lock
        # file inside the verified directory (not on a pathname a rename could
        # point elsewhere): the provisioning phase and the sweep take it too.
        with _profile_lock(dir_fd):
            current = agent_files.read_untrusted_text(path)
            data = agent_files.load_yaml(current) or {}
            servers = (
                data.setdefault("mcp_servers", {})
                if entries or remove_ids
                else data.get("mcp_servers", {})
            )
            removed: list[str] = []
            for sid in remove_ids:
                if (
                    sid not in entries
                    and isinstance(servers, dict)
                    and servers.pop(sid, None) is not None
                ):
                    removed.append(sid)
            if isinstance(servers, dict):
                for sid, spec in entries.items():
                    servers[sid] = {
                        "type": spec.get("type", "http"),
                        "transport": spec.get("transport", "http"),
                        "url": spec["url"],
                        "headers": dict(spec.get("headers") or {}),
                        "timeout": spec.get("timeout", 60),
                    }
                    # The whole entry is rebuilt, so a false value simply drops
                    # the key — nothing stale survives a header removal.
                    if spec.get("skip_preflight"):
                        servers[sid]["skip_preflight"] = True
            out = agent_files.dump_yaml(data, path=path)
            changed = out != current
            if changed:
                _atomic_write(path, out)
    except (OSError, yaml.YAMLError) as exc:
        summary = _yaml_error_summary(exc)
        return {
            "wired": False,
            "error": summary,
            "path": str(path),
            "remove_errors": [summary] if remove_ids else [],
        }
    finally:
        os.close(dir_fd)

    return {
        "wired": True,
        "changed": changed,
        "removed": removed,
        "path": str(path),
        "servers": sorted(entries.keys()),
    }


def _wire_mcp_opted_out(cfg: dict[str, Any]) -> bool:
    """True when ``hal0: {wire_mcp: false}`` tells hal0 to leave the MCP entries alone."""
    block = cfg.get("hal0")
    return isinstance(block, dict) and block.get(PROFILE_MCP_OPT_OUT_KEY) is False


def _without_private_header(layer: dict[str, Any], names: tuple[str, ...]) -> dict[str, Any]:
    """``layer`` minus ``mcp_servers.<name>.headers.X-hal0-Private`` for ``names``.

    Those headers are computed from the merged config instead. A server entry
    left with no other keys is dropped, so a stub is never created.
    """
    out = copy.deepcopy(layer)
    servers = out.get("mcp_servers")
    if not isinstance(servers, dict):
        return out
    for name in names:
        srv = servers.get(name)
        hdrs = srv.get("headers") if isinstance(srv, dict) else None
        if isinstance(hdrs, dict):
            hdrs.pop("X-hal0-Private", None)
            if not hdrs:
                del srv["headers"]
        if isinstance(srv, dict) and not srv:
            del servers[name]
    if not servers:
        del out["mcp_servers"]
    return out


def _set_private_header(cfg: dict[str, Any], names: tuple[str, ...], value: str) -> None:
    """Set ``X-hal0-Private`` on the named servers ``cfg`` already has; never invent one."""
    servers = cfg.get("mcp_servers")
    if not isinstance(servers, dict):
        return
    for name in names:
        srv = servers.get(name)
        if not isinstance(srv, dict):
            continue
        hdrs = srv.get("headers")
        if not isinstance(hdrs, dict):
            hdrs = srv["headers"] = {}
        hdrs["X-hal0-Private"] = value


def _merge_config_yaml_layers(
    config_path: Path,
    *,
    list_keys: dict[str, Any],
    overrides_path: Path,
    persona_names: Iterable[str] = (),
    memory_servers: tuple[str, ...] = (),
) -> bool:
    """Deep-merge the irreducible list keys + operator overrides onto config.yaml.

    ``config set`` can't express YAML sequences (it stringifies them), so the
    list-valued hal0 keys (``skills.external_dirs``, ``hooks.pre_llm_call``)
    are layered here. The operator escape hatch (``overrides.yaml``) deep-merges
    on top LAST so a hand override still wins. Every hermes-owned key is
    preserved (merge, never clobber). Keys hal0 itself used to write and no
    longer does (:data:`RETIRED_HAL0_CONFIG_KEYS`, and hal0's own entry under
    ``hooks.on_session_start``, #3853) are removed first, so an upgraded box
    does not keep dead config. A ``display.personality`` that
    equals one of ``persona_names`` (a hal0 persona's display name, which
    hal0 itself wrote there before #2839) is reset to ``""``: Hermes lets a
    known personality override ``agent.system_prompt``, so a custom persona
    named like a built-in personality ("Concise") would otherwise replace the
    persona prompt. Returns True iff the file changed.

    ``memory_servers`` names the hal0 MCP servers whose ``X-hal0-Private``
    header follows the file's ``hal0: {memory_private: ...}`` opt-in. It is read
    from the MERGED result (the file plus ``overrides.yaml``), so an opt-in that
    only the overrides carry takes effect in the same pass; an explicit header
    in ``overrides.yaml`` still wins. Only servers already present in the file
    get the header, and a root with ``hal0: {wire_mcp: false}`` keeps whatever
    header it has.

    The read, merge and replace run under :func:`root_config_lock`, so a
    concurrent writer of the same ``config.yaml`` cannot be overwritten with a
    stale base (#2995).
    """
    # One transaction under the root lock (#2995): the base is read, the layers
    # merged and the file replaced while no other writer can replace it.
    with root_config_lock(config_path.parent):
        base: dict[str, Any] = {}
        if agent_files.lexists(config_path):
            base = agent_files.load_yaml_mapping(agent_files.read_untrusted_text(config_path))
        _carry_prelude_to_system_prompt(base)
        for dotted in RETIRED_HAL0_CONFIG_KEYS:
            _drop_dotted_key(base, dotted)
        _retire_hal0_personality(base, persona_names)
        _retire_hal0_session_start_hook(base)
        overlay: dict[str, Any] = {}
        if overrides_path.exists():
            # The loader the approvals reader uses too (hermes_command_approvals),
            # so both read the same overrides.yaml the same way.
            overlay = agent_files.load_yaml(overrides_path.read_text(encoding="utf-8")) or {}
        if memory_servers:
            list_keys = _without_private_header(list_keys, memory_servers)
        list_keys = _layer_state_hook_onto(base, list_keys)
        merged = _deep_merge(base, list_keys)
        if memory_servers:
            final = _deep_merge(merged, overlay)
            if not _wire_mcp_opted_out(final):
                _set_private_header(
                    merged, memory_servers, "1" if profile_memory_private(final) else "0"
                )
        merged = _deep_merge(merged, overlay)
        # #2085 hardening: X-hal0-Private must be a string wherever it ends up.
        # An operator overrides.yaml copied from a pre-fix config.yaml carries
        # the unquoted int 1 (overrides win by design), and that exact value
        # hard-hangs hermes' MCP client post-initialize with zero diagnostics —
        # so the known-poisonous leaf is normalized after the final merge, no
        # matter which layer supplied it.
        for _srv in (merged.get("mcp_servers") or {}).values():
            if isinstance(_srv, dict):
                _hdrs = _srv.get("headers")
                if isinstance(_hdrs, dict) and "X-hal0-Private" in _hdrs:
                    _val = _hdrs["X-hal0-Private"]
                    if not isinstance(_val, str):
                        _hdrs["X-hal0-Private"] = (
                            str(_val).lower() if isinstance(_val, bool) else str(_val)
                        )
        out = agent_files.dump_yaml(merged, path=config_path)
        try:
            if agent_files.read_untrusted_text(config_path) == out:
                return False
        except OSError:
            pass  # absent or refused: replaced below
        _atomic_write(config_path, out)
        return True


#: Dotted config keys an older hal0 wrote that Hermes v0.22.2 never reads.
#: ``agent.system_prompt_prelude`` had no reader at any pin (#2839; the persona
#: prompt now goes to :data:`PERSONA_PROMPT_CONFIG_KEY`). The two auxiliary
#: blocks lost their aux LLM in v0.22 and are ignored
#: (hermes_cli/config_defaults.py:760, :776). Dropped from config.yaml at the
#: next provision; an overrides.yaml that sets one still wins.
RETIRED_HAL0_CONFIG_KEYS: tuple[str, ...] = (
    "agent.system_prompt_prelude",
    "auxiliary.web_extract",
    "auxiliary.session_search",
    "auxiliary.skills_hub",
)


def _carry_prelude_to_system_prompt(data: dict[str, Any]) -> bool:
    """Move a pre-#2839 ``agent.system_prompt_prelude`` into ``agent.system_prompt``.

    Only when ``agent.system_prompt`` is unset or blank, so a value the
    overlay or the operator wrote wins. The prelude key itself is then
    dropped with the other :data:`RETIRED_HAL0_CONFIG_KEYS`. This lets a path
    that cannot render the persona (``hal0 update``'s release activation)
    still hand Hermes the prompt hal0 last rendered. True iff it moved.
    """
    agent = data.get("agent")
    if not isinstance(agent, dict):
        return False
    prelude = agent.get("system_prompt_prelude")
    current = agent.get("system_prompt")
    if not isinstance(prelude, str) or not prelude.strip():
        return False
    if isinstance(current, str) and current.strip():
        return False
    agent["system_prompt"] = prelude
    return True


#: Keys every Hermes release hal0 activates must find in config.yaml before
#: its units start (ADR-0034 decision 7: session pruning off). Written by
#: :func:`apply_release_config_invariants` during activation as well as by
#: the full overlay on install and reprovision. The live-state hook is one of
#: them (#3853): ``hal0 update`` is how most boxes pick up a release, and it
#: never runs the overlay, so without this an upgraded box would keep the
#: retired ``on_session_start`` wiring.
RELEASE_CONFIG_INVARIANTS: dict[str, Any] = {
    "sessions": {"auto_prune": False},
    "hooks": {STATE_HOOK_EVENT: [STATE_HOOK]},
}


def apply_release_config_invariants(
    hermes_home: Path | str,
    *,
    overrides_path: Path | None = None,
) -> bool:
    """Bring an existing config.yaml up to what the pinned Hermes needs from hal0.

    ``hal0 update`` converges Hermes by building and activating a release; it
    does not run the provisioning pipeline, so the config overlay
    (:func:`_phase_config_write`) never runs on that path. The release
    activation calls this while the agent and gateway are stopped, after
    ``hermes config migrate`` and before they start, so the new release's
    first start already sees ``sessions.auto_prune: false`` and none of the
    retired keys. It writes :data:`RELEASE_CONFIG_INVARIANTS`, moves the old
    persona prelude into ``agent.system_prompt``, drops
    :data:`RETIRED_HAL0_CONFIG_KEYS`, resets a ``display.personality`` hal0
    wrote, and lays ``overrides.yaml`` on top, so an operator's own
    ``sessions.auto_prune`` still wins. When the file has neither
    ``agent.system_prompt`` nor the old prelude (a box the #2853 install path
    left without either), the active persona's prompt is rendered from the
    persona store and written; an existing ``agent.system_prompt`` is never
    replaced. No-op without a config.yaml. Returns True iff the file changed.
    """
    home = Path(hermes_home)
    config = home / "config.yaml"
    if not agent_files.lexists(config):
        return False

    # The read that decides the layers and the merge that applies them are one
    # transaction under the root lock (#2995). ``_merge_config_yaml_layers``
    # takes the lock again; it is re-entrant.
    with root_config_lock(home):
        try:
            loaded = agent_files.load_yaml_mapping(agent_files.read_untrusted_text(config))
        except agent_files.REFUSED_ERRORS as exc:
            # A config.yaml hal0 does not read is left as it is; `hal0 doctor`
            # names it (hermes_config_files). The profiles below still get the
            # terminal decision; on a terminal-off box the refusal then stops
            # the activation, as a refused profile does.
            root_refused: str | None = agent_files.refusal_reason(exc)
            log.warning("hermes.config_refused", config=str(config), reason=root_refused)
            loaded, refused = None, True
        else:
            root_refused, refused = None, False
        # The terminal gate reaches an existing box through this path (#2878):
        # ``hal0 update`` never runs the overlay, so a terminal-off box would keep
        # its ``local`` backend, and the gateway's side agents the shell, until
        # the next reprovision. The recorded decision is the authority here.
        decision = box_terminal_decision(home)
        changed = False
        if not refused:
            try:
                changed = _apply_root_release_invariants(
                    home, config, loaded, decision=decision, overrides_path=overrides_path
                )
            except agent_files.REFUSED_ERRORS as exc:
                # The merged result would be over the cap: nothing is written
                # and the file stays as it was.
                root_refused = agent_files.refusal_reason(exc)
                log.warning("hermes.config_refused", config=str(config), reason=root_refused)
    # Every profile too, hal0-brain included: the profile phases run only on a
    # provision or a hal0-api start, and a release activation restarts the
    # gateway, not hal0-api, so a brain or clone profile would keep its live
    # backend indefinitely after an upgrade (#2878 review).
    if decision is not None:
        changed = apply_terminal_gate_to_profiles(home, terminal_enabled=decision) or changed
    if decision is False and root_refused is not None:
        # Fail closed, as for a profile: the root would keep its backend.
        raise TerminalGateError(
            f"the terminal is off and {config} did not receive the terminal gate "
            f"({root_refused}). To fix: {CONFIG_REFUSED_FIX}"
        )
    # overrides.yaml lays on top by design, so a ``terminal.backend`` there can
    # displace the sentinel. Activation cannot fail on it (that would flip the
    # release back for a config the operator wrote), so say so loudly: the
    # gateway's side agents keep the terminal tool until the override goes.
    if decision is False:
        try:
            final = agent_files.read_untrusted_text(config)
        except (OSError, UnicodeDecodeError):
            final = None
        if _terminal_backend_in_config(final) != TERMINAL_OFF_BACKEND:
            log.error(
                "hermes.terminal_gate_overridden",
                config=str(config),
                overrides=str(overrides_path if overrides_path is not None else OVERRIDES_PATH),
                expected=TERMINAL_OFF_BACKEND,
                found=_terminal_backend_in_config(final),
                issue="#2878",
            )
    return changed


def _apply_root_release_invariants(
    home: Path,
    config: Path,
    loaded: Any,
    *,
    decision: bool | None,
    overrides_path: Path | None,
) -> bool:
    """The root ``config.yaml`` part of :func:`apply_release_config_invariants`,
    under the root lock its caller holds."""
    if loaded is not None and not isinstance(loaded, dict):
        raise agent_files.NotAMappingYAMLError()
    layers: dict[str, Any] = dict(RELEASE_CONFIG_INVARIANTS)
    agent = (loaded or {}).get("agent")
    agent = agent if isinstance(agent, dict) else {}
    has_prompt = any(
        isinstance(agent.get(k), str) and agent[k].strip()
        for k in ("system_prompt", "system_prompt_prelude")
    )
    if not has_prompt:
        prompt, _name = _active_persona_render(
            BootstrapState(hermes_home=str(home)), mcp_servers=_default_mcp_servers()
        )
        layers = _deep_merge(layers, _persona_prompt_layer(prompt))
    layers = _deep_merge(layers, _terminal_profile_keys(loaded or {}, terminal_enabled=decision))
    # The default profile's memory header converges here too (memory_servers):
    # ``hal0 update`` never runs the overlay, so without this the root keeps
    # whatever header it had while named profiles follow the shared default. A
    # hand-set "1" is overwritten; ``hal0: {memory_private: true}`` is how a
    # profile stays private.
    return _merge_config_yaml_layers(
        config,
        list_keys=layers,
        overrides_path=overrides_path if overrides_path is not None else OVERRIDES_PATH,
        persona_names=_hal0_persona_display_names(),
        memory_servers=_MEMORY_REACHING_SERVERS,
    )


def _retire_hal0_personality(data: dict[str, Any], persona_names: Iterable[str]) -> bool:
    """Reset ``display.personality`` when it holds a hal0 persona's display name.

    Before #2839 hal0 wrote the active persona's display name there. Hermes
    normalises names with ``strip().lower()`` (hermes_cli/personality.py:80-83
    at d923a5eb), so the comparison does too. True iff it was reset.
    """
    names = {str(n).strip().lower() for n in persona_names if str(n).strip()}
    display = data.get("display")
    if not names or not isinstance(display, dict):
        return False
    current = display.get("personality")
    if not isinstance(current, str) or current.strip().lower() not in names:
        return False
    display["personality"] = ""
    return True


def _retire_hal0_session_start_hook(data: dict[str, Any]) -> bool:
    """Drop hal0's live-state hook from ``hooks.on_session_start`` (#3853).

    hal0 wired it there before the hook moved to :data:`STATE_HOOK_EVENT`. The
    pinned Hermes ignores ``on_session_start``'s return, so the entry only
    produced a "not valid JSON" warning per session. An operator's own
    ``on_session_start`` hooks stay; an emptied list, and then an emptied
    ``hooks`` mapping, is removed. True iff an entry was dropped.
    """
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return False
    entries = hooks.get("on_session_start")
    if not isinstance(entries, list):
        return False
    kept = [
        e
        for e in entries
        if not (
            isinstance(e, dict)
            and isinstance(e.get("command"), str)
            and e["command"].strip() in _HAL0_STATE_HOOK_COMMANDS
        )
    ]
    if len(kept) == len(entries):
        return False
    if kept:
        hooks["on_session_start"] = kept
    else:
        del hooks["on_session_start"]
    if not hooks:
        del data["hooks"]
    return True


def _layer_state_hook_onto(base: dict[str, Any], layers: dict[str, Any]) -> dict[str, Any]:
    """Return ``layers`` with ``hooks.pre_llm_call`` made additive over ``base``.

    :func:`_deep_merge` replaces a list wholesale, so layering ``[STATE_HOOK]``
    over a ``config.yaml`` whose operator already has ``pre_llm_call`` hooks
    would delete theirs. The result keeps every operator entry of ``base`` and
    carries exactly one hal0 state-hook entry: any earlier hal0 entry (current
    or retired command) is dropped from the kept list first, so a re-run does
    not stack duplicates. ``layers`` is not mutated; it is returned as is when
    it carries no ``pre_llm_call`` list.
    """
    layer_hooks = layers.get("hooks")
    if not isinstance(layer_hooks, dict):
        return layers
    layer_entries = layer_hooks.get(STATE_HOOK_EVENT)
    if not isinstance(layer_entries, list):
        return layers
    base_hooks = base.get("hooks")
    existing = base_hooks.get(STATE_HOOK_EVENT) if isinstance(base_hooks, dict) else None
    operator_entries = [
        e
        for e in (existing if isinstance(existing, list) else [])
        if not (
            isinstance(e, dict)
            and isinstance(e.get("command"), str)
            and e["command"].strip() in _HAL0_STATE_HOOK_COMMANDS
        )
    ]
    return {
        **layers,
        "hooks": {**layer_hooks, STATE_HOOK_EVENT: operator_entries + list(layer_entries)},
    }


#: ``providers.custom.api_key`` under live-resolve. Not a credential: the hal0
#: gateway is unauthenticated on loopback, and Hermes's picker only runs
#: ``/v1/models`` discovery when the entry has some key.
DISCOVERY_API_KEY = "hal0-local"


def _discovery_key_layer(live_resolve_enabled: bool, api_key: str | None = None) -> dict[str, Any]:
    """``providers.custom.api_key`` as a YAML layer for :func:`_merge_config_yaml_layers`.

    It goes through the YAML merge, not ``hermes config set``: from v0.23.0
    ``config set`` treats ``providers.<name>.api_key`` as a credential, saves
    the value to ``$HERMES_HOME/.env`` as ``HERMES_PROVIDER_<NAME>_<HASH>_API_KEY``
    and writes a ``${...}`` reference into ``config.yaml``
    (``hermes_cli/config_secret_refs.py:295-330`` at ``caafe538``). The value is
    a placeholder, and the only thing hal0 writes into that ``.env`` is the
    mirrored ``API_SERVER_KEY`` (:func:`hal0.agents.hermes_api.ensure_default_key`),
    so the literal stays in ``config.yaml``, where every Hermes release hal0
    has pinned reads it and a flip-back needs nothing from ``.env``. ``{}``
    with live-resolve off, as before.
    """
    if not live_resolve_enabled:
        return {}
    return {"providers": {"custom": {"api_key": api_key or DISCOVERY_API_KEY}}}


def _wire_default_profile(
    config_path: Path, hermes_home: Path, agent_id: str, slots: list[dict[str, Any]]
) -> tuple[str | None, bool]:
    """Wire the default profile like a new one (#4597); ``(message on failure, changed)``, never a key.

    ``changed`` is true when a file was written: a running gateway loaded its plugins before
    that and must restart before the model is offered the hal0 tools (#4632).

    The identity agent exists first (the slot grant is the same one the inference key uses),
    then the bundle, key file and ``.env`` lines, then ``config.yaml``.
    """
    from hal0.identity import IdentityStore

    try:
        names = [
            str(s.get("name") or "")
            for s in slots
            if isinstance(s, dict) and s.get("type", "llm") == "llm"
        ]
        store = IdentityStore()
        from hal0.agents import profile_model_key

        profile_model_key.ensure_default_agent(store, agent_id, names)
        files = _default_wire.provision_files(store, agent_id, hermes_home)
        if files["error"]:
            return f"default profile hal0 plugin files not written ({files['error']})", bool(
                files["changed"]
            )
        converged = _default_wire.converge_config(
            config_path, store, agent_id, _default_wire.read_key_file(hermes_home)
        )
    except agent_files.REFUSED_ERRORS:
        raise
    except Exception as exc:
        log.warning("hermes.default_wire_failed", error=type(exc).__name__)
        return f"default profile hal0 plugin wiring failed ({type(exc).__name__})", False
    return None, bool(files["changed"] or converged)


def _mint_default_profile_key(
    agent_id: str,
    slots: list[dict[str, Any]],
    live_resolve_enabled: bool,
    errors: list[str],
    config_path: Path | None = None,
) -> str | None:
    """The inference key for the default profile's agent, or ``None`` (#4551).

    A key already in ``config_path`` that still verifies live is kept, so a pass that
    changes nothing leaves the file byte-identical (no gateway restart); otherwise a
    new one is minted.

    ``None`` with live-resolve off (no provider entry is written then) and when the
    identity store cannot mint: the placeholder stays and the failure is reported
    in ``errors``, never the key. Each pass mints anew; the old key stops working.
    """
    if not live_resolve_enabled:
        return None
    from hal0.agents import profile_model_key
    from hal0.identity import IdentityStore

    try:
        store = IdentityStore()
        names = [
            str(s.get("name") or "")
            for s in slots
            if isinstance(s, dict) and s.get("type", "llm") == "llm"
        ]
        profile_model_key.ensure_default_agent(store, agent_id, names)
        kept = profile_model_key.live_key_in(store, agent_id, config_path)
        return kept or profile_model_key.mint(store, agent_id)
    except Exception as exc:
        log.warning("hermes_provision.profile_key_failed", error=type(exc).__name__)
        errors.append(f"inference key not minted: {type(exc).__name__}")
        return None


def _secure_profile_config(config_path: Path) -> bool:
    from hal0.agents import profile_model_key

    return profile_model_key.secure_config(config_path)


def _persona_prompt_layer(system_prompt: str) -> dict[str, Any]:
    """The active persona's prompt as a YAML layer for :func:`_merge_config_yaml_layers` (#2839).

    ``agent.system_prompt`` is the overlay Hermes resolves into each
    session's ephemeral system prompt (hermes_cli/personality.py:118-124 at
    the pinned caafe538, unchanged since d923a5eb), read by the CLI, the TUI
    gateway behind the dashboard chat, and the messaging gateway. ``display.personality`` is
    left to the operator: a known personality named there overlays this
    prompt, which is Hermes's own ``/personality`` behaviour.

    It goes through the YAML merge, not ``hermes config set``: from v0.22.2
    (still at v0.23.3, ``hermes_cli/config.py:2974``) ``config set`` refuses a
    value that "looks like a list/mapping", and the
    persona addendum's ``- hal0-admin: …`` lines do, so the write failed
    (non-fatally) and the prompt never landed. ``{}`` when there is no
    prompt, so an existing value is left alone.
    """
    if not system_prompt:
        return {}
    return {"agent": {"system_prompt": system_prompt}}


def _drop_dotted_key(data: dict[str, Any], dotted: str) -> bool:
    """Remove ``a.b.c`` from a nested dict in place; True iff it was present."""
    *parents, leaf = dotted.split(".")
    node: Any = data
    for part in parents:
        node = node.get(part) if isinstance(node, dict) else None
        if not isinstance(node, dict):
            return False
    if leaf not in node:
        return False
    del node[leaf]
    return True


def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """Recursive dict merge — overlay wins; nested dicts merge."""
    out = dict(base)
    for k, v in overlay.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


OVERRIDES_PATH = Path("/etc/hal0/agents/hermes/overrides.yaml")


# ── Legacy Honcho cleanup ───────────────────────────────────────────────────
#
# Honcho was removed as a memory provider (§17.7 — Hindsight is the lone
# memory engine). _disable_honcho_hermes_host survives as cleanup: a box
# provisioned while Honcho routing existed may still carry an enabled
# $HERMES_HOME/honcho.json that hermes's BUILT-IN honcho provider would
# silently autoenable. Every provision run disables it in place (never
# deletes — an operator's hand-made file is preserved, just disabled).


def _load_hal0_config() -> Any:
    """Load hal0.toml (late import keeps this module importable standalone)."""
    from hal0.config.loader import load_hal0_config

    return load_hal0_config()


def _disable_honcho_hermes_host(hermes_home: Path) -> bool:
    """Flip ``hosts.hermes.enabled`` to False in an existing ``honcho.json``.

    Called when the agent is routed to hindsight so a stale ``honcho.json``
    (left over from a prior honcho run, or an operator's hand-made
    Honcho-cloud setup) doesn't silently autoenable hermes's built-in honcho
    provider alongside hal0-memory. Never CREATES the file — a no-op when
    honcho.json is absent — and preserves every other key untouched.
    """
    path = hermes_home / "honcho.json"
    if not agent_files.lexists(path):
        return False
    try:
        loaded = json.loads(agent_files.read_untrusted_text(path, limit=64 * 1024))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(loaded, dict):
        return False
    hosts = loaded.get("hosts")
    if not isinstance(hosts, dict) or not isinstance(hosts.get("hermes"), dict):
        return False
    if hosts["hermes"].get("enabled") is False:
        return False
    hosts["hermes"]["enabled"] = False
    out = json.dumps(loaded, indent=2, sort_keys=False) + "\n"
    _atomic_write(path, out)
    return True


#: Display names of the personas hal0 seeds (personas.py ``_seed_*``); a
#: config.yaml written before #2839 can carry any of them as a personality.
_SEED_PERSONA_DISPLAY_NAMES: tuple[str, ...] = ("Hermes", "Coder", "hal0 Brain")


def _hal0_persona_display_names() -> list[str]:
    """Every hal0 persona display name: the seeds plus the persona store."""
    from hal0.agents import personas as _personas

    try:
        stored = [p.display_name for p in _personas.list_personas()]
    except OSError:
        stored = []
    return [*_SEED_PERSONA_DISPLAY_NAMES, *stored]


_NO_PERSONA_LOGGED: set[tuple[str, str]] = set()


def _log_no_persona_once(root: Path, reason: str) -> None:
    """Log, once per store and reason, that no persona prompt was rendered."""
    key = (str(root), reason)
    if key in _NO_PERSONA_LOGGED or len(_NO_PERSONA_LOGGED) >= 64:
        return
    _NO_PERSONA_LOGGED.add(key)
    log.info(
        "hermes_provision.persona_prompt_left_as_is",
        personas_root=str(root),
        reason=reason,
    )


def _active_persona_render(
    state: BootstrapState,
    *,
    mcp_servers: list[dict[str, Any]] | None = None,
    personas_root: Path | None = None,
) -> tuple[str, str]:
    """Look up the active persona + compose the system-prompt prelude.

    Returns ``(system_prompt, display_name)``. When no personas have
    been seeded yet (very first config_write before persona_seed runs),
    falls back to ``("", "")`` so the render still succeeds — the
    second pass after persona_seed lands the real prelude. The persona
    layer is intentionally optional so an operator who never seeds one
    can still get a functional config; the dashboard surfaces the
    "no persona" state via the empty system_prompt.

    An empty prompt never reaches config.yaml: :func:`_persona_prompt_layer`
    turns it into no layer, so a store that is empty or unreadable (a box
    whose personas have not been moved to the store yet) leaves the prompt
    already there untouched. That case is logged once per store and reason.
    """
    from hal0.agents import personas as _personas

    # The store hal0 owns (personas.personas_root), never the agent's home.
    root = personas_root if personas_root is not None else _personas.personas_root()
    active_id = _personas.get_active(root=root)
    if active_id is None:
        _log_no_persona_once(root, "no active persona")
        return ("", "")
    try:
        persona = _personas.load_persona(active_id, root=root)
    except (_personas.PersonaError, OSError) as exc:
        log.warning("hermes_provision.persona_load_failed", id=active_id, error=str(exc))
        _log_no_persona_once(root, "active persona not readable")
        return ("", "")
    chat_slots_summary = _default_mcp_servers() if mcp_servers is None else mcp_servers
    prompt = _personas.build_prompt_addendum(persona, mcp_servers=chat_slots_summary)
    return (prompt, persona.display_name)


def _phase_config_write(ctx: _StepCtx) -> PhaseResult:
    """Apply hal0's integration overlay onto the hermes-owned ``config.yaml``.

    Config-set redesign (replaces the old whole-file Jinja render that forced
    an exact Hermes pin): hermes owns + migrates ``config.yaml``; hal0 layers
    ONLY its keys on top.

      1. ``hermes config migrate`` — hermes creates/schema-migrates its file.
      2. Scalar/nested-scalar overlay (model wiring, providers.custom, memory,
         model_aliases, delegation, mcp_servers, persona prompt, auxiliary,
         …) applied via ``hermes config set`` — idempotent, headless-safe.
      3. The two irreducible LIST keys (``skills.external_dirs``,
         ``hooks.pre_llm_call``) + operator ``overrides.yaml`` deep-merged
         in via PyYAML, preserving every hermes-owned key.

    Idempotent under ``--repair``: every ``config set`` re-writes the same
    value and the YAML merge is a no-op when the file already matches.
    """
    state = ctx.state
    hermes_home = Path(state.hermes_home)
    config_path = hermes_home / "config.yaml"
    hermes_bin = _hermes_bin(Path(state.venv))
    run = ctx.io.run

    agent_files.ensure_dir(hermes_home)
    # Content snapshot BEFORE any mutation, so we can report whether the overlay
    # actually changed the file (the convergence signal). Also rolled to a single
    # ``config.yaml.bak`` so a repair-revert of hand-edits is recoverable.
    config_before = None
    if agent_files.lexists(config_path):
        with contextlib.suppress(OSError):
            config_before = agent_files.read_untrusted_text(config_path)
    if config_before is not None:
        # The backup is the bytes just read, written by descriptor with atomic
        # replace (never a copy by path), 0600: it carries the same keys.
        with contextlib.suppress(OSError):
            nofollow.write_file(
                config_path.with_name("config.yaml.bak"),
                config_before,
                mode=0o600,
                create_dirs=False,
            )
    # Terminal-tool posture (#1863). Decided from hal0's recorded state plus the
    # PRE-migrate content — `hermes config migrate` materialises hermes' own
    # ``terminal.backend`` default, so reading after it would make a fresh box
    # look like an existing opt-in. Recorded BEFORE the migrate so a run that
    # dies mid-provision still leaves the decision on disk rather than letting
    # the next run re-derive it from hermes' own defaults. See
    # terminal_tool_enabled.
    recorded = read_terminal_state()
    terminal_enabled, terminal_reason = terminal_tool_enabled(
        config_text=config_before,
        recorded=recorded,
        hermes_home=hermes_home,
    )
    # Persist when the record does not already say this (root-only path — the
    # CLI's root prelude normally got there first; this covers dev/root runs of
    # the pipeline itself). Fail closed on a FRESH opt-in that cannot be
    # recorded: an unrecorded "on" is the state a later run could re-derive
    # permissively. A box that is already working (`existing-config`) is left
    # alone — refusing to record must not disable something already in use.
    terminal_state_stale = False
    if recorded != terminal_enabled and not write_terminal_state(terminal_enabled):
        if terminal_enabled and terminal_reason == "opt-in":
            # A FRESH opt-in only. An unrecorded "on" that nothing else on disk
            # attests to is what a later run could re-derive permissively —
            # refuse it outright.
            terminal_enabled, terminal_reason = False, "state-unwritable"
        elif terminal_enabled:
            # `existing-config`: the box is already working, and the marker is
            # root-only, so a provisioning path that legitimately runs
            # unprivileged (`hal0 agent reprovision hermes` as a non-root user,
            # which has no root prelude) simply cannot write it. Disabling here
            # would take a shell away from an operator who asked for nothing of
            # the sort — and the evidence is on disk in config.yaml, so the next
            # run re-derives the same answer rather than a permissive one.
            # Applied and warned, never silently accepted.
            terminal_state_stale = True
            terminal_reason = f"{terminal_reason}+state-stale"
            log.warning(
                "hermes_provision.terminal_enable_not_recorded",
                marker=str(TERMINAL_STATE_PATH),
            )
        elif recorded is True:
            # The inverse, and quieter: this run disables the tools, but the
            # marker still says "on", so the NEXT unflagged provision would put
            # them back. Applied anyway (off now is better than on now) and
            # surfaced as a warn — silently accepting a posture that cannot
            # survive the next run is exactly what must not happen here.
            terminal_state_stale = True
            terminal_reason = f"{terminal_reason}+state-stale"
            log.warning(
                "hermes_provision.terminal_optout_not_recorded",
                marker=str(TERMINAL_STATE_PATH),
            )
    # An operator who moved the backend off `local` by hand keeps that backend.
    terminal_backend = _terminal_backend_in_config(config_before)
    saved_backend = _saved_terminal_backend(config_before)
    migrated = _ensure_hermes_config(hermes_bin, hermes_home, run)

    primary_raw = _resolve_primary_slot(slots_fetcher=ctx.io.fetch_slots)
    # _resolve_primary_slot returns ``model``/``base_url``; the overlay builder
    # wants ``model_id``/``backend_url``. Translate at the seam.
    primary = {
        "model_id": primary_raw["model"],
        "backend_url": primary_raw["base_url"],
        "context_length": primary_raw["context_length"],
    }
    slots_all = ctx.io.fetch_slots()
    chat_slots = _collect_chat_slots(slots_all, contexts=ctx.io.fetch_model_contexts())
    # Delegation follows agent; auxiliary follows the configured memory target.
    # Both hit hal0's /v1 endpoint, so a missing slot degrades safely
    # (delegation omitted / aux → empty model).
    hal0_v1_base = primary["backend_url"]
    delegation = _resolve_delegation(
        slots_all, hal0_base_url=hal0_v1_base, slot_name=read_delegation_slot()
    )
    try:
        graph_config = ctx.io.load_config().memory.graph
        extraction_slot = graph_config.extraction_slot
        extraction_model = graph_config.extraction_model
    except Exception as exc:
        log.warning("hermes_provision.memory_target_unreadable", error=str(exc))
        extraction_slot, extraction_model = "utility", None
    auxiliary_tasks = _resolve_auxiliary_tasks(
        slots_all,
        hal0_base_url=hal0_v1_base,
        extraction_slot=extraction_slot,
        extraction_model=extraction_model,
    )
    # #4535: helper calls (titles, compression, MCP) go to the helper slot, or
    # the model title step goes off when the box has none.
    helper_setting = _read_helper_slot_setting(ctx.io.load_config)
    helper_aux = helper_auxiliary(slots_all, helper_setting, hal0_base_url=hal0_v1_base)
    for task, entry in helper_aux.items():
        auxiliary_tasks[task] = {**auxiliary_tasks.get(task, {}), **entry}
    # Probe-driven mcp_servers: mcp_wire runs immediately BEFORE us in the linear
    # pipeline, so its live probe result is available via output_of. Fall back to
    # the builtin inventory when the probe found nothing (degraded MCP layer).
    probed_servers = ctx.output_of("mcp_wire").get("rendered_servers")
    have_probed = isinstance(probed_servers, list) and bool(probed_servers)
    mcp_servers = probed_servers if have_probed else _default_mcp_servers()
    # The default profile reaches hal0 through the keyed ``hal0`` plugin, like a new profile
    # (#4597): the older MCP servers are neither written nor listed to the persona.
    mcp_servers = [s for s in mcp_servers if s.get("name") not in _default_wire.OLD_MCP_SERVERS]
    # Silent fallbacks stay observable.
    fallbacks: list[dict[str, str]] = []
    if primary_raw.get("placeholder"):
        fallbacks.append(
            {
                "site": "primary_slot",
                "detail": (
                    "no ready llm slot — overlay points model.default at the "
                    "hal0/agent virtual against the gateway"
                ),
            }
        )
    if not have_probed:
        fallbacks.append(
            {
                "site": "mcp_servers",
                "detail": (
                    "no probed rendered_servers checkpoint from mcp_wire — "
                    "applied the default builtin MCP inventory"
                ),
            }
        )
    system_prompt, persona_name = _active_persona_render(state, mcp_servers=mcp_servers)
    live_resolve_enabled = _live_resolve_enabled()
    # Operator's Hermes command-approvals setting, read from the root-owned
    # seed TOML (never from agent-writable state). Lenient: an unreadable or
    # invalid value falls back to HAL0_APPROVALS_MODE.
    from hal0.agents import hermes_command_approvals as _cmd_approvals

    approvals_mode = _cmd_approvals.read_setting().mode

    pairs = _build_config_overlay(
        primary=primary,
        chat_slots=chat_slots,
        delegation=delegation,
        auxiliary_tasks=auxiliary_tasks,
        mcp_servers=mcp_servers,
        agent_id=state.agent_id,
        live_resolve_enabled=live_resolve_enabled,
        hermes_home=hermes_home,
        terminal_enabled=terminal_enabled,
        terminal_backend=terminal_backend,
        saved_backend=saved_backend,
        approvals_mode=approvals_mode,
    )
    ctx.state.terminal_enabled = terminal_enabled
    # A model the operator picked in Hermes is theirs (#3309): leave the three
    # model-wiring keys alone together so default/provider/base_url stay
    # consistent. providers.custom (the gateway wiring) is still converged.
    kept_model = _operator_model_choice(
        config_before,
        primary_model_id=primary["model_id"],
        live_resolve=live_resolve_enabled,
        route_ready=ctx.io.fetch_model_route_ready,
    )
    ctx.state.operator_model_kept = kept_model
    if kept_model is not None:
        pairs = [(k, v) for k, v in pairs if k not in MODEL_WIRING_KEYS]
        log.info("hermes_provision.operator_model_kept", config=str(config_path), model=kept_model)
    applied, errors = _apply_config_set(
        pairs, hermes_bin=hermes_bin, hermes_home=hermes_home, run=run
    )
    removed_aliases, alias_error = _prune_model_aliases_yaml(config_path, chat_slots)
    if alias_error is not None:
        errors.append(f"prune model aliases: {alias_error}")
    # Toolsets the operator disabled by hand survive: hal0 only ever adds or
    # removes its own two terminal entries (a list value replaces on merge).
    # The read that feeds those layers and the merge that applies them are one
    # transaction under the root lock (#2995); the merge takes it again
    # (re-entrant). The ``config set`` calls above each held it on their own.
    refused_warning: str | None = None
    default_wire_changed = False
    profile_key = _mint_default_profile_key(
        state.agent_id, slots_all, live_resolve_enabled, errors, config_path
    )
    with root_config_lock(hermes_home):
        try:
            pre_merge = (
                agent_files.read_untrusted_text(config_path)
                if agent_files.lexists(config_path)
                else None
            )
            list_merge_changed = _merge_config_yaml_layers(
                config_path,
                list_keys=_deep_merge(
                    _deep_merge(
                        _config_list_keys(
                            terminal_enabled=terminal_enabled,
                            existing_disabled=_disabled_toolsets(_parse_yaml_config(pre_merge)),
                            mcp_servers=mcp_servers,
                        ),
                        _terminal_saved_layer(
                            terminal_enabled=terminal_enabled,
                            before_backend=terminal_backend,
                            after_backend=_terminal_backend_in_config(pre_merge),
                            saved_backend=saved_backend,
                        ),
                    ),
                    _deep_merge(
                        _deep_merge(
                            _persona_prompt_layer(system_prompt),
                            _discovery_key_layer(live_resolve_enabled, profile_key),
                        ),
                        # The identity key (#3569), layered here and never through
                        # ``hermes config set`` argv. Computed from the file as it is
                        # now, after the config-set calls named the agent.
                        _agent_key_desired(_parse_yaml_config(pre_merge) or {}, state.agent_id),
                    ),
                ),
                overrides_path=OVERRIDES_PATH,
                persona_names=_hal0_persona_display_names(),
                memory_servers=_MEMORY_REACHING_SERVERS,
            )
            wire_error, default_wire_changed = _wire_default_profile(
                config_path, hermes_home, state.agent_id, slots_all
            )
            if wire_error:
                errors.append(wire_error)
            if profile_key is not None and not _secure_profile_config(config_path):
                errors.append("config.yaml holds the profile key but could not be set to 0600")
        except agent_files.REFUSED_ERRORS as exc:
            # A config.yaml hal0 does not read is left as it is: hal0's list keys
            # and overrides.yaml are not merged this run, and `hal0 doctor` names
            # the file (hermes_config_files). The phase does not fail on it.
            list_merge_changed = False
            refused_warning = f"config.yaml not merged: {agent_files.refusal_reason(exc)}"
            errors.append(refused_warning)

    # #3854: own model.context_length against the FINAL file, so overrides.yaml
    # and an operator's model pick (both laid down above) decide whether the
    # key describes hal0/agent. The window is that of whatever really serves
    # hal0/agent, the ADR-0023 fallback included.
    model_context_length, ctx_error = _sync_model_context_length(
        config_path, ctx.io.fetch_anchor_models
    )
    if ctx_error is not None:
        ctx_error = f"model.context_length: {ctx_error}"
        errors.append(ctx_error)
    yaml_warning = alias_error or ctx_error or refused_warning

    # Legacy honcho.json cleanup — see _disable_honcho_hermes_host.
    honcho_json_changed = _disable_honcho_hermes_host(hermes_home)

    try:
        config_after = (
            agent_files.read_untrusted_text(config_path)
            if agent_files.lexists(config_path)
            else None
        )
    except agent_files.RefusedFile:
        config_after = None
    new_hash = content_hash(config_after) if config_after is not None else None
    # Convergence signal: the overlay changed the file content, a list key was
    # merged, or a stale pre-removal honcho.json was disabled. A no-drift
    # re-run is byte-identical.
    changed = bool((config_before != config_after) or list_merge_changed or honcho_json_changed)
    # Non-fatal posture (run-all): a partial set still leaves a usable config.
    # FAIL only when the overlay couldn't apply at all (hermes_bin broken) —
    # that's a real, actionable stop the operator must see.
    status = PhaseStatus.OK if (applied or not pairs) else PhaseStatus.FAIL
    # The sentinel backend is the one key the gateway's side agents cannot
    # bypass (#2878), so a partial `config set` that lost it is not "a usable
    # config": verify it in the file hal0 just wrote, and fail the phase when
    # it is not there. Off means off for every backend (#2878 review).
    backend_after = _terminal_backend_in_config(config_after)
    if not terminal_enabled and backend_after != TERMINAL_OFF_BACKEND:
        errors.insert(
            0,
            f"terminal.backend is not {TERMINAL_OFF_BACKEND!r} in {config_path} although the "
            "terminal is off: the gateway's side agents would still see the terminal tool "
            "(#2878); re-run the provision",
        )
        status = PhaseStatus.FAIL
    elif terminal_enabled and backend_after == TERMINAL_OFF_BACKEND:
        errors.insert(
            0,
            f"terminal.backend is still {TERMINAL_OFF_BACKEND!r} in {config_path} after the "
            "opt-in: the terminal stays unavailable; re-run the provision",
        )
        status = PhaseStatus.FAIL
    terminal_backend_changed = backend_after != terminal_backend
    # A gateway that started before the hal0 plugin was wired is never offered its tools
    # (#4632). A change made by THIS run is restarted by the CLI that reads
    # ``default_wire_changed``; a stale gateway with no change here means an earlier run
    # wired it and the restart did not happen, which the operator has to hear about.
    if not default_wire_changed:
        stale_gateway = _default_wire.stale_gateway_message(hermes_home)
        if stale_gateway is not None:
            errors.insert(0, stale_gateway)
            status = PhaseStatus.FAIL
    # Both stale cases point the opposite way from each other, so the line the
    # operator reads has to name the direction rather than assume opt-out.
    stale_reason = (
        f"terminal-tool posture ({'on' if terminal_enabled else 'off'}) could not be "
        f"recorded at {TERMINAL_STATE_PATH} — it was applied to the config, but the "
        "marker still disagrees; re-run as root"
    )
    if status == PhaseStatus.OK and terminal_state_stale:
        status = PhaseStatus.WARN
    if status == PhaseStatus.OK and yaml_warning is not None:
        status = PhaseStatus.WARN
    return PhaseResult(
        status=status,
        hash=new_hash,
        reason=(
            "; ".join(errors[:3])
            if status == PhaseStatus.FAIL
            else (stale_reason if terminal_state_stale else yaml_warning)
        ),
        details={
            "config_path": str(config_path),
            "changed": changed,
            "terminal_backend_changed": terminal_backend_changed,
            "default_wire_changed": default_wire_changed,
            "keys_applied": applied,
            "keys_total": len(pairs),
            "list_merge_changed": list_merge_changed,
            "config_migrated": migrated,
            "primary_model": kept_model or primary["model_id"],
            "operator_model_kept": kept_model,
            "chat_slot_count": len(chat_slots),
            "removed_model_aliases": removed_aliases,
            # The model.context_length now in the file (hal0's or the
            # operator's), None when Hermes is left to discover it (#3854).
            "model_context_length": model_context_length,
            "persona": persona_name or None,
            "mcp_server_count": len(mcp_servers),
            "delegation_model": (delegation or {}).get("model"),
            "auxiliary_utility_model": _utility_aux_model(auxiliary_tasks),
            "memory_provider": "hal0-memory",
            # EFFECTIVE posture, read back off the final merged file — an
            # operator's overrides.yaml wins over hal0's disabled_toolsets, so
            # reporting the decision alone could claim "off" on a box where the
            # tool is in fact loaded. The decision is reported alongside it.
            "terminal_tool": (
                "on"
                if terminal_enabled_in_config(config_after)
                or (not terminal_enabled and backend_after != TERMINAL_OFF_BACKEND)
                else "off"
            ),
            "terminal_tool_decision": "on" if terminal_enabled else "off",
            "terminal_tool_reason": terminal_reason,
            "approvals_mode": approvals_mode,
            "terminal_state_stale": terminal_state_stale,
            "honcho_json_changed": honcho_json_changed,
            "config_set_errors": errors,
            "fallbacks": fallbacks,
        },
    )


def _utility_aux_model(auxiliary_tasks: dict[str, dict[str, Any]] | None) -> str | None:
    """Surface the utility-slot model used by the aux compaction group.

    Returns the ``compression`` task's model (representative of the whole
    utility group) for self_report visibility, or ``None`` when the group
    degraded to an empty model.
    """
    if not auxiliary_tasks:
        return None
    comp = auxiliary_tasks.get("compression") or {}
    return comp.get("model") or None


# ── Phase F: mcp_wire ───────────────────────────────────────────────────────
#
# Verifies hal0-admin + hal0-memory MCP servers respond to tools/list +
# records the discovered tool surface in provision.json for downstream
# phases (#243 namespace_register, #245 model_automap). Honors the
# per-agent allow-list at /etc/hal0/agents/hermes.toml, which gates which
# servers the bootstrap will attempt to connect to.


AGENT_ALLOWLIST_PATH = Path("/etc/hal0/agents/hermes.toml")


def _load_agent_allowlist(
    path: Path | None = None,
) -> dict[str, dict[str, Any]] | None:
    """Read ``[mcp.servers.*]`` blocks from the per-agent allow-list.

    Returns ``None`` when the file is missing (the agent installer
    drops it during install; absence means "allow everything that's
    builtin" per the installer-managed convention). Returns
    ``{server_name: section_dict}`` when present.
    """
    target = path or AGENT_ALLOWLIST_PATH
    if not target.exists():
        return None
    try:
        import tomllib
    except ImportError:  # pragma: no cover — Python 3.11+ always has it
        return None
    try:
        data = tomllib.loads(target.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return None
    mcp = data.get("mcp") or {}
    servers = mcp.get("servers") or {}
    return servers if isinstance(servers, dict) else None


def _probe_mcp_server(
    url: str,
    *,
    agent_id: str,
    timeout: float = 5.0,
    private: bool = False,
) -> dict[str, Any]:
    """List the tools an MCP server advertises. Returns shape:
    ``{"ok": bool, "tools": [...], "error": str | None}``.

    Speaks FastMCP Streamable-HTTP transport: POST ``<url>/mcp`` with
    an ``initialize`` request, capture the ``Mcp-Session-Id`` response
    header, then POST ``tools/list`` with that session id. Accepts
    both raw-JSON and ``text/event-stream`` framed responses (FastMCP
    picks either depending on Accept).

    Uses stdlib urllib because the bootstrap can't assume httpx is
    installed in the hal0 daemon's venv (it usually is — but keeping
    this stdlib-only means env_probe can run on a minimal install).

    The ``/mcp`` mount is ADMIN-classed (security/exposure.py), so once
    auth is on the box this probe needs a bearer too, same as the
    provisioned config it's validating — resolved fresh on every call from
    the box service identity (:func:`hal0.service_identity.service_key`),
    so a mid-install key rotation is picked up on the very next probe.
    """
    import contextlib
    from urllib.error import HTTPError, URLError
    from urllib.request import Request

    from hal0.agent_identity import identity_headers
    from hal0.service_identity import open_url, service_key

    transport_url = url.rstrip("/") + "/mcp"
    base_headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        **identity_headers(agent_id),
    }
    bearer = service_key(prefer="admin")
    if bearer:
        base_headers["Authorization"] = f"Bearer {bearer}"
    base_headers["X-hal0-Private"] = "1" if private else "0"

    def _parse_jsonrpc(body: str) -> dict[str, Any]:
        body = (body or "").strip()
        if not body:
            return {}
        if body[0] == "{":
            return json.loads(body)
        # text/event-stream framing: `event: message\ndata: {...}\n\n`
        for line in body.splitlines():
            if line.startswith("data: "):
                try:
                    return json.loads(line[6:])
                except json.JSONDecodeError:
                    continue
        return {}

    def _post(payload: dict[str, Any], session_id: str | None) -> tuple[dict[str, Any], str | None]:
        headers = dict(base_headers)
        if session_id:
            headers["Mcp-Session-Id"] = session_id
        req = Request(
            transport_url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with open_url(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8")
                returned_sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get(
                    "mcp-session-id"
                )
        except HTTPError as exc:  # 4xx/5xx — still try to parse the body
            body = exc.read().decode("utf-8") if hasattr(exc, "read") else ""
            returned_sid = exc.headers.get("Mcp-Session-Id") if exc.headers else None
            parsed = _parse_jsonrpc(body)
            if isinstance(parsed, dict) and parsed.get("error"):
                return parsed, returned_sid
            raise
        return _parse_jsonrpc(body), returned_sid

    try:
        init, sid = _post(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "hal0-bootstrap-probe", "version": "0.1"},
                },
            },
            session_id=None,
        )
        if isinstance(init, dict) and init.get("error"):
            return {"ok": False, "tools": [], "error": f"initialize: {init['error']}"}

        # Fire-and-forget; some FastMCP versions gate tools/list on it.
        with contextlib.suppress(URLError, HTTPError, OSError, TimeoutError):
            _post(
                {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
                session_id=sid,
            )

        tools_resp, _ = _post(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            session_id=sid,
        )
    except (URLError, HTTPError, OSError, json.JSONDecodeError, TimeoutError) as exc:
        return {"ok": False, "tools": [], "error": str(exc)}

    if isinstance(tools_resp, dict) and tools_resp.get("error"):
        return {"ok": False, "tools": [], "error": f"tools/list: {tools_resp['error']}"}

    tools: list[str] = []
    result = tools_resp.get("result") if isinstance(tools_resp, dict) else None
    if isinstance(result, dict):
        raw_tools = result.get("tools") or []
        if isinstance(raw_tools, list):
            tools = [t.get("name") for t in raw_tools if isinstance(t, dict) and t.get("name")]
    return {"ok": True, "tools": tools, "error": None}


#: Runs inside the HERMES venv interpreter (which has no hal0 installed —
#: stdlib + whatever hermes-agent's extras pulled in, nothing else). Emits
#: exactly one JSON verdict line on stdout and always exits 0; the parent
#: (:func:`_probe_mcp_client`) owns turning "no verdict" into a failure.
#:
#: Two client APIs. ``streamable_http_client(url, *, http_client=...)`` exists
#: from mcp 1.24 and is the only one in mcp 2.0, which Hermes v0.22.2 locks
#: (it dropped the older ``streamablehttp_client(url, headers=...)``).
#: Headers ride on a client from the SDK's own ``create_mcp_http_client``, so
#: the client is built on whichever httpx the SDK imports (``httpx2`` from
#: 2.0). The yielded tuple is ``(read, write)`` on 2.0 and
#: ``(read, write, get_session_id)`` on 1.x, so only the first two are used.
#: The older call stays as the fallback for an mcp below 1.24; a 0.19.0
#: release (mcp 1.26) has both and takes the new one.
_MCP_CLIENT_PROBE_SCRIPT = """\
import asyncio, json, os, sys


def _emit(payload):
    sys.stdout.write(json.dumps(payload) + "\\n")


try:
    from mcp import ClientSession
    from mcp.client import streamable_http as _transport
    _new_client = getattr(_transport, "streamable_http_client", None)
    _legacy_client = getattr(_transport, "streamablehttp_client", None)
    if _new_client is not None:
        from mcp.shared._httpx_utils import create_mcp_http_client
    elif _legacy_client is None:
        raise ImportError("mcp.client.streamable_http has no streamable-HTTP client")
except BaseException as exc:  # ImportError, but also half-broken installs
    _emit({"ok": False, "stage": "import", "tools": [],
           "error": f"{type(exc).__name__}: {exc}"})
    sys.exit(0)

url = os.environ.get("HAL0_MCP_PROBE_URL") or ""
if not url:
    _emit({"ok": True, "stage": "import", "tools": [], "error": None})
    sys.exit(0)

headers = json.loads(os.environ.get("HAL0_MCP_PROBE_HEADERS") or "{}")


async def _list_tools(streams):
    async with ClientSession(streams[0], streams[1]) as session:
        await session.initialize()
        listed = await session.list_tools()
        return [t.name for t in listed.tools]


async def _probe():
    if _new_client is not None:
        async with create_mcp_http_client(headers=headers) as http_client:
            async with _new_client(url, http_client=http_client) as streams:
                return await _list_tools(streams)
    async with _legacy_client(url, headers=headers) as streams:
        return await _list_tools(streams)


try:
    tools = asyncio.run(_probe())
except BaseException as exc:
    _emit({"ok": False, "stage": "connect", "tools": [],
           "error": f"{type(exc).__name__}: {exc}"})
    sys.exit(0)

_emit({"ok": True, "stage": "connected", "tools": tools, "error": None})
"""


def _mcp_probe_home() -> Path:
    """A fresh, empty directory to be the MCP client probe's ``HERMES_HOME``.

    ``mkdtemp`` makes it ``0700`` with a random name, owned by this process,
    directly in hal0's state tree (``<var_lib>/state``): hal0-owned, outside
    ``HERMES_HOME``, and on disk rather than ``/tmp`` (a ``PrivateTmp`` unit or
    a RAM-backed ``/tmp`` make that a poor place for it). What is guaranteed
    is that it is a new, empty directory when it is created, made per probe
    rather than reused, so no shared parent can end up owned by the wrong
    account (the updater runs this probe as root). The caller removes it.
    Further hardening of the probe's paths is #4179's.
    """
    import tempfile

    from hal0.config import paths

    state = paths.var_lib() / "state"
    state.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=".mcp-probe-home-", dir=state))


def _probe_mcp_client(
    venv_python: Path,
    url: str | None,
    *,
    agent_id: str,
    private: bool = False,
    timeout: float = 40.0,
) -> dict[str, Any]:
    """Probe an MCP server THROUGH the hermes venv's own client stack.

    :func:`_probe_mcp_server` answers "is the server up?" with the
    bootstrap's stdlib HTTP client — which says nothing about whether
    HERMES can reach it. rc.7 shipped a venv with no ``mcp`` package at all
    and every server-side surface still read green (#2021,
    ``hermes-venv-missing-mcp-extra``). This probe runs the venv's OWN
    interpreter: ``import mcp`` + the streamable-HTTP transport, then a real
    ``initialize`` → ``tools/list`` session against the exact transport URL
    config.yaml wires — the same code path a hermes turn takes.

    ``url=None`` runs the import assertion only (no server round-trip).

    Returns ``{"ok": bool, "stage": str, "tools": [...], "error": str | None}``
    where ``stage`` is where the probe got to: ``venv`` (no interpreter),
    ``import``, ``connect``, ``connected``, or ``exec`` (probe subprocess
    itself misbehaved). Auth mirrors :func:`_probe_mcp_server` — bearer from
    the box service identity, resolved fresh per call.
    """
    from hal0.service_identity import service_key

    python = Path(venv_python)
    if not python.exists():
        return {
            "ok": False,
            "stage": "venv",
            "tools": [],
            "error": f"venv python missing at {python}",
        }
    from hal0.agent_identity import identity_headers

    headers: dict[str, str] = identity_headers(agent_id)
    bearer = service_key(prefer="admin")
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    headers["X-hal0-Private"] = "1" if private else "0"
    # ADR-0065 section 3: this runs the venv's interpreter as hal0 (or root, on
    # the updater's path), so it must never load anything from the agent's
    # home. HERMES_HOME is a new directory, empty when this process creates it
    # (:func:`_mcp_probe_home`), the working directory is ``/`` and the
    # interpreter starts isolated (``-I``: no cwd on sys.path, no PYTHON* env).
    try:
        probe_home = _mcp_probe_home()
    except OSError as exc:
        return {
            "ok": False,
            "stage": "exec",
            "tools": [],
            "error": f"no hal0-owned probe HERMES_HOME: {exc}",
        }
    env = _hal0_subprocess_env(
        HERMES_HOME=str(probe_home),
        HAL0_MCP_PROBE_URL=url or "",
        # Env, not argv: the bearer must not show up in the process list.
        HAL0_MCP_PROBE_HEADERS=json.dumps(headers),
    )
    try:
        result = subprocess.run(  # nosec B603 — fixed argv, our own venv interpreter
            [str(python), "-I", "-c", _MCP_CLIENT_PROBE_SCRIPT],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            cwd="/",
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "stage": "exec", "tools": [], "error": str(exc)}
    finally:
        shutil.rmtree(probe_home, ignore_errors=True)
    for line in reversed((result.stdout or "").strip().splitlines()):
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict) and "ok" in payload:
            return payload
    stderr_tail = (result.stderr or "").strip()[-400:]
    return {
        "ok": False,
        "stage": "exec",
        "tools": [],
        "error": f"probe emitted no verdict (rc={result.returncode}): {stderr_tail}",
    }


#: Provisioning-side ceiling for hermes-client probes. Server entries carry
#: their own RUNTIME timeouts (hal0-memory's 900s covers agentic
#: memory_reflect calls; hal0-admin's is slot-lifecycle-sized) and those are
#: the budget hermes itself renders into config.yaml — but a provisioning
#: probe only performs ``initialize`` + ``tools/list``, and bootstrap must
#: stay bounded: a server that cannot answer tools/list inside two minutes
#: is not slow, it is not answering. ``min(entry timeout, this)`` keeps a
#: slow-but-legitimate server from false-FAILing the honest gate without
#: letting one server hang provisioning for 15 minutes (#2053 review).
_MCP_CLIENT_PROBE_CEILING_S = 120.0


def _mcp_client_probe_timeout(entry_timeout: Any) -> float:
    """Bounded per-server timeout for a provisioning-time client probe."""
    try:
        t = float(entry_timeout)
    except (TypeError, ValueError):
        return 40.0
    if t <= 0:
        return 40.0
    return min(t, _MCP_CLIENT_PROBE_CEILING_S)


def _phase_mcp_wire(ctx: _StepCtx) -> PhaseResult:
    """Verify the two hal0-bundled MCP servers respond + record their tool list.

    When an allow-list exists at
    ``/etc/hal0/agents/hermes.toml``, the bootstrap only attempts
    connection for servers listed under ``[mcp.servers.*]``. A
    missing entry (or a missing allow-list file entirely) is a
    warning, NOT a hard fail — bootstrap continues so the operator
    can wire the missing piece by hand after install.

    #2021: server-side reachability alone is NOT wiring. rc.7 shipped a
    hermes venv with no ``mcp`` package (``hermes-agent[web]`` without the
    ``mcp`` extra) and this phase still checkpointed ``ok`` — every probe
    went through the bootstrap's stdlib HTTP client, never through the
    client hermes actually uses. The phase now also asserts the HERMES
    CLIENT works (:func:`_probe_mcp_client`): the venv must import ``mcp``
    plus its streamable-HTTP transport, and every server the raw probe
    proves live must be reachable through that client too. Either
    client-side failure is a hard ``FAIL`` — a dead client is a broken
    install, not a warm-up warning; the ADR-0013 degraded posture stays
    reserved for servers that are themselves unreachable.
    """
    state = ctx.state
    venv_python = _venv_python(Path(state.venv))
    # Import assertion first: runs unconditionally (even if the allowlist
    # skips every server) so "the venv has no MCP client" can never hide.
    client_import = ctx.io.probe_mcp_client(venv_python, None, agent_id=state.agent_id)
    if not client_import.get("ok"):
        return PhaseResult(
            status=PhaseStatus.FAIL,
            details={
                "mcp_client": client_import,
                "servers": {},
                "allowlist_present": None,
                "warnings": [],
                "rendered_servers": [],
            },
            reason=(
                f"hermes venv has no working MCP client "
                f"({client_import.get('stage')}): {client_import.get('error')} "
                f"— run: hal0 agent reprovision hermes --repair"
            ),
        )
    allowlist = _load_agent_allowlist()
    # PR-3 Phase 6: source the canonical inventory from
    # ``_default_mcp_servers()`` so the probe loop and the template loop
    # see identical entries. Allowlist trims this; probe drops failures.
    servers: list[dict[str, Any]] = list(_default_mcp_servers())

    results: dict[str, Any] = {}
    warnings: list[str] = []
    client_failures: list[str] = []
    rendered_servers: list[dict[str, Any]] = []
    for entry in servers:
        name = entry["name"]
        if allowlist is not None and name not in allowlist:
            warnings.append(
                f"{name}: not listed in /etc/hal0/agents/hermes.toml "
                f"[mcp.servers.{name}] — skipping per ADR-0013"
            )
            results[name] = {"status": "skipped_by_allowlist"}
            continue
        # _probe_mcp_server's contract wants the MOUNT ROOT — it appends
        # "/mcp" itself (see its docstring + _smoke_admin_tools_list, which
        # both pass ".../mcp/admin"). entry["url"] is instead the FULL
        # transport URL (".../mcp/admin/mcp" — correct as-is for
        # config.yaml's mcp_servers.<name>.url), so passing it through
        # unstripped double-appends "/mcp" and 404s every probe,
        # unconditionally, on every bootstrap run. Strip the one trailing
        # "/mcp" _default_mcp_servers() always adds before probing.
        probe = ctx.io.probe_mcp_server(
            entry["url"].removesuffix("/mcp"), agent_id=state.agent_id, private=entry["private"]
        )
        if not probe["ok"]:
            warnings.append(f"{name}: {probe['error']}")
            results[name] = {"status": "degraded", "error": probe["error"]}
            # Still render the server entry so the agent can retry on a
            # later turn — degraded probe is usually just "MCP server
            # warming up", not a permanent failure. The system prompt
            # already tells the agent to retry on connection errors.
            # No client probe against a server that is provably down: the
            # client cannot be blamed for it, and the import assertion
            # above already vouched for the client itself.
            rendered_servers.append(entry)
            continue
        # The server is provably live — now the connection that actually
        # matters: THROUGH the hermes client, at the FULL transport URL
        # config.yaml hands hermes (#2021). A failure here is client-side
        # by construction, so it fails the phase.
        client_probe = ctx.io.probe_mcp_client(
            venv_python,
            entry["url"],
            agent_id=state.agent_id,
            private=entry["private"],
            timeout=_mcp_client_probe_timeout(entry.get("timeout")),
        )
        if not client_probe.get("ok"):
            failure = f"{name}: {client_probe.get('stage')}: {client_probe.get('error')}"
            client_failures.append(failure)
            results[name] = {
                "status": "client_failed",
                "tool_count": len(probe["tools"]),
                "tools": probe["tools"],
                "client": {
                    "status": "failed",
                    "stage": client_probe.get("stage"),
                    "error": client_probe.get("error"),
                },
            }
            rendered_servers.append(entry)
            continue
        results[name] = {
            "status": "ok",
            "tool_count": len(probe["tools"]),
            "tools": probe["tools"],
            "client": {
                "status": "ok",
                "tool_count": len(client_probe.get("tools") or []),
            },
        }
        rendered_servers.append(entry)

    details = {
        "mcp_client": client_import,
        "servers": results,
        "allowlist_present": allowlist is not None,
        "warnings": warnings,
        "rendered_servers": rendered_servers,
    }
    if client_failures:
        # The raw probe proved the server(s) live; the hermes client still
        # could not connect. Reporting ok here is exactly the lie #2021
        # shipped — fail the phase, typed, with every client failure named.
        return PhaseResult(
            status=PhaseStatus.FAIL,
            details=details,
            reason="hermes MCP client cannot connect to live server(s) — "
            + "; ".join(client_failures),
        )

    # Even with warnings we return OK — degraded MCP connectivity (the
    # SERVER side being down/warming up) is surfaced for smoke_tests +
    # self_report to display, not a fatal bootstrap blocker (per the plan
    # §9 contract).
    #
    # ``rendered_servers`` is consumed by Phase 5 (config_write) on the
    # next bootstrap run — it's how Phase 6 hands the template the live
    # probe result. The list survives via the persisted ``provision.json``
    # checkpoint so re-runs use the same shape.
    return PhaseResult(status=PhaseStatus.OK, details=details)


# ── Phase H.5: persona_seed (PR-3) ──────────────────────────────────────────
#
# RELOCATE(brain-lane) — LANDED: no longer in ``_INSTALL_STEPS``. The
# hal0-api boot lifespan's ``_boot_seeds`` phase now covers this (it already
# called ``seed_default_personas`` directly, before this function existed as
# an install step — this function is kept for ``--repair``-style direct
# calls and its existing unit coverage).
#
# Seeds the operator-visible personas hal0 manages on top of Hermes's own
# personality slot. Two personas land on first install — ``hermes``
# (default, helpful) and ``hal0-brain`` (the dashboard agent chat's
# platform steward). Operator edits survive re-runs; ``--repair``
# re-writes the seeds back to their canonical content. The active pointer
# flips to ``hermes`` only when missing or dangling — an operator-chosen
# active persona survives re-seed.


def _phase_persona_seed(ctx: _StepCtx) -> PhaseResult:
    """Seed the default personas + ``active.txt`` pointer.

    Phase 8 (PR-3): idempotent persona file write. The next config_write
    pass picks up the active persona's system_prompt and renders it into
    the prelude block.

    Personas land in the store hal0 owns, ``/var/lib/hal0/personas``
    (:func:`hal0.agents.personas.personas_root`). Before seeding, the files a
    box kept in ``$HERMES_HOME/personas`` are copied there
    (:func:`hal0.agents.personas.migrate_out_of_agent_home`), so the seeder
    finds them and writes defaults only where a persona is missing.
    """
    from hal0.agents import personas as _personas

    state = ctx.state
    root = _personas.personas_root()
    migration = _personas.migrate_out_of_agent_home(
        old_root=Path(state.hermes_home) / "personas", new_root=root
    )
    # Honor ``--repair`` by forcing seed overwrite. Operator edits stand
    # in the steady-state case; repair explicitly resets to known-good.
    overwrite = ctx.repair
    written = _personas.seed_default_personas(
        agent_id=state.agent_id,
        root=root,
        overwrite=overwrite,
    )
    active = _personas.get_active(root=root)
    return PhaseResult(
        status=PhaseStatus.OK,
        details={
            "personas_root": str(root),
            "migration": migration.as_dict(),
            "active": active,
            "seeded": [p.id for p in written],
            "all_personas": [p.id for p in _personas.list_personas(root=root)],
        },
    )


# ── Phase G: context_link ───────────────────────────────────────────────────
#
# Renders SOUL.md + HERMES.md + AGENTS.md from Jinja2 templates and
# symlinks hal0-bundled skills into /etc/hal0/agent-skills/. The
# templates live next to config.yaml.j2 in the wheel's package-data
# (see pyproject.toml [tool.hatch.build.targets.wheel.force-include]
# — if the package layout shifts, the template loader fails fast at
# import-time which surfaces in CI before bootstrap ever runs).
#
# Per #244 sharpening: SOUL.md render failure falls back to upstream's
# DEFAULT_SOUL_MD; HERMES.md / AGENTS.md render failures log + skip.
# Symlink-create is idempotent (only relinks when target differs).


CONTEXT_TEMPLATE_DIR = Path(__file__).resolve().parent / "hermes_templates"
HAL0_BUNDLED_SKILLS = Path("/usr/share/hal0/skills")
ETC_HAL0_DIR = Path("/etc/hal0")
ETC_HAL0_AGENT_SKILLS = ETC_HAL0_DIR / "agent-skills"

# STATE.md AND HERMES.md — the live files rewritten on every restart / model
# swap — live under the hal0-owned /var/lib/hal0 rather than the root-owned
# /etc/hal0 (#473): the hermes unit runs User=hal0 with ProtectSystem=strict,
# AND the runtime re-render is spawned detached from hal0-api (whose sandbox
# also makes /etc/hal0 read-only), so the writer can only touch ReadWritePaths
# — /var/lib/hal0 is in them, /etc/hal0 is not. HERMES.md is cwd-injected from
# /etc/hal0, so /etc/hal0/HERMES.md is kept as a symlink to the /var/lib copy
# (provision, running as root, maintains the link). The rest of the config
# (AGENTS.md, MCP-CLIENTS.md, seeds) stays under ETC_HAL0_DIR, written once at
# provision time as root.
RUNTIME_SNAPSHOT_DIR = Path("/var/lib/hal0")

#: Mode for the runtime snapshots rendered into RUNTIME_SNAPSHOT_DIR. This is
#: the SAME value the ownership table declares for STATE.md
#: (``hal0.install.perms.ownership_table``); the two are asserted equal by
#: ``tests/install/test_perms_converge.py`` so they can never drift apart
#: again (#1896). Group-writable because the file is written by the hal0
#: daemon AND by a root-run ``hal0 hermes render-context``, and read by the
#: session-start hook — one shared group, no owner-dependent access.
RUNTIME_SNAPSHOT_MODE = 0o664


def _latest_env_snapshot(hermes_home: Path) -> dict[str, Any]:
    """Load the env snapshot env_probe wrote (stable ``env.json``, or a legacy
    ``env-<ts>.json`` from an older install).

    Falls back to empty dict when no snapshot exists — templates use
    Jinja2 ``default`` filters so partial data is OK.
    """
    stable = hermes_home / ENV_SNAPSHOT_NAME
    if agent_files.lexists(stable):
        candidates = [stable]
    else:
        try:
            names = agent_files.list_dir(hermes_home)
        except OSError:
            names = []
        candidates = [hermes_home / n for n in names if fnmatch.fnmatch(n, "env-*.json")]
    if not candidates:
        return {}
    try:
        return json.loads(agent_files.read_untrusted_text(candidates[-1], limit=ENV_SNAPSHOT_CAP))
    except (OSError, json.JSONDecodeError):
        return {}


def _render_template(name: str, **vars_: Any) -> str:
    """Render a Jinja2 template from the hermes_templates dir."""
    from jinja2 import Environment, FileSystemLoader

    env = Environment(
        loader=FileSystemLoader(str(CONTEXT_TEMPLATE_DIR)),
        keep_trailing_newline=True,
        autoescape=False,  # Markdown output; escaping would corrupt prose.
    )
    return env.get_template(name).render(**vars_)


def _atomic_write(
    path: Path,
    content: str,
    *,
    mode: int | None = None,
    owner: tuple[int, int] | None = None,
) -> str:
    """Tmp-write + rename for atomicity. Returns the sha256 of content.

    The replacement file inherits ``mode`` when given, else the mode of the
    file it replaces, else the process umask (#1896). A tmp-write + ``rename``
    otherwise silently RE-MODES its target: the new inode is born at the
    umask, so the daemon's ``UMask=0022`` rewrote ``STATE.md`` back to ``0644``
    after every render, discarding the ``0664`` the ownership table declares
    and ``hal0 doctor perms --fix`` had just applied. That made the self-audit
    unable to converge — a rewrite is a content change, not a posture change.

    The chmod happens on the TMP file, before the rename, so the target is
    never observable at the wrong mode.

    A root caller also keeps the replaced file's owner and group. Without
    that, a root run (``install.sh``'s post-activation pass reaching
    ``hermes_arm._config_backstop``) would leave ``config.yaml`` root-owned
    and the ``hal0`` agent unable to rewrite it.

    The write goes through :func:`hal0.security.nofollow.write_file`: a random
    ``O_CREAT|O_EXCL|O_NOFOLLOW`` temp name (#2903), and a directory walked
    from ``/`` by descriptor, so a ``.hermes`` (or any other parent) the
    ``hal0`` service account swapped for a symlink is refused instead of
    followed by a root repair (#2975).
    """
    nofollow.write_file(path, content, mode=mode, owner=owner)
    return content_hash(content)


def _atomic_write_if_changed(
    path: Path, content: str, *, mode: int | None = None
) -> tuple[str, bool]:
    """Atomic write that skips a byte-identical file. Returns ``(sha256, wrote)``.

    The convergence signal for the rendered context files: a re-render that
    produces the same bytes leaves the file (and its mtime) untouched.
    """
    try:
        if nofollow.read_text(path) == content:
            return content_hash(content), False
    except (OSError, UnicodeDecodeError):
        pass
    return _atomic_write(path, content, mode=mode), True


#: The hash of the SOUL.md hal0 last rendered for the default profile, kept in the provisioning
#: state directory. Provisioning runs as the service account (it refuses root), so this is the
#: one place it can write; the agent runs as the same account today and could edit the record,
#: but all that buys it is hal0 replacing or keeping text the agent could already write itself.
SOUL_RENDER_RECORD = _DEFAULT_STATE_ROOT / "soul-render.sha256"


def _soul_record_state(record: Path) -> str | None:
    """The recorded hash; ``""`` when there is no record yet; ``None`` when it cannot be read."""
    try:
        return (nofollow.read_text(record, require_trusted_dir=False) or "").strip()
    except (OSError, UnicodeDecodeError):
        return None


def _write_soul(path: Path, rendered: str) -> tuple[str, bool, bool]:
    """Write the default profile's SOUL.md from the template unless the operator changed it.

    Returns ``(sha256 of the file's text, wrote, kept_operator_text)``. The file is replaced only
    when it is absent, when it equals what was last rendered (the recorded hash), or when no
    record exists yet (a box from before the record: its file is taken as the template once).
    A record that cannot be read, or cannot be written, keeps the file: the record is written
    before the file, so a pass without the right to keep it never replaces text it cannot protect. Operator edits go through ``PUT /api/identity/agents/{name}/instructions``.
    """
    record = SOUL_RENDER_RECORD
    recorded = _soul_record_state(record)
    try:
        current = nofollow.read_text(path)  # None when absent
    except (OSError, UnicodeDecodeError):
        current = ""  # unreadable or not text: not ours to replace blindly
        if recorded == "":
            recorded = None
    if current is not None and recorded is None:
        return content_hash(current), False, True
    if current is not None and recorded and content_hash(current) != recorded:
        return content_hash(current), False, True
    sha = content_hash(rendered)
    # The record goes first: a file replaced with no record to protect it would be replaced
    # again on every pass, destroying an operator edit. No record, no replacement.
    try:
        nofollow.write_file(record, sha, mode=0o644, create_dirs=True)
    except OSError as exc:
        log.warning("hermes.soul_record_unwritten", error=type(exc).__name__)
        return (content_hash(current) if current is not None else sha), False, True
    _sha, wrote = _atomic_write_if_changed(path, rendered)
    return sha, wrote, False


def _safe_symlink(target: Path, link: Path) -> bool:
    """Create ``link`` -> ``target`` only when the link doesn't already
    resolve there. Returns True when a (re)link happened."""
    if link.is_symlink():
        try:
            if os.readlink(link) == str(target):
                return False
        except OSError:
            pass
        link.unlink()
    elif link.exists():
        # Existing non-symlink file at link path — leave alone (operator
        # may have hand-managed it; we don't clobber).
        return False
    link.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(str(target), str(link))
    return True


def _relink_managed(target: Path, link: Path) -> bool:
    """Force ``link`` to be a symlink -> ``target``, atomically replacing a
    stale regular file or a wrong symlink. Returns True when a (re)link
    happened, False when ``link`` already points at ``target``.

    Unlike :func:`_safe_symlink`, this DOES clobber a pre-existing regular
    file — it's only used for hal0-MANAGED paths (HERMES.md) where the file
    is ours. It exists to migrate the pre-relocation layout, where HERMES.md
    was a real file under /etc/hal0, to the new symlink -> /var/lib/hal0 form
    in place (so the read path /etc/hal0/HERMES.md is unchanged for consumers).
    """
    if link.is_symlink():
        try:
            if os.readlink(link) == str(target):
                return False
        except OSError:
            pass
    link.parent.mkdir(parents=True, exist_ok=True)
    tmp = link.with_suffix(link.suffix + ".lnktmp")
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink()
    os.symlink(str(target), str(tmp))
    os.replace(tmp, link)  # atomic over an existing file OR symlink
    return True


class SkillMirror(NamedTuple):
    """What one ``_mirror_bundled_skills`` pass did.

    ``failed`` is the subset of ``warnings`` that are real per-skill link
    FAILURES (#1828) — a bundled skill that exists on disk and could not be
    mirrored, so the agent comes up without it. The absent-source warning is
    deliberately NOT in here: a dev install ships no /usr/share/hal0/skills at
    all, and "nothing to mirror" is not a partial failure. Only ``failed``
    drives the phase status.
    """

    linked: list[str]
    warnings: list[str]
    failed: list[str]


def _mirror_bundled_skills(src_root: Path, dst_root: Path) -> SkillMirror:
    """Symlink every immediate child of ``src_root`` into ``dst_root``.

    Missing src is a warning, not a failure — bundled skills are optional in a
    dev install. A skill that IS present and fails to link is a failure and is
    reported as one (see :class:`SkillMirror`). A retired skill
    (:data:`hal0.agents.bundled_skills.RETIRED_BUNDLED_SKILLS`) still on disk
    from an older release is never linked, and its stale link is removed.
    """
    from hal0.agents.bundled_skills import RETIRED_BUNDLED_SKILLS, prune_retired_skills

    linked: list[str] = []
    warnings: list[str] = []
    failed: list[str] = []
    if not src_root.exists():
        warnings.append(f"hal0-bundled skills source {src_root} not present; nothing to mirror")
        return SkillMirror(linked, warnings, failed)
    dst_root.mkdir(parents=True, exist_ok=True)
    # Unlink only: the copies under src_root are root-owned and install.sh
    # removes them.
    prune_retired_skills(ship_root=None, mirror=dst_root)
    for entry in sorted(src_root.iterdir()):
        if entry.name in RETIRED_BUNDLED_SKILLS:
            continue
        link = dst_root / entry.name
        try:
            if _safe_symlink(entry, link):
                linked.append(entry.name)
        except OSError as exc:
            msg = f"symlink {entry.name}: {exc}"
            warnings.append(msg)
            failed.append(msg)
    return SkillMirror(linked, warnings, failed)


def _phase_context_link(ctx: _StepCtx) -> PhaseResult:
    """Render persona + context files; mirror bundled skills.

    Files rendered (atomically):
      - $HERMES_HOME/SOUL.md
      - /var/lib/hal0/HERMES.md (read via the /etc/hal0/HERMES.md symlink)
      - /etc/hal0/AGENTS.md
      - $HERMES_HOME/memories/HOST.md (symlink -> /etc/hal0/HERMES.md)

    SOUL.md render failure falls back to a minimal hal0-themed default
    (we can't import upstream's DEFAULT_SOUL_MD from inside hal0; the
    fallback is short + accurate). HERMES.md + AGENTS.md render
    failures log + skip per #244 sharpening.
    """
    state = ctx.state
    hermes_home = Path(state.hermes_home)
    snapshot = _latest_env_snapshot(hermes_home)
    env_report = snapshot.get("env_report", {}) if isinstance(snapshot, dict) else {}

    # Resolve live slot state so HERMES.md actually advertises the
    # active primary + chat slots (otherwise the dashboard "no chat
    # slots loaded" branch always wins — surprising operators who
    # have a working primary and trip the
    # `hermes_md_contains_primary` smoke test).
    slots_all: list[dict[str, Any]] = []
    # _fetch_slots is already failure-tolerant (returns [] on transport
    # error). No try/except needed here — it can't raise.
    slots_all = ctx.io.fetch_slots()
    chat_slots = _collect_chat_slots(slots_all, contexts=ctx.io.fetch_model_contexts())
    primary_raw = _resolve_primary_slot(slots_fetcher=lambda: slots_all)
    primary_for_template: dict[str, Any] | None = None
    # One selection, one answer (#1892 review): the alias comes from the SAME
    # slot _resolve_primary_slot picked — re-deriving it here by bare name
    # match let an unwired `agent` seed relabel a serving slot's model with
    # an alias `model_aliases` never contains. `placeholder` is the explicit
    # "nothing wired" signal (#702).
    if not primary_raw.get("placeholder"):
        primary_for_template = {
            "alias": primary_raw.get("alias") or "agent",
            "model_id": primary_raw["model"],
            "backend_url": primary_raw["base_url"],
        }

    try:
        from hal0.oauth.providers import load_providers as _load_oauth_providers

        oauth_providers = [
            {"id": p.id, "name": p.name, "skill_id": p.skill_id} for p in _load_oauth_providers()
        ]
    except Exception:
        # Best-effort like the slot/context fetches above — a malformed or
        # unwritable registry should never block persona rendering.
        oauth_providers = []

    vars_ = {
        "env": env_report,
        "hal0_version": _hal0_version_string(),
        "hermes_version": _hermes_version_pin(),
        "primary": primary_for_template,
        "chat_slots": chat_slots,
        "peer_agents": [],
        "dashboard_url": os.environ.get(
            "HAL0_DASHBOARD_URL",
            os.environ.get("HAL0_API_URL", "http://hal0.local:8080").rstrip("/"),
        ),
        "oauth_providers": oauth_providers,
    }

    rendered: dict[str, str] = {}
    warnings: list[str] = []
    fallbacks: list[dict[str, str]] = []
    fallback_soul = (
        "# Identity\n\n"
        "You are the hal0 admin agent — the right-hand assistant for this "
        "homelab inference platform. Use `hal0_admin` MCP tools to probe slot "
        "state before changes; use `hal0-memory` for durable facts.\n"
    )
    try:
        rendered["SOUL.md"] = _render_template("SOUL.md.j2", **vars_)
    except Exception as exc:
        warnings.append(f"SOUL.md render: {exc}; falling back to default")
        # #702: the inline-default fallback is observable, not silent.
        fallbacks.append(
            {
                "site": "soul_md",
                "detail": f"SOUL.md.j2 render failed ({exc}) — wrote the inline default SOUL.md",
            }
        )
        rendered["SOUL.md"] = fallback_soul
    rendered["SOUL.md"] = chat_formats.with_section(rendered["SOUL.md"])

    for tpl_name, _out_name in (
        ("AGENTS.md.j2", "AGENTS.md"),
        ("MCP-CLIENTS.md.j2", "MCP-CLIENTS.md"),
    ):
        try:
            rendered[_out_name] = _render_template(tpl_name, **vars_)
        except Exception as exc:
            warnings.append(f"{tpl_name} render: {exc}; skipping")

    details: dict[str, Any] = {
        "warnings": warnings,
        "rendered": {},
        "links": [],
        "fallbacks": fallbacks,
    }

    changed = False
    soul_path = hermes_home / "SOUL.md"
    h, wrote, kept = _write_soul(soul_path, rendered["SOUL.md"])
    changed = changed or wrote
    details["rendered"]["SOUL.md"] = {"path": str(soul_path), "sha256": h}
    if kept:
        details["rendered"]["SOUL.md"]["kept_operator_text"] = True

    # STATE.md + HERMES.md are the live files — render via the one shared
    # path used by the per-restart / per-swap writers. Best-effort: failure
    # here must not fail bootstrap (SOUL/AGENTS already written).
    try:
        # NB: render_live_context re-fetches /api/slots + /v1/models itself
        # (separate from the vars_ fetch above). Acceptable at bootstrap
        # frequency; keeps it usable standalone from the restart/swap writers.
        live = render_live_context(
            hermes_home=hermes_home,
            slots_fetcher=ctx.io.fetch_slots,
            contexts_fetcher=ctx.io.fetch_model_contexts,
            health_probe=ctx.io.http_get,
        )
        changed = changed or bool(live.get("state_written") or live.get("hermes_written"))
        details["rendered"]["STATE.md"] = {"path": live["state_path"]}
        # render_live_context writes the REAL HERMES.md under the hal0-owned
        # RUNTIME_SNAPSHOT_DIR (so the User=hal0 runtime re-render isn't blocked
        # by /etc/hal0 being read-only in the hal0-api spawn sandbox). Provision
        # runs as root, so it (re)establishes /etc/hal0/HERMES.md as a symlink to
        # that file — keeping the stable read path consumers (Hermes cwd-inject,
        # the HOST.md mirror, the smoke test) already use. Migrates an older
        # install where /etc/hal0/HERMES.md was a real file.
        etc_hermes = ETC_HAL0_DIR / "HERMES.md"
        runtime_hermes = Path(live.get("hermes_path") or (RUNTIME_SNAPSHOT_DIR / "HERMES.md"))
        details["rendered"]["HERMES.md"] = {
            "path": str(etc_hermes),
            "written": live["hermes_written"],
        }
        if live["degraded"]:
            warnings.append("STATE.md rendered with daemon degraded")
        if live.get("hermes_error"):
            warnings.append(f"HERMES.md render: {live['hermes_error']}")
        try:
            # Skip when the two resolve to the same file (e.g. tests that point
            # both dirs at one tmp_path) — can't symlink a file onto itself.
            same_file = runtime_hermes.exists() and etc_hermes.resolve() == runtime_hermes.resolve()
            if (
                not same_file
                and runtime_hermes.exists()
                and _relink_managed(runtime_hermes, etc_hermes)
            ):
                details["links"].append(f"{etc_hermes} -> {runtime_hermes}")
        except OSError as exc:
            warnings.append(f"HERMES.md /etc symlink: {exc}")
        # The memory tier reads $HERMES_HOME/memories/HOST.md; mirror it to the
        # stable /etc/hal0/HERMES.md read path (which now follows the symlink).
        if etc_hermes.exists():
            host_md = hermes_home / "memories" / "HOST.md"
            if _safe_symlink(etc_hermes, host_md):
                details["links"].append(str(host_md))
    except Exception as exc:  # best-effort
        warnings.append(f"render_live_context: {exc}")

    if "AGENTS.md" in rendered:
        try:
            ETC_HAL0_DIR.mkdir(parents=True, exist_ok=True)
            apath = ETC_HAL0_DIR / "AGENTS.md"
            h, wrote = _atomic_write_if_changed(apath, rendered["AGENTS.md"])
            changed = changed or wrote
            details["rendered"]["AGENTS.md"] = {"path": str(apath), "sha256": h}
        except OSError as exc:
            warnings.append(f"AGENTS.md write to /etc/hal0: {exc}")

    if "MCP-CLIENTS.md" in rendered:
        try:
            ETC_HAL0_DIR.mkdir(parents=True, exist_ok=True)
            mcppath = ETC_HAL0_DIR / "MCP-CLIENTS.md"
            h, wrote = _atomic_write_if_changed(mcppath, rendered["MCP-CLIENTS.md"])
            changed = changed or wrote
            details["rendered"]["MCP-CLIENTS.md"] = {"path": str(mcppath), "sha256": h}
        except OSError as exc:
            warnings.append(f"MCP-CLIENTS.md write to /etc/hal0: {exc}")

    # Mirror bundled skills last so a failure here doesn't block context files.
    mirror = _mirror_bundled_skills(HAL0_BUNDLED_SKILLS, ETC_HAL0_AGENT_SKILLS)
    linked = mirror.linked
    details["bundled_skills_linked"] = linked
    warnings.extend(mirror.warnings)
    details["warnings"] = warnings
    details["changed"] = changed or bool(details["links"]) or bool(linked)

    # #1828: a phase whose skill mirror failed must not report ``ok``. Each
    # failed link means the agent comes up without that skill — the five EACCES
    # symlinks (root-owned mirror + the §7.4 privilege drop) read as a clean
    # install in both `hal0 agent status` and provision.json, and the only
    # signal was a warnings list nobody reads on a green phase.
    #
    # This is the partial-failure precedent for provisioning phases: a step
    # that converged but could not do part of its declared job reports WARN,
    # which is non-fatal by construction (``InstallReport.ok`` only looks at
    # ``fail``, and #1793 already set this shape for smoke_tests). Only real
    # link failures are status-bearing: an absent bundled-skill source (dev
    # install) stays a plain warning, and the render/HERMES.md warnings above
    # keep their existing status because those paths have declared fallbacks
    # (#244) — the skill mirror has none.
    status = PhaseStatus.WARN if mirror.failed else PhaseStatus.OK
    return PhaseResult(status=status, details=details)


# ── Phase H: namespace_register ─────────────────────────────────────────────
#
# Writes the Hermes-Agent identity card to the `agents` memory dataset.
# Card is immutable post-write — re-bootstrap deletes the
# existing card and writes a fresh one to refresh metadata (the only
# legitimate post-install write). On hal0-memory failure, log + continue
# (per #243 sharpening); the card is nice-to-have and
# bootstrap MUST NOT fail because the peer registry is down.


AGENT_IDENTITY_TAG = "agent-identity"
# Identity cards live in the shared dataset, scoped by AGENT_IDENTITY_TAG —
# the dedicated ``agents`` namespace was retired (ADR 0005).
AGENTS_DATASET = "shared"


def _hermes_version_pin() -> str:
    """Best-effort human identifier for the pinned hermes-agent build.

    Surfaced in the identity card + self-report. The requirement may be an exact
    ``==X.Y.Z`` spec, a floored/capped range, or a pin to a reviewed upstream git
    commit/tag (the production posture) — none of the latter is a PEP 440
    version, so this returns whatever pin identifier is present rather than
    crashing on a commit ref. A 40-char SHA is shortened for display; a tag ref
    (e.g. ``v2026.7.7.2``) is returned verbatim. Falls back to ``"unknown"`` when
    the file is unreadable or carries no recognizable hermes-agent line.
    """
    req = REPO_ROOT_FOR_INSTALLER / "installer" / "agents" / "hermes" / "requirements.txt"
    try:
        text = req.read_text(encoding="utf-8")
    except OSError:
        return "unknown"
    try:
        line = _hermes_requirement_line(text)
    except ValueError:
        return "unknown"
    exact = re.search(r"==\s*([0-9][^\s#,]*)", line)
    if exact:
        return exact.group(1)
    ref = hermes_pinned_ref(line)
    if ref is not None:
        return ref[:12] if _HERMES_SHA_RE.fullmatch(ref) else ref
    floor = hermes_requirement_floor(line)
    if floor is not None:
        return ">=" + ".".join(str(p) for p in floor)
    return "unknown"


def _hal0_version_string() -> str:
    try:
        from hal0 import __version__

        return __version__
    except (ImportError, AttributeError):
        return "unknown"


def _build_identity_card(state: BootstrapState) -> dict[str, Any]:
    """Schema v1. Text + structured metadata."""
    return {
        "text": (
            "I am Hermes, the hal0 admin agent. I have read/write access to the slot "
            "lifecycle and the memory store on this host. I can do generalist chat and "
            "code review on the LAN."
        ),
        "tags": [AGENT_IDENTITY_TAG, "hermes"],
        "dataset": AGENTS_DATASET,
        "metadata": {
            "agent_id": state.agent_id,
            "display_name": "Hermes (hal0 admin)",
            "namespace": f"private:{state.agent_id}",
            "roles": ["homelab-admin", "generalist-chat", "memory-curator"],
            "endpoint": {
                "type": "mcp-serve",
                "url": "http://127.0.0.1:8081/mcp",
                "transport": "streamable-http",
            },
            "delegation": {
                "accepts_tasks_from": ["claude-code", "user"],
                "max_concurrent": 3,
            },
            "hal0_state": {
                "registered_at": _utcnow(),
                "bootstrap_version": 1,
                "hal0_version": _hal0_version_string(),
                "hermes_version": _hermes_version_pin(),
            },
        },
    }


def _mcp_memory_call(
    method: str,
    params: dict[str, Any],
    *,
    agent_id: str,
    base_url: str = "http://127.0.0.1:8080",
    timeout: float = 5.0,
    private: bool = False,
) -> dict[str, Any]:
    """Call the hal0-memory surface. Returns ``{ok, result?, error?}``.

    **Was** a one-shot JSON-RPC POST to ``/mcp/memory`` — broken per
    #302 because real FastMCP requires the initialize handshake at
    ``/mcp/memory/mcp`` with session-tagged subsequent calls. That made
    every call here silently fail with HTTP 405 + the failure-tolerant
    path in :func:`_phase_namespace_register` swallowed the error,
    meaning identity cards were never being written.

    **Now** translates the MCP ``tools/call`` shape to the REST shims
    at ``/api/memory/{add,search,delete}`` (added in #302). The method/
    params shape is preserved so existing call sites don't change.

    Supported method/tool combinations:
      - ``method="tools/call"``, ``params.name="memory_search"`` → POST /api/memory/search
      - ``method="tools/call"``, ``params.name="memory_add"`` → POST /api/memory/add
      - ``method="tools/call"``, ``params.name="memory_delete"`` → POST /api/memory/delete

    Anything else returns ``{"ok": False, "error": "unsupported method"}``
    — proper MCP tool calls still need an MCP SDK client. That's tracked
    as a v0.4 cleanup (see #302 comment).

    The ``/api/memory`` prefix is ADMIN-classed (security/exposure.py), so
    once auth is on the box this call also needs a bearer — same box
    service identity as the ``/mcp`` sites (:func:`hal0.service_identity.
    service_key`), resolved fresh on every call so a mid-install key
    rotation is picked up on the very next call.
    """
    from urllib.error import HTTPError, URLError
    from urllib.request import Request

    from hal0.service_identity import open_url, service_key

    base_url = base_url.rstrip("/")

    # Translate MCP envelope → REST endpoint.
    if method == "tools/call" and isinstance(params, dict):
        tool = params.get("name")
        arguments = params.get("arguments") or {}
        route_map = {
            "memory_search": "/api/memory/search",
            "memory_add": "/api/memory/add",
            "memory_delete": "/api/memory/delete",
        }
        path = route_map.get(tool)
        if path is None:
            return {"ok": False, "error": f"unsupported tool {tool!r}"}
        body_bytes = json.dumps(arguments).encode("utf-8")
        url = f"{base_url}{path}"
    else:
        return {"ok": False, "error": f"unsupported method {method!r}"}

    from hal0.agent_identity import identity_headers

    headers = {"Content-Type": "application/json", **identity_headers(agent_id)}
    bearer = service_key(prefer="admin")
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    headers["X-hal0-Private"] = "1" if private else "0"
    req = Request(url, data=body_bytes, headers=headers, method="POST")
    try:
        with open_url(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        # Surface the body if it's a hal0 error envelope so the warning
        # message in the caller is operator-actionable.
        try:
            err_body = json.loads(exc.read().decode("utf-8"))
            err_msg = (err_body.get("error") or {}).get("message") or str(exc)
        except Exception:
            err_msg = str(exc)
        return {"ok": False, "error": err_msg}
    except (URLError, OSError, json.JSONDecodeError, TimeoutError) as exc:
        return {"ok": False, "error": str(exc)}
    # REST shims return the wrapper's dict directly (e.g.
    # {"items": [...]} for search, {"id": ..., "timestamp": ...} for
    # add). Preserve the old ``result`` envelope key for call-site
    # compat — every reader does ``call["result"].get("items")`` etc.
    return {"ok": True, "result": data}


def _prior_card_ids(search_result: Any, agent_id: str) -> list[str]:
    """Distinct document ids of ``agent_id``'s existing identity cards (#2700).

    Reads a ``memory_search`` result in either shape ``ctx.io.mcp_memory_call``
    can hand back: ``{"results": [...]}`` from the in-process MCP dispatcher
    (what the hal0-api boot brain lane uses) and ``{"items": [...]}`` from the
    ``/api/memory/search`` REST shim (``_mcp_memory_call``'s default). Reading
    only ``items`` found nothing on the boot path, so every boot added another
    identical card.

    Search returns one hit per extracted FACT, and every fact of a document
    carries that document's id, so the ids are de-duplicated (order kept):
    the delete-count guard compares ``deleted`` against the number of
    documents, not facts.
    """
    if not isinstance(search_result, dict):
        return []
    hits = search_result.get("results") or search_result.get("items") or []
    ids: list[str] = []
    for hit in hits if isinstance(hits, list) else []:
        if not isinstance(hit, dict):
            continue
        md = hit.get("metadata") or {}
        if md.get("agent_id") == agent_id and hit.get("id"):
            ids.append(hit["id"])
    return list(dict.fromkeys(ids))


def _phase_namespace_register(ctx: _StepCtx) -> PhaseResult:
    """Write the Hermes identity card to the `agents` memory dataset.

    RELOCATE(brain-lane) — LANDED: no longer in ``_INSTALL_STEPS``. Called
    from the hal0-api boot lifespan's terminal ``_boot_brain_lane`` phase
    instead, with ``ctx.io.mcp_memory_call`` swapped for an in-process
    boot-safe adapter (the HTTP-loopback ``_mcp_memory_call`` default only
    works once uvicorn's socket is bound, which is never true during
    lifespan startup). This function's body is unchanged and reused as-is.

    Idempotency: search for an existing card by ``agent_id`` first;
    if present, delete it before writing the fresh one (cards are
    immutable, but bootstrap rewrites refresh the
    snapshot of hal0_version + hermes_version).

    Failure mode: any MCP transport error logs + returns OK with a
    warning. Bootstrap MUST NOT block on registry unavailability.
    """
    state = ctx.state
    card = _build_identity_card(state)
    warnings: list[str] = []
    # #702: every memory-layer warn-as-OK degradation is recorded here so
    # the fallback posture is observable in provision.json, not silent.
    fallbacks: list[dict[str, str]] = []

    # Look up existing card so re-bootstrap doesn't accumulate duplicates.
    search = ctx.io.mcp_memory_call(
        "tools/call",
        {
            "name": "memory_search",
            "arguments": {
                "query": state.agent_id,
                "tags": [AGENT_IDENTITY_TAG],
                "dataset": AGENTS_DATASET,
                "limit": 50,
            },
        },
        agent_id=state.agent_id,
    )
    existing_ids: list[str] = []
    if search["ok"]:
        existing_ids = _prior_card_ids(search["result"], state.agent_id)
    else:
        warnings.append(f"memory_search: {search['error']}")
        fallbacks.append(
            {
                "site": "memory_layer",
                "detail": f"memory_search failed ({search['error']}) — continuing without dedupe",
            }
        )

    if existing_ids:
        deleted = ctx.io.mcp_memory_call(
            "tools/call",
            {"name": "memory_delete", "arguments": {"ids": existing_ids}},
            agent_id=state.agent_id,
        )
        # #448: a delete that returns HTTP 200 but removes fewer ids than
        # requested (e.g. the custom-dataset skip bug behind #446) looks
        # identical to a real prune. Re-adding on top of un-deleted priors
        # floods the Peer view with duplicates. Verify the count, not just
        # the transport status — on any shortfall, skip the rewrite.
        if not deleted["ok"]:
            warnings.append(f"memory_delete: {deleted['error']}")
            fallbacks.append(
                {
                    "site": "memory_layer",
                    "detail": f"memory_delete failed ({deleted['error']}) — card not rewritten",
                }
            )
            return PhaseResult(
                status=PhaseStatus.OK,
                details={
                    "registered": False,
                    "refreshed_existing": False,
                    "warnings": warnings,
                    "card": card,
                    "fallbacks": fallbacks,
                },
                reason="memory_delete failed; not rewriting to avoid duplicate accumulation",
            )
        removed = (deleted.get("result") or {}).get("deleted", 0)
        if removed != len(existing_ids):
            warnings.append(
                f"memory_delete: requested {len(existing_ids)}, removed {removed} "
                "— not rewriting to avoid duplicate accumulation"
            )
            fallbacks.append(
                {
                    "site": "memory_layer",
                    "detail": (
                        f"memory_delete removed {removed}/{len(existing_ids)} — "
                        "card not rewritten to avoid duplicate accumulation"
                    ),
                }
            )
            return PhaseResult(
                status=PhaseStatus.OK,
                details={
                    "registered": False,
                    "refreshed_existing": False,
                    "warnings": warnings,
                    "card": card,
                    "fallbacks": fallbacks,
                },
                reason="memory_delete count mismatch; not rewriting to avoid duplicate accumulation",
            )

    add = ctx.io.mcp_memory_call(
        "tools/call",
        {"name": "memory_add", "arguments": card},
        agent_id=state.agent_id,
    )
    if not add["ok"]:
        # Bootstrap continues — the card is nice-to-have, not a blocker.
        warnings.append(f"memory_add: {add['error']}")
        fallbacks.append(
            {
                "site": "memory_layer",
                "detail": f"memory_add failed ({add['error']}) — identity card not registered",
            }
        )
        return PhaseResult(
            status=PhaseStatus.OK,
            details={
                "registered": False,
                "warnings": warnings,
                "card": card,
                "fallbacks": fallbacks,
            },
            reason="hal0-memory unreachable; identity card not registered (continuing)",
        )

    memory_id = None
    if isinstance(add["result"], dict):
        memory_id = add["result"].get("id")
    return PhaseResult(
        status=PhaseStatus.OK,
        details={
            "registered": True,
            "memory_id": memory_id,
            "card": card,
            "warnings": warnings,
            "refreshed_existing": bool(existing_ids),
            "fallbacks": fallbacks,
        },
    )


# ── Phase H.6: brain_profile_seed ───────────────────────────────────────────
#
# RELOCATE(brain-lane) — LANDED: no longer in ``_INSTALL_STEPS``. Called
# from the hal0-api boot lifespan's terminal ``_boot_brain_lane`` phase
# (same in-process ``mcp_memory_call`` substitution as namespace_register).
#
# ``hal0-brain`` ships both as a hal0 persona (personas.py) AND as a
# first-class memory *profile* agent-id (``hermes__hal0-brain``). Prior to
# this phase it was only a persona: its bank was never provisioned and it was
# never registered as an agent identity, so it was a second-class citizen next
# to the default ``hermes`` agent. This phase registers its identity card in
# the ``agents`` dataset — the same treatment ``_phase_namespace_register``
# gives the default agent — so the steward is a real profile, discoverable and
# with its identity card written (its memory is shared, tagged
# ``hermes__hal0-brain``). Warn-as-OK:
# memory-layer unavailability never blocks bootstrap.


def _build_brain_identity_card() -> dict[str, Any]:
    """Identity card for the hal0-brain profile (schema v1).

    Mirrors :func:`_build_identity_card` (the default agent's card) so the
    dashboard steward registers as a first-class agent identity rather than a
    mere persona overlay. Its memory is shared, tagged ``hermes__hal0-brain``
    (the card's ``namespace`` metadata is the historical identity key).
    """
    from hal0.agents.personas import BRAIN_PROFILE_AGENT_ID

    return {
        "text": (
            "I am hal0-brain, the resident platform steward of this hal0 home AI box, "
            "embedded in the dashboard's agent chat. I administer the instance itself: "
            "inference slots, the model library, benchmarks, hardware headroom, the "
            "Operator Board, and orchestration settings."
        ),
        "tags": [AGENT_IDENTITY_TAG, "hal0-brain"],
        "dataset": AGENTS_DATASET,
        "metadata": {
            "agent_id": BRAIN_PROFILE_AGENT_ID,
            "display_name": "hal0 Brain (platform steward)",
            "namespace": f"private:{BRAIN_PROFILE_AGENT_ID}",
            "roles": ["platform-steward", "dashboard-agent-chat"],
            "hal0_state": {
                "registered_at": _utcnow(),
                "bootstrap_version": 1,
                "hal0_version": _hal0_version_string(),
                "hermes_version": _hermes_version_pin(),
            },
        },
    }


def _phase_brain_profile_seed(ctx: _StepCtx) -> PhaseResult:
    """Register the hal0-brain profile as a first-class agent identity.

    Writes the brain identity card to the ``shared`` dataset under the
    ``agent-identity`` tag (search → delete
    stale → add), keyed on the ``hermes__hal0-brain`` agent-id. Idempotent;
    warn-as-OK so bootstrap never blocks on the memory layer.
    """
    from hal0.agents.personas import BRAIN_PROFILE_AGENT_ID

    card = _build_brain_identity_card()
    warnings: list[str] = []
    fallbacks: list[dict[str, str]] = []

    search = ctx.io.mcp_memory_call(
        "tools/call",
        {
            "name": "memory_search",
            "arguments": {
                "query": BRAIN_PROFILE_AGENT_ID,
                "tags": [AGENT_IDENTITY_TAG],
                "dataset": AGENTS_DATASET,
                "limit": 50,
            },
        },
        agent_id=BRAIN_PROFILE_AGENT_ID,
    )
    existing_ids: list[str] = []
    if search["ok"]:
        existing_ids = _prior_card_ids(search["result"], BRAIN_PROFILE_AGENT_ID)
    else:
        warnings.append(f"memory_search: {search['error']}")
        fallbacks.append(
            {
                "site": "memory_layer",
                "detail": f"memory_search failed ({search['error']}) — continuing without dedupe",
            }
        )

    if existing_ids:
        deleted = ctx.io.mcp_memory_call(
            "tools/call",
            {"name": "memory_delete", "arguments": {"ids": existing_ids}},
            agent_id=BRAIN_PROFILE_AGENT_ID,
        )
        removed = (deleted.get("result") or {}).get("deleted", 0)
        # Same guard as namespace_register: a 200 that pruned fewer ids than
        # asked (the #446 custom-dataset skip) must not trigger a rewrite, or
        # the Peer view floods with duplicate cards.
        if not deleted["ok"] or removed != len(existing_ids):
            detail = (
                deleted["error"] if not deleted["ok"] else f"removed {removed}/{len(existing_ids)}"
            )
            warnings.append(f"memory_delete: {detail} — brain card not rewritten")
            fallbacks.append(
                {
                    "site": "memory_layer",
                    "detail": f"memory_delete {detail} — brain card not rewritten to avoid duplicates",
                }
            )
            return PhaseResult(
                status=PhaseStatus.OK,
                details={
                    "registered": False,
                    "refreshed_existing": False,
                    "card": card,
                    "warnings": warnings,
                    "fallbacks": fallbacks,
                },
                reason="memory_delete failed/short; not rewriting brain card",
            )

    add = ctx.io.mcp_memory_call(
        "tools/call",
        {"name": "memory_add", "arguments": card},
        agent_id=BRAIN_PROFILE_AGENT_ID,
    )
    if not add["ok"]:
        warnings.append(f"memory_add: {add['error']}")
        fallbacks.append(
            {
                "site": "memory_layer",
                "detail": f"memory_add failed ({add['error']}) — brain identity card not registered",
            }
        )
        return PhaseResult(
            status=PhaseStatus.OK,
            details={
                "registered": False,
                "card": card,
                "warnings": warnings,
                "fallbacks": fallbacks,
            },
            reason="hal0-memory unreachable; brain identity card not registered (continuing)",
        )

    memory_id = add["result"].get("id") if isinstance(add["result"], dict) else None
    return PhaseResult(
        status=PhaseStatus.OK,
        details={
            "registered": True,
            "agent_id": BRAIN_PROFILE_AGENT_ID,
            "memory_id": memory_id,
            "card": card,
            "refreshed_existing": bool(existing_ids),
            "warnings": warnings,
            "fallbacks": fallbacks,
        },
    )


# ── Phase H.7: brain_profile_mcp_wire ───────────────────────────────────────
#
# RELOCATE(brain-lane) — LANDED: no longer in ``_INSTALL_STEPS``. Folded into
# the hal0-api boot lifespan's ``_boot_seeds`` phase (local FS only, no
# memory call, so it belongs beside the persona/slot seeds rather than the
# memory-dependent trio in ``_boot_brain_lane``).
#
# The hal0-brain profile (``~/.hermes/profiles/hal0-brain/``, created by the
# upstream hermes binary) needs the two hal0-owned MCP servers — hal0-admin
# (platform control) + hal0-memory (shared memory tagged as the steward) — so
# the steward can actually interact with + control the box. On a
# hand-configured host these were wired out-of-band; this phase makes them
# reproducible. ``hermes config set`` has no per-profile target, so — exactly
# like honcho.json and the YAML list-keys — hal0 deep-merges the block into
# the profile's config.yaml, preserving every upstream/operator key. Only rewrites when the wiring is
# actually missing/wrong (a correct box is left byte-untouched, so the file's
# comments/formatting survive). Warn-as-OK; skips when the profile isn't there.

_BRAIN_PROFILE_NAME = "hal0-brain"  # on-disk hermes profile directory name


def _brain_profile_config_path(state: BootstrapState) -> Path:
    return Path(state.hermes_home) / "profiles" / _BRAIN_PROFILE_NAME / "config.yaml"


def _build_profile_mcp_servers(agent_id: str, *, private: bool = False) -> dict[str, Any]:
    """The hal0-owned MCP servers a Hermes profile is wired to, as ``agent_id``.

    Mirrors the top-level ``_default_mcp_servers`` admin + memory pair but scoped
    to the profile's identity (``X-hal0-Agent``); memory is shared by default
    (``X-hal0-Private: "0"``) and private (its own bank) when ``private``.
    Deliberately just these two — a profile gets platform control + memory
    only, not any other MCP surface.

    The ``/mcp`` mount is ADMIN-classed (security/exposure.py), so — same as
    the top-level overlay — a bearer is attached from the box service identity
    (:func:`hal0.service_identity.service_key`) whenever one is discoverable.
    Resolved fresh on every call: the wiring phases re-run this (and re-diff
    the merge) on every provision/``--repair`` pass and every hal0-api sweep,
    so a rotated key is re-propagated the next time one runs — the static
    config.yaml itself does not update live on rotation.
    """
    from hal0.service_identity import service_key

    bearer = service_key(prefer="admin")
    # hal0-admin carries the header too: its catalog has ``memory_add``, so a
    # private profile's writes through it must land in the private bank.
    admin_headers: dict[str, Any] = {
        "X-hal0-Agent": agent_id,
        "X-hal0-Private": "1" if private else "0",
    }
    memory_headers: dict[str, Any] = {
        "X-hal0-Agent": agent_id,
        "X-hal0-Private": "1" if private else "0",
    }
    if bearer:
        admin_headers["Authorization"] = f"Bearer {bearer}"
        memory_headers["Authorization"] = f"Bearer {bearer}"
    # The key that backs the identity claim (#3569, :mod:`hal0.agent_identity`).
    # Derived, so every sweep writes the same value and a converged profile is
    # left byte-untouched.
    from hal0.agent_identity import AGENT_KEY_HEADER, key_for

    agent_key = key_for(agent_id)
    if agent_key:
        admin_headers[AGENT_KEY_HEADER] = agent_key
        memory_headers[AGENT_KEY_HEADER] = agent_key

    return {
        "hal0-admin": {
            "type": "http",
            "url": "http://127.0.0.1:8080/mcp/admin/mcp",
            "headers": admin_headers,
            "timeout": _HAL0_ADMIN_MCP_TIMEOUT_S,
        },
        "hal0-memory": {
            "type": "http",
            "url": "http://127.0.0.1:8080/mcp/memory/mcp",
            "headers": memory_headers,
            # Same budget as the default profile's entry: memory_reflect runs
            # minutes on the engine side, and a short client timeout cancels
            # the call while the engine finishes the job anyway.
            "timeout": _memory_mcp_timeout(),
        },
    }


def _memory_mcp_timeout() -> int:
    """The canonical ``hal0-memory`` client timeout from :func:`_default_mcp_servers`."""
    for srv in _default_mcp_servers():
        if srv["name"] == "hal0-memory":
            return int(srv["timeout"])
    return 900


def _build_brain_profile_mcp_servers() -> dict[str, Any]:
    """:func:`_build_profile_mcp_servers` for the hal0-brain steward identity."""
    from hal0.agents.personas import BRAIN_PROFILE_AGENT_ID

    return _build_profile_mcp_servers(BRAIN_PROFILE_AGENT_ID)


#: Top-level key in a profile's ``config.yaml`` that turns hal0's wiring off:
#: ``hal0: {wire_mcp: false}``. The profile then keeps whatever ``mcp_servers``
#: the operator wrote, and hal0 never touches the file again.
PROFILE_MCP_OPT_OUT_KEY = "wire_mcp"

#: ``hal0: {memory_private: true}`` in a profile's config.yaml gives that
#: profile a private memory bank (``X-hal0-Private: "1"``); the default is shared.
PROFILE_MEMORY_PRIVATE_KEY = "memory_private"

#: Hermes's own profile id rule (``hermes_constants.py:323`` at d923a5eb). A
#: directory under ``profiles/`` that breaks it is not a profile Hermes serves,
#: so hal0 never wires it.
HERMES_PROFILE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def profile_agent_id(profile: str) -> str:
    """The MCP identity a named profile calls hal0 as: ``hermes__<profile>``.

    Sanitised to the identity charset the MCP mount accepts
    (``api/mcp_mount.py:client_id_resolver``, ``[A-Za-z0-9_-]{1,64}``): a
    character outside it would collapse the caller to ``anonymous`` and get
    every private memory write refused. A name that had to be rewritten or
    cut carries a hash suffix of the original, so ``foo.bar`` and ``foo_bar``
    never share one private memory bank. ``hal0-brain`` keeps its own constant.
    """
    import hashlib

    slug = re.sub(r"[^A-Za-z0-9_-]", "_", profile)
    plain = "hermes__" + slug
    if slug == profile and len(plain) <= 64:
        return plain
    suffix = "-" + hashlib.sha256(profile.encode("utf-8")).hexdigest()[:8]
    return plain[: 64 - len(suffix)] + suffix


def _profile_wire_opted_out(base: dict[str, Any]) -> bool:
    block = base.get("hal0")
    return isinstance(block, dict) and block.get(PROFILE_MCP_OPT_OUT_KEY) is False


_DIR_NOFOLLOW = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _nofollow_error(exc: OSError, path: Path) -> str:
    """Message for an ``O_DIRECTORY|O_NOFOLLOW`` open that failed on ``path``.

    A symlink answers ``ELOOP`` (or ``ENOTDIR``, when it points at a
    directory and ``O_DIRECTORY`` is set); name it, rather than the errno.
    """
    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
        if agent_files.is_link(path):
            return "profiles/ is a symlink" if path.name == "profiles" else "symlink"
        if path.name == "profiles" and agent_files.is_link(path.parent):
            return "HERMES_HOME is a symlink"
    return str(exc)


def _open_profile_dir(home: Path, name: str) -> int:
    """Descriptor of ``home/profiles/<name>`` with no symlink followed on the way.

    Opens ``profiles/`` and then ``<name>`` relative to it, each with
    ``O_DIRECTORY|O_NOFOLLOW``, so a link planted by the service account at
    either level is refused (``ELOOP``) instead of followed by a root repair.
    Raises ``OSError``; the caller turns it into a per-profile error.
    """
    root_fd = _open_profiles_root(home)
    try:
        return os.open(name, _DIR_NOFOLLOW, dir_fd=root_fd)
    finally:
        os.close(root_fd)


def _open_profiles_root(home: Path) -> int:
    """Descriptor of ``home/profiles`` with neither the home nor ``profiles`` a symlink.

    The Hermes home is opened first with ``O_DIRECTORY|O_NOFOLLOW`` and
    ``profiles`` relative to it, so a home the service account replaced with a
    link cannot steer a root repair into a real-looking tree elsewhere.
    """
    home_fd = os.open(home, _DIR_NOFOLLOW)
    try:
        return os.open("profiles", _DIR_NOFOLLOW, dir_fd=home_fd)
    finally:
        os.close(home_fd)


def _merge_profile_config(
    path: Path,
    desired: dict[str, Any] | Callable[[dict[str, Any]], dict[str, Any]],
    *,
    identity_agent: str | None = None,
) -> dict[str, Any]:
    """Deep-merge hal0's keys into one profile ``config.yaml`` (path form).

    ``path`` is ``<home>/profiles/<name>/config.yaml``; the work happens on a
    directory descriptor (:func:`_merge_profile_config_at`), so the path only
    names the profile. Never raises.
    """
    try:
        dir_fd = _open_profile_dir(path.parent.parent.parent, path.parent.name)
    except FileNotFoundError:
        return {"wired": False, "changed": False, "reason": "profile config absent"}
    except OSError as exc:
        return {"wired": False, "changed": False, "error": _yaml_error_summary(exc)}
    try:
        return _merge_profile_config_at(dir_fd, path, desired, identity_agent=identity_agent)
    finally:
        os.close(dir_fd)


def _open_config_nofollow(dir_fd: int) -> int:
    """``config.yaml`` in ``dir_fd``, opened without following links and without
    blocking (a FIFO would otherwise wait for a writer forever)."""
    return os.open("config.yaml", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)


def _config_version(st: os.stat_result) -> tuple[int, int, int, int]:
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _same_inode(root_fd: int, name: str, dir_fd: int) -> bool:
    """``name`` under ``root_fd`` is still the directory ``dir_fd`` was opened on."""
    try:
        now = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
    except OSError:
        return False
    was = os.fstat(dir_fd)
    return (now.st_dev, now.st_ino) == (was.st_dev, was.st_ino)


def _merge_profile_config_at(
    dir_fd: int,
    path: Path,
    desired: dict[str, Any] | Callable[[dict[str, Any]], dict[str, Any]],
    *,
    still_named: Callable[[], bool] | None = None,
    identity_agent: str | None = None,
) -> dict[str, Any]:
    """Deep-merge hal0's keys into the ``config.yaml`` inside directory ``dir_fd``.

    ``identity_agent`` is the memory identity this profile's location implies;
    its identity key (:func:`_agent_key_desired`) is merged after the opt-out
    filter, because a profile opted out of hal0's MCP wiring still needs it for
    the memory it uses (#3569 review, S6).

    Every file operation is relative to the verified directory descriptor and
    refuses symlinks (``O_NOFOLLOW``), the file must be regular (a FIFO would
    block the sweep for good), and the replacement is a random-named
    ``O_EXCL`` temp file in that directory with its mode and owner set on the
    descriptor, renamed over ``config.yaml`` through the same ``dir_fd``. So a
    root repair never reads or writes outside the profile directory, whatever
    the service account renames meanwhile. ``path`` is for messages and the
    cross-process lock only.

    Merge, never clobber: scalars and dicts only, no list keys (``_deep_merge``
    replaces lists, which would clobber an operator's ``plugins.enabled``).
    Rewritten only when the parsed content differs, so a correct profile keeps
    its comments and Hermes's formatting. Returns ``{"wired", "changed"}`` plus
    ``reason`` (config absent, opted out, PyYAML missing) or ``error`` (I/O or
    YAML, redacted) — never raises, so no caller blocks on one profile.
    """
    try:
        import yaml  # type: ignore[import-untyped]
    except ImportError:
        return {"wired": False, "changed": False, "reason": "PyYAML unavailable"}
    try:
        # One read-merge-write transaction under a cross-process lock taken on
        # a lock file inside the verified directory (not on a pathname that a
        # rename could point elsewhere): the periodic sweep, a provision and
        # an operator edit may overlap.
        with _profile_lock(dir_fd):
            # An operator's editor does not take hal0's lock, so the file is
            # re-stat'ed right before the replacement; a version that moved
            # since the read is read and merged again (a few times, then given
            # up on), never overwritten from the stale parse.
            for _attempt in range(4):
                try:
                    fd = _open_config_nofollow(dir_fd)
                except FileNotFoundError:
                    return {"wired": False, "changed": False, "reason": "profile config absent"}
                except OSError as exc:
                    if exc.errno == errno.ELOOP:
                        return {
                            "wired": False,
                            "changed": False,
                            "error": "config.yaml is a symlink",
                        }
                    raise
                with os.fdopen(fd, "rb") as fh:
                    st = os.fstat(fh.fileno())
                    if not stat.S_ISREG(st.st_mode):
                        return {
                            "wired": False,
                            "changed": False,
                            "error": "config.yaml is not a regular file",
                        }
                    if st.st_nlink != 1:
                        return {
                            "wired": False,
                            "changed": False,
                            "error": "config.yaml has more than one link",
                        }
                    raw = fh.read(agent_files.CONFIG_CAP + 1)
                    if len(raw) > agent_files.CONFIG_CAP:
                        return {
                            "wired": False,
                            "changed": False,
                            "error": f"config.yaml is larger than {agent_files.CONFIG_CAP} bytes",
                        }
                    current = raw.decode("utf-8")
                base = agent_files.load_yaml(current)
                if base is None:  # an empty file is an empty mapping; ``[]``/``false`` are not
                    base = {}
                if not isinstance(base, dict):
                    return {
                        "wired": False,
                        "changed": False,
                        "error": agent_files.NOT_A_MAPPING,
                    }
                # ``desired`` may depend on the document (the terminal gate
                # replaces only hal0's own sentinel, never an operator's backend).
                wanted = desired(base) if callable(desired) else desired
                opted_out = _profile_wire_opted_out(base)
                if opted_out:
                    # ``hal0: {wire_mcp: false}`` opts out of the MCP servers and
                    # the memory provider, not of the box's terminal decision:
                    # the backend gate is what keeps the terminal tool away from
                    # the gateway's side agents in THIS profile too (#2878).
                    wanted = {k: v for k, v in wanted.items() if k in ("terminal", "hal0", "agent")}
                if identity_agent is not None:
                    wanted = _deep_merge(wanted, _agent_key_desired(base, identity_agent))
                if opted_out and not wanted:
                    return {"wired": False, "changed": False, "reason": "opted out"}
                merged = _deep_merge(base, wanted)
                changed = merged != base
                if not changed:
                    break
                out = agent_files.dump_yaml(merged, path=path)
                # The identity in ``desired`` was derived from the profile's
                # name: it must still be this directory's name, or an older
                # sweep would stamp a renamed profile with the wrong one.
                if still_named is not None and not still_named():
                    return {
                        "wired": False,
                        "changed": False,
                        "error": "profile renamed during the sweep",
                    }
                probe = _open_config_nofollow(dir_fd)
                try:
                    live = os.fstat(probe)
                finally:
                    os.close(probe)
                if _config_version(live) != _config_version(st):
                    continue  # edited under us: read and merge again
                _replace_profile_config_at(dir_fd, out, st)
                break
            else:
                return {
                    "wired": False,
                    "changed": False,
                    "error": "config.yaml kept changing during the sweep",
                }
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:  # type: ignore[attr-defined]
        # Never ``str(exc)`` of a parse error: a PyYAML message quotes the
        # offending line, which in this file can be a resolved Authorization
        # header. A refusal's reason quotes nothing from the file.
        if isinstance(exc, agent_files.UntrustedYAMLError):
            return {"wired": False, "changed": False, "error": agent_files.refusal_reason(exc)}
        return {"wired": False, "changed": False, "error": _yaml_error_summary(exc)}
    if opted_out:
        return {"wired": False, "changed": changed, "reason": "opted out"}
    return {"wired": True, "changed": changed}


@contextlib.contextmanager
def _profile_lock(dir_fd: int) -> Iterator[None]:
    """Exclusive ``flock`` on ``.config.yaml.lock`` inside ``dir_fd``.

    Anchored to the directory descriptor, so two sweeps that overlap a rename
    of the profile still serialise on the same inode.
    """
    import fcntl

    fd = os.open(".config.yaml.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
    try:
        if os.geteuid() == 0:
            # A root pass must not leave a root-owned lock that the hal0-api
            # sweeps (User=hal0) could never open again: own it like the dir.
            owner = os.fstat(dir_fd)
            mine = os.fstat(fd)
            if (mine.st_uid, mine.st_gid) != (owner.st_uid, owner.st_gid):
                os.fchown(fd, owner.st_uid, owner.st_gid)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


class _HeldRootLocks(threading.local):
    """The root-config locks the current thread holds, by the home's ``(st_dev, st_ino)``."""

    def __init__(self) -> None:
        self.homes: set[tuple[int, int]] = set()


_HELD_ROOT_LOCKS = _HeldRootLocks()


@contextlib.contextmanager
def root_config_lock(home: Path | str) -> Iterator[None]:
    """Serialise a read-modify-write of the root ``<home>/config.yaml`` (#2995).

    The root file has several writers that each read it, merge their own keys
    and atomically replace it: the provisioner, the release activation, the
    command-approvals route, the persona refresh and the MCP join. Without one
    lock, two of them in the same window lose one side's change. Every one of
    them holds this across its read, merge and replace; the lock is
    ``<home>/.config.yaml.lock``, the file :func:`_profile_lock` already uses
    for a named profile's directory, taken the same way (mode ``0600``, owned
    like the directory when root made it). Hermes's own writers (``hermes
    config set`` and ``migrate``) are covered only when hal0 runs them: they
    do not take this lock themselves.

    Re-entrant within a thread, so a writer can hold the lock across the read
    that feeds its merge and call a helper that takes it again; the inner
    entry does nothing and the outer exit releases it. Threads, and processes,
    exclude each other. ``home`` is opened from ``/`` without following links
    (:func:`hal0.security.nofollow.open_dir`), like the writes it protects. A
    home that does not exist has no ``config.yaml`` to lose an update to, so
    there is nothing to lock.
    """
    dir_fd: int | None
    try:
        dir_fd = nofollow.open_dir(home)
    except FileNotFoundError:
        dir_fd = None
    if dir_fd is None:
        yield
        return
    try:
        st = os.fstat(dir_fd)
        key = (st.st_dev, st.st_ino)
        if key in _HELD_ROOT_LOCKS.homes:
            yield
            return
        with _profile_lock(dir_fd):
            _HELD_ROOT_LOCKS.homes.add(key)
            try:
                yield
            finally:
                _HELD_ROOT_LOCKS.homes.discard(key)
    finally:
        os.close(dir_fd)


def _replace_profile_config_at(dir_fd: int, text: str, st: os.stat_result) -> None:
    """Replace ``config.yaml`` in ``dir_fd`` atomically, keeping ``st``'s mode and owner.

    Random temp name, ``O_CREAT|O_EXCL|O_NOFOLLOW`` through ``dir_fd``, metadata
    via ``fchmod``/``fchown`` on the open descriptor, then ``rename`` through the
    same ``dir_fd``: no step takes a pathname the service account could swap.
    """
    import secrets

    tmp = f".config.yaml.{secrets.token_hex(8)}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fchmod(fh.fileno(), stat.S_IMODE(st.st_mode))
            if os.geteuid() == 0:
                os.fchown(fh.fileno(), st.st_uid, st.st_gid)
        os.replace(tmp, "config.yaml", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp, dir_fd=dir_fd)
        raise


#: ``memory_private`` values that mean shared, besides absent, null and false.
#: Anything else is private: a typo on a privacy switch fails closed. The Hermes
#: memory plugin (``memory_hindsight/provider.py``) carries a copy of this rule,
#: and a test holds the two together.
_MEMORY_PRIVATE_OFF_WORDS = frozenset({"false", "no", "0", "off"})


def memory_private_value_is_private(value: Any) -> bool:
    """The one ``memory_private`` rule: absent/null/false/"false|no|0|off" is shared."""
    if value is None or value is False:
        return False
    off = isinstance(value, (str, int, float)) and (
        str(value).strip().lower() in _MEMORY_PRIVATE_OFF_WORDS
    )
    return not off


def profile_memory_private(cfg: dict[str, Any] | None) -> bool:
    """True when a profile's own config opts into a private memory bank.

    ``hal0: {memory_private: true}``. Absent, null, false and the strings
    false/no/0/off mean shared, the default; any other value is private
    (:func:`memory_private_value_is_private`). A ``hal0`` that is not a
    mapping cannot carry the opt-in.
    """
    hal0 = cfg.get("hal0") if isinstance(cfg, dict) else None
    if not isinstance(hal0, dict):
        return False
    return memory_private_value_is_private(hal0.get(PROFILE_MEMORY_PRIVATE_KEY))


def read_profile_memory_private(config_path: Path) -> bool:
    """Whether the profile at ``config_path`` opts into private memory. FAILS CLOSED.

    Only a missing file, or an opt-in that is absent/null/false/an off word,
    means shared. A file that exists but cannot be read or parsed, or is not
    a mapping, means private: a broken config must not publish a private
    profile's notes. Used by the dashboard steward, which has no request
    headers to carry the opt-in; the Hermes memory plugin carries a copy of
    the same rule.
    """
    try:
        text = agent_files.read_untrusted_text(Path(config_path))
    except FileNotFoundError:
        return False
    except (OSError, UnicodeDecodeError) as exc:
        log.warning(
            "hermes.memory_private_unreadable",
            path=str(config_path),
            error=_yaml_error_summary(exc),
        )
        return True
    try:
        data = agent_files.load_yaml(text)
    except Exception as exc:
        log.warning(
            "hermes.memory_private_unparseable",
            path=str(config_path),
            error=_yaml_error_summary(exc),
        )
        return True
    if data is None:
        return False
    if not isinstance(data, dict):
        log.warning("hermes.memory_private_not_a_mapping", path=str(config_path))
        return True
    return profile_memory_private(data)


def memory_private_is_boolean(cfg: dict[str, Any] | None) -> bool:
    """False when ``hal0.memory_private`` is set to something other than a bool or null.

    Such a value still works (see :func:`profile_memory_private`), but
    ``"true"`` or ``1`` is almost certainly a typo for ``true``; the doctor
    rows warn on it.
    """
    hal0 = cfg.get("hal0") if isinstance(cfg, dict) else None
    if not isinstance(hal0, dict):
        return True
    value = hal0.get(PROFILE_MEMORY_PRIVATE_KEY)
    return value is None or isinstance(value, bool)


def _profile_wire_desired(agent_id: str, *, private: bool = False) -> dict[str, Any]:
    # hal0-owned profile keys: the two MCP servers + the memory provider. Only
    # scalar/dict keys are set — never a list (see _merge_profile_config_at).
    return {
        "mcp_servers": _build_profile_mcp_servers(agent_id, private=private),
        "memory": {"provider": "hal0-memory"},
    }


def _terminal_profile_keys(
    base: dict[str, Any], *, terminal_enabled: bool | None
) -> dict[str, Any]:
    """The ``terminal.backend`` a profile gets from the box's terminal decision.

    OFF subtracts hal0's execution toolsets (:data:`TERMINAL_OFF_TOOLSETS`,
    appended to whatever the operator disabled) and writes the backend
    sentinel, the part the gateway's side agents cannot bypass (#2878). OFF writes
    :data:`TERMINAL_OFF_BACKEND` over any backend, remembering an operator's
    docker/ssh/… under ``hal0.terminal_backend_saved``; ON replaces only the
    sentinel, with the remembered backend or ``local``. ``None`` (no decision,
    e.g. a hal0-api reconcile on a box whose marker is unreadable) changes
    nothing.
    """
    if terminal_enabled is None:
        return {}
    terminal = base.get("terminal")
    backend = str(terminal.get("backend") or "").strip() if isinstance(terminal, dict) else ""
    hal0_block = base.get("hal0")
    saved = (
        str(hal0_block.get(TERMINAL_SAVED_BACKEND_KEY) or "").strip()
        if isinstance(hal0_block, dict)
        else ""
    )
    existing = _disabled_toolsets(base)
    added_raw = (
        hal0_block.get(TERMINAL_ADDED_TOOLSETS_KEY) if isinstance(hal0_block, dict) else None
    )
    added = [str(t) for t in added_raw] if isinstance(added_raw, list) else []
    keys: dict[str, Any] = {}
    if terminal_enabled is False:
        # The sentinel removes terminal + process_manage for every agent; the
        # profile's own agent would still reach execute_code and delegate_task
        # without the subtraction, so the clone gets hal0's entries too. The
        # list is computed from the document (hal0's entries appended to the
        # operator's), so the replace-on-merge of a list clobbers nothing, and
        # the entries hal0 added are recorded so an opt-in removes only those.
        missing = [t for t in TERMINAL_OFF_TOOLSETS if t not in existing]
        if missing:
            keys["agent"] = {"disabled_toolsets": [*existing, *missing]}
            keys["hal0"] = {TERMINAL_ADDED_TOOLSETS_KEY: sorted({*added, *missing})}
        if backend != TERMINAL_OFF_BACKEND:
            keys["terminal"] = {"backend": TERMINAL_OFF_BACKEND}
            if backend not in ("", "local"):
                # Off means off for every backend; remember the operator's so an
                # opt-in puts it back (#2878 review).
                keys.setdefault("hal0", {})[TERMINAL_SAVED_BACKEND_KEY] = backend
        return keys
    if backend != TERMINAL_OFF_BACKEND:
        # No sentinel: hal0 never gated this profile, so a ``terminal`` entry
        # the operator disabled by hand on a terminal-on box stays theirs.
        return {}
    if added and any(t in existing for t in added):
        # Only what hal0 appended goes; an entry the profile's operator had
        # disabled before the gate (or added since) is theirs to keep.
        keys["agent"] = {"disabled_toolsets": [t for t in existing if t not in added]}
    hal0_keys: dict[str, Any] = {}
    if added:
        hal0_keys[TERMINAL_ADDED_TOOLSETS_KEY] = []
    keys["terminal"] = {"backend": saved or "local"}
    if saved:
        hal0_keys[TERMINAL_SAVED_BACKEND_KEY] = ""
    if hal0_keys:
        keys["hal0"] = hal0_keys
    return keys


_UNSET: Any = object()


def _profile_wire_desired_for(
    agent_id: str,
    *,
    terminal_enabled: bool | Any | None = _UNSET,
    auxiliary: dict[str, dict[str, Any]] | None = None,
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """``desired`` for :func:`_merge_profile_config_at`, folding the terminal gate in.

    ``terminal_enabled`` is the decision config_write applied this run when a
    provisioning phase calls; a hal0-api reconcile has none and reads the
    recorded marker.
    """
    if terminal_enabled is _UNSET:
        terminal_enabled = read_terminal_state()

    def desired(base: dict[str, Any]) -> dict[str, Any]:
        fixed = _profile_wire_desired(agent_id, private=profile_memory_private(base))
        if auxiliary:
            # Only hal0's own helper keys; a person's other auxiliary edits stay.
            fixed["auxiliary"] = auxiliary
        return _deep_merge(fixed, _terminal_profile_keys(base, terminal_enabled=terminal_enabled))

    return desired


#: The identity grammar the memory surfaces accept for ``X-hal0-Agent``.
_AGENT_ID_CLAIM_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


#: The memory identity of the default Hermes profile (``BootstrapState.agent_id``).
DEFAULT_PROFILE_AGENT_ID = "hermes"

#: Where hal0 records a profile's identity key for the memory provider plugin
#: (``hal0: {agent_key: {agent, key}}``), read when no hal0 MCP entry carries it.
PROFILE_AGENT_KEY_KEY = "agent_key"


def _uses_hal0_memory(base: dict[str, Any]) -> bool:
    memory = base.get("memory")
    return isinstance(memory, dict) and memory.get("provider") == "hal0-memory"


def _agent_key_desired(base: dict[str, Any], expected: str) -> dict[str, Any]:
    """The identity-key keys a profile ``config.yaml`` needs for agent ``expected`` (#3569).

    ``expected`` is the identity the caller derived from where the file lives
    (``hermes`` for the default profile, ``hermes__<name>`` for a named one),
    never what the file says (#3569 review, S4): a ``hal0-admin`` /
    ``hal0-memory`` entry whose ``X-hal0-Agent`` names anyone else gets no key.
    Each entry that names ``expected`` gets ``X-hal0-Agent-Key``, and a profile
    that uses the hal0 memory provider gets ``hal0.agent_key`` for the plugin,
    which a profile opted out of hal0's MCP wiring still needs for its own
    memory (S6). Nothing else in the document changes.
    """
    from hal0.agent_identity import AGENT_KEY_HEADER, key_for

    if not _AGENT_ID_CLAIM_RE.match(expected):
        return {}
    servers = base.get("mcp_servers")
    named = [
        name
        for name in _MEMORY_REACHING_SERVERS
        if isinstance(servers, dict)
        and isinstance(servers.get(name), dict)
        and isinstance(servers[name].get("headers"), dict)
        and servers[name]["headers"].get("X-hal0-Agent") == expected
    ]
    plugin = _uses_hal0_memory(base)
    if not named and not plugin:
        return {}
    key = key_for(expected)
    if not key:
        return {}
    wanted: dict[str, Any] = {}
    entries = {
        name: {"headers": {AGENT_KEY_HEADER: key}}
        for name in named
        if servers[name]["headers"].get(AGENT_KEY_HEADER) != key
    }
    if entries:
        wanted["mcp_servers"] = entries
    if plugin:
        hal0 = base.get("hal0")
        current = hal0.get(PROFILE_AGENT_KEY_KEY) if isinstance(hal0, dict) else None
        record = {"agent": expected, "key": key}
        if current != record:
            wanted["hal0"] = {PROFILE_AGENT_KEY_KEY: record}
    return wanted


def converge_default_profile_agent_key(home: Path) -> dict[str, Any]:
    """Give the default profile's hal0 MCP entries their identity key (#3569).

    Named profiles and the hal0-brain profile get the key from their own
    wiring (:func:`wire_named_profiles`, :func:`_phase_brain_profile_mcp_wire`),
    which hal0-api re-runs on every start. The default profile's ``config.yaml``
    is written by provisioning only, so a box upgraded from before #3569 would
    keep sending a bare ``X-hal0-Agent: hermes`` (refused with 403 on the memory
    surfaces) until a ``--repair``. hal0-api calls this at startup so the
    upgrade converges on its own. Derived keys: a converged file is left
    byte-untouched. Never raises.
    """
    try:
        dir_fd = os.open(home, _DIR_NOFOLLOW)
    except FileNotFoundError:
        return {"wired": False, "changed": False, "reason": "hermes home absent"}
    except OSError as exc:
        return {"wired": False, "changed": False, "error": _yaml_error_summary(exc)}
    try:
        return _merge_profile_config_at(
            dir_fd, home / "config.yaml", lambda _base: {}, identity_agent=DEFAULT_PROFILE_AGENT_ID
        )
    finally:
        os.close(dir_fd)


def converge_default_profile_agent_key_on_boot(
    home: Path, *, restart: Callable[[], list[str]] | None = None
) -> dict[str, Any]:
    """hal0-api's startup step: converge the default profile's key, bounce Hermes once.

    The gateway and the agent unit load ``config.yaml`` (and the memory
    provider plugin ``hal0 update`` just mirrored) in their own process, so
    they are ``try-restart``ed on the one boot that wrote the key; a stopped
    unit stays stopped. A unit that does not restart keeps the old config and
    plugin, and its REST memory calls get 403 until it does, so that is a
    warning naming the remedy (#3569 review, S8). Never raises.
    """
    result = converge_default_profile_agent_key(home)
    if result.get("error"):
        log.warning("hermes.default_profile_agent_key_failed", error=result["error"])
        return result
    if not result.get("changed"):
        return result
    failed = (restart or try_restart_hermes_consumers)()
    result["restart_failed"] = failed
    if failed:
        log.warning(
            "hermes.default_profile_agent_key_restart_failed",
            units=failed,
            remedy="systemctl restart hermes-gateway, or hal0 agent reprovision hermes --repair",
        )
    else:
        log.info("hermes.default_profile_agent_key_written")
    return result


def _hermes_profile_agent_names() -> set[str]:
    """Names hal0's own identity store records as ``hermes-profile`` agents.

    These profiles reach hal0 through the plugin bundle with their own key; the sweep
    never gives them hal0's MCP pair. Raises when the store cannot be read.
    """
    from hal0.identity import IdentityStore

    return {a.name for a in IdentityStore().list_agents() if a.kind == "hermes-profile"}


def wire_named_profiles(
    home: Path,
    *,
    terminal_enabled: bool | Any | None = _UNSET,
    auxiliary: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Give every named Hermes profile hal0's MCP servers and memory (#2891).

    A profile cloned by the operator starts with no ``mcp_servers`` at all, so
    through Open WebUI (ADR-0035) it answered without hal0-admin and
    hal0-memory. Every directory under ``profiles/`` except ``hal0-brain``
    (its own phase, its own identity) gets the hal0-admin + hal0-memory pair
    as ``hermes__<profile>`` (:func:`profile_agent_id`) and
    ``memory.provider: hal0-memory``, merged the way the brain profile is.
    A profile that hal0's identity store records as a ``hermes-profile`` agent is skipped:
    that record, not anything in the profile's own files, decides it. When the store cannot
    be read no profile can be classified, so none is wired and the report says why. A 1.x
    profile opts out with ``hal0: {wire_mcp: false}``. Hermes re-reads a
    profile's ``mcp_servers`` on its own 60 s reconcile, so no restart follows.

    The walk is descriptor-anchored: ``profiles/`` is opened with
    ``O_DIRECTORY|O_NOFOLLOW`` and each profile relative to it the same way,
    so a symlink planted at either level is refused, not followed
    (:func:`_merge_profile_config_at` for the file itself).

    Returns ``{"wired": [...], "changed": [...], "skipped": {name: reason},
    "errors": {name: error}}``; never raises.
    """
    if terminal_enabled is _UNSET:
        terminal_enabled = box_terminal_decision(home)
    report: dict[str, Any] = {"wired": [], "changed": [], "skipped": {}, "errors": {}}
    profiles = Path(home) / "profiles"
    try:
        own_key_agents = _hermes_profile_agent_names()
    except Exception as exc:
        report["errors"]["identity"] = (
            f"identity store unreadable; no profile wired: {type(exc).__name__}"
        )
        return report
    try:
        root_fd = _open_profiles_root(Path(home))
    except FileNotFoundError:
        return report  # no profiles at all: nothing to wire
    except OSError as exc:
        # A symlinked or unreadable root: say so, never a clean empty report
        # that the caller would take for "every profile wired".
        report["errors"]["profiles/"] = _nofollow_error(exc, profiles)
        return report
    try:
        with os.scandir(root_fd) as it:
            entries = sorted(it, key=lambda e: e.name)
            for entry in entries:
                name = entry.name
                try:
                    if entry.is_symlink():
                        report["skipped"][name] = "symlink"
                        continue
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                except OSError as exc:
                    report["errors"][name] = str(exc)
                    continue
                if name == _BRAIN_PROFILE_NAME:
                    continue
                if not HERMES_PROFILE_ID_RE.match(name):
                    report["skipped"][name] = "invalid profile name"
                    continue
                if name in own_key_agents:
                    report["skipped"][name] = "hermes-profile agent (own key)"
                    continue
                try:
                    dir_fd = os.open(name, _DIR_NOFOLLOW, dir_fd=root_fd)
                except OSError as exc:
                    report["errors"][name] = _nofollow_error(exc, profiles / name)
                    continue
                try:
                    result = _merge_profile_config_at(
                        dir_fd,
                        profiles / name / "config.yaml",
                        _profile_wire_desired_for(
                            profile_agent_id(name),
                            terminal_enabled=terminal_enabled,
                            auxiliary=auxiliary,
                        ),
                        still_named=lambda n=name, d=dir_fd: _same_inode(root_fd, n, d),
                        identity_agent=profile_agent_id(name),
                    )
                finally:
                    os.close(dir_fd)
                if result.get("error"):
                    report["errors"][name] = result["error"]
                elif not result["wired"]:
                    report["skipped"][name] = result.get("reason", "skipped")
                    if result.get("changed"):
                        # an opted-out profile still took the terminal gate
                        report["changed"].append(name)
                else:
                    report["wired"].append(name)
                    if result["changed"]:
                        report["changed"].append(name)
    except OSError as exc:
        report["errors"]["profiles/"] = str(exc)
    finally:
        os.close(root_fd)
    return report


def wire_profile(
    home: Path,
    name: str,
    *,
    extra: dict[str, Any] | None = None,
    hal0_mcp: bool = True,
) -> dict[str, Any]:
    """Wire one named profile the way :func:`wire_named_profiles` wires each of them.

    The same descriptor-anchored open and the same merge (hal0's MCP pair,
    memory provider, identity key, terminal gate), for the one profile a
    creation route has just made. ``extra`` is merged under hal0's own keys
    (the model the profile talks to). Returns the merge result; ``error`` is
    set when the profile could not be written.

    ``hal0_mcp=False`` leaves out hal0's MCP pair, the memory provider and the identity
    key: only the terminal gate (and ``extra``) is written, for a profile that reaches
    hal0 through the plugin bundle with its own key.
    """
    if not HERMES_PROFILE_ID_RE.match(name) or name == _BRAIN_PROFILE_NAME:
        return {"wired": False, "error": "not a profile hal0 wires"}
    terminal_enabled = box_terminal_decision(home)
    try:
        root_fd = _open_profiles_root(Path(home))
    except OSError as exc:
        return {"wired": False, "error": str(exc)}
    try:
        try:
            dir_fd = os.open(name, _DIR_NOFOLLOW, dir_fd=root_fd)
        except OSError as exc:
            return {"wired": False, "error": _nofollow_error(exc, Path(home) / "profiles" / name)}
        try:
            wanted = _profile_wire_desired_for(
                profile_agent_id(name), terminal_enabled=terminal_enabled
            )

            def desired(base: dict[str, Any]) -> dict[str, Any]:
                fixed = (
                    wanted(base)
                    if hal0_mcp
                    else _terminal_profile_keys(base, terminal_enabled=terminal_enabled)
                )
                return _deep_merge(extra, fixed) if extra else fixed

            return _merge_profile_config_at(
                dir_fd,
                Path(home) / "profiles" / name / "config.yaml",
                desired,
                still_named=lambda: _same_inode(root_fd, name, dir_fd),
                identity_agent=profile_agent_id(name) if hal0_mcp else None,
            )
        finally:
            os.close(dir_fd)
    finally:
        os.close(root_fd)


def _phase_profile_mcp_wire(ctx: _StepCtx) -> PhaseResult:
    """Wire hal0's MCP servers into every named profile (:func:`wire_named_profiles`).

    Warn-as-OK on a per-profile error (the step stays ``OK`` with a ``reason``),
    so a profile that was rewritten in the same pass still counts as a change
    for the install's convergence signal (``_step_changed`` drops the signal of
    a non-OK step). A correct box is left untouched.
    """
    terminal_enabled = (
        ctx.state.terminal_enabled
        if ctx.state.terminal_enabled is not None
        else box_terminal_decision(ctx.state.hermes_home)
    )
    backends_before = profile_backends(ctx.state.hermes_home)
    # #4535: the same helper-slot decision the default profile got in config_write.
    helper_aux = helper_auxiliary(
        ctx.io.fetch_slots(),
        _read_helper_slot_setting(ctx.io.load_config),
        hal0_base_url=_DEFAULT_PRIMARY_BACKEND_URL,
    )
    report = wire_named_profiles(
        Path(ctx.state.hermes_home), terminal_enabled=terminal_enabled, auxiliary=helper_aux
    )
    details = {
        **report,
        "changed": bool(report["changed"]),
        "changed_profiles": report["changed"],
        # The CLI restarts the consumers on this (#2878): a profile gated here
        # reaches a running gateway only once it re-reads its config.
        "terminal_backend_changed": profile_backends(ctx.state.hermes_home) != backends_before,
    }
    reason = None
    status = PhaseStatus.OK
    if report["errors"]:
        reason = "profile MCP wiring failed for: " + ", ".join(
            f"{n} ({e})" for n, e in sorted(report["errors"].items())
        )
    # A profile that could not be rewritten (an error, or a symlinked profile
    # directory Hermes serves but this sweep never follows) is a FAIL when it
    # leaves the gate wrong: off and ungated, its side agents still see the
    # terminal tool (#2878); on and still on the sentinel, the box-wide opt-in
    # it just reported did not reach it.
    untouched = set(report["errors"]) | {
        n for n, why in report["skipped"].items() if why == "symlink"
    }
    if untouched and terminal_enabled is not None:
        backends = profile_backends(ctx.state.hermes_home)
        if terminal_enabled is False:
            wrong = sorted(untouched)
            note = "the terminal is off and these profiles did not receive the terminal gate: "
        else:
            wrong = sorted(n for n in untouched if backends.get(n) == TERMINAL_OFF_BACKEND)
            note = "the terminal is on and these profiles are still gated: "
        if wrong:
            note += ", ".join(wrong)
            reason = f"{reason}; {note}" if reason else note
            status = PhaseStatus.FAIL
    return PhaseResult(status=status, details=details, reason=reason)


def _phase_brain_profile_mcp_wire(ctx: _StepCtx) -> PhaseResult:
    """Reproducibly write hal0's brain-profile keys: MCP servers + memory provider.

    Deep-merges the hal0-owned keys (hal0-admin + hal0-memory MCP servers, and
    ``memory.provider = hal0-memory``) into the profile config.yaml via
    :func:`_merge_profile_config`. Skips when the profile config is absent —
    the upstream hermes binary owns profile creation. Any I/O / PyYAML gap
    degrades warn-as-OK; bootstrap never blocks on it.
    """
    from hal0.agents.personas import BRAIN_PROFILE_AGENT_ID

    path = _brain_profile_config_path(ctx.state)
    desired = _profile_wire_desired(BRAIN_PROFILE_AGENT_ID)
    terminal_enabled = (
        ctx.state.terminal_enabled
        if ctx.state.terminal_enabled is not None
        else box_terminal_decision(ctx.state.hermes_home)
    )
    backend_before = _terminal_backend_in_config(_read_text_or_none(path))
    result = _merge_profile_config(
        path,
        _profile_wire_desired_for(BRAIN_PROFILE_AGENT_ID, terminal_enabled=terminal_enabled),
        identity_agent=BRAIN_PROFILE_AGENT_ID,
    )
    backend_changed = _terminal_backend_in_config(_read_text_or_none(path)) != backend_before
    if result.get("error"):
        if terminal_enabled is False:
            # Fail closed: a brain profile that could not take the terminal
            # gate still shows the terminal tool to the gateway's side agents.
            return PhaseResult(
                status=PhaseStatus.FAIL,
                details={"wired": False, "error": result["error"], "path": str(path)},
                reason=(
                    f"brain profile MCP wire failed ({result['error']}); the terminal is off "
                    "and the profile did not receive the terminal gate (#2878)"
                ),
            )
        return PhaseResult(
            status=PhaseStatus.OK,
            details={"wired": False, "error": result["error"], "path": str(path)},
            reason=f"brain profile MCP wire failed ({result['error']}); continuing",
        )
    if not result["wired"]:
        reason = result.get("reason", "skipped")
        return PhaseResult(
            status=PhaseStatus.OK,
            details={"wired": False, "reason": reason, "path": str(path)},
            reason=(
                "hal0-brain profile not present (upstream owns creation); MCP wiring skipped"
                if reason == "profile config absent"
                else f"brain profile MCP not wired ({reason}; continuing)"
            ),
        )
    return PhaseResult(
        status=PhaseStatus.OK,
        details={
            "wired": True,
            "changed": result["changed"],
            "terminal_backend_changed": backend_changed,
            "path": str(path),
            "servers": sorted(desired["mcp_servers"].keys()),
        },
    )


# ── Live slot/model resolution ──────────────────────────────────────────────
#
# The slot fetchers + resolvers config_write uses to build the [model_aliases],
# delegation, and auxiliary blocks. (The old post-bootstrap model_automap phase
# is gone — config_write already sets model.* + model_aliases.*, and the runtime
# slot refresh is render_live_context's job, not an install step.)


HAL0_API_URL = "http://127.0.0.1:8080"


def _fetch_slots() -> list[dict[str, Any]]:
    """Pull the full slot list from the local hal0 daemon.

    Returns an empty list when the daemon is unreachable — the phase
    surfaces ``status=degraded`` so downstream consumers can tell the
    diff between "no slots" and "couldn't ask."
    """
    from urllib.error import URLError
    from urllib.request import Request

    from hal0.service_identity import attach_service_auth, open_url

    req = Request(f"{HAL0_API_URL}/api/slots", headers={"Accept": "application/json"})
    # With sign-in on an anonymous read is refused (401) and would look like "no slots".
    attach_service_auth(req)
    try:
        with open_url(req, timeout=3.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (URLError, OSError, json.JSONDecodeError, TimeoutError) as exc:
        log.warning(
            "hermes_provision.fetch_slots_failed",
            error=type(exc).__name__,
            status=getattr(exc, "code", None),
        )
        return []
    if isinstance(data, dict):
        # Some routes wrap in {"slots": [...]}, others return a bare list.
        data = data.get("slots") or []
    return list(data) if isinstance(data, list) else []


def _fetch_model_contexts() -> dict[str, int]:
    """Map gateway model id -> context_length from ``/v1/models``.

    The gateway's ``/v1/models`` is the authoritative source (it resolves
    the slot profile's ``ctx_size``, else the model's native window), keyed
    by the slot ALIAS (== the ``/v1/models`` ``id``). Returns ``{}`` when the
    daemon is unreachable or no chat slot is loaded.
    """
    from urllib.error import URLError
    from urllib.request import Request

    from hal0.service_identity import attach_service_auth, open_url

    req = Request(f"{HAL0_API_URL}/v1/models", headers={"Accept": "application/json"})
    attach_service_auth(req)
    try:
        with open_url(req, timeout=3.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (URLError, OSError, json.JSONDecodeError, TimeoutError):
        return {}
    out: dict[str, int] = {}
    for entry in (data or {}).get("data") or []:
        mid = entry.get("id")
        ctx = entry.get("context_length")
        if mid and isinstance(ctx, int) and ctx > 0:
            out[str(mid)] = ctx
    return out


def _fetch_anchor_models(
    model_id: str, base_url: str = "", gateway_url: str = ""
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """``(by-id row, catalog rows)`` for ``model_id`` on the endpoint that serves it.

    The by-id row is the authoritative window: ``GET /v1/models/{id}`` resolves
    the routing fallback chain exactly as chat dispatch does and returns the
    RESOLVED model's row (``api/routes/v1.py::_resolve_virtual_model_entry``),
    so its ``context_length`` is the window Hermes will really be handed. The
    list route cannot answer this — it deliberately never advertises the
    canonical virtuals (#1153), and on a box whose agent slot is offline it
    carries no row spelled like the anchor at all.

    ``base_url`` is hermes' ``model.base_url``, so under
    ``HAL0_HERMES_LIVE_RESOLVE=0`` the question goes to the pinned
    llama-server the turns actually reach rather than to a gateway catalog
    that deliberately suppresses that id (#1831's lesson, applied here).

    Never raises: an unreachable endpoint yields ``(None, [])``, which the
    caller must report as "cannot see", not as a pass.
    """
    base = (base_url or f"{(gateway_url or HAL0_API_URL).rstrip('/')}/v1").rstrip("/")
    _status, entry = _http_status_json(f"{base}/models/{_quote_model_id(model_id)}")
    row = entry if isinstance(entry, dict) and entry.get("id") else None
    _listed_status, payload = _http_status_json(f"{base}/models")
    entries = (payload or {}).get("data")
    catalog = [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []
    if row is None:
        # No by-id route (llama-server has none): the list route may still carry
        # the id verbatim, which for a pinned physical id is the same evidence.
        row = next((e for e in catalog if str(e.get("id")) == model_id), None)
    return (row, catalog)


def _fetch_model_route_ready(model_id: str, base_url: str = "") -> bool | None:
    """Is ``model_id`` routable **on the endpoint the caller will dispatch to**?

    Three-valued on purpose:

    * ``True``  — the endpoint says the id resolves.
    * ``False`` — the endpoint authoritatively says it does not.
    * ``None``  — inconclusive; the endpoint's answer does not settle it.

    ``base_url`` is hermes' ``model.base_url`` (empty → the hal0 gateway),
    i.e. the same origin :func:`_smoke_chat_completions` POSTs
    ``/chat/completions`` to. Asking a *different* server is how #1831
    happened: under ``HAL0_HERMES_LIVE_RESOLVE=0`` the config pins a chat
    slot's own llama-server plus that slot's RAW physical model id, and the
    gateway catalog deliberately suppresses that id in favour of the slot's
    alias row (``hal0_chat_slot_model_ids``) while its by-id route only
    resolves ``hal0/*`` virtuals — so the gateway 404s an id that routes
    perfectly well where the probe actually sends it.

    Resolution order, cheapest first:

    1. ``GET {base_url}/models/{id}`` — the by-id route. hal0's gateway
       resolves the canonical virtuals (``hal0/agent`` …) here via the
       LiveSlotResolver (``_resolve_virtual_model_entry``); the list route
       deliberately never advertises them (#1153).
    2. On 404, ``GET {base_url}/models`` — llama-server and friends have no
       by-id route at all but do list the model they have loaded.
    3. Still nothing: only a **canonical virtual name asked of the hal0
       gateway** is conclusively absent — that pair is exactly what the by-id
       route resolves. Elsewhere the ``hal0/`` prefix carries no routing
       meaning, and any other id could simply be folded into an alias row, so
       report ``None`` and let the caller run the real probe rather than skip
       on a guess.

    Never raises: every transport failure is inconclusive, not "not ready" —
    an unreachable endpoint is a fact the chat probe should report, not one
    the preflight should hide behind a skip.
    """
    gateway = f"{HAL0_API_URL}/v1"
    base = (base_url or gateway).rstrip("/")
    status = _http_status_json(f"{base}/models/{_quote_model_id(model_id)}")[0]
    if status is not None and 200 <= status < 300:
        return True
    if status != 404:
        return None  # 5xx / auth / unreachable — no evidence either way
    listed_status, payload = _http_status_json(f"{base}/models")
    if listed_status is None or not (200 <= listed_status < 300):
        return None
    entries = (payload or {}).get("data")
    if not isinstance(entries, list):
        # 2xx with a body we could not parse into a catalog is not evidence of
        # an EMPTY catalog — it is no evidence at all. An empty ``data`` list
        # is a real answer; a missing or malformed one is not.
        return None
    ids = {str(entry.get("id")) for entry in entries if isinstance(entry, dict) and entry.get("id")}
    if model_id in ids:
        return True
    if base == gateway.rstrip("/") and _is_canonical_virtual(model_id):
        # A CANONICAL virtual asked of the GATEWAY is the one conclusive
        # negative available: that pair is exactly what the by-id route
        # resolves, so a 404 plus a valid catalog means no slot backs it.
        # Neither half generalises — on a pinned backend the ``hal0/`` prefix
        # is just characters in a model id, and a physical registry id may
        # legitimately carry the prefix while chat dispatch still resolves it
        # by exact match.
        return False
    return None


def _is_canonical_virtual(model_id: str) -> bool:
    """Is ``model_id`` one of hal0's advertised virtual names?

    Read from the resolver's own table rather than re-deriving it from the
    ``hal0/`` prefix, which is deliberately broader (ADR-0023 §2: any enabled
    llm slot is addressable as ``hal0/<slot>``).
    """
    try:
        from hal0.normalize.resolver import DEFAULT_CHAINS
    except Exception:  # pragma: no cover — defensive
        return False
    return model_id in DEFAULT_CHAINS


def _quote_model_id(model_id: str) -> str:
    from urllib.parse import quote

    return quote(model_id, safe="/")


def _http_status_json(url: str) -> tuple[int | None, dict[str, Any] | None]:
    """``GET url`` → ``(status, decoded_json)``; ``(None, None)`` if unreachable.

    An HTTP error still carries a status (that is the evidence callers need
    to tell "the server said no" from "the server said nothing").
    """
    from urllib.error import HTTPError, URLError
    from urllib.request import Request

    from hal0.service_identity import open_url

    req = Request(url, headers={"Accept": "application/json"})
    try:
        with open_url(req, timeout=3.0) as resp:
            try:
                body = json.loads(resp.read().decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError, OSError):
                body = None
            return (resp.status, body if isinstance(body, dict) else None)
    except HTTPError as exc:
        return (exc.code, None)
    except (URLError, OSError, TimeoutError):
        return (None, None)


# ── Smoke-test cold-load guard ──────────────────────────────────────────────
#
# A model request sent through hal0's gateway makes hal0 LOAD the slot behind
# that model when it is cold: chat dispatch maps the id to its slot and calls
# ``SlotManager.load`` before routing (``api/routes/v1.py``
# ``_ensure_backend_for_model``). A repair whose smoke chat cold-loaded a large
# agent model saturated the host for minutes, and the agent's systemd watchdog
# killed it. The probes that can reach a model therefore ask hal0-api for the
# live state of the slot that would serve it, and run only when that slot is
# already loaded.

#: Budget for ``GET /api/slots`` and ``GET /api/slots/{name}``. The routes probe
#: slot containers, which takes seconds on a wide box; the guard reads the list
#: once per smoke run and each candidate slot's detail at most once.
_SLOT_LIST_TIMEOUT_S = 10.0

#: Every guard skip ends with this, so the report says why nothing was tried.
_COLD_LOAD_SKIP = "skipped so the smoke test does not cold-load it"
_COLD_LOAD_SKIP_UNKNOWN = "skipped so the smoke test does not cold-load a slot"
_RESTART_SKIP = "skipped so the smoke test does not restart it"

#: ``(HTTP status, slot rows)`` from :func:`_fetch_slot_list`.
SlotListAnswer = tuple[int | None, list[dict[str, Any]] | None]
#: ``(HTTP status, slot detail)`` from :func:`_fetch_slot_detail`.
SlotDetailAnswer = tuple[int | None, dict[str, Any] | None]


def _get_api_json(path: str) -> tuple[int | None, Any]:
    """``GET {HAL0_API_URL}{path}`` with the box identity: ``(status, body)``.

    ``(None, None)`` when hal0-api did not answer; body ``None`` when the
    answer was not JSON. The key is attached with
    :func:`hal0.service_identity.attach_service_auth`, because
    :func:`hal0.service_identity.open_url` sends none, so the read keeps
    working once auth is enforced.
    """
    from urllib.error import HTTPError, URLError
    from urllib.request import Request

    from hal0.service_identity import attach_service_auth, open_url

    req = Request(f"{HAL0_API_URL}{path}", headers={"Accept": "application/json"})
    attach_service_auth(req, prefer="admin")
    try:
        with open_url(req, timeout=_SLOT_LIST_TIMEOUT_S) as resp:
            status = resp.status
            try:
                return (status, json.loads(resp.read().decode("utf-8")))
            except (json.JSONDecodeError, UnicodeDecodeError, OSError):
                return (status, None)
    except HTTPError as exc:
        return (exc.code, None)
    except (URLError, OSError, TimeoutError):
        return (None, None)


def _fetch_slot_list() -> SlotListAnswer:
    """``GET /api/slots`` with the box identity: ``(status, rows)``.

    Unlike :func:`_fetch_slots`, which folds every failure into ``[]``, this
    keeps "hal0-api said no" (a status), "hal0-api said nothing" (status
    ``None``) and "the answer was not a slot list" (rows ``None``) apart: the
    smoke guard must tell an empty box from a question it could not ask.
    """
    status, body = _get_api_json("/api/slots")
    if isinstance(body, dict):
        body = body.get("slots")
    if not isinstance(body, list):
        return (status, None)
    return (status, [row for row in body if isinstance(row, dict)])


def _fetch_slot_detail(name: str) -> SlotDetailAnswer:
    """``GET /api/slots/{name}`` with the box identity: ``(status, slot)``.

    The by-name route computes the slot's ``config_drift``
    (``api/routes/slots.py`` ``get_slot``); the list route does not. Same
    status/body split as :func:`_fetch_slot_list`.
    """
    from urllib.parse import quote

    status, body = _get_api_json(f"/api/slots/{quote(name, safe='')}")
    return (status, body if isinstance(body, dict) else None)


def _read_memory_engine_llm() -> dict[str, Any]:
    """The LLM hindsight-api really calls: ``{provider, base_url, model, …}``.

    :func:`hal0.memory.extraction_env.effective_engine_llm` — the running
    engine's own environment, else its unit plus ``hindsight-llm.env`` — so a
    file override that points the engine off-box is seen. Never raises there.
    """
    from hal0.memory.extraction_env import effective_engine_llm

    return effective_engine_llm()


def _is_gateway_base_url(base_url: str) -> bool:
    """Is ``base_url`` hal0's own ``/v1`` gateway? Empty means the gateway.

    Any host whose port is hal0-api's (:data:`HAL0_API_URL`) and whose path is
    ``/v1`` counts, so an ``overrides.yaml`` that names the gateway by host
    name or LAN address is still guarded. Compared parsed rather than as a
    string, so a trailing slash counts too. Erring this way is safe: a gateway
    URL misread as a direct backend would put the smoke probe back on the path
    that cold-loads a slot, while a non-hal0 server on that port is only
    skipped ("no local slot serves ...").
    """
    url = base_url.strip()
    if not url:
        return True
    from urllib.parse import urlsplit

    try:
        got, want = urlsplit(url), urlsplit(HAL0_API_URL)
        got_port, want_port = got.port, want.port
    except ValueError:
        return False
    return got_port == want_port and got.path.rstrip("/") == "/v1"


def _slot_row_model(row: dict[str, Any]) -> str:
    """The slot's configured model (``model.default``), as ``/api/slots`` lifts it."""
    return str(row.get("model_default") or "").strip()


def _slot_row_device(row: dict[str, Any]) -> str:
    """The slot's device; an FLM ``declared_backend`` means the NPU."""
    device = row.get("device")
    if isinstance(device, str) and device:
        return device
    return "npu" if row.get("declared_backend") == "flm" else ""


def _slots_serving_model(
    model_id: str, rows: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], str]:
    """The ``/api/slots`` rows a gateway request for ``model_id`` could land on.

    Mirrors the gateway so the guard asks about the slot a request would
    really load:

    * A ``hal0/<name>`` virtual walks
      :func:`hal0.normalize.resolver.resolve_chain` over the views the gateway
      builds (``hal0.api.hal0_llm_slot_views``: real ``llm`` slots with a
      configured ``model.default``, which each row carries as
      ``model_default``). The first chain entry with a bound model wins,
      loaded or not (#2741), and that is the slot the chat route loads.
    * Any other id is a slot's name (its alias) or its configured model id,
      which the chat route maps back to the slot that owns it.

    Returns ``([row], "")`` when one slot is pinned. When no chain entry has a
    bound model the gateway substitutes its configured primary, the first
    bound llm slot in ITS order, which this list need not share: then every
    bound row is returned and the request lands on one of them. ``([], why)``
    when nothing can be pinned: no bound slot at all, an id no slot carries,
    or one several slots carry.
    """
    # ``_slot_matches_name`` is the resolver's own name rule (including the
    # ``npu`` device escape hatch); importing it keeps one definition.
    from hal0.normalize.resolver import SlotView, _slot_matches_name, resolve_chain

    llm = [
        row
        for row in rows
        if not row.get("_synthetic")
        and str(row.get("type") or "").lower() == "llm"
        and str(row.get("name") or "")
    ]
    bound = [row for row in llm if _slot_row_model(row)]
    views = [
        SlotView(
            name=str(row["name"]),
            device=_slot_row_device(row),
            model_id=_slot_row_model(row),
            context_length=0,
            binary=str(row.get("binary") or ""),
        )
        for row in bound
    ]
    loaded = {
        view.model_id
        for row, view in zip(bound, views, strict=True)
        if is_dispatchable_state(_slot_state(row))
    }
    res = resolve_chain(model_id, views, loaded)
    if res is not None:
        if res.fallback or not res.matched_name:
            if not bound:
                return [], f"no slot in the '{model_id}' chain has a model bound"
            return bound, ""
        matched = [
            row
            for row, view in zip(bound, views, strict=True)
            if _slot_matches_name(view, res.matched_name)
        ]
        if len(matched) != 1:
            return [], f"{len(matched)} slots answer to '{res.matched_name}'"
        return matched, ""
    if model_id.startswith("hal0/"):
        return [], f"'{model_id}' names no hal0 slot"
    owners = [row for row in llm if model_id in (str(row.get("name")), _slot_row_model(row))]
    if not owners:
        return [], f"no local slot serves '{model_id}'"
    if len(owners) > 1:
        return [], f"{len(owners)} slots serve '{model_id}'"
    return owners, ""


def _slot_drift_blocks(name: str, answer: SlotDetailAnswer) -> str | None:
    """Why a request must not reach loaded slot ``name``, or ``None`` if it may.

    ``SlotManager.load`` restarts a loaded slot whose running config lags its
    TOML (``_should_converge``, :func:`hal0.slots.drift.load_would_restart`), which after ``hal0 update`` re-renders units without
    bouncing them is a full model reload. This mirrors that rule on the slot's
    detail (:func:`_fetch_slot_detail`); a detail read that cannot answer
    blocks too.
    """
    status, body = answer
    if status is None:
        return f"hal0-api did not answer for slot {name}'s config; {_RESTART_SKIP}"
    if not 200 <= status < 300:
        return f"hal0-api answered slot {name}'s config with HTTP {status}; {_RESTART_SKIP}"
    if body is None:
        return f"hal0-api's config for slot {name} was unreadable; {_RESTART_SKIP}"
    from hal0.slots.drift import load_would_restart

    drift = body.get("config_drift")
    if isinstance(drift, dict) and load_would_restart(drift):
        return f"slot {name} has a pending config change; a load would restart it"
    return None


def _slot_cold_load_guard(
    model_id: str,
    answer: SlotListAnswer,
    slot_detail: Callable[[str], SlotDetailAnswer],
) -> tuple[bool, str]:
    """May a gateway request for ``model_id`` go out without loading a slot?

    ``(True, why)`` only on affirmative evidence: hal0-api listed its slots,
    every slot the request could land on is dispatchable (``ready``,
    ``serving`` or ``idle``, :func:`hal0.slots.state.is_dispatchable_state`,
    the states ``SlotManager.load`` returns from without starting anything),
    and none of them has a pending config change that load would restart it
    for (:func:`_slot_drift_blocks`, read through ``slot_detail``). Everything
    else is ``(False, why)``: a cold or drifted slot, and every case where the
    question could not be answered, because asking by sending the request IS
    the load.
    """
    status, rows = answer
    if status is None:
        return False, f"hal0-api did not answer the slot list; {_COLD_LOAD_SKIP_UNKNOWN}"
    if not 200 <= status < 300:
        return (
            False,
            f"hal0-api answered the slot list with HTTP {status}; {_COLD_LOAD_SKIP_UNKNOWN}",
        )
    if rows is None:
        return False, f"hal0-api's slot list was unreadable; {_COLD_LOAD_SKIP_UNKNOWN}"
    candidates, why = _slots_serving_model(model_id, rows)
    if not candidates:
        return (
            False,
            f"cannot tell which slot serves '{model_id}' ({why}); {_COLD_LOAD_SKIP_UNKNOWN}",
        )
    for row in candidates:
        name = str(row.get("name"))
        state = _slot_state(row) or "unknown"
        if is_dispatchable_state(state):
            continue
        if len(candidates) == 1:
            return False, f"slot {name} is {state}; {_COLD_LOAD_SKIP}"
        return False, (
            f"'{model_id}' falls back to one of {len(candidates)} slots and slot {name} "
            f"is {state}; {_COLD_LOAD_SKIP_UNKNOWN}"
        )
    for row in candidates:
        blocked = _slot_drift_blocks(str(row.get("name")), slot_detail(str(row.get("name"))))
        if blocked is not None:
            return False, blocked
    if len(candidates) == 1:
        row = candidates[0]
        return True, f"slot {row.get('name')} is {_slot_state(row)}"
    return True, f"'{model_id}' falls back to one of {len(candidates)} slots, all loaded"


def _slot_kind(slot: dict[str, Any]) -> str:
    """Best-effort capability classifier — handles a few schema variants.

    NOTE: still used by _phase_model_automap (~line 2743) for the embed/rerank/img
    skip list — do NOT remove. The "kind"-before-"type" priority is a latent bug
    for those slot types (tracked separately); voice_wire uses _find_slot instead,
    which checks slot["type"] directly.
    """
    for key in ("capability", "kind", "type"):
        v = slot.get(key)
        if isinstance(v, str) and v:
            return v.lower()
    return ""


def _slot_alias(slot: dict[str, Any]) -> str:
    for key in ("name", "alias", "slug"):
        v = slot.get(key)
        if isinstance(v, str) and v:
            return v
    return "agent"  # ADR-0023 canonical default anchor


def _slot_model_id(slot: dict[str, Any]) -> str | None:
    for key in ("model_id", "model", "default_model"):
        v = slot.get(key)
        if isinstance(v, str) and v:
            return v
    return None


def _slot_backend_url(slot: dict[str, Any]) -> str:
    for key in ("backend_url", "base_url", "url"):
        v = slot.get(key)
        if isinstance(v, str) and v:
            return v
    return _DEFAULT_PRIMARY_BACKEND_URL


_DEFAULT_PRIMARY_BACKEND_URL = f"{HAL0_API_URL}/v1"


def _slot_state(slot: dict[str, Any]) -> str:
    """Normalised wire state string for a slot dict (``state`` before ``status``)."""
    return str(slot.get("state") or slot.get("status") or "").lower()


def _is_ready(slot: dict[str, Any]) -> bool:
    """True iff the slot reports a dispatchable (request-safe) state.

    Delegates to :func:`hal0.slots.state.is_dispatchable_state`, the ONE
    canonical definition of "safe to route to" (finding DR-8). Before #1892
    this re-declared its own vocabulary (``ready``/``running``/``loaded``/
    ``ok``/``online``) that never matched the real ``SlotState`` wire values
    (``ready``/``serving``/``idle``) — a serving slot always read as
    not-ready here.
    """
    return is_dispatchable_state(_slot_state(slot))


def _slot_missing_required_model(slot: dict[str, Any]) -> bool:
    """True when this slot's provider needs a bound model but none is bound.

    ``idle`` is in the dispatchable ready-set, but it is ALSO the state
    SlotManager coerces a model-requiring slot into when it reaches READY
    with no model (``slot.modelless_ready_blocked``, slots/manager.py) —
    such a slot cannot fulfil a request, so consumers that advertise or
    wire capabilities must skip it. Self-managed providers (kokoro,
    moonshine, …) bake their model in and legitimately report no
    ``model_id``; this mirrors the manager's own semantics exactly:
    reject only when the provider is KNOWN and requires a model —
    permissive when the provider can't be determined.
    """
    provider = slot.get("provider") or slot.get("backend")
    return bool(provider) and provider_requires_model(str(provider)) and not _slot_model_id(slot)


def _slot_context_length(slot: dict[str, Any]) -> int | None:
    """Resolve a slot's effective context length (the value /v1/models
    advertises), or ``None`` when the slot reports none.

    Reads ``ctx_effective`` (the slot view's resolved window), then
    ``context_length`` then ``ctx_size`` — the same precedence
    :func:`_resolve_primary_slot` uses — so the chat-slot entries match
    what the gateway serves.
    """
    raw = slot.get("ctx_effective") or slot.get("context_length") or slot.get("ctx_size")
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


# capability slot `type` (from /api/slots) -> STATE.md rollup label. Keyed by
# the canonical slot types (hal0.model_meta.SLOT_TYPES): every type except
# ``llm`` (handled by the primary/chat path) must have a label, or its slots
# silently drop out of STATE.md.
_CAPABILITY_TYPE_LABELS = {
    "embedding": "embed",
    "reranking": "rerank",
    "transcription": "voice-stt",
    "tts": "voice-tts",
    "image": "img",
}


def _collect_capability_rollup(slots: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Ready non-chat capability slots, mapped to STATE.md rollup rows.

    Chat (``type=='llm'``) slots are handled by the primary/chat path and
    excluded here. Only ready slots are advertised so we never tell the
    agent about a capability that isn't actually loaded.
    """
    out: list[dict[str, Any]] = []
    for s in slots:
        if not isinstance(s, dict):
            continue
        label = _CAPABILITY_TYPE_LABELS.get((s.get("type") or "").lower())
        if not label:
            continue
        if not _is_ready(s):
            continue
        # `idle` is dispatchable, but a model-requiring slot parked idle by
        # the modelless_ready_blocked guard has nothing loaded — advertising
        # it would put `model_id: None` in the very STATE.md line #1892 is
        # about. Self-managed providers (kokoro, …) pass: their model is
        # baked in.
        if _slot_missing_required_model(s):
            continue
        out.append(
            {
                "capability": label,
                "model_id": _slot_model_id(s),
                "backend": s.get("backend"),
            }
        )
    return out


def _igpu_sclk_mhz(sysfs_root: Path = Path("/sys/class/drm")) -> int | None:
    """Active iGPU shader clock (MHz) from amdgpu sysfs, or None.

    Reads ``pp_dpm_sclk`` and returns the MHz of the active ('*') DPM
    level. Best-effort: any read/parse error returns None so the template
    simply omits the clock line. Tries card0..card3 (Strix Halo dev nodes);
    ``sysfs_root`` is injectable for tests.
    """
    for idx in range(4):
        path = sysfs_root / f"card{idx}" / "device" / "pp_dpm_sclk"
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for line in text.splitlines():
            if line.rstrip().endswith("*"):
                # e.g. "2: 2900Mhz *"
                for tok in line.replace("Mhz", " ").replace("MHz", " ").split():
                    if tok.isdigit():
                        return int(tok)
        # no active line on this card — try the next one
    return None


def _state_body_minus_timestamp(text: str) -> str:
    """STATE.md body with the volatile ``_as_of:`` line removed.

    Used for content-hash gating so a regen that finds nothing
    substantive changed does not churn the file (and bust prompt-cache).
    Assumes ``_as_of:`` is not a prefix of any substantive content line
    (guaranteed by STATE.md.j2, which emits it only as the final footer).
    """
    return "\n".join(line for line in text.splitlines() if not line.startswith("_as_of:"))


def _refresh_context_stamp(
    config_path: Path,
    fetch_anchor_models: Callable[..., tuple[dict[str, Any] | None, list[dict[str, Any]]]] | None,
) -> None:
    """Re-reconcile ``model.context_length`` iff hal0 recorded a stamp (#3854)."""
    if not agent_files.lexists(config_path):
        return
    try:
        data = agent_files.load_yaml(agent_files.read_untrusted_text(config_path))
    except Exception:
        return
    hal0 = data.get("hal0") if isinstance(data, dict) else None
    if not isinstance(hal0, dict) or hal0.get("model_context_length") is None:
        return
    _sync_model_context_length(config_path, fetch_anchor_models or _fetch_anchor_models)


def render_live_context(
    *,
    hermes_home: Path,
    slots_fetcher: Callable[[], list[dict[str, Any]]] | None = None,
    contexts_fetcher: Callable[[], dict[str, int]] | None = None,
    health_probe: Callable[..., int] | None = None,
    now_iso: str | None = None,
    anchor_fetcher: Callable[..., tuple[dict[str, Any] | None, list[dict[str, Any]]]] | None = None,
) -> dict[str, Any]:
    """Re-probe live slot/capability state; (re)write HERMES.md + STATE.md.

    STATE.md is content-hash gated: rewritten (and its ``_as_of`` line
    bumped) only when the substantive body changes. HERMES.md is written
    atomically (identical content => identical bytes => prompt-cache safe).
    Both land under the hal0-writable RUNTIME_SNAPSHOT_DIR (/var/lib/hal0);
    /etc/hal0/HERMES.md is a provision-maintained symlink to the latter, so
    this writer never touches the read-only /etc/hal0 in its sandbox.
    Never raises on a daemon-unreachable read — leaves last-good files and
    reports ``degraded=True``.

    Returns: {"state_written": bool, "hermes_written": bool,
              "degraded": bool, "state_path": str, "hermes_path": str}.
    """
    fetch = slots_fetcher or _fetch_slots
    slots_all = fetch() or []
    # Reachability is independent of slot count. A reachable daemon with
    # zero configured slots is NOT degraded (we render "no chat model
    # loaded" + reachable). degraded == the daemon couldn't be reached at
    # all — in which case we must NOT clobber a last-good snapshot. A
    # non-empty fetch implies the daemon answered, so we only probe health
    # when the slot list came back empty.
    probe = health_probe or _http_get
    reachable = True if slots_all else probe(DAEMON_HEALTH_URL) == 200
    degraded = not reachable

    contexts = (contexts_fetcher or _fetch_model_contexts)()
    chat_slots = _collect_chat_slots(slots_all, contexts=contexts)
    primary_raw = _resolve_primary_slot(slots_fetcher=lambda: slots_all)

    # One selection, one answer (#1892 review): alias + backend come from the
    # SAME slot _resolve_primary_slot picked. Re-deriving "the primary slot"
    # here by bare name match let an unwired `agent` seed relabel a serving
    # slot's model with `model_aliases.agent` — an alias _collect_chat_slots
    # (which skips model-less slots) never writes.
    primary_for_template: dict[str, Any] | None = None
    if not primary_raw.get("placeholder"):
        primary_for_template = {
            "alias": primary_raw.get("alias") or "agent",
            "model_id": primary_raw["model"],
            "backend_url": primary_raw["base_url"],
            "context_length": primary_raw["context_length"],
            "backend": primary_raw.get("backend"),
        }
    # An operator's own model pick (#3309) is what config.yaml names, so
    # HERMES.md names it too.
    try:
        kept_for_template = _foreign_model_wiring(
            agent_files.read_untrusted_text(hermes_home / "config.yaml")
        )
    except (OSError, UnicodeDecodeError):
        kept_for_template = None
    # Remediation must name a command valid for the box's actual state
    # (#1892 register `expect`): when an llm slot already exists but has no
    # model bound, `hal0 slot create` would collide with it — the right
    # move is loading a model into the existing slot.
    unwired_llm_slot: str | None = None
    if primary_for_template is None:
        unwired_llm_slot = next(
            (
                str(s["name"])
                for s in slots_all
                if isinstance(s, dict)
                and str(s.get("type") or s.get("kind") or "").lower() in {"llm", "chat"}
                and s.get("name")
            ),
            None,
        )

    # #3854: a slot swap lands here (hermes_refresh), and a window hal0 stamped
    # into config.yaml for hal0/agent may no longer be the one that serves it
    # (an agent model was bound, or its profile changed). Re-reconcile it, but
    # only where hal0 owns a stamp, so a box without one makes no extra calls.
    # Best-effort: a read-only or unreachable config never fails the render.
    if not degraded:
        try:
            _refresh_context_stamp(hermes_home / "config.yaml", anchor_fetcher)
        except Exception as exc:
            log.warning("hermes_provision.context_stamp_refresh_failed", error=str(exc))

    capabilities = _collect_capability_rollup(slots_all)

    # NPU: present from the cached env snapshot; loaded model from any FLM
    # backend slot (NPU LLM path is FastFlowLM).
    env_report = _latest_env_snapshot(hermes_home).get("env_report", {})
    npu_model = next(
        (
            _slot_model_id(s)
            for s in slots_all
            if isinstance(s, dict) and "flm" in str(s.get("backend") or "").lower()
        ),
        None,
    )
    npu = {"present": bool(env_report.get("npu", {}).get("present")), "model_id": npu_model}

    now = now_iso or datetime.datetime.now(datetime.UTC).isoformat()

    state_vars = {
        "primary": primary_for_template,
        "unwired_llm_slot": unwired_llm_slot,
        "capabilities": capabilities,
        "npu": npu,
        "igpu_sclk_mhz": _igpu_sclk_mhz(),
        "dashboard_url": os.environ.get(
            "HAL0_DASHBOARD_URL",
            os.environ.get("HAL0_API_URL", "http://hal0.local:8080").rstrip("/"),
        ),
        "inference_base": os.environ.get("HAL0_INFERENCE_BASE", "http://127.0.0.1:8080"),
        "daemon": "degraded" if degraded else "reachable",
        "as_of": now,
    }
    new_state = _render_template("STATE.md.j2", **state_vars)

    out: dict[str, Any] = {
        "state_written": False,
        "hermes_written": False,
        "degraded": degraded,
        "state_path": str(RUNTIME_SNAPSHOT_DIR / "STATE.md"),
        "hermes_path": str(RUNTIME_SNAPSHOT_DIR / "HERMES.md"),
    }

    # STATE.md — content-hash gated (ignore the as_of line). Written under the
    # hal0-owned RUNTIME_SNAPSHOT_DIR so render-context works under the User=hal0
    # / ProtectSystem=strict hermes sandbox (#473).
    ensure_shared_dir(RUNTIME_SNAPSHOT_DIR)
    state_path = RUNTIME_SNAPSHOT_DIR / "STATE.md"
    existing = ""
    if state_path.exists():
        existing = state_path.read_text(encoding="utf-8")

    # Daemon unreachable but we already have a last-good snapshot: preserve
    # it (spec — never clobber good state with a degraded one, e.g. when
    # the context oneshot runs before hal0-api is up). Leave mtime stale so the
    # session hook keeps retrying the regen until the daemon returns.
    if degraded and existing:
        return out  # state_written=False, hermes_written=False, degraded=True

    if _state_body_minus_timestamp(existing) != _state_body_minus_timestamp(new_state):
        _atomic_write(state_path, new_state, mode=RUNTIME_SNAPSHOT_MODE)
        out["state_written"] = True
    elif reachable:
        # Content unchanged, but we just confirmed it current against a
        # reachable daemon — bump mtime so the pre_llm_call state hook's TTL
        # staleness check settles instead of firing a background regen every
        # session forever. mtime is not content, so Hermes's injected text
        # is byte-identical and the prompt-cache prefix stays warm.
        os.utime(state_path, None)

    # HERMES.md — structural map; atomic write (identical content => identical
    # bytes => prompt-cache safe). Render failure is non-fatal.
    #
    # Written under the hal0-owned RUNTIME_SNAPSHOT_DIR (like STATE.md, #473),
    # NOT /etc/hal0: the runtime re-render is spawned detached from hal0-api
    # (hermes_refresh) on a slot/model swap and inherits *that* unit's
    # ProtectSystem=strict sandbox, where /etc/hal0 is read-only — writing it
    # there raised the non-fatal "Read-only file system: /etc/hal0/HERMES.md.tmp"
    # warning and silently froze HERMES.md on slot changes. /etc/hal0/HERMES.md
    # stays the stable read path via a symlink that provision (root) maintains.
    try:
        hermes_md = _render_template(
            "HERMES.md.j2",
            env=env_report,
            hal0_version=_hal0_version_string(),
            hermes_version=_hermes_version_pin(),
            primary=primary_for_template,
            model_default=(
                kept_for_template
                or (
                    ""
                    if primary_for_template is None
                    else _model_default_id(
                        primary_for_template["model_id"], _live_resolve_enabled()
                    )
                )
            ),
            chat_slots=chat_slots,
            peer_agents=[],
            dashboard_url=os.environ.get(
                "HAL0_DASHBOARD_URL",
                os.environ.get("HAL0_API_URL", "http://hal0.local:8080").rstrip("/"),
            ),
        )
        hpath = RUNTIME_SNAPSHOT_DIR / "HERMES.md"
        out["hermes_path"] = str(hpath)
        if not hpath.exists() or hpath.read_text(encoding="utf-8") != hermes_md:
            _atomic_write(hpath, hermes_md, mode=RUNTIME_SNAPSHOT_MODE)
            out["hermes_written"] = True
    except Exception as exc:  # best-effort; STATE.md already written
        log.warning("hermes_provision.render_live_context_hermes_failed", error=str(exc))
        out["hermes_error"] = str(exc)

    return out


def _collect_chat_slots(
    slots: list[dict[str, Any]],
    contexts: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    """Filter ``slots`` to chat-capable entries (``type=="llm"``) with a model_id.

    ``contexts`` is an optional ``{alias: context_length}`` map (from
    :func:`_fetch_model_contexts`); callers pass it so the per-model context
    comes from the gateway's ``/v1/models`` rather than the context-less
    ``/api/slots`` state. When omitted (e.g. unit tests) no network call is
    made and the per-slot fallback (:func:`_slot_context_length`) is used.

    The real ``/api/slots`` payload sets ``type=="llm"`` for chat slots and
    ``kind=="local"`` for the deployment shape. The previous ``_slot_kind``
    check looked at ``kind`` first and rejected 100% of real slots (R4 H1)
    — the rendered ``model_aliases`` block never appeared, so Hermes only
    ever saw the primary upstream's single model in ``/v1/models``.

    Both warm and cold slots are advertised — the gateway cold-loads on
    demand when a request addresses a cold slot by alias, so restricting
    to only ready slots needlessly hid models the gateway would happily
    serve.

    Each alias's ``backend_url`` is the STABLE hal0 gateway (`:8080/v1`),
    NOT the slot's raw ``backend_url``. The per-slot upstream port
    (`:8001/:8002/…`) can change on every model reload, so a baked-in
    alias port goes stale immediately — and could then point at a port
    now serving a DIFFERENT co-resident model. The gateway resolves both
    the alias name and the model_id to the correct co-resident slot, so
    `model_id` + `:8080/v1` stays correct across reloads (the same source
    the ``model:`` / ``delegation:`` / ``auxiliary:`` blocks use). This is
    what lets the in-agent model switcher pick a slot up after a restart.
    """
    # Context lives on the gateway's /v1/models (keyed by alias), NOT on the
    # /api/slots state dict — callers pass it in; fall back to any context the
    # slot dict happens to carry.
    ctx_map = contexts or {}
    out: list[dict[str, Any]] = []
    for s in slots:
        if (s.get("type") or "").lower() != "llm":
            continue
        model_id = _slot_model_id(s)
        if not model_id:
            continue
        alias = _slot_alias(s)
        out.append(
            {
                "alias": alias,
                "model_id": model_id,
                "backend_url": _DEFAULT_PRIMARY_BACKEND_URL,
                "context_length": ctx_map.get(alias) or _slot_context_length(s),
            }
        )
    return out


# ── Role→slot resolution (delegation + auxiliary) ───────────────────────────
#
# hermes-agent supports per-ROLE models beyond the main chat block:
#   * subagents  → the `delegation:` block (delegate_tool.py
#     `_resolve_delegation_credentials` reads delegation.{model,provider,
#     base_url}; a `base_url` forces provider → "custom").
#   * side-tasks → `auxiliary.<task>.{provider,model,base_url}` read by
#     auxiliary_client.py `_resolve_task_provider_model` (a base_url +
#     non-"auto" provider routes the task to that direct endpoint).
#
# Runtime auxiliary policy is resolved from typed live slot candidates, not
# hardcoded model ids, so model swaps flow through on the next `--repair`.
# ADR-0023 makes `agent` the canonical default anchor (`chat`/`primary` are
# compatibility aliases); delegation also targets the ready `agent` slot. Utility
# roles use the platform role hint when supplied, allowing labels to change
# without changing opaque slot identity or semantic assignment.
#
# Vision has no dedicated slot — it renders provider:"custom" with an empty
# model, inheriting the chat model ("main" is rejected by `hermes doctor`). Hermes v0.22
# dropped the aux LLM for web_extract and session_search and ignores a
# leftover ``auxiliary.<task>`` block for them
# (hermes_cli/config_defaults.py:760, :776 at d923a5eb), so hal0 no longer
# writes either; :data:`RETIRED_HAL0_CONFIG_KEYS` removes the old blocks.
# v0.23.3 did the same to skills_hub (config_defaults.py:747 at caafe538;
# nothing in that tree reads the task), so it left this list too. A box that
# flips back to v0.22.4 runs that task on its default route, the main model.

# The hal0-routed side-tasks (everything that should run on the cheap
# `utility` slot). vision is intentionally excluded — it keeps an empty
# model so it inherits the chat model (which may carry a vision
# label) rather than the tiny utility model.
_UTILITY_AUX_TASKS: tuple[str, ...] = (
    "compression",
    "title_generation",
    "mcp",
)

# Tasks that always stay on the main chat provider regardless of slot
# state. Rendered verbatim so the auxiliary: block is fully parameterized
# (no hard-coded entries left in the template).
_MAIN_AUX_TASKS: tuple[str, ...] = ("vision",)

# Delegation retains its existing overlay adapter; auxiliary role policy lives
# in role_slots.py and is shared with runtime consumers.
_DELEGATION_SLOT_NAME = "agent"


def read_delegation_slot(path: Path | None = None) -> str:
    """The operator's ``[hermes].delegation_slot`` from the root-owned seed TOML.

    Lenient like the command-approvals reader: an absent key, an unreadable
    seed or an invalid value all yield :data:`_DELEGATION_SLOT_NAME`
    (``agent``). Never raises; provisioning must not abort over this key.
    """
    import tomllib

    from pydantic import ValidationError

    from hal0.config.schema import HermesAgentSettings

    seed = path or INSTALL_SEED_PATH
    try:
        data = tomllib.loads(seed.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _DELEGATION_SLOT_NAME
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        log.warning("hermes_provision.delegation_slot_seed_unreadable", path=str(seed))
        return _DELEGATION_SLOT_NAME
    table = data.get("hermes")
    if not isinstance(table, dict) or "delegation_slot" not in table:
        return _DELEGATION_SLOT_NAME
    raw = table["delegation_slot"]
    try:
        return HermesAgentSettings(delegation_slot=raw).delegation_slot
    except ValidationError:
        log.warning(
            "hermes_provision.delegation_slot_invalid",
            value=str(raw),
            fallback=_DELEGATION_SLOT_NAME,
        )
        return _DELEGATION_SLOT_NAME


def _find_named_ready_slot(slots: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
    """Return the ready ``type=='llm'`` slot whose name matches ``name``.

    Degrade-safe: returns ``None`` when the slot is absent OR present but
    not ready/loaded OR carries no model_id, so callers can fall back
    gracefully (delegation omitted; aux tasks keep an empty model).
    """
    for s in slots:
        if not isinstance(s, dict):
            continue
        if _slot_alias(s) != name:
            continue
        if (s.get("type") or "").lower() != "llm":
            continue
        if not _is_ready(s):
            continue
        if not _slot_model_id(s):
            continue
        return s
    return None


def _resolve_delegation(
    slots: list[dict[str, Any]],
    *,
    hal0_base_url: str,
    slot_name: str = _DELEGATION_SLOT_NAME,
) -> dict[str, Any] | None:
    """Build the ``delegation`` template dict from ``slot_name`` (default ``agent``).

    Returns ``{model, base_url, provider}`` when the slot is live, else
    ``None`` so the template omits the block and subagents inherit the
    parent (chat) model. ``model`` is the raw model id for the default
    ``agent`` slot and ``hal0/<slot>`` otherwise. ``base_url`` is the hal0 /v1 endpoint already
    used for the main model — setting it makes upstream auto-resolve the
    provider to "custom".
    """
    slot = _find_named_ready_slot(slots, slot_name)
    if slot is None:
        return None
    # A non-default slot is rendered slot-qualified (``hal0/<slot>``): the /v1
    # route resolves it to the model AND pins the lane (v1.py _normalize_chat_body,
    # resolver ``_chain_for``), so two slots sharing a model id cannot swap the
    # children back onto the parent's slot. The default ``agent`` slot keeps its
    # raw model id (unchanged behaviour).
    model = _slot_model_id(slot) if slot_name == _DELEGATION_SLOT_NAME else f"hal0/{slot_name}"
    return {
        "model": model,
        "base_url": hal0_base_url,
        "provider": "custom",
    }


def _resolve_auxiliary_tasks(
    slots: list[dict[str, Any]],
    *,
    hal0_base_url: str,
    extraction_slot: str = "utility",
    extraction_model: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Build the ``auxiliary_tasks`` template dict (task → {provider, model, base_url}).

    The typed adapter preserves stable IDs and explicit role hints, then the
    shared resolver applies the configured extraction target and main fallback.
    Custom extraction targets keep the prior utility preference.
    This function only translates resolved roles back into the
    existing Hermes auxiliary overlay keys.
    """
    candidates = [candidate_from_slot_mapping(slot) for slot in slots if isinstance(slot, dict)]

    if not extraction_model and extraction_slot == "memory":
        auxiliary_slot = "memory"
    elif not extraction_model and extraction_slot == "agent":
        auxiliary_slot = None
    else:
        auxiliary_slot = "utility"
    role_map = resolve_role_slots(
        "hermes",
        candidates,
        auxiliary_slot=auxiliary_slot,
        # The NPU virtual lane (`hal0/npu`) is a FALLBACK for when no
        # dedicated auxiliary slot is bound — it is not the "utility"
        # mode's privilege. Gating it on auxiliary_slot == "utility"
        # dropped it for every fresh install, where the configured
        # extraction slot is "memory" (config/schema.py, memory.graph
        # default) and for "agent" mode. Only agent mode opts out
        # entirely: there the aux task inherits the main chat model.
        npu_fallback=auxiliary_slot is not None,
    )
    by_role = {entry.role: entry for entry in role_map.entries}
    task_roles = {
        "vision": "vision",
        "compression": "compression",
        "title_generation": "compression",
        "mcp": "mcp",
    }
    tasks: dict[str, dict[str, Any]] = {}
    for task in (*_MAIN_AUX_TASKS, *_UTILITY_AUX_TASKS):
        entry = by_role[task_roles[task]]
        custom = entry.basis not in {"main", "main_fallback"}
        # The memory lane is addressed by SLOT NAME, not by the slot's
        # display label: `hal0/<name>` resolves by name
        # (normalize.resolver._slot_matches_name). A role_hint match whose
        # label differs from the name would otherwise build a lane id that
        # names no slot.
        lane = entry.name or entry.label or ""
        tasks[task] = {
            # Always "custom": Hermes' doctor rejects provider "main" as an
            # unknown provider (#2882). Without a dedicated slot the model
            # stays empty so the task inherits the main chat model through
            # the hal0 endpoint.
            "provider": "custom",
            "model": (f"hal0/{lane}" if entry.basis == "memory" else entry.model) if custom else "",
            "base_url": hal0_base_url,
        }
    return tasks


#: The auxiliary tasks a helper slot serves. ``title_generation`` also carries
#: the switch for the model-written session title (#4535).
_HELPER_AUX_TASKS: tuple[str, ...] = ("title_generation", "compression", "mcp")


def helper_auxiliary(
    slots: list[dict[str, Any]], setting: str | None, *, hal0_base_url: str
) -> dict[str, dict[str, Any]]:
    """The ``auxiliary`` entries hal0 owns for helper calls (#4535).

    One slot decision (:func:`hal0.agents.role_slots.resolve_helper_slot`) for
    every profile. With a helper slot, the helper tasks point at it and the
    model title step is on; without one, the helper tasks are reset to the
    main model (so a slot that went away leaves nothing stale) and
    ``title_generation.model_upgrade_enabled`` is false: the runtime keeps its
    instant derived title and makes no background model call that would wait
    behind the person's message on a one-slot box
    (``agent/title_generator.py::_model_title_upgrade_enabled`` in the pinned
    runtime, default true).
    """
    candidates = [candidate_from_slot_mapping(s) for s in slots if isinstance(s, dict)]
    helper = resolve_helper_slot(setting, candidates)
    named = helper is not None and bool(helper.name)
    # The slot's own model id, as the utility lane already does; the memory
    # lane is addressed by name.
    model = ""
    if named and helper is not None:
        model = f"hal0/{helper.name}" if helper.name == "memory" else helper.model
    out = {
        task: {"provider": "custom", "model": model, "base_url": hal0_base_url}
        for task in _HELPER_AUX_TASKS
    }
    out["title_generation"]["model_upgrade_enabled"] = named
    return out


def _read_helper_slot_setting(load_config: Callable[[], Any]) -> str:
    try:
        return str(load_config().agents.helper_slot or "")
    except Exception as exc:
        log.warning("hermes_provision.helper_slot_unreadable", error=str(exc))
        return ""


# ── Phase J: voice_wire ─────────────────────────────────────────────────────
#
# Conditional. Emits STT/TTS provider config + writes
# /var/lib/hal0/secrets/agents/hermes.env. Per the #246
# correction, that secrets file is OUTBOUND credentials only
# now (HF token + external MCP tokens + STT_/TTS_OPENAI_BASE_URL).
# voice_wire skips with reason when neither slot is `ready`.


HERMES_SECRETS_ENV = Path("/var/lib/hal0/secrets/agents/hermes.env")

# ── Gateway secrets drop-in (#437, SYSTEM scope) ─────────────────────────────
#
# The Hermes gateway runs as a SYSTEM-scope unit
# (/etc/systemd/system/hermes-gateway.service, User=hal0). Its platform
# tokens (Telegram + Discord bot tokens, allowed-user lists, FAL_KEY,
# OPENROUTER_API_KEY) live in the root:root 0600 vault at
# HERMES_SECRETS_ENV and are wired into the unit via a systemd drop-in —
# NOT a main-unit edit. A drop-in survives ``hermes gateway install``
# regenerating the main .service (hermes_cli rewrites the .service body
# but never touches the .d/ tree), so platform connectivity persists
# across main-unit regeneration. Under a system unit, pid1 (root) reads
# the EnvironmentFile, so the vault can stay 0600 root:root while the
# drop-in itself is world-readable 0644 like any normal unit fragment.
GATEWAY_SYSTEMD_DROPIN_DIR = Path("/etc/systemd/system/hermes-gateway.service.d")
GATEWAY_SYSTEMD_DROPIN_FILE = GATEWAY_SYSTEMD_DROPIN_DIR / "10-hal0-secrets.conf"


def _gateway_dropin_body() -> str:
    """Render the gateway secrets drop-in body.

    Mirrors the live drop-in: a why-comment header plus a ``[Service]``
    ``EnvironmentFile=`` pointing at the secrets vault. The path is
    absolute + stable, so the body is deterministic — the content hash
    only changes if HERMES_SECRETS_ENV or this header changes, which is
    what makes the idempotent hash-skip below correct.
    """
    return (
        "# hal0-managed (issue #437) — DO NOT EDIT BY HAND.\n"
        "#\n"
        "# Wires the Hermes gateway's platform tokens (Telegram + Discord\n"
        "# bot tokens, allowed-user lists, OPENROUTER_API_KEY, FAL_KEY) into\n"
        "# the SYSTEM-scope hermes-gateway.service. Lives in a drop-in (not a\n"
        "# main-unit edit) so it survives `hermes gateway install` rewriting\n"
        "# the main .service body. pid1 (root) reads the 0600 vault below.\n"
        "#\n"
        "# Re-apply: `systemctl daemon-reload && systemctl restart hermes-gateway`.\n"
        "#\n"
        "# The `-` prefix makes the vault OPTIONAL: on a fresh install with no\n"
        "# platform tokens provisioned yet, the file doesn't exist — without the\n"
        "# `-`, systemd hard-fails the unit with `Failed to load environment\n"
        "# files` and crash-loops it. Optional lets the gateway come up (idle,\n"
        "# no platform) until tokens are added.\n"
        "[Service]\n"
        f"EnvironmentFile=-{HERMES_SECRETS_ENV}\n"
    )


@dataclass
class GatewayDropinResult:
    """Outcome of :func:`write_gateway_secrets_dropin`.

    ``outcome`` is one of ``"written"`` (drop-in (re)written), ``"unchanged"``
    (hash-skip), ``"skipped"`` (non-root or pytest-sandbox guard), or
    ``"failed"`` (filesystem write error). ``reason`` carries the human note for
    skip/fail (and a non-fatal daemon-reload warning on ``"written"``).
    """

    outcome: str
    dropin_path: str
    reason: str | None = None
    content_hash: str | None = None
    daemon_reload: bool = False


def write_gateway_secrets_dropin(*, run: Callable[..., Any] | None = None) -> GatewayDropinResult:
    """Idempotently write the gateway secrets drop-in + ``daemon-reload`` (#437).

    Owns ONLY the drop-in ``10-hal0-secrets.conf`` under
    ``/etc/systemd/system/hermes-gateway.service.d/`` — NOT the main
    ``hermes-gateway.service`` unit (generated separately by ``hermes gateway
    install --system``). The drop-in survives every main-unit regeneration
    because ``refresh_systemd_unit_if_needed`` rewrites the ``.service`` but
    never the ``.d/`` tree.

    Extracted from :func:`_phase_gateway_secrets_wire` so the CLI/installer
    gateway path can lay the drop-in down BEFORE ``hermes gateway install
    --system`` ``--now``-starts the unit. That ordering matters: hal0 flags a
    system gateway "foreign" iff it is active with no drop-in present
    (:func:`_detect_foreign_gateways`). If the vanilla unit starts before the
    drop-in exists, hal0 mistakes its OWN just-started unit for a foreign
    poller and refuses to manage it — blocking the Telegram/Discord bridge on
    fresh installs. Writing the drop-in first closes that window.

    Posture mirrors :func:`_merge_env_file` / config_write:

    * Hash-skip — an on-disk drop-in matching the rendered body skips both the
      write AND the ``systemctl daemon-reload`` (no needless systemd churn).
    * Atomic write — tmpfile + ``os.replace``; mode 0644 (systemd unit
      fragments must be world-readable; the *secrets* live in the 0600 vault
      the drop-in references, not in the drop-in itself).
    * daemon-reload only fires when the file actually changed.

    Privilege-aware (§7.4 drop-to-hal0): root writes ``/etc/systemd/system``
    directly; a non-root (hal0) caller routes the write + ``daemon-reload``
    through the ``hal0-systemctl`` seam (``sudo -n``). The drop-in is 0644
    world-readable, so the hash-skip read works for either caller.

    Guard (``outcome="skipped"``, never a crash): under pytest with an
    un-sandboxed (real ``/etc``) drop-in path we refuse to touch the host tree.
    Best-effort throughout — a filesystem/systemctl failure is reported in the
    result, never raised, so a gateway hiccup never aborts the caller.
    """
    run = run if run is not None else subprocess.run
    path = str(GATEWAY_SYSTEMD_DROPIN_FILE)

    # Defense-in-depth (regression: 2026-06-04 outage). The euid!=0 guard below
    # normally keeps the test suite off the host's real systemd tree — but it is
    # DEFEATED when pytest runs as root (or where /etc/systemd is ACL-writable).
    # A fixture that monkeypatches HERMES_SECRETS_ENV but forgets
    # GATEWAY_SYSTEMD_DROPIN_FILE would then write the live drop-in with a
    # pytest-tmp EnvironmentFile path, restart-looping the gateway once the tmp
    # dir is reaped. So: under pytest, refuse to touch the real /etc tree. A test
    # that genuinely exercises the write monkeypatches the dir to tmp_path.
    if os.environ.get("PYTEST_CURRENT_TEST") and str(GATEWAY_SYSTEMD_DROPIN_DIR).startswith(
        "/etc/"
    ):
        return GatewayDropinResult(
            outcome="skipped",
            dropin_path=path,
            reason=(
                "running under pytest with an un-sandboxed system drop-in path "
                "— refusing to write the real /etc/systemd tree; monkeypatch "
                "GATEWAY_SYSTEMD_DROPIN_DIR/FILE to tmp in the test fixture"
            ),
        )

    body = _gateway_dropin_body()
    content_sha = content_hash(body)

    # Privilege-aware write. Root writes /etc/systemd/system directly; the
    # unprivileged hal0 provisioner (post §7.4 drop-to-hal0) cannot, so it routes
    # the write + daemon-reload through the hal0-systemctl seam. The drop-in is
    # 0644 world-readable, so the hash-skip read below works either way.
    via_seam = os.geteuid() != 0

    # Hash-skip: an unchanged drop-in needs neither a rewrite nor a
    # daemon-reload (#437 idempotency criterion, mirroring config_write).
    if GATEWAY_SYSTEMD_DROPIN_FILE.exists():
        try:
            current = GATEWAY_SYSTEMD_DROPIN_FILE.read_text(encoding="utf-8")
        except OSError:
            current = None
        if current is not None and content_hash(current) == content_sha:
            return GatewayDropinResult(
                outcome="unchanged",
                dropin_path=path,
                content_hash=content_sha,
                daemon_reload=False,
            )

    try:
        if via_seam:
            # Root:root dir — delegate the write to the seam (fixed path, body
            # on stdin). The seam mkdir's the .d dir and pins 0644 root:root.
            _privileged_systemctl("write-gateway-dropin", body)
        else:
            GATEWAY_SYSTEMD_DROPIN_DIR.mkdir(parents=True, exist_ok=True)
            GATEWAY_SYSTEMD_DROPIN_DIR.chmod(0o755)
            tmp = GATEWAY_SYSTEMD_DROPIN_FILE.with_suffix(".conf.tmp")
            tmp.write_text(body, encoding="utf-8")
            os.replace(tmp, GATEWAY_SYSTEMD_DROPIN_FILE)
            GATEWAY_SYSTEMD_DROPIN_FILE.chmod(0o644)
    except (OSError, subprocess.SubprocessError) as exc:
        return GatewayDropinResult(
            outcome="failed",
            dropin_path=path,
            reason=f"gateway drop-in write to {path} failed: {exc}",
            content_hash=content_sha,
        )

    try:
        if via_seam:
            _privileged_systemctl("daemon-reload")
        else:
            run(["systemctl", "daemon-reload"], check=True)  # nosec B603 B607
    except (subprocess.SubprocessError, OSError) as exc:
        # The drop-in is on disk; the operator can daemon-reload by hand.
        # Surface as a non-fatal warning rather than failing — the wiring lands
        # on the next `systemctl daemon-reload`.
        return GatewayDropinResult(
            outcome="written",
            dropin_path=path,
            reason=f"drop-in written but `systemctl daemon-reload` failed: {exc}",
            content_hash=content_sha,
            daemon_reload=False,
        )

    return GatewayDropinResult(
        outcome="written",
        dropin_path=path,
        content_hash=content_sha,
        daemon_reload=True,
    )


def _phase_gateway_secrets_wire(ctx: _StepCtx) -> PhaseResult:
    """Idempotently write the gateway secrets drop-in + daemon-reload (#437).

    Thin phase adapter over :func:`write_gateway_secrets_dropin` (which owns
    the write + guards + idempotency). Keeping unit generation out of this phase
    avoids the hermes_cli generator's custom-HERMES_HOME trap; the orchestrator
    runs ``hermes gateway install --system`` separately to lay the main unit.
    Non-root (hal0) callers route the write through the hal0-systemctl seam; a
    pytest-sandboxed caller SKIPs with a clear reason rather than failing the
    whole bootstrap.
    """
    result = write_gateway_secrets_dropin(run=ctx.io.run)
    details: dict[str, Any] = {"dropin_path": result.dropin_path}
    if result.content_hash is not None:
        details["content_hash"] = result.content_hash

    # RATIFIED 2026-07-18: ensure the gateway's API_SERVER_KEY is a strong
    # random secret in the vault the drop-in above references. Hermes' gateway
    # api_server refuses to start without it; a placeholder would be a shared
    # secret. Idempotent — a rerun keeps an existing strong key. Log-safe: we
    # record only the outcome + key length, never the value.
    key_generated = False
    minted: list[str] = []

    def _generate() -> str:
        key = _generate_api_server_key()
        minted.append(key)
        return key

    try:
        key_result = ensure_gateway_api_server_key(generate=_generate)
        key_generated = key_result.outcome == "generated"
        details["api_server_key"] = {
            "outcome": key_result.outcome,
            "key_len": key_result.key_len,
        }
    except (OSError, subprocess.SubprocessError) as exc:
        details["api_server_key"] = {"outcome": "failed", "error": str(exc)}

    if key_generated and minted:
        # Mirror the key into Hermes's own ``.env`` while the value is still in
        # hand. The vault is root-only and this provisioner usually runs as
        # hal0, so this is the one moment hal0 can make the default key
        # readable to hal0-api (hermes_api.ensure_default_key: same value, so
        # nothing changes for the gateway).
        from hal0.agents import hermes_api  # lazy: hermes_api imports this module

        try:
            mirrored = hermes_api.ensure_default_key(Path(ctx.state.hermes_home), value=minted[0])
        except OSError as exc:
            details["api_server_key"]["mirrored"] = f"failed: {exc}"
        else:
            details["api_server_key"]["mirrored"] = mirrored

    if result.outcome == "skipped":
        return PhaseResult(status=PhaseStatus.SKIP, reason=result.reason, details=details)
    if result.outcome == "failed":
        return PhaseResult(status=PhaseStatus.FAIL, reason=result.reason, details=details)
    if details["api_server_key"].get("outcome") == "failed":
        # The drop-in is fine but the gateway has no key: its API server will
        # not start, and every /v1 consumer is dead. Surface it in the summary
        # instead of an ok row with the failure buried in details (#2908).
        return PhaseResult(
            status=PhaseStatus.WARN,
            reason="gateway API_SERVER_KEY not written: "
            + str(details["api_server_key"].get("error")),
            details=details,
        )

    # "written" | "unchanged" → OK. Convergence signal: the drop-in was
    # (re)written or a fresh API key was generated. A converged box is "unchanged"
    # + an already-present key → changed False.
    details["daemon_reload"] = result.daemon_reload
    details["changed"] = (result.outcome == "written") or key_generated
    if result.outcome == "unchanged":
        details["unchanged"] = True
    return PhaseResult(
        status=PhaseStatus.OK,
        hash=result.content_hash,
        reason=result.reason,
        details=details,
    )


def _phase_profile_api_keys(ctx: _StepCtx) -> PhaseResult:
    """Give every Hermes profile an ``API_SERVER_KEY`` hal0-api can read.

    Named profiles get a fresh key in their own ``.env``; the default profile's
    key is mirrored from the vault into ``$HERMES_HOME/.env`` (root only — a
    non-root pass cannot read the vault, see ``hermes_api.ensure_default_key``).
    Covers every profile directory, not only served ones: a parked profile that
    later wakes already has its key. Idempotent — profiles with a usable key are
    left alone and reported under ``present``. A default key hal0-api still
    cannot read is a non-fatal ``warn`` naming the fix, as is a failure of the
    sweep itself (``OSError``).
    """
    # Lazy: hermes_api imports this module at load time.
    from hal0.agents import hermes_api

    home = Path(ctx.state.hermes_home)
    try:
        wrote = hermes_api.ensure_profile_keys(home)
        present = [p for p in hermes_api.profile_dirs(home) if p not in wrote]
        default_readable = hermes_api.api_key_for(hermes_api.DEFAULT_PROFILE, home) is not None
    except OSError as exc:
        return PhaseResult(
            status=PhaseStatus.WARN,
            reason=f"profile API keys not ensured: {exc}",
            details={"wrote": [], "present": [], "errors": [str(exc)]},
        )
    details = {
        "wrote": wrote,
        "present": present,
        "default_key": "present" if default_readable else "unreadable",
    }
    if not default_readable:
        return PhaseResult(
            status=PhaseStatus.WARN,
            reason=(
                "the default profile's API key is not readable by hal0-api; "
                "run sudo hal0 agent reprovision hermes --repair"
            ),
            details=details,
        )
    return PhaseResult(status=PhaseStatus.OK, details=details)


# /api/slots uses "transcription" as the type for STT slots; accept both so
# _find_slot(slots, "stt") matches regardless of which label the server uses.
_STT_SLOT_TYPES: frozenset[str] = frozenset({"stt", "transcription"})


def _find_slot(slots: list[dict[str, Any]], kind: str) -> dict[str, Any] | None:
    # Check the functional type field directly — _slot_kind checks "kind" before
    # "type", but "kind" carries the local/remote deployment shape ("local"),
    # not the capability.  Matching on "type" (then "capability") avoids the
    # short-circuit that made voice_wire always skip local tts/transcription slots.
    accept = _STT_SLOT_TYPES if kind == "stt" else frozenset({kind})
    for s in slots:
        slot_type = (s.get("type") or s.get("capability") or "").lower()
        # Reject model-requiring slots with nothing bound (the
        # modelless_ready_blocked `idle` shape) — wiring STT/TTS env vars
        # at a backend that cannot serve trades #1892 for a worse bug.
        # Self-managed providers (kokoro, moonshine, …) pass without a
        # model_id.
        if slot_type in accept and _is_ready(s) and not _slot_missing_required_model(s):
            return s
    # STT special case: the NPU-trio transcription facade (type=transcription,
    # served_by=<anchor>) always reports state=offline — it has no unit of its
    # own and routes through the npu anchor's FLM child. container_enrichment
    # stamps served_by on these shadows. Accept the facade when its anchor is
    # ready so voice_wire auto-provisions STT_OPENAI_BASE_URL.
    if kind == "stt":
        ready_names = {
            str(s.get("name"))
            for s in slots
            if _is_ready(s) and not _slot_missing_required_model(s) and s.get("name")
        }
        for s in slots:
            slot_type = (s.get("type") or s.get("capability") or "").lower()
            anchor = s.get("served_by")
            if slot_type in accept and isinstance(anchor, str) and anchor in ready_names:
                return s
    return None


def _merge_env_file(path: Path, updates: dict[str, str]) -> None:
    """Idempotent in-place update of a KEY=VALUE env file.

    Preserves existing lines (comments + other entries the operator
    added by hand) and replaces values when keys match. Atomic via
    tmpfile + rename, ``0600 root:root`` from the first byte.

    The sole caller is the root-only vault (``secrets/agents/hermes.env``),
    whose grandparent ``/var/lib/hal0`` the ``hal0`` account can write: it
    could rename ``secrets/`` and put a link, or a tree it owns, in its place
    (#2975). The directory is therefore walked by descriptor and must be owned
    by root alone (``require_trusted_dir``), for the read and for the write.
    A missing ``secrets/`` or ``secrets/agents`` is born ``0700`` (#1896,
    #1942) and a pre-existing one is never re-moded.
    """
    existing: list[str] = []
    seen: set[str] = set()
    # Born 0700 before the trust check runs, so a fresh box passes it.
    os.close(nofollow.open_dir(path.parent, create=True, mkdir_mode=SECRETS_DIR_MODE))
    try:
        existing = (nofollow.read_text(path, require_trusted_dir=True) or "").splitlines()
    except nofollow.UnsafePathError:
        raise
    except (OSError, UnicodeDecodeError):
        existing = []

    out_lines: list[str] = []
    for line in existing:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            out_lines.append(line)
            continue
        key = stripped.split("=", 1)[0].strip()
        if key in updates:
            out_lines.append(f"{key}={updates[key]}")
            seen.add(key)
        else:
            out_lines.append(line)
    for key, val in updates.items():
        if key not in seen:
            out_lines.append(f"{key}={val}")

    owner = (0, 0) if os.geteuid() == 0 else None
    nofollow.write_file(
        path,
        "\n".join(out_lines) + "\n",
        mode=0o600,
        owner=owner,
        require_trusted_dir=True,
    )


#: Privileged seam for writing the root:root agent .env files when hal0-api runs
#: unprivileged (D hardened-perms). Mirrors the hal0-slotctl seam: a non-root
#: provisioner cannot write the secrets vault
#: (/var/lib/hal0/secrets/agents/<agent>.env, 0600 root:root) or the driver env
#: (/etc/hal0/agents/<agent>.env, 0600 root:root driver env; it can carry
#: HAL0_MCP_TOKEN, a live secret) directly, so it delegates the write to this
#: root helper over `sudo -n`. Env-overridable for tests.
_HAL0_AGENTENV = os.environ.get("HAL0_AGENTENV", "/usr/lib/hal0/bin/hal0-agentenv")

#: The agent this provisioner manages; the seam re-validates it server-side.
_HERMES_AGENT_NAME = "hermes"

#: Privileged seam for the genuinely-root systemd ops the provisioner needs when
#: it runs unprivileged (as the hal0 user): writing the fixed hermes-gateway
#: secrets drop-in under /etc/systemd/system and `daemon-reload`. Mirrors the
#: hal0-agentenv seam — a non-root provisioner cannot write /etc/systemd/system
#: or reload systemd, so it delegates to this root helper over `sudo -n`. The
#: helper builds the (literal) drop-in path itself and takes the body on stdin.
#: Env-overridable for tests.
_HAL0_SYSTEMCTL = os.environ.get("HAL0_SYSTEMCTL", "/usr/lib/hal0/bin/hal0-systemctl")


# ── Stale agent drop-in cleanup (RATIFIED 2026-07-18, deliverable 5) ─────────
#
# systemd merges EVERY *.conf under hal0-agent@<id>.service.d/, so a drop-in an
# OLD installer left behind still applies even after the current template
# ships its own 10-hal0.conf. halo150 O3: a stale `ConfigurationDirectory=`
# drop-in brick-loops the unit with status=241/CONFIGURATION_DIRECTORY (the
# current template ships no such directive). Convergent cleanup: scan the
# drop-in dirs and DISABLE (rename to ``<name>.hal0-disabled``, which systemd
# does not load) any NON-shipped fragment carrying a directive the template
# doesn't ship. Renamed, never deleted: no shipped version ever carried that
# directive, so a hit is operator content and hal0 must not destroy a file it
# cannot prove it wrote (#2391).

SYSTEMD_SYSTEM_DIR = Path("/etc/systemd/system")

#: Drop-in filenames the CURRENT template legitimately ships (never disabled).
_SHIPPED_AGENT_DROPINS: frozenset[str] = frozenset({"10-hal0.conf"})

#: Directives the current hal0-agent@ template does NOT set; a drop-in that
#: carries one is stale debris from an old install and is disabled. The 241
#: brick-loop class is ConfigurationDirectory= (halo150 O3).
_STALE_AGENT_DIRECTIVES: tuple[str, ...] = ("ConfigurationDirectory=",)


@dataclass
class StaleDropinCleanupResult:
    """Outcome of :func:`cleanup_stale_agent_dropins`."""

    disabled: list[str] = field(default_factory=list)
    #: original path -> the path it was actually renamed to (``.hal0-disabled``
    #: or ``.hal0-disabled.N`` when an earlier disabled copy exists).
    renamed_to: dict[str, str] = field(default_factory=dict)
    daemon_reloaded: bool = False


def cleanup_stale_agent_dropins(
    *,
    systemd_dir: Path = SYSTEMD_SYSTEM_DIR,
    shipped: frozenset[str] = _SHIPPED_AGENT_DROPINS,
    stale_directives: tuple[str, ...] = _STALE_AGENT_DIRECTIVES,
    rename: Callable[[Path, Path], None] | None = None,
    run: Callable[..., Any] = subprocess.run,
) -> StaleDropinCleanupResult:
    """Disable stale hal0-agent@ drop-in fragments the template doesn't ship.

    Scans every ``hal0-agent@*.service.d/`` under ``systemd_dir`` and renames
    any ``*.conf`` that is (a) NOT a shipped drop-in name and (b) carries a
    ``stale_directives`` directive (the 241/CONFIGURATION_DIRECTORY class) to
    ``<name>.hal0-disabled`` so systemd stops loading it but the operator keeps
    the content. Runs ``daemon-reload`` only if something was disabled. Idempotent: a clean
    box removes nothing and never reloads. Every seam is injectable for tests.
    """
    # Host-safety guard (mirrors write_gateway_secrets_dropin): under pytest with
    # the real /etc/systemd path, refuse to touch the host tree — a test that
    # genuinely exercises the cleanup passes systemd_dir=tmp_path.
    if os.environ.get("PYTEST_CURRENT_TEST") and str(systemd_dir).startswith("/etc/"):
        return StaleDropinCleanupResult()

    do_rename = rename if rename is not None else (lambda src, dst: src.rename(dst))
    disabled: list[str] = []
    renamed_to: dict[str, str] = {}
    for dropin_dir in sorted(systemd_dir.glob("hal0-agent@*.service.d")):
        if not dropin_dir.is_dir():
            continue
        for conf in sorted(dropin_dir.glob("*.conf")):
            if conf.name in shipped:
                continue
            try:
                text = conf.read_text(encoding="utf-8")
            except OSError:
                continue
            if any(directive in text for directive in stale_directives):
                target = conf.with_name(conf.name + ".hal0-disabled")
                # Never overwrite an earlier disabled copy: pick a free suffix.
                n = 1
                while target.exists():
                    target = conf.with_name(f"{conf.name}.hal0-disabled.{n}")
                    n += 1
                try:
                    do_rename(conf, target)
                except OSError as exc:
                    log.warning(
                        "hermes_provision.stale_dropin_disable_failed",
                        path=str(conf),
                        error=str(exc),
                    )
                    continue
                disabled.append(str(conf))
                renamed_to[str(conf)] = str(target)
                log.warning(
                    "hermes_provision.disabled_stale_agent_dropin",
                    path=str(conf),
                    renamed_to=str(target),
                )

    reloaded = False
    if disabled:
        try:
            run(["systemctl", "daemon-reload"], check=True)  # nosec B603 B607
            reloaded = True
        except (subprocess.SubprocessError, OSError) as exc:
            log.warning("hermes_provision.stale_dropin_daemon_reload_failed", error=str(exc))
    return StaleDropinCleanupResult(
        disabled=disabled, renamed_to=renamed_to, daemon_reloaded=reloaded
    )


def sweep_stale_agent_dropins_as_root() -> None:
    """Run :func:`cleanup_stale_agent_dropins` and tell the operator what moved.

    Root-only and best-effort. Called from ``_provision_hermes``'s root prelude
    (#2803): ``install_hermes`` itself runs re-exec'd as ``hal0`` on every CLI and
    installer path, so its own euid guard never fires there. Safe to call twice
    (idempotent).
    """
    if os.geteuid() != 0:
        return
    try:
        cleanup = cleanup_stale_agent_dropins()
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("hermes_provision.stale_dropin_cleanup_failed", error=str(exc))
        return
    if cleanup.disabled:
        # Unconditional (not verbose-gated): an operator file was taken out of service.
        moves = ", ".join(
            f"{p} -> {cleanup.renamed_to.get(p, p + '.hal0-disabled')}" for p in cleanup.disabled
        )
        print(
            "[cleanup] WARNING: disabled agent drop-in(s) declaring "
            "ConfigurationDirectory= (crash-loops the unit with status=241): "
            + moves
            + ". Re-add your other settings via `systemctl edit "
            "--drop-in=local hal0-agent@hermes`."
        )


def _privileged_systemctl(verb: str, body: str | None = None) -> None:
    """Run one hal0-systemctl seam verb as root via ``sudo -n``.

    Thin wrapper over :func:`hal0.system.seam.privileged_systemctl` — the ONE
    place the ``sudo -n <seam-bin> <verb>`` invocation is spelled, now shared
    with the agent-unit teardown path (``HermesDriver._stop_services``). Kept as
    a module-local name so ``_HAL0_SYSTEMCTL`` stays the env-overridable knob
    this module's tests monkeypatch.

    ``body`` (when given) is piped on stdin — used for ``write-gateway-dropin``.
    Raises ``subprocess.CalledProcessError`` on a non-zero seam exit so the
    caller surfaces the failure instead of masquerading a broken gateway as up.
    """
    _seam.privileged_systemctl(verb, body=body, seam_bin=_HAL0_SYSTEMCTL, check=True)


def _privileged_env_write(verb: str, body: str) -> None:
    """Pipe ``body`` to the hal0-agentenv seam as root via ``sudo -n``.

    The unprivileged path for an env write that lands in a root:root dir. Raises
    ``subprocess.CalledProcessError`` on a non-zero seam exit (no sudo grant,
    bad verb, write failure) so the caller surfaces it loudly — the optional
    ``EnvironmentFile=-`` would otherwise let a swallowed failure masquerade as
    "gateway up, no tokens".
    """
    subprocess.run(  # nosec B603 — fixed argv; agent name re-validated by the seam
        ["sudo", "-n", _HAL0_AGENTENV, verb, _HERMES_AGENT_NAME],
        input=body,
        text=True,
        check=True,
    )


def _write_secrets_env(updates: dict[str, str]) -> None:
    """Merge ``updates`` into the root:root secrets vault, privilege-aware.

    Root (install-time) writes directly via :func:`_merge_env_file` and re-pins
    the file root:root. Unprivileged (the flipped hal0-api at runtime) routes
    the merge through the hal0-agentenv seam, which read-merges AS ROOT so the
    0600 vault never has to be readable by the ``hal0`` user.
    """
    if os.geteuid() == 0:
        # _merge_env_file pins root:root 0600 through the descriptor (#2975).
        _merge_env_file(HERMES_SECRETS_ENV, updates)
    else:
        body = "".join(f"{k}={v}\n" for k, v in updates.items())
        _privileged_env_write("merge-secrets", body)


# ── Gateway API_SERVER_KEY (RATIFIED 2026-07-18, security) ───────────────────
#
# Hermes' gateway HTTP API (``gateway/platforms/api_server.py``) REFUSES to
# start without ``API_SERVER_KEY`` and rejects placeholder / <16-char keys
# (contract: tests/fixtures/hermes/contracts/api_surface.py). The installer
# must therefore provision a STRONG random key into the secrets vault — never a
# hardcoded placeholder (which would be a shared secret across every hal0 box).
# Idempotent: an already-strong key is left untouched so reruns don't rotate it.

#: Minimum length for a provisioned gateway API key. We generate 43-char
#: (token_urlsafe(32) = 256-bit) keys; the floor is 32 (double Hermes' own 16).
API_SERVER_KEY_MIN_LENGTH = 32

#: Values we must NEVER accept as a real key — the placeholder/weak set. A key
#: matching any of these (case-insensitive) is treated as absent → regenerated.
_WEAK_API_SERVER_KEYS: frozenset[str] = frozenset(
    {"", "changeme", "change-me", "placeholder", "dummy", "hal0-local", "secret", "test", "none"}
)


def _is_strong_api_server_key(value: str | None) -> bool:
    """True iff ``value`` is a real, cryptographically-strong gateway key."""
    if not value:
        return False
    if value.strip().lower() in _WEAK_API_SERVER_KEYS:
        return False
    return len(value) >= API_SERVER_KEY_MIN_LENGTH


def _generate_api_server_key() -> str:
    """Return a fresh 256-bit URL-safe key (43 chars). Never a placeholder."""
    import secrets as _secrets

    return _secrets.token_urlsafe(32)


def _vault_key_names() -> set[str]:
    """Names of the keys set in the vault, for a caller that cannot read it.

    Routes through ``hermes_platforms.read_vault``: root reads the file, a
    ``hal0`` caller asks the ``hal0-agentenv`` seam's ``secret-keys`` verb,
    which prints names only. An absent vault or seam reads as no names.
    """
    from hal0.agents import hermes_platforms as hpl  # lazy: hpl imports this module

    return set(hpl.read_vault(HERMES_SECRETS_ENV, seam=_HAL0_AGENTENV))


def _read_secrets_env(path: Path | None = None) -> dict[str, str]:
    """Parse ``KEY=VALUE`` lines from the secrets vault (best-effort read)."""
    target = path if path is not None else HERMES_SECRETS_ENV
    try:
        text = target.read_text(encoding="utf-8")
    except OSError:
        return {}
    out: dict[str, str] = {}
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        out[k.strip()] = v.strip()
    return out


@dataclass
class ApiServerKeyResult:
    """Outcome of :func:`ensure_gateway_api_server_key`.

    ``outcome`` is ``"generated"`` (a new strong key was written),
    ``"present"`` (an existing strong key was kept — the idempotent rerun
    path), or ``"unreadable"`` (a non-root caller could not read the 0600
    vault, so the install-time root key is assumed and left alone). ``key_len``
    never carries the key VALUE — only its length, so results are log-safe.
    """

    outcome: str
    key_len: int = 0


def ensure_gateway_api_server_key(
    *,
    existing: dict[str, str] | None = None,
    generate: Callable[[], str] = _generate_api_server_key,
    write: Callable[[dict[str, str]], None] = _write_secrets_env,
) -> ApiServerKeyResult:
    """Idempotently ensure a strong ``API_SERVER_KEY`` in the gateway vault.

    Reads the current vault (``existing`` overrides for tests); if it already
    holds a strong key, returns ``present`` and writes nothing (so reruns never
    rotate the key). Otherwise generates a 256-bit random key and merges it into
    the root:root secrets vault. There is deliberately NO hardcoded fallback: a
    placeholder key would let Hermes' gateway start with a shared, guessable
    secret across every hal0 box.
    """
    if existing is not None:
        env = existing
    elif os.geteuid() == 0 or os.access(HERMES_SECRETS_ENV, os.R_OK):
        env = _read_secrets_env()
    else:
        # The provisioner runs as ``hal0`` and the vault's directory is 0700
        # root, so it cannot even stat the file: on Python 3.12+
        # ``Path.exists()`` raises ``PermissionError`` there instead of
        # returning False, which this phase recorded as a failed key while
        # reporting itself ok, and a fresh box never got a key (#2908). Ask the
        # seam which names are set instead. A set key is kept: it cannot be
        # verified from here, and regenerating every rerun would rotate a
        # working key.
        if "API_SERVER_KEY" in _vault_key_names():
            return ApiServerKeyResult(outcome="unreadable")
        env = {}

    current = env.get("API_SERVER_KEY")
    if _is_strong_api_server_key(current):
        return ApiServerKeyResult(outcome="present", key_len=len(current or ""))

    new_key = generate()
    write({"API_SERVER_KEY": new_key})
    return ApiServerKeyResult(outcome="generated", key_len=len(new_key))


# ── Repair-only ownership reconcile (RATIFIED 2026-07-18, deliverable 6) ──────
#
# The always-run ownership_reconcile phase is DEAD (§7.4 F.7): a normal install
# drops to hal0 so files are born hal0:hal0 with nothing to reconcile. But a box
# provisioned by an OLD root-clobbering installer can still have HERMES_HOME /
# venv / config owned root:root — `hal0 doctor perms` flags this as "Hermes
# ownership drift" (halo150 O3). `hal0 agent reprovision hermes --repair` must
# ACTUALLY FIX what that audit reports, not just re-run the converging writes.
# So repair (root only) reconciles the exact perms.py rows the audit checks.


@dataclass
class OwnershipReconcileResult:
    """Outcome of :func:`reconcile_ownership_on_repair`."""

    reconciled: list[str] = field(default_factory=list)
    skipped_reason: str | None = None


#: perms.py roles the Hermes provision lane owns — the drift `doctor perms`
#: reports and `--repair` must fix. Kept in lockstep with perms.ownership_table.
_HERMES_OWNERSHIP_ROLES: frozenset[str] = frozenset(
    {"HERMES_HOME", "agents/ (per-agent sub-homes)"}
)


def reconcile_ownership_on_repair(
    *,
    enabled: bool,
    venv: Path | str = HERMES_VENV_DEFAULT,
    observe_fn: Callable[..., Any] | None = None,
    chown: Callable[[str, int, int], None] = nofollow.chown,
    chmod: Callable[[str, int], None] = nofollow.chmod,
    chown_tree: Callable[[Path, int, int], None] = nofollow.chown_tree,
) -> OwnershipReconcileResult:
    """Reconcile HERMES_HOME/agents + the venv to hal0:hal0 (repair path only).

    ``enabled`` is ``repair and euid == 0`` — the caller computes it so this is
    a pure, fakes-testable function. When disabled, returns a no-op result with
    a reason. When enabled, it drives :mod:`hal0.install.perms` (the single
    declarative ownership truth) for the Hermes rows the audit checks, then
    recursively chowns the venv tree (which perms has no per-file row for).
    The default seams never follow a link (#2975): a venv's ``bin/python`` is
    a symlink to the interpreter, and a pathname ``chown`` re-owned the
    interpreter itself. The release layout's ``venvs/hermes`` is a symlink by
    design, so the tree re-owned there is the concrete venv of the release
    ``current`` names (:func:`_venv_tree_for_reconcile`), walked with
    :func:`hal0.security.nofollow.chown_tree`.
    Every seam (observe/chown/chmod/chown_tree) is injectable so tests exercise
    the drift→fix path without a real filesystem.
    """
    if not enabled:
        return OwnershipReconcileResult(
            skipped_reason="repair reconcile is root-only (`--repair` as root)"
        )

    from hal0.install import perms as _perms

    reconciled: list[str] = []

    # 1. Declarative rows (HERMES_HOME + agents/): plan against disk, commit the
    #    drift. perms.commit resolves hal0:hal0 and applies chown+chmod.
    rows = [r for r in _perms.ownership_table() if r.role in _HERMES_OWNERSHIP_ROLES]
    plan_kwargs: dict[str, Any] = {}
    if observe_fn is not None:
        plan_kwargs["observe_fn"] = observe_fn
    plan_ = _perms.plan(rows, **plan_kwargs)
    changed = _perms.commit(plan_, chown=chown, chmod=chmod)
    reconciled.extend(str(p) for p in changed)

    # 2. The venv tree has no per-file perms row — recursively chown it to hal0
    #    so a root-installed venv the User=hal0 unit can't exec is repaired.
    tree = _venv_tree_for_reconcile(Path(venv))
    if tree is not None:
        uid = pwd.getpwnam("hal0").pw_uid
        gid = grp.getgrnam("hal0").gr_gid
        chown_tree(tree, uid, gid)
        reconciled.append(str(tree))

    return OwnershipReconcileResult(reconciled=reconciled)


def _venv_tree_for_reconcile(venv: Path) -> Path | None:
    """The real venv directory ``--repair`` re-owns, or ``None`` when there is none.

    A pre-layout ``venvs/hermes`` is that directory. Under the release layout
    it is a symlink through ``current`` (ADR-0032 decision 4), and following
    it would let the hal0 account, which owns both links, aim root's chown
    anywhere. Only the release id is taken from ``current`` (its last path
    component), and the tree is ``<release root>/releases/<id>/venv``; the
    walk itself still refuses a link on the way.
    """
    if venv.is_symlink():
        try:
            rid = Path(os.readlink(release_root_for(venv) / "current")).name
        except OSError:
            return None
        if rid in ("", ".", ".."):
            return None
        venv = release_root_for(venv) / "releases" / rid / "venv"
    try:
        st = venv.lstat()
    except OSError:
        return None
    return venv if stat.S_ISDIR(st.st_mode) else None


def _phase_voice_wire(ctx: _StepCtx) -> PhaseResult:
    """Emit STT/TTS provider config + secrets env when both slots are ready.

    Skip semantics: when neither STT nor TTS is configured + ready,
    return SKIP with a clear reason — same posture as voice_wire in
    the plan §13.
    """
    state = ctx.state
    slots = ctx.io.fetch_slots()
    stt = _find_slot(slots, "stt")
    tts = _find_slot(slots, "tts")
    if stt is None and tts is None:
        return PhaseResult(
            status=PhaseStatus.SKIP,
            reason="no stt/tts slots ready",
            details={"slots_total": len(slots)},
        )

    updates: dict[str, str] = {}
    details: dict[str, Any] = {"stt": None, "tts": None}
    if stt is not None:
        url = _slot_backend_url(stt)
        updates["STT_OPENAI_BASE_URL"] = url
        updates["STT_OPENAI_API_KEY"] = "dummy"  # voice OpenAI client wants a key value
        details["stt"] = {"backend_url": url, "model": _slot_model_id(stt)}
    if tts is not None:
        url = _slot_backend_url(tts)
        updates["TTS_OPENAI_BASE_URL"] = url
        updates["TTS_OPENAI_API_KEY"] = "dummy"
        details["tts"] = {"backend_url": url, "model": _slot_model_id(tts)}

    try:
        _write_secrets_env(updates)
    except (OSError, subprocess.SubprocessError) as exc:
        return PhaseResult(
            status=PhaseStatus.FAIL,
            reason=f"secrets env write to {HERMES_SECRETS_ENV} failed: {exc}",
            details=details,
        )

    # Wire the stt:/tts: blocks via `hermes config set` (nested scalars).
    # The backend URL lives in the secrets env above (STT_/TTS_OPENAI_BASE_URL);
    # config carries only provider + per-engine model, matching the old render.
    hermes_home = Path(state.hermes_home)
    config_path = hermes_home / "config.yaml"
    hermes_bin = _hermes_bin(Path(state.venv))
    pairs: list[tuple[str, Any]] = []
    if details["stt"]:
        pairs.append(("stt.provider", "openai"))
        if details["stt"]["model"]:
            pairs.append(("stt.openai.model", details["stt"]["model"]))
    if details["tts"]:
        pairs.append(("tts.provider", "openai"))
        if details["tts"]["model"]:
            pairs.append(("tts.openai.model", details["tts"]["model"]))
    applied, errors = _apply_config_set(
        pairs, hermes_bin=hermes_bin, hermes_home=hermes_home, run=ctx.io.run
    )

    return PhaseResult(
        status=PhaseStatus.OK,
        details={
            **details,
            "secrets_env": str(HERMES_SECRETS_ENV),
            "config_path": str(config_path),
            "keys_applied": applied,
            "config_set_errors": errors,
            # A wired voice slot writes the secrets vault + config keys. Boxes
            # without stt/tts SKIP above (never reach here) — so this only fires
            # when there is genuinely voice wiring to apply.
            "changed": bool(updates),
        },
    )


# ── Phase K: smoke_tests ────────────────────────────────────────────────────
#
# Seven non-fatal probes per plan §14 + #246 (the seventh, anchor_context_window,
# is #1867's window preflight). Each surface check writes a
# `passed: bool` row into PhaseResult.details["results"]; failures
# also carry a remediation hint operators can paste at the user.
#
# The phase never FAILS the install over a smoke miss — smoke_tests are
# diagnostic, not gating — but a phase carrying real failures must not
# report itself ``ok`` either (#1793): the phase status is ``warn`` when
# any probe fails, so `hal0 agent status` / the API surface it instead of
# burying it in the Detail column. self_report surfaces the same rollup in
# the bootstrap-completion memory item.
#
# chat_completions needs a routable chat model to mean anything; at install
# time — before any model has ever been loaded — that's structurally
# impossible, so a preflight (`_chat_model_ready`) decides ONCE whether the
# route is live and the probe reports `skipped: chat model not loaded`
# instead of burning its timeout on a doomed request that then gets
# recorded as an opaque failure. memory_roundtrip has no chat dependency
# (#1831), but its memory_add makes the memory engine call ITS model through
# hal0, so its own preflight (`_memory_engine_ready`) asks about that model.
#
# Neither probe may make hal0 load a slot: through hal0's gateway a request
# for a cold model loads its slot first, and a repair that loaded a large
# agent model that way stalled the host until the agent's watchdog killed it.
# Both preflights therefore run their probe only when the slot that would
# serve it is already loaded and has no pending config change, for which a
# load restarts it (see the cold-load guard above `_fetch_slot_list`). anchor_context_window only READS the anchor's window
# (GETs that never load a slot), so it keeps the #1831 route preflight
# (`_anchor_route_ready`) and still runs on a cold slot. hermes_doctor,
# admin_tools_list, wrapper_ready and hermes_md_contains_primary send no model
# request at all and are not gated.


def _wrapper_bin() -> Path:
    # The canonical entry point (the hal0-hermes back-compat symlink is retired).
    return HERMES_CLI_INSTALL_PATH


#: Client timeout of the chat probe's one request. A fresh install can queue
#: the probe behind first-boot memory consolidation on a single-sequence brain
#: (about 125 s of generation, #3809), so the wait must outlast that. A timeout
#: stays a failure: only a reply within the budget proves the chat path works.
_CHAT_PROBE_TIMEOUT_S = 180.0


def _smoke_chat_completions(state: BootstrapState, _io: InstallIO) -> tuple[bool | None, str]:
    """POST against model.base_url/chat/completions; assert 'ready' in reply.

    Reads the live config.yaml so we hit whatever model_automap left
    behind, not a hardcoded URL.
    """
    import yaml  # type: ignore[import-untyped]

    config_path = Path(state.hermes_home) / "config.yaml"
    if not agent_files.lexists(config_path):
        return (False, "config.yaml missing — bootstrap incomplete")
    try:
        cfg = agent_files.load_yaml(agent_files.read_untrusted_text(config_path)) or {}
    except (OSError, yaml.YAMLError) as exc:
        return (False, f"config parse: {exc}")
    model_cfg = cfg.get("model") or {}
    base_url = model_cfg.get("base_url", "")
    model_name = model_cfg.get("default", "")
    kept = state.operator_model_kept or _foreign_model_wiring(
        agent_files.read_untrusted_text(config_path)
    )
    if kept:
        # The operator's own pick (#3309): hal0 does not own its endpoint or
        # credentials, so a failed round-trip is not a hal0 wiring defect.
        return (None, f"operator model kept ({kept}); chat round-trip not probed")
    if not base_url:
        return (False, "model.base_url unset in config.yaml")
    if not model_name:
        return (False, "model.default unset in config.yaml")
    # Thinking-mode models (Qwen3, etc.) burn most of their token budget
    # on a `<think>...</think>` reasoning block before emitting any
    # visible content. A 16-token cap drains entirely into reasoning
    # and the `content` field comes back empty — which falsely flags
    # the wiring as broken. Give the model enough room to think + reply
    # and accept matches in either field.
    body = json.dumps(
        {
            "model": model_name,
            "messages": [{"role": "user", "content": "Reply with the single word 'ready'."}],
            "max_tokens": 256,
        }
    ).encode("utf-8")
    from urllib.error import URLError
    from urllib.request import Request

    from hal0.service_identity import open_url

    req = Request(
        f"{base_url.rstrip('/')}/chat/completions",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    # Thinking models can spend tens of seconds on the reasoning block
    # before emitting visible content; 10s wasn't long enough.
    try:
        with open_url(req, timeout=_CHAT_PROBE_TIMEOUT_S) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (URLError, OSError, json.JSONDecodeError, TimeoutError) as exc:
        return (False, f"chat/completions: {exc}")
    try:
        message = data["choices"][0]["message"]
    except (KeyError, IndexError, TypeError):
        return (False, "response missing choices[0].message")
    content = message.get("content") or ""
    reasoning = message.get("reasoning_content") or ""
    haystack = f"{content}\n{reasoning}".lower()
    detail = (content or reasoning).strip().replace("\n", " ")[:120] or "(empty)"
    return ("ready" in haystack, detail)


def _smoke_memory_roundtrip(state: BootstrapState, io: InstallIO) -> tuple[bool, str]:
    add = io.mcp_memory_call(
        "tools/call",
        {
            "name": "memory_add",
            "arguments": {
                "text": "hal0 smoke-test marker",
                "tags": ["smoke-test"],
                "dataset": f"private:{state.agent_id}",
            },
        },
        agent_id=state.agent_id,
        private=True,
    )
    if not add["ok"]:
        return (False, f"memory_add: {add['error']}")
    search = io.mcp_memory_call(
        "tools/call",
        {
            "name": "memory_search",
            "arguments": {
                "query": "smoke-test marker",
                "tags": ["smoke-test"],
                "dataset": f"private:{state.agent_id}",
                "limit": 5,
            },
        },
        agent_id=state.agent_id,
        private=True,
    )
    if not search["ok"]:
        return (False, f"memory_search: {search['error']}")
    items = (search["result"] or {}).get("items") if isinstance(search["result"], dict) else []
    if items:
        return (True, f"{len(items)} item(s) returned")
    return (False, "memory_search returned no items for just-written marker")


def _anchor_window(state: BootstrapState, io: InstallIO) -> AnchorWindow | str:
    """Resolve the anchor slot's effective window, or a reason it can't be (#1867).

    Reads ``model.default`` from the live config.yaml (the id Hermes actually
    dispatches with), asks the installed Hermes for its own
    ``MINIMUM_CONTEXT_LENGTH`` rather than trusting a second hardcoded 64,000,
    and pairs the gateway's advertised window with the slot profile's ``ctx_size``.

    Returns a plain string when the question could not even be asked (no
    config.yaml, no ``model.default``) — that is a config problem, not a window
    verdict.
    """
    import yaml  # type: ignore[import-untyped]

    config_path = Path(state.hermes_home) / "config.yaml"
    if not agent_files.lexists(config_path):
        return "config.yaml missing — bootstrap incomplete"
    try:
        cfg = agent_files.load_yaml(agent_files.read_untrusted_text(config_path)) or {}
    except (OSError, yaml.YAMLError) as exc:
        return f"config parse: {exc}"
    model_cfg = cfg.get("model") or {}
    model_name = str(model_cfg.get("default") or "").strip()
    if not model_name:
        return "model.default unset in config.yaml"
    base_url = str(model_cfg.get("base_url", "") or "")
    floor, floor_source = read_hermes_minimum_context(_venv_python(Path(state.venv)))
    try:
        entry, catalog = io.fetch_anchor_models(model_name, base_url)
    except Exception as exc:  # a preflight must never raise
        return f"could not read advertised windows ({exc})"
    return resolve_anchor_window(
        model_name,
        entry=entry,
        catalog=catalog,
        floor=floor,
        floor_source=floor_source,
        slots_dir=ETC_HAL0_DIR / "slots",
        endpoint=base_url or f"{HAL0_API_URL}/v1",
    )


def _smoke_anchor_context_window(state: BootstrapState, io: InstallIO) -> tuple[bool | None, str]:
    """Is the anchor's window at or above Hermes' hard floor? (#1867)

    Hermes raises below ``MINIMUM_CONTEXT_LENGTH`` instead of degrading, so a
    box whose anchor slot resolves under it refuses EVERY turn — and used to do
    so as an opaque upstream error ~1.6s in, naming neither the slot nor the
    profile window that caused it. The classic shape is a box whose agent slot
    runs a profile with a small ``ctx_size`` (or none, over a model with a small
    native window), so the window Hermes sees is under its floor.

    Fails with both numbers, the slot, its profile's window, and the repair.
    An anchor whose window cannot be read (nothing loaded, endpoint
    unreachable, a backend that advertises no ``context_length``) is
    ``unknown`` — reported as ``None``/SKIPPED, never as a pass. A preflight
    that cannot see the value has to say so: passing on no evidence is how a
    box that refuses every turn read green (#1831, and the ct152 shape that
    #1867's own first cut still reported clean).
    """
    window = _anchor_window(state, io)
    if isinstance(window, str):
        return (False, window)
    if window.verdict == "unknown":
        return (None, window.message())
    if window.verdict == "below_floor":
        log.warning(
            "hermes.anchor_window_below_floor",
            extra={
                "model": window.model,
                "slot": window.slot,
                "effective": window.effective,
                "slot_profile": window.profile,
                "profile_ctx_size": window.ceiling,
                "floor": window.floor,
                "floor_source": window.floor_source,
                "fix": window.fix_command,
            },
        )
        return (False, window.message())
    return (True, window.message())


def _smoke_admin_tools_list(state: BootstrapState, io: InstallIO) -> tuple[bool, str]:
    """tools/list THROUGH the hermes client, not the bootstrap's HTTP probe.

    #2021: this smoke used to POST at the server with the bootstrap's own
    stdlib client and passed green while the hermes venv had no ``mcp``
    package at all. It now runs :func:`_probe_mcp_client` — the venv's own
    interpreter and MCP client stack, against the hal0-admin entry from
    :func:`_default_mcp_servers` (the same inventory config_write renders,
    so the smoke cannot drift from the transport URL config.yaml actually
    wires) — and a dead client fails the smoke the same way it fails the
    agent.
    """
    entry = next((e for e in _default_mcp_servers() if e["name"] == "hal0-admin"), None)
    if entry is None:
        return (False, "hal0-admin missing from the builtin MCP server inventory")
    probe = io.probe_mcp_client(
        _venv_python(Path(state.venv)),
        entry["url"],
        agent_id=state.agent_id,
        private=bool(entry.get("private")),
        timeout=_mcp_client_probe_timeout(entry.get("timeout")),
    )
    if not probe.get("ok"):
        stage = probe.get("stage") or "probe"
        return (False, f"hermes mcp client {stage}: {probe.get('error') or 'unreachable'}")
    n = len(probe.get("tools") or [])
    return (n >= 5, f"{n} tools via hermes mcp client")


#: The line ``HERMES.md.j2`` renders for the primary model. The probe matches
#: this line, not a bare substring: ``hal0/agent`` also appears in unrelated
#: prose, so a substring test passed whatever the file said about the model.
#: The template renders ``_none wired yet_`` when no LLM slot is dispatchable.
_HERMES_MD_PRIMARY_LINE = re.compile(
    r"^- Primary model: (?:`([^`\n]+)`|(_none wired yet_))[ \t]*$", re.MULTILINE
)


def _smoke_hermes_md_contains_primary(
    state: BootstrapState, _io: InstallIO
) -> tuple[bool | None, str]:
    """Check HERMES.md names the primary model config.yaml points at.

    Under live-resolve (the default) both sides are the constant ``hal0/agent``,
    so this proves the line exists and a primary resolved at render time; an id
    mismatch is only observable with ``HAL0_HERMES_LIVE_RESOLVE=0``. A
    ``model.default`` set in overrides.yaml wins in config.yaml but is not
    reflected in HERMES.md, so it reports a mismatch.

    Returns ``None`` (skipped, advisory) when no primary is wired yet: that is
    legitimately unknown state on a fresh install or with stopped slots, not a
    failure (#1793).
    """
    hermes_md = ETC_HAL0_DIR / "HERMES.md"
    if not hermes_md.exists():
        return (False, f"{hermes_md} not present")
    config = Path(state.hermes_home) / "config.yaml"
    if not agent_files.lexists(config):
        return (False, f"{config} not present")
    try:
        import yaml

        cfg = agent_files.load_yaml(agent_files.read_untrusted_text(config)) or {}
    except (OSError, yaml.YAMLError) as exc:
        return (False, f"config parse: {exc}")
    primary = str((cfg.get("model") or {}).get("default") or "").strip()
    kept = state.operator_model_kept or _foreign_model_wiring(
        agent_files.read_untrusted_text(config)
    )
    if kept:
        return (None, f"operator model kept ({kept}); not compared with HERMES.md")
    if not primary:
        # No verdict is reachable; report skipped, never a pass (#1793).
        return (None, "no primary configured; nothing to compare HERMES.md against")
    body = hermes_md.read_text(encoding="utf-8")
    match = _HERMES_MD_PRIMARY_LINE.search(body)
    if match is None:
        return (False, f"HERMES.md has no 'Primary model' line (config primary='{primary}')")
    rendered = match.group(1)
    if rendered is None:
        return (None, "HERMES.md renders no primary model yet (no dispatchable LLM slot)")
    if rendered != primary:
        return (False, f"HERMES.md names primary '{rendered}' but config.yaml has '{primary}'")
    return (True, f"primary='{primary}' named in HERMES.md")


def _smoke_wrapper_ready(_state: BootstrapState, io: InstallIO) -> tuple[bool, str]:
    wrapper = _wrapper_bin()
    if not wrapper.exists():
        return (False, f"wrapper missing at {wrapper}")
    try:
        result = io.run(  # nosec B603 — known-safe argv
            [str(wrapper), "--hal0-ready"],
            check=False,
            capture_output=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return (False, f"wrapper exec: {exc}")
    return (result.returncode == 0, f"--hal0-ready rc={result.returncode}")


#: `hermes doctor`'s issue list is advisory here (#2951). Upstream exits 1
#: whenever it lists anything, and what it lists is its view of a standalone
#: install, which no hal0 box matches: no provider key in Hermes' `.env` (hal0
#: keeps keys in its vault and serves models through its own gateway), optional
#: tools without their own keys, hal0's terminal-off sentinel as an unknown
#: backend, no `~/.local/bin/hermes` (hal0's entry point is
#: /usr/local/bin/hermes), npm audit findings in upstream's own workspaces.
#: hal0's own doctor rows cover what the operator can act on. So the probe
#: checks that `hermes doctor` runs and reports, and records the issues in its
#: detail; a crash, a timeout, an unreadable summary or any other exit code
#: still fails it.
#: One numbered entry of `hermes doctor`'s closing "Found N issue(s)" list
#: (doctor.py `_print_summary`).
_HERMES_DOCTOR_ISSUE_RE = re.compile(r"^\s*\d+\.\s+(?P<issue>\S.*?)\s*$")


def _hermes_doctor_issues(stdout: str) -> list[str] | None:
    """The issues `hermes doctor` listed in its summary, or None when it printed none.

    At the v0.23.3 pin `hermes doctor` exits 1 exactly when that list is
    non-empty (doctor.py `run_doctor`, :176-200). None means the summary is missing,
    unrecognised, or holds a different number of entries than its own count,
    which the caller treats as a failure.
    """
    # Hermes colours its output only on a TTY; strip SGR codes in case that changes.
    lines = re.sub(r"\x1b\[[0-9;]*m", "", stdout).splitlines()
    # The summary prints last; a check's own output could echo its header.
    for i in range(len(lines) - 1, -1, -1):
        header = re.search(r"Found (\d+) issue\(s\) to address:", lines[i])
        if header is None:
            continue
        issues = []
        for entry in lines[i + 1 :]:
            match = _HERMES_DOCTOR_ISSUE_RE.match(entry)
            if match:
                issues.append(match.group("issue"))
            elif issues and entry.strip():
                break
        return issues if issues and len(issues) == int(header.group(1)) else None
    return None


def _smoke_hermes_doctor(_state: BootstrapState, io: InstallIO) -> tuple[bool, str]:
    venv_hermes = _venv_python(Path(_state.venv)).parent / "hermes"
    if not venv_hermes.exists():
        return (False, f"hermes binary missing at {venv_hermes}")
    # Never cold-loads a slot: at the v0.23.3 pin plain `hermes doctor` only GETs
    # .../models; real model calls need `--live` (hermes_cli/doctor_live.py
    # maybe_run_live_checks, doctor.py :196-198), which this never passes.
    try:
        result = io.run(  # nosec B603 — known-safe argv
            [str(venv_hermes), "doctor"],
            check=False,
            capture_output=True,
            timeout=30,
            text=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return (False, f"hermes doctor: {exc}")
    if result.returncode == 0:
        return (True, "rc=0")
    if result.returncode != 1:
        return (False, f"rc={result.returncode}")
    issues = _hermes_doctor_issues(result.stdout or "")
    if issues is None:
        return (False, "rc=1 (no issue list in its output)")
    return (True, f"rc=1, {len(issues)} advisory issue(s): " + "; ".join(issues))


#: Probes that send a chat request to ``model.default``. Gated behind
#: :func:`_chat_model_ready` so an install-time smoke run (no model has ever
#: been loaded yet) reports `skipped`, not a timeout, and so a repair never
#: cold-loads the chat model's slot to test it.
#: memory_roundtrip does NOT belong here — it exercises the MCP
#: memory_add/memory_search tools directly and has no chat dependency
#: whatsoever (#1831); gating it behind the chat anchor over-skipped it even
#: when memory itself was fully working. It has its own gate on the memory
#: engine's model (:data:`_MEMORY_MODEL_PROBES`).
_MODEL_DEPENDENT_PROBES = frozenset({"chat_completions"})

#: Probes that only READ the anchor's advertised window, gated behind the
#: route preflight :func:`_anchor_route_ready` (#1867): with no routable anchor
#: there is no window to compare against Hermes' floor, so the honest report is
#: ``skipped``, not a manufactured verdict. Their requests are GETs on
#: ``/v1/models`` and ``/v1/models/{id}``, which never load a slot
#: (``api/routes/v1.py`` ``get_model`` / ``_aggregate_models``), so they keep
#: running on a cold slot and still catch an anchor whose window is under the
#: floor there.
_ANCHOR_ROUTE_PROBES = frozenset({"anchor_context_window"})

#: Probes whose request makes the memory engine call its own model through
#: hal0, gated behind :func:`_memory_engine_ready`.
_MEMORY_MODEL_PROBES = frozenset({"memory_roundtrip"})

#: Why each gated probe skipped — a skip is a claim (#1793), so it has to
#: state the claim that probe is actually making, not a borrowed one.
_SKIP_REASONS = {
    "chat_completions": "chat model not loaded",
    "anchor_context_window": "no routable anchor to measure a window on",
    "memory_roundtrip": "memory engine's model not loaded",
}


def _chat_model_ready(
    state: BootstrapState,
    io: InstallIO,
    slot_list: Callable[[], SlotListAnswer] | None = None,
    slot_detail: Callable[[str], SlotDetailAnswer] | None = None,
) -> tuple[bool, str]:
    """Cheap preflight: is a chat-capable model actually routable right now?

    Reads ``model.default`` AND ``model.base_url`` from config.yaml — the two
    fields :func:`_smoke_chat_completions` dispatches with — and asks about
    *that endpoint*, instead of paying a full chat-completion round trip just
    to find out nothing is loaded.

    **Through hal0's gateway** (``model.base_url`` empty or hal0's own
    ``/v1``, the shipped live-resolve wiring) the probe runs only when the slot
    that serves ``model.default`` is already loaded and has no pending config
    change a load would restart it for, per hal0-api's slot list and that
    slot's detail (:func:`_slot_cold_load_guard`; ``slot_list`` and
    ``slot_detail`` are the phase's shared reads, else ``io.fetch_slot_list``
    and ``io.fetch_slot_detail``). The gateway answers a model's routability
    even when its slot is cold, and the chat request then LOADS that slot: a
    repair that cold-loaded a large agent model this way saturated the host
    for minutes and the agent's systemd watchdog killed it. So a cold slot
    skips, and so does every case where the slot list cannot answer
    (hal0-api unreachable, non-2xx, unreadable, the id not pinned to one
    slot). This is a deliberate exception to the "skip only on affirmative
    evidence" rule below: the only other way to find out is the cold load.

    **Against a slot's own llama-server** (``HAL0_HERMES_LIVE_RESOLVE=0``)
    nothing loads on request, so the route probe (``io.fetch_model_route_ready``)
    decides, under the two rules learned from #1831:

    * **Ask the endpoint the probe will use.** Consulting the hal0 gateway's
      catalog is answering a routability question with a discovery answer.
      Under ``HAL0_HERMES_LIVE_RESOLVE=0`` the probe POSTs straight at a chat
      slot's llama-server using that slot's raw physical model id, which the
      gateway catalog suppresses in favour of the slot's alias row and whose
      by-id route only resolves ``hal0/*`` virtuals — a guaranteed 404 for a
      route that works.
    * **Skip only on affirmative evidence.** ``fetch_model_route_ready``
      returns ``None`` when the endpoint's answer settles nothing; then the
      probe RUNS and reports what really happens. A skip is a claim ("no
      chat model exists yet", #1793) and must be earned, because a wrong
      skip is invisible — it reads as a clean install.

    Never raises: any config/parse/probe problem resolves to a decision plus
    the reason behind it.
    """
    wiring = _read_model_wiring(state)
    if isinstance(wiring, str):
        return False, wiring
    model_name, base_url = wiring
    if _is_gateway_base_url(base_url):
        ready, why = _slot_cold_load_guard(
            model_name, _read_slot_list(io, slot_list), _slot_detail_reader(io, slot_detail)
        )
        return ready, (f"ready ({why})" if ready else why)
    return _route_preflight(model_name, base_url, io)


def _anchor_route_ready(state: BootstrapState, io: InstallIO) -> tuple[bool, str]:
    """Route preflight for the anchor-window probe (#1867): is ``model.default`` routable?

    The anchor probe only GETs ``/v1/models`` and ``/v1/models/{id}``, which
    never load a slot, so it does NOT take the chat probe's cold-load guard: it
    keeps the #1831 route preflight on every endpoint, gateway included, and
    still runs when the serving slot is cold. That keeps a box whose anchor
    resolves under Hermes' floor failing loudly (the ct152 shape) instead of
    skipping. Never raises.
    """
    wiring = _read_model_wiring(state)
    if isinstance(wiring, str):
        return False, wiring
    model_name, base_url = wiring
    return _route_preflight(model_name, base_url, io)


def _read_model_wiring(state: BootstrapState) -> tuple[str, str] | str:
    """``(model.default, model.base_url)`` from config.yaml, or why it cannot be read."""
    import yaml  # type: ignore[import-untyped]

    config_path = Path(state.hermes_home) / "config.yaml"
    if not agent_files.lexists(config_path):
        return "config.yaml missing"
    try:
        cfg = agent_files.load_yaml(agent_files.read_untrusted_text(config_path)) or {}
    except (OSError, yaml.YAMLError) as exc:
        return f"config parse: {exc}"
    model_cfg = cfg.get("model") or {}
    model_name = model_cfg.get("default", "")
    if not model_name:
        return "model.default unset in config.yaml"
    return str(model_name), str(model_cfg.get("base_url", "") or "")


def _route_preflight(model_name: str, base_url: str, io: InstallIO) -> tuple[bool, str]:
    """The #1831 route preflight: ask ``base_url`` whether ``model_name`` routes.

    Skips only on an authoritative "no route"; an inconclusive or failed probe
    lets the probe run and report what really happens.
    """
    try:
        routable = io.fetch_model_route_ready(model_name, base_url)
    except Exception as exc:  # preflight must never raise
        # Inconclusive, not negative: let the probe report the real state.
        return True, f"route probe errored ({exc}); probing anyway"
    endpoint = base_url or f"{HAL0_API_URL}/v1"
    if routable is None:
        return True, f"'{model_name}' unverifiable at {endpoint}; probing anyway"
    if not routable:
        return False, f"'{model_name}' has no route at {endpoint}"
    return True, "ready"


def _extraction_helper_model(
    model: str, graph: Any, helper_setting: str, answer: SlotListAnswer
) -> str:
    """``hal0/<helper>`` when extraction falls back to the helper slot (#4535), else ``model``."""
    _status, rows = answer
    if not rows or getattr(graph, "extraction_slot", "memory") != "memory":
        return model
    from hal0.agents.role_slots import resolve_extraction_slot
    from hal0.memory.extraction_env import EXTRACTION_MIN_CONTEXT_TOKENS

    pick = resolve_extraction_slot(
        extraction_model=None,
        extraction_slot="memory",
        helper_setting=helper_setting,
        slots=[
            {
                "name": r.get("name"),
                "model_id": r.get("model_default") or r.get("model_id") or r.get("model"),
                "context_length": r.get("context_length") or r.get("ctx_size") or 0,
            }
            for r in rows
            if str(r.get("type") or "llm").lower() == "llm"
        ],
        min_context=EXTRACTION_MIN_CONTEXT_TOKENS,
    )
    return f"hal0/{pick.slot}"


def _read_slot_list(
    io: InstallIO, slot_list: Callable[[], SlotListAnswer] | None
) -> SlotListAnswer:
    """The slot list via ``slot_list`` (else ``io.fetch_slot_list``); a raise is no answer."""
    try:
        return (slot_list or io.fetch_slot_list)()
    except Exception:  # a preflight must never raise
        return (None, None)


def _slot_detail_reader(
    io: InstallIO, slot_detail: Callable[[str], SlotDetailAnswer] | None
) -> Callable[[str], SlotDetailAnswer]:
    """One slot's detail via ``slot_detail`` (else ``io.fetch_slot_detail``); a raise is no answer."""
    fetch = slot_detail or io.fetch_slot_detail

    def _read(name: str) -> SlotDetailAnswer:
        try:
            return fetch(name)
        except Exception:  # a preflight must never raise
            return (None, None)

    return _read


def _memory_engine_ready(
    io: InstallIO,
    slot_list: Callable[[], SlotListAnswer] | None = None,
    slot_detail: Callable[[str], SlotDetailAnswer] | None = None,
) -> tuple[bool, str]:
    """May memory_roundtrip run without making hal0 load a slot?

    Its ``memory_add`` is a Hindsight retain, and the engine extracts facts
    from it with its own LLM call to hal0's gateway as ``hal0/memory``
    (``installer/systemd/hindsight-api.service``). hal0 resolves that to the
    upstream ``[memory.graph].extraction_model`` when set, else to
    ``hal0/<extraction_slot>`` (``memory`` by default, falling back to the
    ``agent`` anchor when that slot has no model), and loads the slot if it is
    cold. So the probe runs when that call cannot reach a slot (memory off,
    the ``pgvector`` engine, which calls no model, an engine LLM pointed away
    from hal0, an upstream target) or when :func:`_slot_cold_load_guard` finds
    the slot loaded with no pending config change. Anything it cannot tell
    skips, like the chat gate.

    Never raises.
    """
    from hal0.memory.extraction_env import MEMORY_ALIAS, memory_engine_target

    try:
        memory = io.load_config().memory
        enabled = bool(memory.enabled)
        engine = str(memory.engine or "hindsight").lower()
        graph = memory.graph
    except Exception as exc:
        return False, f"could not read [memory] from hal0.toml ({exc}); {_COLD_LOAD_SKIP_UNKNOWN}"
    if not enabled:
        return True, "memory is disabled; no engine to call a model"
    if engine == "pgvector":
        return True, "the pgvector engine calls no model"
    try:
        engine_llm = io.read_memory_engine_llm() or {}
    except Exception:
        engine_llm = {}
    engine_base_url = str(engine_llm.get("base_url") or "")
    if engine_base_url and not _is_gateway_base_url(engine_base_url):
        return True, "the memory engine's LLM is not hal0's gateway"
    model = str(engine_llm.get("model") or "") or MEMORY_ALIAS
    if model == MEMORY_ALIAS:
        try:
            kind, target = memory_engine_target(graph)
        except Exception as exc:
            return False, f"could not resolve {MEMORY_ALIAS} ({exc}); {_COLD_LOAD_SKIP_UNKNOWN}"
        if kind == "upstream":
            return True, f"{MEMORY_ALIAS} routes to the upstream model {target}"
        model = target
    answer = _read_slot_list(io, slot_list)
    if model == MEMORY_ALIAS:
        model = _extraction_helper_model(
            model, graph, _read_helper_slot_setting(io.load_config), answer
        )
    ready, why = _slot_cold_load_guard(model, answer, _slot_detail_reader(io, slot_detail))
    return ready, f"{model}: {why}"


def _phase_smoke_tests(ctx: _StepCtx) -> PhaseResult:
    """Run the diagnostic probes; collect results into the checkpoint.

    ``status`` is ``warn`` (not ``ok``) when any probe genuinely fails — a
    phase that recorded failures must say so, not report a clean ``ok`` with
    the failures buried in ``details`` (#1793). It never becomes ``fail``:
    smoke_tests stays diagnostic, so the overall install still succeeds.
    A skipped probe (a gate said no, or a probe could not reach a verdict) is
    recorded under ``skipped`` and never counts as a failure, so a box whose
    model slots are simply cold reports ``ok``.

    Three gates: the chat probe and the memory round trip can make hal0 load a
    slot, so they need it already loaded (cold-load guard); the anchor-window
    probe only reads, so it keeps its route preflight. hal0-api's slot list,
    and each slot's detail, are read at most once and shared by the two
    cold-load gates.
    """
    state = ctx.state
    slot_answer: list[SlotListAnswer] = []
    detail_answers: dict[str, SlotDetailAnswer] = {}
    read_detail = _slot_detail_reader(ctx.io, None)

    def _slot_list() -> SlotListAnswer:
        if not slot_answer:
            slot_answer.append(_read_slot_list(ctx.io, None))
        return slot_answer[0]

    def _slot_detail(name: str) -> SlotDetailAnswer:
        if name not in detail_answers:
            detail_answers[name] = read_detail(name)
        return detail_answers[name]

    chat_ready, chat_reason = _chat_model_ready(state, ctx.io, _slot_list, _slot_detail)
    anchor_ready, anchor_reason = _anchor_route_ready(state, ctx.io)
    memory_ready, memory_reason = _memory_engine_ready(ctx.io, _slot_list, _slot_detail)
    probes: list[tuple[str, Callable[[BootstrapState, InstallIO], tuple[bool | None, str]]]] = [
        ("wrapper_ready", _smoke_wrapper_ready),
        ("hermes_doctor", _smoke_hermes_doctor),
        ("anchor_context_window", _smoke_anchor_context_window),
        ("chat_completions", _smoke_chat_completions),
        ("memory_roundtrip", _smoke_memory_roundtrip),
        ("admin_tools_list", _smoke_admin_tools_list),
        ("hermes_md_contains_primary", _smoke_hermes_md_contains_primary),
    ]
    results: dict[str, dict[str, Any]] = {}
    failures: list[str] = []
    skipped: list[str] = []
    for name, fn in probes:
        gate_reason = None
        if name in _MODEL_DEPENDENT_PROBES and not chat_ready:
            gate_reason = chat_reason
        elif name in _ANCHOR_ROUTE_PROBES and not anchor_ready:
            gate_reason = anchor_reason
        elif name in _MEMORY_MODEL_PROBES and not memory_ready:
            gate_reason = memory_reason
        if gate_reason is not None:
            detail = f"skipped: {_SKIP_REASONS[name]} ({gate_reason})"
            results[name] = {"passed": None, "skipped": True, "detail": detail}
            skipped.append(f"{name}: {detail}")
            continue
        try:
            passed, detail = fn(state, ctx.io)
        except Exception as exc:
            passed, detail = (False, f"{type(exc).__name__}: {exc}")
        if passed is None:
            # A probe that ran and could not reach a verdict reports SKIPPED,
            # never a pass — the roll-up must not read clean off no evidence.
            detail = f"skipped: {detail}"
            results[name] = {"passed": None, "skipped": True, "detail": detail}
            skipped.append(f"{name}: {detail}")
            continue
        results[name] = {"passed": passed, "detail": detail}
        if not passed:
            failures.append(f"{name}: {detail}")
    status = PhaseStatus.WARN if failures else PhaseStatus.OK
    return PhaseResult(
        status=status,
        details={"results": results, "failures": failures, "skipped": skipped},
    )


# ── Phase L: self_report ────────────────────────────────────────────────────
#
# Final summary memory item under private:<agent_id> — first thing
# the agent recalls on next session start. Includes the smoke-test
# rollup so a degraded install surfaces in chat.


def _phase_self_report(ctx: _StepCtx) -> PhaseResult:
    """Write a bootstrap-completion summary into the agent's private namespace.

    RELOCATE(brain-lane) — LANDED: no longer in ``_INSTALL_STEPS``. Called
    LAST from the hal0-api boot lifespan's terminal ``_boot_brain_lane``
    phase. ``ctx.output_of("smoke_tests")`` has no lifespan analogue — the
    boot phase substitutes a ``{"failures": [...]}`` shape derived from
    ``app.state.boot_report`` (boot-phase failures, not real smoke-test
    results; see ``_boot_brain_lane``'s docstring).

    Failure of the memory write is non-fatal — same posture as
    namespace_register (#243): the memory layer being unavailable
    shouldn't fail bootstrap.
    """
    state = ctx.state
    smoke = ctx.output_of("smoke_tests")
    smoke_failures = smoke.get("failures") or []
    primary_alias = ""
    config_path = Path(state.hermes_home) / "config.yaml"
    if agent_files.lexists(config_path):
        try:
            cfg = agent_files.load_yaml(agent_files.read_untrusted_text(config_path)) or {}
            primary_alias = (cfg.get("model") or {}).get("default", "")
        except (OSError, Exception):
            pass

    text = (
        f"Hermes-Agent bootstrap completed. Pinned to "
        f"hermes-agent {_hermes_version_pin()} on hal0 {_hal0_version_string()}. "
        f"Primary model: {primary_alias or 'unwired'}. "
        f"Smoke failures: {len(smoke_failures)}."
    )
    add = ctx.io.mcp_memory_call(
        "tools/call",
        {
            "name": "memory_add",
            "arguments": {
                "text": text,
                "tags": ["bootstrap", "self-report"],
                "dataset": f"private:{state.agent_id}",
                "metadata": {
                    "bootstrap_version": 1,
                    "smoke_failures": smoke_failures,
                    "completed_at": _utcnow(),
                },
            },
        },
        agent_id=state.agent_id,
        private=True,
    )
    if not add["ok"]:
        return PhaseResult(
            status=PhaseStatus.OK,
            details={"published": False, "warning": add["error"]},
        )
    summary_id = None
    if isinstance(add["result"], dict):
        summary_id = add["result"].get("id")
    return PhaseResult(status=PhaseStatus.OK, details={"published": True, "summary_id": summary_id})


# ── Phase: install_artifacts (issue #432) ────────────────────────────────────
#
# Writes the two manager install artifacts the provision pipeline used to
# leak (seed TOML, driver env file). Runs before the phases that read the
# seed/allowlist (mcp_wire) so a single bootstrap converges. Idempotent;
# ``--repair`` rewrites every artifact.


def _seed_payload(state: BootstrapState) -> dict[str, Any]:
    """Build the ``[agent]`` seed block, mirroring AgentManager._write_seed.

    Shape matches ``hal0.agents.manager.AgentManager._write_seed`` so the
    manager's ``_read_record`` parses an identical layout regardless of which
    install path wrote the file.
    """
    return {
        "agent": {
            "name": "hermes",
            "installed_at": datetime.datetime.now(tz=datetime.UTC).isoformat(),
            # Track-latest by design. No version pin.
            "version_pin": False,
        },
        "data_dir": str(Path("/var/lib/hal0/agents/hermes")),
    }


# Builtin MCP servers every hermes install must be able to reach — the
# [mcp.servers.<name>] seed-TOML counterpart of _default_mcp_servers()'s two
# entries (that one shapes config.yaml; this one shapes AgentMCPClient's
# policy file). `url` is deliberately omitted: MCPServerConfig.url is
# required only for non-builtin servers (schema.py url_required_for_external)
# — hal0 already knows where its own /mcp/admin + /mcp/memory mounts live.
_BUILTIN_MCP_SERVER_NAMES: tuple[str, ...] = ("hal0-admin", "hal0-memory")


def _builtin_mcp_seed_servers() -> dict[str, dict[str, Any]]:
    """The ``[mcp.servers.hal0-admin]`` / ``[mcp.servers.hal0-memory]`` blocks
    the seed TOML needs so two things work:

    * :meth:`hal0.agents.mcp_client.AgentMCPClient.token_for` can resolve a
      bearer for in-platform callers — it reads ``auth.kind``/``auth.env``
      straight off this file.
    * :func:`_phase_mcp_wire`'s allow-list gate (ADR-0013) doesn't filter the
      builtins out. ``_load_agent_allowlist`` treats a present-but-empty
      ``[mcp.servers]`` table as "nothing is allowed" (not "no restriction" —
      that reading only applies when the whole seed file is absent), and the
      seed TOML always exists once install_artifacts has run once. Without
      this, every mcp_wire probe silently reports both builtins
      ``skipped_by_allowlist`` forever, so the live handshake that would
      catch a broken/missing bearer never runs — the exact silent-401 class
      the ``doctor`` MCP check now guards against.

    ``auth`` is attached only when a box service key is currently resolvable
    (mirrors ``_build_config_overlay``'s bearer resolution): on a keyless/dev
    box the entries still register (so mcp_wire can probe them tokenless) but
    carry no auth block, matching ``AgentAuthConfig``'s ``kind="none"``
    default — no failure, just tokenless, same as every other auth-optional
    site in this module.
    """
    from hal0.service_identity import service_key

    bearer = service_key(prefer="admin")
    block: dict[str, Any] = {"builtin": True, "enabled": True}
    if bearer:
        block = {**block, "auth": {"kind": "bearer-from-env", "env": "HAL0_MCP_TOKEN"}}
    return {name: dict(block) for name in _BUILTIN_MCP_SERVER_NAMES}


def _write_seed_toml(state: BootstrapState, *, repair: bool) -> tuple[Path, bool]:
    """Write/merge the manager seed at :data:`INSTALL_SEED_PATH`.

    The seed file doubles as the MCP allow-list (``[mcp.servers.*]``), so we
    deep-merge: refresh ``[agent]`` + ``data_dir`` + the two builtin
    ``[mcp.servers.*]`` blocks (:func:`_builtin_mcp_seed_servers`) while
    preserving any operator-added server blocks. Returns ``(path, wrote)`` —
    ``wrote`` is ``False`` when an existing ``[agent]`` block already carried
    an ``installed_at`` and ``repair`` is off (idempotent no-op on re-run).
    """
    import tomllib

    import tomli_w

    path = INSTALL_SEED_PATH
    existing: dict[str, Any] = {}
    if path.exists():
        try:
            existing = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            existing = {}

    has_seed = bool((existing.get("agent") or {}).get("installed_at"))
    if has_seed and not repair:
        return path, False

    payload = _seed_payload(state)
    merged = dict(existing)
    merged["agent"] = payload["agent"]
    merged["data_dir"] = payload["data_dir"]

    # Refresh (never remove) the two builtin [mcp.servers.*] blocks — merge at
    # the per-server level so any operator-added server (e.g.
    # [mcp.servers.custom]) survives untouched.
    mcp_block = dict(existing.get("mcp") or {})
    servers_block = dict(mcp_block.get("servers") or {})
    servers_block.update(_builtin_mcp_seed_servers())
    mcp_block["servers"] = servers_block
    merged["mcp"] = mcp_block

    write_seed_toml_body(tomli_w.dumps(merged))
    return path, True


def write_seed_toml_body(body: str) -> None:
    """Write a complete seed TOML body to :data:`INSTALL_SEED_PATH`, privilege-aware.

    The seed lives in root:root ``/etc/hal0/agents`` (``install/perms.py``), so
    an unprivileged caller (hal0-api, the dropped provisioner) delegates the
    write to the ``hal0-agentenv write-seed-toml`` seam, which builds the path
    from the validated agent name. Callers read-merge first: the file is 0644
    world-readable. Raises ``OSError`` / ``subprocess.CalledProcessError`` on
    failure.
    """
    path = INSTALL_SEED_PATH
    if os.geteuid() == 0:
        # /etc/hal0 is hal0-owned, so agents/ must really be root's (#2975).
        nofollow.write_file(path, body, mode=0o644, owner=(0, 0), require_trusted_dir=True)
    else:
        _privileged_env_write("write-seed-toml", body)


#: Hosts Hermes must always reach directly, never through an environment proxy:
#: hal0's own API/MCP endpoints (:data:`HAL0_API_URL`) and the usual spellings
#: of a local MCP server (#2330).
_NO_PROXY_BASE = ("localhost", "127.0.0.1", "::1")

#: One ``NO_PROXY`` entry the driver env will write: a host name (optionally
#: with a leading dot or ``*.``), an IPv4/IPv6 address (bracketed or not), a
#: CIDR, an optional ``:port``, or ``*``. Nothing that can quote, comment,
#: assign or break a line in a systemd ``EnvironmentFile``.
_NO_PROXY_ENTRY_RE = re.compile(r"[A-Za-z0-9._:/\[\]*-]+")


def _split_no_proxy(value: str | None) -> list[str]:
    return [part.strip() for part in (value or "").split(",") if part.strip()]


def _no_proxy_in_env_file(body: str | None) -> list[str]:
    """``NO_PROXY`` then ``no_proxy`` entries assigned in an env-file body.

    Accepts the shell spellings an operator may use in ``api.env``: an
    ``export`` prefix and a value wrapped in matching single or double
    quotes, which would otherwise end up inside the first and last entries.
    """
    out: list[str] = []
    for line in (body or "").splitlines():
        key, sep, value = line.partition("=")
        key = key.strip()
        if key.startswith("export ") or key.startswith("export\t"):
            key = key[len("export") :].strip()
        if not sep or key not in ("NO_PROXY", "no_proxy"):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out += _split_no_proxy(value)
    return out


def _no_proxy_env_lines(body: str | None) -> list[str]:
    """The verbatim ``NO_PROXY``/``no_proxy`` lines of an env-file body.

    Only this renderer writes the file, and it writes both spellings as plain
    ``KEY=value`` lines, so a raw prefix match is enough — no shell spellings
    to unfold here. Used to carry the previous policy forward verbatim when a
    render cannot verify the required host set (#2534 review), never to
    compute a new one.
    """
    return [
        line
        for line in (body or "").splitlines()
        if line.split("=", 1)[0] in ("NO_PROXY", "no_proxy")
    ]


def _driver_env_no_proxy(exposed: list[str] | None = None) -> str | None:
    """The ``NO_PROXY`` value for the driver env (#2330).

    Hermes's MCP client is an ``httpx.AsyncClient`` with the default
    ``trust_env=True``: with ``HTTP_PROXY`` set it sends a loopback MCP url,
    and the record's ``[secrets]`` headers, to the proxy in clear text unless
    ``NO_PROXY`` names the host. This file is an ``EnvironmentFile=`` of the
    unit, so its value replaces whatever the unit inherits; the result
    therefore keeps the operator's entries first and appends
    :data:`_NO_PROXY_BASE` plus every loopback host an exposed record uses.
    Operator entries come from this process's environment and hal0-api's
    ``api.env`` (readable by the hal0 user, so a run from a shell without
    them still keeps them). The file being replaced is *not* a source
    (#2534): folding its previous value back in made every entry permanent
    for root renders, so an entry the operator removed from api.env stayed
    in the service's ``NO_PROXY`` forever.

    ``exposed`` is the loopback host list the caller already looked up (the
    MCP join passes the set it is about to record, so a second lookup can't
    fail and leave the recorded set unwritten); ``None`` looks it up here.
    Returns ``None`` when that lookup failed and the caller supplied no list:
    the required-host set is then unknown, and the caller decides whether a
    reduced value is safe to commit (a rewrite here keeps the previous
    policy verbatim instead).
    """
    from hal0.config import paths as _cfg_paths

    operator: list[str] = []
    for name in ("NO_PROXY", "no_proxy"):
        operator += _split_no_proxy(os.environ.get(name))
    api_env: str | None = None
    with contextlib.suppress(OSError):
        api_env = _cfg_paths.api_env().read_text(encoding="utf-8")
    operator += _no_proxy_in_env_file(api_env)
    if exposed is None:
        try:
            from hal0.mcp.installed import exposed_loopback_hosts

            exposed = exposed_loopback_hosts()
        except Exception as exc:
            log.warning("hermes_provision.driver_env_mcp_hosts_failed", error=str(exc))
            # Signalled, not degraded to an empty list: a recomputed value here
            # could drop the exclusions surviving local connections still need
            # (#2534 review). The caller keeps the previous policy or fails
            # closed — a reduced value is never committed sight-unseen.
            return None
    # Only host, IP, CIDR, `*` and leading-dot entries reach the file: the
    # value lands unquoted in a systemd EnvironmentFile, where a stray quote
    # (say from a malformed api.env line) would swallow the lines after it.
    operator = [e for e in operator if _NO_PROXY_ENTRY_RE.fullmatch(e)]
    exposed = [e for e in exposed if _NO_PROXY_ENTRY_RE.fullmatch(e)]
    # urllib and requests honour `*` (bypass every proxy) only as the whole
    # value, so an operator's `*` is written alone, as the #2371 wrappers do.
    if "*" in operator:
        return "*"
    return ",".join(dict.fromkeys([*operator, *_NO_PROXY_BASE, *exposed]))


class DriverEnvPolicyUnknown(RuntimeError):
    """Raised when a driver env render cannot determine the required
    ``NO_PROXY`` host set and no previous policy is readable to keep.

    Committing a policy without the exposed hosts could route a surviving
    local MCP connection's traffic — including its ``[secrets]`` headers —
    through an environment proxy (#2330), and treating the render as a no-op
    would strand a credential refresh behind a false success (#2602 review).
    Failing closed makes the refresh visible and retryable.
    """


def _write_driver_env(
    state: BootstrapState | None = None,
    *,
    env_path: Path | None = None,
    no_proxy_hosts: list[str] | None = None,
) -> tuple[Path, bool]:
    """Write the driver env file at :data:`DRIVER_ENV_PATH`.

    The one writer of this file (#2372): the dashboard/API install path
    (``HermesDriver.install``) and the OAuth routes reach it through
    :func:`refresh_driver_env`. The systemd unit's
    ``EnvironmentFile=-/etc/hal0/agents/%i.env`` sources this into the
    ``hal0-agent@hermes`` process env on every start — the hal0 API URL, the
    MCP endpoint URLs, and (when a box service key is resolvable)
    ``HAL0_MCP_TOKEN``, the bearer :class:`hal0.agents.mcp_client.AgentMCPClient`
    resolves for in-platform MCP callers via ``auth.env`` in the seed TOML
    (:func:`_builtin_mcp_seed_servers`). Content is deterministic, so a
    hash-equal file is left untouched — a rotated key naturally changes the
    content and is picked up on the next bootstrap/``--repair`` run, same
    posture as the config.yaml bearer (:func:`_build_config_overlay`).

    Also appends one ``HAL0_OAUTH_<PROVIDER>_TOKEN`` line per skill the
    operator has connected via ``hal0 oauth`` / the dashboard's Connections
    page (study 3.3) — :func:`hal0.oauth.store.driver_env_lines` is the one
    owner of that env-var shape; this function only appends what it
    returns. Same restart caveat as the MCP token: a running agent picks up
    a newly connected/rotated OAuth token on its next restart, not live.

    Ends with ``NO_PROXY``/``no_proxy`` (:func:`_driver_env_no_proxy`, #2330)
    so Hermes's MCP client never sends a loopback server's header values to
    an environment proxy. :func:`hal0.mcp.hermes_join.sync_exposure` calls
    :func:`refresh_driver_env` when the exposed loopback hosts change.

    ``state`` is accepted for call-site symmetry with the other bootstrap
    phase functions but unused — every value below comes from module
    constants, ``service_identity``, or the secrets store. Optional so
    :func:`refresh_driver_env` can call this outside the bootstrap
    pipeline (e.g. right after an OAuth token is stored).

    Once this file can carry a live secret, its mode always lands ``0600``
    (root:root — read by pid1 as the unit's EnvironmentFile, never by the
    unprivileged hal0 user directly; see :func:`_build_hermes_env` in
    ``cli/agent_shim.py``, which forwards ``os.environ`` rather than
    re-reading the file). Auth OFF (no resolvable key) still writes the file
    — just without the token line — so a keyless/dev box never fails here.
    Returns ``(path, wrote)``.

    The whole file is regenerated on every call, so it is not an operator
    override location (#2373). Its header says so and names the systemd
    drop-in (``systemctl edit hal0-agent@hermes``), the same place
    ``installer/systemd/hal0-agent@hermes.service.d/10-hal0.conf`` points
    operators to. A key this file sets cannot be overridden by ``Environment=``
    there (systemd ranks ``EnvironmentFile=`` higher), so the header also names
    a later, operator-owned ``EnvironmentFile=`` for those keys.

    ``env_path`` is for a ``$HAL0_HOME`` dev/test sandbox, where the driver's
    ``_env_file_path()`` is not ``/etc/hal0/agents/hermes.env``. The
    hal0-agentenv seam only writes the real ``/etc`` path, so a caller-supplied
    path is a user-owned tree: it is written directly (same renderer, same
    atomic write, same 0600), never through the seam and never chowned.
    """
    from hal0.oauth.store import driver_env_lines
    from hal0.service_identity import service_key

    api_base = HAL0_API_URL.rstrip("/")
    lines = [
        *DRIVER_ENV_HEADER,
        f"HAL0_API_URL={api_base}",
        f"HAL0_MCP_ADMIN_URL={api_base}/mcp/admin",
        f"HAL0_MCP_MEMORY_URL={api_base}/mcp/memory",
    ]
    token = service_key(prefer="admin")
    if token:
        lines.append(f"HAL0_MCP_TOKEN={token}")
    lines.extend(driver_env_lines())
    sandboxed = env_path is not None
    path = env_path if env_path is not None else DRIVER_ENV_PATH
    # The seam can only reach the real /etc path; a sandbox is ours to write.
    direct = sandboxed or os.geteuid() == 0
    existing: str | None = None
    if direct:
        # Root reads by descriptor too (#2975 review): a pathname read follows
        # an agents/ the hal0 account swapped for a link to its renamed
        # original, finds identical content and reports a converged no-op.
        # An unsafe path raises; anything else just forces a rewrite.
        try:
            existing = nofollow.read_text(path, require_trusted_dir=not sandboxed)
        except nofollow.UnsafePathError:
            raise
        except (OSError, UnicodeDecodeError):
            existing = None
    elif path.exists():
        # Only for the no-op check below — not an operator NO_PROXY source
        # (#2534): folding the file's own value back in made every entry
        # permanent for root renders. Unreadable when unprivileged (0600
        # root:root), which just forces a rewrite through the seam.
        with contextlib.suppress(OSError):
            existing = path.read_text(encoding="utf-8")
    # #2330: keep loopback MCP traffic, and its header values, off any proxy.
    # When discovery failed and the caller gave no host list, a recomputed
    # value could drop exclusions surviving local connections still need, so
    # the previous policy is kept verbatim; the next render with healthy
    # discovery prunes it normally (#2534). With no readable previous policy
    # there is nothing safe to write: installed MCP records can predate the
    # file, and skipping the render would strand an already-rendered token
    # rotation behind a fake no-op — fail closed instead and let the caller
    # retry once discovery heals (#2602 review).
    no_proxy = _driver_env_no_proxy(no_proxy_hosts)
    if no_proxy is None:
        prev = _no_proxy_env_lines(existing)
        if prev:
            lines += prev
        else:
            log.warning(
                "hermes_provision.driver_env_policy_unknown",
                path=str(path),
            )
            raise DriverEnvPolicyUnknown(
                "MCP host discovery failed and no previous NO_PROXY policy is "
                "readable; the driver env is left unchanged — retry once host "
                "discovery works"
            )
    else:
        lines += [f"NO_PROXY={no_proxy}", f"no_proxy={no_proxy}"]
    body = "\n".join(lines) + "\n"
    if existing is not None or (not direct and path.exists()):
        unchanged = existing == body
        if unchanged:
            # Re-tighten perms even on a no-op content match — self-heals a
            # file written 0644 by an older build now that it may carry a
            # secret.
            #
            # Both privilege levels must heal here (issue #1876). Provisioning
            # normally runs as `hal0`, NOT root (§7.4 F.7), so a root-only
            # chmod healed exactly nothing on the population that needs it:
            # an UPGRADED box hits `unchanged=True` on every reprovision and
            # returned early with the stale 0644 intact, while a fresh install
            # always takes the content-changing branch below (which pins 0600)
            # and so looked fine. Unprivileged we cannot chmod a root:root
            # file, so we re-drive the same `write-driver-env` seam verb with
            # byte-identical content — the seam writes atomically (tmp + mv)
            # and pins 0600 root:root, so the mode converges with no window in
            # which the unit's EnvironmentFile is missing or partial.
            #
            # Reusing the existing verb rather than adding a `tighten-*` one is
            # deliberate: it needs no new sudoers surface and it works against
            # the hal0-agentenv wrapper already deployed on the old boxes that
            # carry this defect.
            if direct:
                # An UnsafePathError propagates: a refused path is not converged.
                try:
                    nofollow.chmod(path, 0o600)
                except nofollow.UnsafePathError:
                    raise
                except OSError:
                    pass
                return path, False
            try:
                mode = path.stat().st_mode & 0o777
            except OSError:
                mode = None
            if mode == 0o600:
                return path, False
            log.info(
                "hermes_provision.driver_env_perms_tightening",
                path=str(path),
                mode=None if mode is None else f"{mode:04o}",
            )
            _privileged_env_write("write-driver-env", body)
            return path, False
    if direct:
        # The body can carry a live secret: 0600 before the first byte. A root
        # write lands only in a root-owned agents/ (#2975: /etc/hal0 is
        # hal0-owned, so the hal0 account could swap agents/ for a link).
        nofollow.write_file(
            path,
            body,
            mode=0o600,
            owner=None if sandboxed else (0, 0),
            require_trusted_dir=not sandboxed,
        )
    else:
        # Driver env lives in root:root /etc/hal0/agents — delegate the write
        # to the seam (it builds the path from the validated agent name and
        # pins 0600 — see installer/wrappers/hal0-agentenv `write-driver-env`).
        _privileged_env_write("write-driver-env", body)
    return path, True


def refresh_driver_env(
    *, env_path: Path | None = None, no_proxy_hosts: list[str] | None = None
) -> tuple[Path, bool]:
    """Public entry point: re-render :data:`DRIVER_ENV_PATH` on its own.

    For callers outside the bootstrap phase pipeline that need the driver
    env to reflect a change right now — today, ``hal0.api.routes.oauth``
    after a skill's OAuth token is connected/disconnected — without paying
    for (or risking a side effect from) the full provision run. Idempotent
    and side-effect-scoped like :func:`_write_driver_env` itself, which does
    all the actual work; this just supplies the unused ``state`` argument.
    ``env_path`` is forwarded as-is (see :func:`_write_driver_env`).
    ``no_proxy_hosts`` pins the exposed loopback hosts written to
    ``NO_PROXY`` (see :func:`_driver_env_no_proxy`).
    """
    return _write_driver_env(env_path=env_path, no_proxy_hosts=no_proxy_hosts)


def _phase_install_artifacts(ctx: _StepCtx) -> PhaseResult:
    """Write the seed TOML and driver env file (issue #432).

    These artifacts were previously only written by
    ``AgentManager.install``; the ``hal0 agent reprovision hermes`` path skipped
    them entirely, leaving the manager reporting ``broken``. Idempotent +
    ``--repair``-aware (mirrors persona_seed).

    Sandbox guard (mirrors gateway_secrets_wire): under pytest, refuse to
    write the seed/env when they still point at the real ``/etc/`` tree.
    A test that genuinely exercises these writes monkeypatches
    INSTALL_SEED_PATH / DRIVER_ENV_PATH to tmp_path.
    """
    state = ctx.state
    repair = ctx.repair

    under_pytest = bool(os.environ.get("PYTEST_CURRENT_TEST"))
    if under_pytest and (
        str(INSTALL_SEED_PATH).startswith("/etc/") or str(DRIVER_ENV_PATH).startswith("/etc/")
    ):
        return PhaseResult(
            status=PhaseStatus.SKIP,
            reason=(
                "running under pytest with un-sandboxed /etc seed/env paths "
                "— refusing to write the real /etc/hal0 tree; monkeypatch "
                "INSTALL_SEED_PATH/DRIVER_ENV_PATH to tmp in the test fixture"
            ),
            details={
                "seed_path": str(INSTALL_SEED_PATH),
                "env_path": str(DRIVER_ENV_PATH),
            },
        )

    # ── root:root artifacts via the hal0-agentenv seam (§7.4 privilege split) ─
    # seed TOML + driver env live in root-owned /etc/hal0/agents. Both writers
    # are euid-aware: root writes directly (re-pinning root:root), a hal0-run
    # provisioner delegates the write to `sudo -n hal0-agentenv`.
    seed_path, seed_wrote = _write_seed_toml(state, repair=repair)
    try:
        env_path, env_wrote = _write_driver_env(state)
    except nofollow.UnsafePathError as exc:
        # A swapped /etc/hal0/agents (#2975): refuse, and say so, rather than
        # report a driver env that never converged.
        log.warning("hermes_provision.install_artifacts_unsafe_path", error=str(exc))
        return PhaseResult(
            status=PhaseStatus.FAIL,
            reason=(
                f"driver env not written: {exc} — restore a root-owned "
                "/etc/hal0/agents (`sudo hal0 doctor perms --fix`), then rerun "
                "`hal0 agent bootstrap hermes --repair`"
            ),
            details={"seed_path": str(seed_path), "seed_wrote": seed_wrote},
        )
    except DriverEnvPolicyUnknown as exc:
        # Fail the step, not the pipeline with a raw traceback: the reason is
        # actionable and a rerun converges once the registry is readable
        # (#2602 review). The seed write above is unaffected.
        log.warning("hermes_provision.install_artifacts_policy_unknown", error=str(exc))
        return PhaseResult(
            status=PhaseStatus.FAIL,
            reason=(
                f"driver env not written: {exc} — fix the MCP registry, then "
                "rerun `hal0 agent reprovision hermes --repair`"
            ),
            details={
                "seed_path": str(seed_path),
                "seed_wrote": seed_wrote,
            },
        )

    return PhaseResult(
        status=PhaseStatus.OK,
        details={
            "seed_path": str(seed_path),
            "seed_wrote": seed_wrote,
            "env_path": str(env_path),
            "env_wrote": env_wrote,
        },
    )


# ── Linear convergent installer ──────────────────────────────────────────────
#
# The resumable-checkpoint pipeline (PHASES / Phase / PhaseContext / run /
# provision.json) was replaced by ONE linear pass: :func:`install_hermes`. Each
# step converges its slice of host state and reports whether it changed anything,
# so re-running is cheap and a second run over an already-provisioned box mutates
# nothing (the convergence contract). Idempotency comes from every write being a
# converging write (``hermes config set`` re-applies the same value; file writes
# hash-skip), not from stored checkpoints.
#
# RELOCATE(brain-lane) — LANDED: the brain/persona/memory-identity steps
# (persona_seed, namespace_register, brain_profile_seed, brain_profile_mcp_wire,
# self_report) no longer run as part of this linear pipeline. They moved into
# the hal0-api boot lifespan (src/hal0/api/__init__.py: _boot_seeds folds in
# persona_seed + brain_profile_mcp_wire; the new terminal _boot_brain_lane phase
# runs namespace_register, brain_profile_seed, self_report) so they execute on
# every API boot (fresh/update/dev) instead of once at install time. The step
# FUNCTIONS below stay put and reusable — the lifespan phases call them
# directly via the same InstallIO/_StepCtx injection seam the tests use, only
# swapping ``mcp_memory_call`` for a boot-safe in-process adapter (the HTTP
# loopback ``_mcp_memory_call`` below only works once uvicorn's socket is
# bound, which is never true during lifespan startup).


@dataclass(frozen=True)
class InstallIO:
    """Injectable IO seams :func:`install_hermes` touches.

    Defaults bind the real implementations, so ``InstallIO()`` is production
    behaviour; tests construct ``InstallIO(fetch_slots=fake, run=recorder, …)``
    to run hermetically and record the mutating calls a step makes.
    """

    http_get: Callable[..., int] = _http_get
    fetch_slots: Callable[[], list[dict[str, Any]]] = _fetch_slots
    fetch_model_contexts: Callable[[], dict[str, int]] = _fetch_model_contexts
    fetch_model_route_ready: Callable[[str, str], bool | None] = _fetch_model_route_ready
    fetch_slot_list: Callable[[], SlotListAnswer] = _fetch_slot_list
    fetch_slot_detail: Callable[[str], SlotDetailAnswer] = _fetch_slot_detail
    read_memory_engine_llm: Callable[[], dict[str, Any]] = _read_memory_engine_llm
    fetch_anchor_models: Callable[..., tuple[dict[str, Any] | None, list[dict[str, Any]]]] = (
        _fetch_anchor_models
    )
    probe_mcp_server: Callable[..., dict[str, Any]] = _probe_mcp_server
    probe_mcp_client: Callable[..., dict[str, Any]] = _probe_mcp_client
    mcp_memory_call: Callable[..., dict[str, Any]] = _mcp_memory_call
    ensure_release: Callable[..., Any] = _ensure_release
    read_env_probe: Callable[[], dict[str, Any]] = _read_env_probe
    load_config: Callable[[], Any] = _load_hal0_config
    run: Callable[..., Any] = subprocess.run


@dataclass(frozen=True)
class _StepCtx:
    """What one install step body sees: the resolved target, the IO seams, the
    ``--repair`` flag, and read access to the details of already-run steps.

    Replaces the old ``PhaseContext``/``PhaseIO`` pair. ``output_of(name)``
    returns an earlier step's ``details`` (empty when it hasn't run) — no
    needs-graph enforcement, because linear order makes the reads self-evident.
    """

    state: BootstrapState
    io: InstallIO = field(default_factory=InstallIO)
    repair: bool = False
    _prior: dict[str, dict[str, Any]] = field(default_factory=dict)

    def output_of(self, name: str) -> dict[str, Any]:
        got = self._prior.get(name) or {}
        return got if isinstance(got, dict) else {}


@dataclass
class InstallStep:
    """One step's outcome in an :class:`InstallReport`.

    ``changed`` is the convergence signal: ``True`` iff the step altered
    persistent host state on this run. A converged re-run leaves every
    host-mutating step ``changed=False`` — that is what the double-run
    convergence test asserts.
    """

    name: str
    status: str  # "ok" | "skip" | "fail"
    changed: bool = False
    reason: str | None = None
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class InstallReport:
    """Aggregate outcome of one :func:`install_hermes` pass."""

    hermes_home: str
    venv: str
    agent_id: str
    repair: bool = False
    steps: list[InstallStep] = field(default_factory=list)

    def step(self, name: str) -> InstallStep | None:
        return next((s for s in self.steps if s.name == name), None)

    @property
    def failed(self) -> list[str]:
        return [s.name for s in self.steps if s.status == "fail"]

    @property
    def ok(self) -> bool:
        return not self.failed

    @property
    def mutated(self) -> list[str]:
        """Names of the host-mutating steps that changed state this run.

        The brain-lane memory/persona publishes (RELOCATE(brain-lane)) no
        longer run as install steps at all — they moved to the hal0-api boot
        lifespan — so they never appear here either way; the convergence
        contract is about the on-disk install surface.
        """
        return [s.name for s in self.steps if s.changed]

    @property
    def converged(self) -> bool:
        """True when no host-mutating step changed anything (a no-op re-run)."""
        return not self.mutated


# RELOCATE(brain-lane) — LANDED: the brain-lane steps (persona/memory
# publishes) no longer appear in ``_INSTALL_STEPS`` at all (see the module
# docstring above ``InstallIO``), so the convergence contract never sees
# their names — the ``_BRAIN_LANE_STEPS`` exemption this function used to
# consult is retired along with them.
def _step_changed(name: str, result: PhaseResult) -> bool:
    """Derive a step's convergence signal from its :class:`PhaseResult`."""
    d = result.details or {}
    if result.status != PhaseStatus.OK:
        # A failed install may still have rewritten plugin trees (#2884): the
        # mirror runs before the release build, so keep that mutation visible.
        return name == "install" and bool(d.get("changed"))
    if name == "install_artifacts":
        return bool(d.get("seed_wrote") or d.get("env_wrote"))
    return bool(d.get("changed"))


# The ordered pipeline. ``mcp_wire`` runs BEFORE ``config_write`` (was a
# cross-run checkpoint edge under the old machinery) so the render sees the live
# probe result directly. ``model_automap`` is gone — config_write already sets
# ``model.*`` + ``model_aliases.*`` (the post-bootstrap slot refresh is a runtime
# concern of ``render_live_context``). ``ownership_reconcile`` is gone (§7.4 F.7).
# RELOCATE(brain-lane) — LANDED: persona_seed, namespace_register,
# brain_profile_seed, brain_profile_mcp_wire, and self_report used to run
# here (each marked ``# RELOCATE(brain-lane):``); they now run in the
# hal0-api boot lifespan instead (see the module docstring above
# ``InstallIO``). The functions are unchanged and still directly callable
# (tests + the lifespan phases both use them) — only their membership in
# this pipeline moved.
_INSTALL_STEPS: tuple[tuple[str, Callable[[_StepCtx], PhaseResult]], ...] = (
    ("preflight", _phase_preflight),
    ("install", _phase_install),
    ("env_probe", _phase_env_probe),
    ("home_init", _phase_home_init),
    ("kanban_db_init", _phase_kanban_db_init),
    ("install_artifacts", _phase_install_artifacts),
    ("mcp_wire", _phase_mcp_wire),
    ("config_write", _phase_config_write),
    ("context_link", _phase_context_link),
    ("voice_wire", _phase_voice_wire),
    ("gateway_secrets_wire", _phase_gateway_secrets_wire),
    ("profile_api_keys", _phase_profile_api_keys),
    ("profile_mcp_wire", _phase_profile_mcp_wire),
    ("smoke_tests", _phase_smoke_tests),
)


#: Why the provisioning phases do not run as root, and what to run instead.
ROOT_PROVISION_REFUSAL = (
    "hal0 does not run the Hermes provisioning phases as root; run "
    "`sudo hal0 agent reprovision hermes`, which runs them as the service account"
)


class RootProvisioningRefused(RuntimeError):
    """:func:`install_hermes` was called with euid 0."""


def _phases_as_root() -> bool:
    """True when this process would run the phases as root. Module-level seam."""
    return os.geteuid() == 0


def install_hermes(
    *,
    repair: bool = False,
    hermes_home: Path | str = HERMES_HOME_DEFAULT,
    venv: Path | str = HERMES_VENV_DEFAULT,
    agent_id: str = "hermes",
    io: InstallIO | None = None,
    state_root: Path | None = None,
    write_report: bool = True,
    verbose: bool = False,
) -> InstallReport:
    """Provision Hermes in one linear, convergent pass.

    resolve python → pinned SDK venv → plugin trees → apply the hal0 config keys
    (``hermes config set`` + targeted deep-merge, never a wholesale config.yaml
    rewrite) → render context files → install artifacts → wire the gateway
    secrets drop-in + API key → smoke test. Each step converges its slice and
    reports whether it changed anything; a second run over an already-provisioned
    box mutates nothing (``report.converged``).

    ``repair`` re-runs every step and, as root, first reconciles ownership drift
    (:func:`reconcile_ownership_on_repair`) so a root-clobbered tree is fixed
    before the converging writes rather than re-written on top of ``root:root``.

    The injectable knobs (``hermes_home``/``venv``/``agent_id``/``io``/
    ``state_root``) carry production defaults, so ``install_hermes(repair=...)``
    is the whole public contract; tests point them at a tmp tree.

    Raises :class:`RootProvisioningRefused` with euid 0: the phases run as the
    service account only (``hal0 agent reprovision hermes`` drops to it).
    """
    if _phases_as_root():
        raise RootProvisioningRefused(ROOT_PROVISION_REFUSAL)
    io = io if io is not None else InstallIO()
    state = BootstrapState(hermes_home=str(hermes_home), venv=str(venv), agent_id=agent_id)

    # RATIFIED 2026-07-18 (inc-1 deliverable 6): `--repair` reconciles ownership
    # drift BEFORE the converging writes, so a root-clobbered HERMES_HOME/venv is
    # actually fixed — not re-written on top of root:root. No-op unless root.
    if repair:
        try:
            recon = reconcile_ownership_on_repair(enabled=os.geteuid() == 0, venv=Path(state.venv))
            if recon.reconciled and verbose:
                print(f"[repair] reconciled ownership: {', '.join(recon.reconciled)}")
        except (OSError, KeyError, subprocess.SubprocessError) as exc:
            log.warning("hermes_provision.repair_reconcile_failed", error=str(exc))

    # RATIFIED 2026-07-18 (inc-1 deliverable 5): scrub stale hal0-agent@ drop-in
    # debris (the 241/CONFIGURATION_DIRECTORY brick-loop class) BEFORE the unit is
    # (re)enabled, on every install. Root-only, convergent, best-effort.
    sweep_stale_agent_dropins_as_root()

    report = InstallReport(
        hermes_home=state.hermes_home, venv=state.venv, agent_id=agent_id, repair=repair
    )
    prior: dict[str, dict[str, Any]] = {}
    for name, fn in _INSTALL_STEPS:
        if verbose:
            print(f"[run ] {name}")
        ctx = _StepCtx(state=state, io=io, repair=repair, _prior=prior)
        result = fn(ctx)
        prior[name] = result.details
        step = InstallStep(
            name=name,
            status=result.status.value,
            changed=_step_changed(name, result),
            reason=result.reason,
            details=result.details,
        )
        report.steps.append(step)
        if verbose and result.reason:
            print(f"       {result.status.value}: {result.reason}")

    if write_report:
        try:
            _write_run_report(report, state_root)
        except OSError as exc:
            log.warning("hermes_provision.run_report_write_failed", error=str(exc))
    return report


def _write_run_report(report: InstallReport, state_root: Path | None) -> None:
    """Persist a flat last-run report for ``hal0 agent status`` to render.

    This is NOT a resumable checkpoint (the linear installer has none) — just a
    snapshot of the most recent run keyed by step name, so ``agent status`` /
    ``agent log`` keep working without the retired provision.json machinery.
    """
    root = state_root if state_root is not None else _DEFAULT_STATE_ROOT
    root.mkdir(parents=True, exist_ok=True)
    now = _utcnow()

    def _phase_entry(s: InstallStep) -> dict[str, Any]:
        # `failure_count` is derived generically from `details["failures"]`
        # (a list[str]) so any phase — not just smoke_tests — that records
        # non-fatal failures surfaces a count `hal0 agent status` can render
        # as its own column instead of forcing operators to parse the
        # (possibly truncated) Detail JSON blob (#1793).
        failures = s.details.get("failures") if isinstance(s.details, dict) else None
        skipped = s.details.get("skipped") if isinstance(s.details, dict) else None
        entry: dict[str, Any] = {
            "status": s.status,
            "at": now,
            "changed": s.changed,
        }
        if isinstance(failures, list) and failures:
            entry["failure_count"] = len(failures)
        if isinstance(skipped, list) and skipped:
            entry["skipped_count"] = len(skipped)
        if s.reason:
            entry["reason"] = s.reason
        if s.details:
            entry["details"] = s.details
        return entry

    data = {
        "hal0_version": _hal0_version_string(),
        "hermes_version": _hermes_version_pin(),
        "completed_at": now if report.ok else None,
        "repair": report.repair,
        "phases": {s.name: _phase_entry(s) for s in report.steps},
    }
    # _atomic_write, not a fixed ``provision.json.tmp``: the state root is
    # service-writable and a root repair writes this report (#2903).
    _atomic_write(
        root / _STATE_FILE_NAME,
        json.dumps(data, indent=2, sort_keys=True) + "\n",
        owner=state_root_owner(),
    )


#: ``details["source"]`` of an ``install`` phase a converge rewrote.
CONVERGE_REPORT_SOURCE = "hal0 update"


def record_converged_release(
    release_id: str, *, state_root: Path | None = None, changed: bool = False
) -> bool:
    """Mark the last-run report's ``install`` phase ``ok`` for a live release (#2914).

    ``hal0 update`` converges Hermes through the release builder, which is the
    build half of the ``install`` step, but only :func:`install_hermes` wrote
    ``provision.json``, so an ``install: fail`` from an earlier bootstrap
    outlived the build that fixed it. A converge that leaves ``release_id``
    live and on the pin calls this to rewrite that one phase: ``ok``, stamped
    now, with the release overlaid onto the details the bootstrap recorded (the
    ``venv`` that uninstall needs survives). Every other phase stays as the last
    provision run wrote it; the converge did not run them. ``completed_at`` is
    set when no phase is left failed (a phase the failed bootstrap skipped
    counts as passed, as it does for the provisioner itself), and ``hermes_version`` becomes the pin.

    Does nothing (returns ``False``) when there is no report (nothing ever
    provisioned, so there is nothing to correct), the report is unreadable,
    or ``install`` is already ``ok`` on this release. Write errors propagate.
    """
    root = state_root if state_root is not None else _DEFAULT_STATE_ROOT
    target = root / _STATE_FILE_NAME
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    phases = data.get("phases")
    if not isinstance(phases, dict):
        return False
    prior = phases.get("install")
    prior = prior if isinstance(prior, dict) else {}
    details = prior.get("details") if isinstance(prior.get("details"), dict) else {}
    if prior.get("status") == PhaseStatus.OK.value and details.get("release") == release_id:
        return False
    now = _utcnow()
    phases["install"] = {
        "status": PhaseStatus.OK.value,
        "at": now,
        "changed": changed,
        # Overlay, never replace: the bootstrap recorded `venv` and
        # `hermes_bin` here and uninstall locates the venv through them.
        "details": {**details, "release": release_id, "source": CONVERGE_REPORT_SOURCE},
    }
    data["hermes_version"] = _hermes_version_pin()
    failed = any(
        isinstance(entry, dict) and entry.get("status") == PhaseStatus.FAIL.value
        for entry in phases.values()
    )
    if not failed and not data.get("completed_at"):
        data["completed_at"] = now
    _atomic_write(
        target, json.dumps(data, indent=2, sort_keys=True) + "\n", owner=state_root_owner()
    )
    return True


# ── CLI surface ──────────────────────────────────────────────────────────────


def kept_model_notice(kept: str) -> str:
    """The line naming a kept operator model pick and the way back (#3315).

    One string shared by the reprovision print and the ``hermes_model_choice``
    doctor row, so the two never drift.
    """
    return (
        f"kept your Hermes model choice '{kept}'. To return to the hal0 agent slot: "
        "hermes config set model.default hal0/agent; "
        "hermes config set model.provider custom; then reprovision --repair"
    )


def bootstrap_cli(
    *,
    repair: bool,
    verbose: bool = False,
    state_root: Path | None = None,
) -> int:
    """CLI entry point — thin delegator to :func:`install_hermes`.

    Returns a POSIX exit code (0 = success, 1 = any step failed). The
    ``--adopt`` capture flag is retired (spec-retired, O14): the single-managed
    HERMES_HOME model means hal0 owns the tree by construction, so there is no
    foreign install to capture. The former ``dry_run`` / ``skip_phases``
    parameters are gone too (#2445): the pass is linear with no plan-only
    mode, so "dry run" only ever meant "real install, no report" and phase
    skipping was silently dropped. The CLI now refuses both flags up front.

    With euid 0 it runs no phase, prints :data:`ROOT_PROVISION_REFUSAL` and
    returns 1.
    """
    if _phases_as_root():
        print(ROOT_PROVISION_REFUSAL, file=sys.stderr)
        return 1
    report = install_hermes(repair=repair, state_root=state_root, verbose=verbose)
    if verbose:
        target = (state_root or _DEFAULT_STATE_ROOT) / _STATE_FILE_NAME
        print(f"state: {target}")
    cw = report.step("config_write")
    kept = (cw.details if cw else {}).get("operator_model_kept")
    if kept:
        print(kept_model_notice(kept))
    if report.failed:
        print(f"bootstrap failed in steps: {', '.join(report.failed)}")
        return 1
    return 0


def _detect_foreign_gateways(**_kwargs: Any) -> list[dict[str, str]]:
    """Retired foreign-gateway scan — now a no-op shim.

    hal0's single-managed-gateway model dropped the capture/adopt path; the
    detector stays as an empty-returning shim only so the CLI gateway-install
    site (which best-effort-imports it) keeps working without an edit.
    """
    return []
