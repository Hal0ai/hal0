"""Hermes-Agent driver.

Hermes is user-owned upstream — and crucially, the user cannot PR
upstream NousResearch/hermes-agent. So hal0-awareness lives on the
hal0 side: hal0-owned wrapper scripts (``hermes``, and the back-compat
``hal0-hermes``) set the hal0 env, source the outbound-credentials file
``/var/lib/hal0/secrets/agents/hermes.env`` when present, and ``exec``
the upstream ``hermes`` binary. The driver env file
``/etc/hal0/agents/hermes.env`` is NOT sourced by the wrappers; only the
``hal0-agent@hermes`` unit loads it (``EnvironmentFile=``).

This driver's responsibilities:

1. Probe whether Hermes is provisioned in the hal0-managed venv
   (``_probe_hermes_provisioned``) and whether the ``hal0-hermes``
   wrapper is installed and functional (``--hal0-ready`` returns 0).
2. On the API/dashboard install path, register an already-provisioned
   agent by writing the canonical env file at
   ``/etc/hal0/agents/hermes.env`` that the ``hal0-agent@hermes`` unit
   loads via ``EnvironmentFile=``. Provisioning itself (venv create +
   pip install hermes-agent + ``/usr/local/bin/hermes`` shim) lives in
   the bootstrap pipeline (:mod:`hal0.agents.hermes_provision`), run in
   the foreground by ``hal0 agent install hermes``.

The pre-install gate shifted (see :func:`_probe_hermes_provisioned`):
the old gate ran ``shutil.which("hermes")`` against the daemon's
minimal PATH, which a ``pipx``/``pip --user`` install can never
satisfy — so the recommended remedy looped forever. The gate now
keys off the concrete managed-venv artifacts instead.
"""

from __future__ import annotations

import json
import shutil
import socket
import subprocess  # nosec B404 — required for shim
from pathlib import Path
from typing import Any

import structlog

from hal0.agents.hermes_layout import HERMES_VENV_PATH
from hal0.agents.manager import (
    AgentDriver,
    HermesUpstreamMissingError,
)
from hal0.config import paths as _paths

# The hal0-systemctl privilege seam. `hal0.system.seam` imports nothing from
# hal0 (stdlib only), so this cannot cycle — which is why the shared sudo
# helper lives there rather than in `hal0.agents.hermes_provision`, whose
# `_privileged_systemctl` it was factored out of: that module is a 5k-line
# provisioner in this driver's own package, so importing it here would invert
# the driver -> provisioner layering and cost a heavy import on every driver
# load (the same reason the venv-layout constants above are mirrored, not
# imported).
from hal0.system import seam as _seam

log = structlog.get_logger(__name__)

# NOTE: provisioning (venv create + pip install hermes-agent + wrapper
# shim) moved wholesale into the bootstrap pipeline
# (``hal0.agents.hermes_provision``), driven by the foreground CLI
# ``hal0 agent install hermes`` (which first ensures the OS toolchain
# via ``installer/agents/hermes-prereqs.sh``). This driver no longer
# shells out to a per-agent installer script; on the API path it only
# registers an already-provisioned agent (writes the env file).


# The wrapper binary name. Installed by the bootstrap pipeline's
# install phase to /usr/local/bin. Sourcing the env file + exec'ing
# the venv ``hermes`` is the whole job.
_WRAPPER_BIN_NAME = "hal0-hermes"
_WRAPPER_READY_FLAG = "--hal0-ready"

# Managed-venv layout — keep in sync with
# ``hal0.agents.hermes_provision`` (BootstrapState.venv default +
# HERMES_CLI_INSTALL_PATH). Mirrored here as plain constants so the
# probe stays cheap and doesn't import the heavy provisioning module
# at driver-import time.
_MANAGED_VENV = HERMES_VENV_PATH
_MANAGED_VENV_HERMES = _MANAGED_VENV / "bin" / "hermes"
_HERMES_CLI_SHIM = Path("/usr/local/bin/hermes")


def _probe_hermes_provisioned() -> bool:
    """Return True iff Hermes is provisioned in the hal0-managed venv.

    This is the **pre-register** gate for the API/dashboard install
    path. Upstream Hermes no longer lives wherever the operator's
    interactive ``pipx``/``pip`` happened to drop it (a location a
    systemd daemon's minimal PATH can't see, and the ``hal0`` agent
    user can't read under 0700 ``/root``). Instead ``hal0 agent
    install hermes`` provisions it into ``/var/lib/hal0/venvs/hermes``
    (world-traversable, runnable by the ``hal0`` user) with a thin
    ``/usr/local/bin/hermes`` shim on the system PATH.

    We check the concrete artifacts the bootstrap install phase
    writes — the venv interpreter's ``hermes`` entry point and the
    canonical CLI shim — rather than ``shutil.which`` against the
    daemon's incidental PATH (the bug that made the old gate
    unsatisfiable for a pipx install).
    """
    return _MANAGED_VENV_HERMES.exists() or _HERMES_CLI_SHIM.exists()


def _probe_wrapper_installed() -> bool:
    """Return True iff the hal0-hermes wrapper is installed and functional.

    This is the **post-install** health check — used by
    :meth:`HermesDriver.status` and the dashboard's installed-agent row
    to surface whether the wrapper is wired correctly. NOT used to gate
    ``install()``; that gates on :func:`_probe_hermes_upstream` because
    the installer's job *is* to put the wrapper on PATH.

    Two cheap checks, AND-ed:

    1. ``shutil.which("hal0-hermes")`` resolves (wrapper is on PATH).
    2. ``hal0-hermes --hal0-ready`` returns rc 0 (wrapper is readable,
       executable, and not corrupted).
    """
    bin_path = shutil.which(_WRAPPER_BIN_NAME)
    if bin_path is None:
        return False

    try:
        result = subprocess.run(  # nosec B603 — known-safe argv
            [bin_path, _WRAPPER_READY_FLAG],
            check=False,
            capture_output=True,
            timeout=5,
            text=True,
        )
    except (OSError, subprocess.SubprocessError):
        return False

    return result.returncode == 0


def _probe_systemd_unit_active(unit: str) -> bool:
    """Return True iff ``systemctl is-active <unit>`` exits 0.

    Non-blocking: uses a 2-second subprocess timeout. Returns False on any
    error (no systemctl on PATH, timeout, permission denied) so callers
    fall through to the next probe rather than raising.
    """
    if shutil.which("systemctl") is None:
        return False
    try:
        result = subprocess.run(  # nosec B603 — known-safe argv
            ["systemctl", "is-active", unit],
            check=False,
            capture_output=True,
            timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


# systemd's "no such unit" family. `systemctl stop` on a unit that was never
# installed exits 5 (EXIT_NOTINSTALLED); `disable` on the same exits 1 with a
# "does not exist" message. Both mean "nothing to tear down", which the
# documented best-effort contract says is NOT an error — so they are classified
# out of the warning path rather than suppressing every failure indiscriminately
# (the #453 defect). Matched on stderr too, because exit 1 alone is ambiguous:
# it is also what a DENIED escalation returns, and that one must warn.
_UNIT_ABSENT_RC = 5
_UNIT_ABSENT_MARKERS = (
    "not loaded",
    "not found",
    "does not exist",
    "no such file or directory",
)


def _as_text(raw: object) -> str:
    """Coerce captured stderr to str.

    ``capture_output=True`` without ``text=True`` yields bytes in production;
    an injected test fake may yield str or nothing at all. Both are handled
    here so the classifier below sees one type.
    """
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", "replace").strip()
    return str(raw).strip()


def _unit_absent(returncode: int, stderr: str) -> bool:
    """True when a non-zero systemctl exit only means "there is no such unit"."""
    if returncode == _UNIT_ABSENT_RC:
        return True
    low = stderr.lower()
    return any(marker in low for marker in _UNIT_ABSENT_MARKERS)


def _probe_tcp_port(host: str, port: int, *, timeout: float = 1.0) -> bool:
    """Return True iff a TCP connection to ``host:port`` succeeds within ``timeout`` seconds."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


class HermesDriver(AgentDriver):
    """Driver for the Hermes-Agent bundled agent."""

    name = "hermes"

    def __init__(self, *, runner: object | None = None, prober: object | None = None) -> None:
        # ``runner`` parallels :class:`PiCoderDriver` — tests inject a
        # fake subprocess. ``prober`` lets tests force the upstream
        # pre-install gate without needing a real ``hermes`` on PATH.
        self._runner: Any = runner if runner is not None else subprocess
        self._prober = prober if prober is not None else _probe_hermes_provisioned

    # ── AgentDriver protocol ────────────────────────────────────────────

    def install(self, *, bearer_token: str | None = None) -> None:
        # API/dashboard install is the THIN path: it registers an
        # already-provisioned Hermes by writing the env file the
        # wrapper sources. It does NOT provision — creating the venv +
        # pip-installing hermes-agent is a multi-minute job that can't
        # run inside a single HTTP request, so provisioning lives in
        # the foreground CLI (`hal0 agent install hermes`, which runs
        # the bootstrap pipeline). If the managed venv isn't there yet,
        # point the operator at the CLI rather than looping forever on
        # a pipx hint the daemon's minimal PATH can never satisfy.
        if not self._prober():
            raise HermesUpstreamMissingError(
                "Hermes is not provisioned — the managed venv at "
                f"{_MANAGED_VENV} does not exist. Run `hal0 agent install "
                "hermes` on the host: it installs the python/venv/pipx "
                "toolchain, creates the venv, and provisions Hermes into "
                "it. (The hal0 daemon can't run the multi-minute "
                "provisioning over HTTP, so the dashboard/API install only "
                "registers an already-provisioned agent.)"
            )

        data_dir = self._data_dir()
        data_dir.mkdir(parents=True, exist_ok=True)

        # Render the driver env (/etc/hal0/agents/hermes.env) through the
        # provisioner's single writer (#2372). It carries HAL0_MCP_TOKEN
        # (the box service key, not the caller's ``bearer_token``) and the
        # OAuth lines, and goes through the hal0-agentenv seam when this
        # process is unprivileged, because the directory is root:root.
        # Imported here, not at module level: the provisioner is a large
        # module and only this path needs it (see the seam note above).
        from hal0.agents import hermes_provision

        # Under a $HAL0_HOME sandbox our resolved path is not the provisioner's
        # (the real /etc path, the only one the seam can reach): hand it over
        # so the write neither touches the host's file nor needs privilege.
        env_path = self._env_file_path()
        try:
            hermes_provision.refresh_driver_env(
                env_path=None if env_path == hermes_provision.DRIVER_ENV_PATH else env_path
            )
        except hermes_provision.DriverEnvPolicyUnknown as exc:
            # Keep the failure visible and retryable, but say what it means
            # for this driver: the env file on disk still holds the previous
            # policy and credentials (#2602 review).
            raise RuntimeError(
                f"driver env for {self.name!r} not refreshed: {exc} — the "
                "existing file was left untouched"
            ) from exc

    def uninstall(self) -> None:
        # Stop the running service BEFORE removing files so the agent
        # doesn't recreate them while we're tearing down (#453).
        self._stop_services()

        # Order matters (#348 + #349): we MUST read provision.json
        # BEFORE the manager strips the state dir. The manager calls
        # ``driver.uninstall()`` first specifically so the driver can
        # consume bookkeeping that is about to be deleted.
        #
        # Two driver-specific artifacts live OUTSIDE the manager's
        # seed + data + state triad and so will leak if we don't
        # clean them here:
        #
        #   * the venv link at ``/var/lib/hal0/venvs/<name>/`` and the
        #     release tree behind it (``/var/lib/hal0/hermes``, built by
        #     ``hermes_release``) — two releases plus a mirror, ~1 GiB.
        #   * the operator-facing docs the ``context_link`` phase
        #     renders into ``/etc/hal0/`` (HERMES.md + AGENTS.md).
        #
        # Both gaps are recorded in ``provision.json`` so we don't
        # hardcode paths — if a future phase adds another file the
        # inverse stays correct as long as it stamps a ``"path"``
        # entry. Each removal is idempotent: a missing path is a
        # no-op, never an error, so a re-run / partial-uninstall is
        # safe.
        provision = self._load_provision()
        if provision is not None:
            self._remove_context_link_outputs(provision)
            self._remove_venv(provision)

        env_file = self._env_file_path()
        if env_file.exists():
            env_file.unlink()

        # A `hal0 update component hermes --target` override belongs to this
        # install: a fresh install must not rebuild an old one (#2865).
        from hal0.components.hermes_arm import override_path

        try:
            override_path().unlink(missing_ok=True)
        except OSError as exc:
            log.warning("hermes.uninstall_override_not_removed", error=str(exc))

    def status(self) -> str:
        """Return ``"installed"`` when Hermes is running/reachable, ``"broken"`` otherwise.

        Priority order (cheapest first):

        1. ``systemctl is-active hal0-agent@hermes.service`` — a single
           dbus round-trip, ~0 ms when the unit is active.
        2. TCP connect to ``127.0.0.1:9119`` (1 s timeout) — catches the
           case where the agent runs outside systemd (e.g. dev mode).
        3. Env-file presence — the "installed but not yet started" case.

        Only returns ``"broken"`` when all three signals say the agent is not
        reachable *and* the env file (our install-time artefact) is absent.
        This avoids the false-negative where the unit is active/running but
        ``/etc/hal0/agents/hermes.env`` was never written (e.g. the wrapper
        installed without going through :meth:`install`).
        """
        # 1. systemctl probe — fast, no network.
        if _probe_systemd_unit_active("hal0-agent@hermes.service"):
            return "installed"

        # 2. Socket probe — catches out-of-systemd invocations.
        if _probe_tcp_port("127.0.0.1", 9119, timeout=1.0):
            return "installed"

        # 3. Env-file fallback — installed but service hasn't started yet.
        if self._env_file_path().exists():
            return "installed"

        return "broken"

    # ── Internals ───────────────────────────────────────────────────────

    def _stop_services(self) -> None:
        """Stop + disable the hermes-agent systemd service so it doesn't
        recreate files during uninstall (#453).

        Two things this must get right, both of which it previously got wrong.

        **Privilege.** The argv comes from
        :func:`hal0.system.seam.agent_unit_argv`, not from a literal
        ``["systemctl", "stop", ...]``. A bare unprivileged ``systemctl stop``
        on a *system* unit escalates via polkit — an interactive password
        dialog mid-uninstall, and a unit still running when the operator
        cancels it. Off root, the seam builds
        ``sudo -n /usr/lib/hal0/bin/hal0-systemctl stop-agent hermes``
        (installer/wrappers/hal0-systemctl); ``sudo -n`` can fail but can
        never prompt. As root it stays a direct ``systemctl``.

        **Silence.** The calls used to sit inside ``contextlib.suppress`` with
        ``capture_output=True`` and the return code discarded, so a denied
        escalation was indistinguishable from a clean stop — precisely the
        condition #453 added this method to prevent (agent still live,
        recreating the files we are about to delete). Failures are now
        classified and logged:

        * no systemctl on PATH — return, no log. No systemd, no unit.
        * unit absent / not loaded — debug. Not an error.
        * any other non-zero (no sudo grant, seam not installed, stop
          failed) — **warning**, with exit code, stderr, and a remedy.
        * ``OSError`` / timeout — warning.

        Still best-effort in the sense that matters: it never raises, and the
        uninstall always proceeds. Best-effort is not the same as silent.

        Execution goes through ``self._runner`` (upstream #1357): as a
        ``@staticmethod`` on the module-global ``subprocess`` this bypassed
        the driver's injection point, so every ``uninstall()`` test shelled
        out to the real system bus.
        """
        if shutil.which("systemctl") is None:
            return
        # stop before disable: disabling a running unit leaves it running.
        for verb, timeout in (("stop", 10), ("disable", 5)):
            self._systemctl_agent_verb(verb, timeout=timeout)

    def _systemctl_agent_verb(self, verb: str, *, timeout: int) -> None:
        """One seam-routed agent-unit verb + failure classification.

        Split out of :meth:`_stop_services` so the "what counts as a real
        failure" policy is stated once rather than per-verb.
        """
        argv = _seam.agent_unit_argv(verb, self.name)
        try:
            proc = self._runner.run(  # nosec B603 — argv built by the seam from a validated id
                argv,
                check=False,
                capture_output=True,
                timeout=timeout,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            # TimeoutExpired, or sudo/systemctl vanished mid-uninstall.
            log.warning(
                "hermes.stop_services_failed",
                verb=verb,
                agent=self.name,
                argv=argv,
                error=str(exc),
            )
            return

        returncode = getattr(proc, "returncode", 0)
        if returncode == 0:
            return
        stderr = _as_text(getattr(proc, "stderr", None))
        if _unit_absent(returncode, stderr):
            log.debug(
                "hermes.stop_services_unit_absent",
                verb=verb,
                agent=self.name,
                returncode=returncode,
            )
            return
        log.warning(
            "hermes.stop_services_failed",
            verb=verb,
            agent=self.name,
            argv=argv,
            returncode=returncode,
            stderr=stderr,
            hint=(
                f"could not {verb} {_seam.agent_unit_name(self.name)} — the agent "
                "may still be running and recreating files during uninstall (#453). "
                "Re-run as root, or check the /etc/sudoers.d/hal0-systemctl grant "
                "and that /usr/lib/hal0/bin/hal0-systemctl is installed."
            ),
        )

    def _data_dir(self) -> Path:
        return _paths.var_lib() / "agents" / self.name

    def _env_file_path(self) -> Path:
        # Writes /etc/hal0/agents/hermes.env. Lives in
        # /etc so the user/admin can tweak it without disturbing
        # /var/lib state, same ownership posture as other agent state. The wrapper
        # sources this file on every hermes invocation.
        return _paths.etc() / "agents" / "hermes.env"

    def _provision_state_path(self) -> Path:
        """Return the path to ``provision.json`` for this agent.

        Mirrors :meth:`AgentManager._state_dir` so test harnesses that
        route ``$HAL0_HOME`` through ``_paths.var_lib()`` see the same
        state file the manager would clean up. Production
        ``hermes_provision`` hardcodes ``/var/lib/hal0/state/agents/hermes``
        (see ``_DEFAULT_STATE_ROOT``); under HAL0_HOME both resolutions
        agree because ``_paths.var_lib()`` returns ``/var/lib/hal0``
        when HAL0_HOME is unset.
        """
        return _paths.var_lib() / "state" / "agents" / self.name / "provision.json"

    def _load_provision(self) -> dict[str, Any] | None:
        """Best-effort load of the bootstrap checkpoint.

        Returns ``None`` on any failure (missing file, unreadable JSON,
        unexpected shape) — the driver's uninstall remains a no-op
        rather than failing the whole teardown over bookkeeping we
        can't parse. The manager will still strip the state dir after
        we return, so a half-loaded provision.json doesn't strand
        artifacts indefinitely.
        """
        path = self._provision_state_path()
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        return data

    def _remove_context_link_outputs(self, provision: dict[str, Any]) -> None:
        """Unlink every file the ``context_link`` phase rendered (#349).

        Reads ``phases.context_link.details.rendered.<name>.path`` —
        currently HERMES.md + AGENTS.md (written to /etc/hal0/) plus
        SOUL.md (written under HERMES_HOME, which the manager will
        rmtree anyway, but removing it here first is harmless and
        keeps the inverse symmetrical to the install).

        Idempotent: a missing path or a non-file (e.g. directory)
        produces no error, just a skip. Symlinks created in
        ``details.links`` aren't tracked here — those all live under
        HERMES_HOME (data_dir) and get cleaned by the manager's
        ``shutil.rmtree``.
        """
        phases = provision.get("phases")
        if not isinstance(phases, dict):
            return
        context_link = phases.get("context_link")
        if not isinstance(context_link, dict):
            return
        details = context_link.get("details")
        if not isinstance(details, dict):
            return
        rendered = details.get("rendered")
        if not isinstance(rendered, dict):
            return
        for entry in rendered.values():
            if not isinstance(entry, dict):
                continue
            raw_path = entry.get("path")
            if not isinstance(raw_path, str) or not raw_path:
                continue
            target = Path(raw_path)
            try:
                # ``missing_ok=True`` covers the "already gone" branch
                # without a separate exists() check. OSError catches
                # the "exists but is a directory" branch (unlink would
                # raise IsADirectoryError) — we skip rather than
                # rmtree because the manager owns directory teardown
                # and we don't want this driver hook to delete a tree
                # an operator hand-placed at a recorded path.
                target.unlink(missing_ok=True)
            except OSError:
                continue

    def _remove_venv(self, provision: dict[str, Any]) -> None:
        """Remove the Hermes venv recorded in provision.json and its releases (#348).

        Reads ``venv`` from the checkpoint (top level, or the install step's
        details, where the linear installer's last-run report records it) —
        the record of where the venv lives on this host, including any
        operator override.
        Production default is ``/var/lib/hal0/venvs/hermes``.

        Symlink-aware (ADR-0032 decision 13): after the release-layout
        migration that path is a symlink into ``/var/lib/hal0/hermes``. The
        link is unlinked, never followed by ``rmtree``, and the whole release
        tree it belongs to (mirror, every release, ``current``/``previous``) is
        removed with it. A pre-layout real-directory venv is removed as before.
        Idempotent and best-effort: a missing path is a no-op, and a
        permissions failure never aborts the rest of the uninstall.
        """
        from hal0.agents.hermes_layout import release_root_for, remove_hermes_install

        raw_venv = provision.get("venv")
        if not isinstance(raw_venv, str) or not raw_venv:
            # The linear installer's last-run report records the venv under
            # the install step, not at the top level.
            phases = provision.get("phases")
            install = phases.get("install") if isinstance(phases, dict) else None
            details = install.get("details") if isinstance(install, dict) else None
            raw_venv = details.get("venv") if isinstance(details, dict) else None
        if not isinstance(raw_venv, str) or not raw_venv:
            return
        venv = Path(raw_venv)
        root = release_root_for(venv)
        if not root.is_dir():
            remove_hermes_install(venv)
            return
        # Hold the builder lock so an uninstall never deletes a tree a build
        # or activation is writing. Waits for a running build to finish.
        from hal0.agents.hermes_release import Layout, builder_lock

        try:
            with builder_lock(Layout.for_venv(venv), caller="uninstall", wait=True):
                remove_hermes_install(venv)
        except OSError:
            remove_hermes_install(venv)
