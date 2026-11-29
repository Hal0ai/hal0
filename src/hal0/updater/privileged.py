"""UpdateSeam — the one narrow privileged seam self-update needs post-flip (#1464).

P3-perms flipped ``hal0-api.service`` to ``User=hal0`` and made
:mod:`hal0.install.perms` the ownership authority, where ``/usr/lib/hal0`` is
pinned ``root:root 0755`` and declared "never service-writable at any point".
The updater, however, kept writing that tree in-process: extract to
``<usr_lib>/hal0-<version>/``, swap the ``<usr_lib>/current`` symlink, and
``pip install --force-reinstall`` into the root-owned venv. On a shipped v1.0
box every one of those is ``EACCES``, so self-update was structurally
impossible — and the failure only landed *after* a full download, sha256 and
cosign pass, surfacing as a raw ``Permission denied``.

This module closes that the same way slot lifecycle was closed: a narrow,
argument-validated sudo wrapper (``installer/wrappers/hal0-update`` +
``packaging/sudoers/hal0-update``), fronted by an injectable Python seam that
mirrors :class:`hal0.system.seam.SystemCtlSeam` verb for verb.

**Why the whole staging phase runs root-side.** The obvious smaller grant —
let the unprivileged API download and verify, then ask root to install the
result — is not smaller at all, it is a root-code-execution hole: ``activate``
ends in ``pip install``, which runs the tree's build backend as root, so a
compromised hal0-api would simply skip verification and hand root an
attacker-supplied tarball. Instead root re-fetches the manifest, re-derives the
target version, re-checks the digest and re-runs ``cosign verify-blob`` itself.
The only things that cross the boundary are a channel name from a three-value
allow-list, an optional exact-match version pin, and a ``hal0-<version>``
directory *basename* — never a path, never a file body.

**What deliberately stays unprivileged.** Config migrations, seed-profile
pruning, the mtp / extra-args / image sweeps, the ``hal0.previous`` breadcrumb
and the slot-unit re-render all write ``/etc/hal0``, ``/var/lib/hal0`` or go
through the existing ``hal0-systemctl`` seam — surfaces the ``hal0`` service
account already owns. Running them as root would silently re-own hal0's own
config and SQLite files and break the next unprivileged write.

Gating mirrors :class:`~hal0.system.seam.SystemCtlSeam` exactly: **never** a
bare "not root" check. The seam engages only when the current process runs as
the literal ``hal0`` service account (resolved by name via :mod:`pwd`) — true
for the real ``hal0-api`` process on a provisioned box, never for a dev shell,
a CI runner, or a unit test, none of which have the grant installed. There the
seam is a permanent passthrough and every primitive runs in-process, identical
to pre-#1464 behaviour.

``run``/``is_hal0_user`` are injected seams (default-constructed = production
behaviour) so all of this is unit-testable without sudo, a real ``hal0`` user,
or a privileged filesystem.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import structlog

from hal0.agents.hermes_gateway_regen import RESTART_TIMEOUT_S
from hal0.log_setup import configure_stderr_logging
from hal0.system.seam import is_hal0_service_user
from hal0.updater.updater import (
    UpdateError,
    UpdatePrivilegeError,
    _current_symlink,
    _require_release_version,
    _usr_lib_root,
    activate_release,
    assert_release_dir_name,
    assert_trusted_release_dir,
    discard_release,
    refresh_api_unit,
    refresh_openwebui_unit,
    refresh_podman_forward_unit,
    stage_release,
)

log = structlog.get_logger(__name__)

#: The wrapper's installed path (``installer/wrappers/hal0-update`` ->
#: ``${LIB_DIR}/bin/hal0-update`` at install time).
SEAM_BIN = "/usr/lib/hal0/bin/hal0-update"

#: The sudoers drop-in that grants ``hal0`` NOPASSWD on :data:`SEAM_BIN`.
SEAM_SUDOERS = "/etc/sudoers.d/hal0-update"

#: Release channels the seam forwards. Mirrors ``validate_channel`` in
#: ``installer/wrappers/hal0-update`` EXACTLY — the wrapper re-validates
#: server-side (as root), this copy is the fail-fast convenience.
CHANNELS = frozenset({"stable", "preview", "nightly"})

#: Sentinel key on the single stdout line the root helper emits. Structured
#: logs go to STDERR precisely so stdout carries nothing but this envelope.
_RESULT_KEY = "hal0_update_result"

#: Bound the root helper. ``stage`` downloads a release tarball and runs cosign;
#: ``activate`` runs a full ``pip install``. Generous, but never unbounded — a
#: wedged child must not pin an update job open forever.
_STAGE_TIMEOUT = 1800.0
_ACTIVATE_TIMEOUT = 1800.0
_SHORT_TIMEOUT = 60.0
#: A restart waits out the gateway's TimeoutStopSec and its start, and the verb
#: can restart twice: once moving off upstream's suffixed unit, once healing (#2895).
_GATEWAY_TIMEOUT = 2 * RESTART_TIMEOUT_S


def _remediation(detail: str) -> UpdatePrivilegeError:
    """Build the one actionable privilege error, with the fix spelled out."""
    return UpdatePrivilegeError(
        f"self-update cannot reach the root-owned install tree: {detail}",
        details={
            "install_root": str(_usr_lib_root()),
            "seam_bin": SEAM_BIN,
            "sudoers": SEAM_SUDOERS,
            "hint": (
                "re-run the installer (`sudo bash install.sh`) to (re)install the "
                f"update seam, then confirm with `hal0 doctor all` — it reports the "
                f"privileged-seam row. To check by hand: `sudo -n {SEAM_BIN} check`."
            ),
        },
    )


class UpdateSeam:
    """Direct filesystem ops when not the hal0 service user; the ``hal0-update``
    sudo seam when running as it.

    Every method mirrors a module-level primitive in
    :mod:`hal0.updater.updater` (:func:`~hal0.updater.updater.stage_release`,
    :func:`~hal0.updater.updater.activate_release`,
    :func:`~hal0.updater.updater.discard_release`) — this class just adds the
    service-account-gated routing in front of each, so :class:`Updater` doesn't
    need to know which mode it is in.
    """

    def __init__(
        self,
        *,
        run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        is_hal0_user: Callable[[], bool] = is_hal0_service_user,
        seam_bin: str = SEAM_BIN,
        job_id: str | None = None,
    ) -> None:
        self._run = run
        self._is_hal0_user = is_hal0_user
        self._seam_bin = seam_bin
        self._job_id = job_id

    # ── routing ────────────────────────────────────────────────────────────────

    @property
    def routed(self) -> bool:
        """True when this process must go through the sudo seam."""
        return bool(self._is_hal0_user())

    def _seam_argv(self, *parts: str) -> list[str]:
        return ["sudo", "-n", self._seam_bin, *parts]

    def _invoke(self, *parts: str, timeout: float) -> dict[str, Any]:
        """Run one seam verb as root and return its parsed result envelope.

        ``-n`` is load-bearing: a missing or broken grant fails immediately with
        a non-zero exit instead of prompting for a password inside a daemon.
        The child's stderr (its structured log) is captured, not inherited, so
        on BOTH the success and failure paths it is replayed in full into the
        parent's own log (see :func:`_relay_child_log`) — without this replay
        every prepare/verify breadcrumb (``sha256_ok``, ``cosign_verify_ok``,
        ``prepare_ok``, …) the root helper emits is silently discarded and
        never reaches the journal (#1901). A failure occurring AFTER those
        breadcrumbs (e.g. during ``activate``, after a long cleanup/reaping
        tail) still needs them in the durable journal, not just in a raised
        error's details (#1940). The failure path additionally folds a
        *bounded* stderr tail into the raised error so a failure is
        diagnosable from the job result alone — that tail is a separate,
        truncated sink for quick triage, not a substitute for the full
        journal relay.
        """
        try:
            proc = self._run(  # nosec B603 — fixed argv; every arg re-validated as root
                self._seam_argv(*parts),
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise UpdateError(
                f"privileged update seam timed out after {timeout:.0f}s ({parts[0]})",
                details={"verb": parts[0], "timeout": timeout},
            ) from exc
        except OSError as exc:
            raise _remediation(f"could not execute `sudo -n {self._seam_bin}`: {exc}") from exc

        full_stderr = proc.stderr or ""
        # Relay the FULL stderr to the journal on EVERY outcome, not a
        # truncated tail and not success-only: a run (successful or not) can
        # emit many post-verification cleanup lines (stale quarantine/staging
        # reaping in `_extract_tarball`) after the sha256/cosign breadcrumbs,
        # and a 4000-char tail can push those breadcrumbs out of the relayed
        # data — silently reopening the very audit gap this replay closes. A
        # failure occurring after those breadcrumbs (e.g. during `activate`)
        # is exactly the run where the evidence matters most (#1940).
        _relay_child_log(full_stderr, verb=parts[0], job_id=self._job_id)
        if proc.returncode != 0:
            # The bounded tail here is a SEPARATE sink from the journal relay
            # above: a quick-triage breadcrumb folded into the raised error
            # itself, not the durable audit trail. Truncating it is fine
            # because the full record already reached the journal.
            raise UpdateError(
                f"privileged update seam failed: {parts[0]} (rc={proc.returncode})",
                details={
                    "verb": parts[0],
                    "returncode": proc.returncode,
                    "stderr": full_stderr[-4000:],
                    "seam_bin": self._seam_bin,
                },
            )
        return _parse_result(proc.stdout or "", verb=parts[0], stderr=full_stderr[-4000:])

    # ── preflight ──────────────────────────────────────────────────────────────

    def assert_privileges(self) -> None:
        """Fail fast when neither privilege route is usable (#1464).

        Called at the top of ``prepare``/``commit``/``rollback`` so an operator
        learns the seam is missing *before* a multi-hundred-megabyte download,
        and with a remediation instead of a bare ``EACCES`` traceback.

        * routed (we are the ``hal0`` service account) — the grant must exist
          and actually work: ``sudo -n <seam> check`` has to exit 0.
        * not routed (root, a dev box, CI, ``HAL0_HOME``) — the install root
          and the venv must be directly writable.
        """
        if self.routed:
            if not Path(self._seam_bin).exists():
                raise _remediation(f"{self._seam_bin} is not installed")
            try:
                proc = self._run(  # nosec B603 — fixed argv, no caller input
                    self._seam_argv("check"),
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=_SHORT_TIMEOUT,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise _remediation(
                    f"`sudo -n {self._seam_bin} check` could not run: {exc}"
                ) from exc
            if proc.returncode != 0:
                raise _remediation(
                    f"`sudo -n {self._seam_bin} check` exited {proc.returncode} — the "
                    f"{SEAM_SUDOERS} grant is missing or does not apply "
                    f"({(proc.stderr or '').strip()[:300]})"
                )
            return

        # The install root itself may not exist yet (a first staging run, or a
        # HAL0_HOME dev tree), so probe the deepest EXISTING ancestor — that is
        # the directory we would actually have to create it in.
        probe = _usr_lib_root()
        while not probe.exists() and probe.parent != probe:
            probe = probe.parent
        if not os.access(probe, os.W_OK | os.X_OK):
            raise _remediation(
                f"{probe} is not writable by uid {os.geteuid()} and this process is not "
                "the hal0 service account, so the sudo seam does not apply — "
                "run the update as root (`sudo hal0 update apply`)"
            )

    # ── primitives ─────────────────────────────────────────────────────────────

    async def stage(self, channel: str, version: str | None = None) -> dict[str, Any]:
        """Download, authenticate, verify and extract a release (§9 steps 1-6)."""
        chan = _validate_channel(channel)
        pinned = _validate_optional_version(version)
        if not self.routed:
            return await stage_release(chan, pinned, job_id=self._job_id)
        args = ["stage", chan] + ([pinned] if pinned else [])
        return await asyncio.to_thread(self._invoke, *args, timeout=_STAGE_TIMEOUT)

    async def activate(self, dir_name: str) -> dict[str, Any]:
        """Swap ``current`` to ``<usr_lib>/<dir_name>`` and re-pip it (§9 8+8b)."""
        name = _validate_dir_name(dir_name)
        if not self.routed:
            return await asyncio.to_thread(activate_release, name, job_id=self._job_id)
        return await asyncio.to_thread(self._invoke, "activate", name, timeout=_ACTIVATE_TIMEOUT)

    def hermes_gateway(self) -> dict[str, Any]:
        """Heal an old-shape Hermes gateway unit and turn linger on, as root.

        Routed (the ``hal0`` service account): ``sudo -n hal0-update
        hermes-gateway``. Unrouted root (an operator's own root run) calls the
        same primitive in-process. Anyone else has no way to write
        ``/etc/systemd/system`` and gets ``action="skipped"``. Raises
        :class:`UpdateError` when the root side fails or the grant is missing.
        """
        if self.routed:
            return self._invoke("hermes-gateway", timeout=_GATEWAY_TIMEOUT)
        if os.geteuid() != 0:
            return {"action": "skipped", "message": "not root and not the hal0 service account"}
        from hal0.agents.hermes_gateway_regen import GatewayRegenError, regenerate_gateway_unit

        try:
            return regenerate_gateway_unit().as_dict()
        except GatewayRegenError as exc:
            raise UpdateError(f"hermes gateway: {exc}", details={}) from exc

    def refresh_api_unit(self) -> dict[str, Any]:
        """Re-render ``hal0-api.service`` from the active release, as root (#3160).

        Routed: ``sudo -n hal0-update refresh-api-unit``, a fresh root interpreter
        of the code ``activate`` just installed. Unrouted, the same primitive runs
        in-process, and is a no-op unless root. Returns ``{"api_unit": <outcome>}``.
        """
        if self.routed:
            return self._invoke("refresh-api-unit", timeout=_SHORT_TIMEOUT)
        return {"api_unit": refresh_api_unit(_current_symlink().resolve(), job_id=self._job_id)}

    def refresh_podman_forward_unit(self) -> dict[str, Any]:
        """Refresh ``hal0-podman-forward.service`` from the active release, as root (#3211).

        Routed: ``sudo -n hal0-update refresh-podman-forward``, a fresh root
        interpreter of the code ``activate`` just installed. Unrouted, the same
        primitive runs in-process, and is a no-op unless root. Returns
        ``{"podman_forward_unit": <outcome>}``.
        """
        if self.routed:
            # Up to three systemctl calls of 30 s each on the root side.
            return self._invoke("refresh-podman-forward", timeout=_SHORT_TIMEOUT * 2)
        return {
            "podman_forward_unit": refresh_podman_forward_unit(
                _current_symlink().resolve(), job_id=self._job_id
            )
        }

    def refresh_openwebui_unit(self) -> dict[str, Any]:
        """Refresh ``hal0-openwebui.service`` from the active release, as root (#3526).

        Routed: ``sudo -n hal0-update refresh-openwebui-unit``, a fresh root
        interpreter of the code ``activate`` just installed. Unrouted, the same
        primitive runs in-process, and is a no-op unless root. Returns
        ``{"openwebui_unit": <outcome>}``.
        """
        if self.routed:
            return self._invoke("refresh-openwebui-unit", timeout=_SHORT_TIMEOUT)
        return {
            "openwebui_unit": refresh_openwebui_unit(
                _current_symlink().resolve(), job_id=self._job_id
            )
        }

    def refresh_agent_skills(self) -> dict[str, Any]:
        """Ship the active release's bundled skills to /usr/share/hal0/skills, as root (#4091).

        Routed: ``sudo -n hal0-update refresh-agent-skills``, a fresh root
        interpreter of the code ``activate`` just installed, through the wrapper
        that same ``activate`` re-installed. Unrouted root runs the same
        primitive in-process; anyone else cannot write the ship root and gets
        ``{"agent_skills": {"status": "skipped"}}``.
        """
        if self.routed:
            return self._invoke("refresh-agent-skills", timeout=_SHORT_TIMEOUT)
        if os.geteuid() != 0:
            return {"agent_skills": {"status": "skipped"}}
        from hal0.agents.bundled_skills import ship_bundled_skills

        target = _current_symlink().resolve()
        assert_trusted_release_dir(target)
        return {"agent_skills": ship_bundled_skills(target)}

    def discard(self, dir_name: str) -> None:
        """Remove a staged ``<usr_lib>/<dir_name>`` tree (idempotent)."""
        name = _validate_dir_name(dir_name)
        if not self.routed:
            discard_release(name, job_id=self._job_id)
            return
        self._invoke("discard", name, timeout=_SHORT_TIMEOUT)


# ── argument validation (client-side fail-fast; root re-validates) ─────────────


def _validate_channel(channel: str) -> str:
    if channel not in CHANNELS:
        raise UpdateError(
            f"unsupported release channel: {channel!r}",
            details={"channel": channel, "supported": sorted(CHANNELS)},
        )
    return channel


def _validate_optional_version(version: str | None) -> str | None:
    """Validate an optional exact version pin.

    Delegates to the updater's own ``_require_release_version`` so a bad pin
    keeps raising the typed ``UpdateManifestInvalid`` (HTTP 400) it always did
    — the seam adds a privilege boundary, not a new error taxonomy.
    """
    if version is None:
        return None
    return _require_release_version(version, field="requested_version")


def _validate_dir_name(dir_name: str) -> str:
    try:
        return assert_release_dir_name(dir_name)
    except ValueError as exc:
        raise UpdateError(str(exc), details={"dir_name": dir_name}) from exc


def _relay_child_log(stderr: str, *, verb: str, job_id: str | None) -> None:
    """Replay the root helper's captured stderr into the parent's own log.

    ``_pin_logs_to_stderr`` sends the child's structured log to its stderr so
    stdout carries nothing but the result envelope (see :data:`_RESULT_KEY`).
    ``subprocess.run(capture_output=True)`` captures that stderr rather than
    letting it inherit the parent's fd, so on success it was going nowhere —
    the child's ``sha256_ok`` / ``cosign_verify_ok`` / ``prepare_ok`` /
    ``extract_ok`` breadcrumbs never reached the journal (#1901). Each
    non-empty line is re-emitted as its own parent-side event, tagged with the
    verb and this seam's ``job_id``, so a durable prepare/verify trail exists
    on the happy path and not only inside a failure's error details.
    """
    for line in stderr.splitlines():
        line = line.strip()
        if not line:
            continue
        log.info("updater.privileged_child_log", verb=verb, job_id=job_id, line=line)


def _parse_result(stdout: str, *, verb: str, stderr: str = "") -> dict[str, Any]:
    """Extract the result envelope from the root helper's stdout.

    Scans from the END so an unexpected banner (a pip warning that escaped to
    stdout, a motd) cannot displace the answer. Anything that isn't a
    :data:`_RESULT_KEY` envelope is ignored.
    """
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if isinstance(payload, dict) and _RESULT_KEY in payload:
            result = payload[_RESULT_KEY]
            return result if isinstance(result, dict) else {}
    raise UpdateError(
        f"privileged update seam returned no result envelope for {verb}",
        details={"verb": verb, "stdout": stdout[-2000:], "stderr": stderr},
    )


# ── root-side entry point (`python -m hal0.updater.privileged`) ────────────────


def _emit(result: dict[str, Any] | None) -> None:
    """Write the single result line to stdout."""
    sys.stdout.write(json.dumps({_RESULT_KEY: result or {}}) + "\n")
    sys.stdout.flush()


def _pin_logs_to_stderr() -> None:
    """Send structured logs to stderr so stdout carries only the result line.

    Called from the ``__main__`` guard, never from :func:`main` — reconfiguring
    structlog is process-global, and a unit test calling ``main()`` directly
    must not leave every later test logging into a closed capture buffer.
    """
    # hal0.log_setup keeps traceback locals out of the journal (#3137); the
    # root helper handles api.env and the client key, so its frames hold them.
    configure_stderr_logging()


def main(argv: list[str] | None = None) -> int:
    """Run one privileged verb as root and print its result envelope.

    Invoked ONLY by ``installer/wrappers/hal0-update`` (which is what the
    sudoers grant is pinned to). Every argument is re-validated here, as root,
    because the wrapper's own regexes are a convenience and not the security
    boundary.

    Structured logs are pinned to **stderr** (see :func:`_pin_logs_to_stderr`)
    so stdout carries exactly one line — the result envelope the unprivileged
    parent parses.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print(
            "usage: python -m hal0.updater.privileged <check|stage|activate|discard|hermes-gateway|refresh-api-unit|refresh-podman-forward|refresh-openwebui-unit|refresh-agent-skills>",
            file=sys.stderr,
        )
        return 64
    verb, rest = args[0], args[1:]

    try:
        if verb == "check":
            # Non-mutating liveness probe: proves the grant resolves and the
            # helper can import hal0. `hal0 doctor` and the updater preflight
            # both lean on this.
            _emit({"ok": True, "install_root": str(_usr_lib_root())})
            return 0
        if verb == "stage":
            if not rest or len(rest) > 2:
                raise UpdateError("stage takes <channel> [version]", details={"argv": rest})
            channel = _validate_channel(rest[0])
            version = _validate_optional_version(rest[1]) if len(rest) == 2 else None
            _emit(asyncio.run(stage_release(channel, version)))
            return 0
        if verb == "activate":
            if len(rest) != 1:
                raise UpdateError("activate takes exactly <dir-name>", details={"argv": rest})
            name = _validate_dir_name(rest[0])
            # THE root trust boundary: activate ends in `pip install`, which runs
            # the tree's build backend as root. A tree the unprivileged caller
            # could have written must never reach it.
            assert_trusted_release_dir(_usr_lib_root() / name)
            _emit(activate_release(name))
            return 0
        if verb == "hermes-gateway":
            # No arguments cross this boundary. The verb runs only hal0's own
            # code from this root-owned tree and never executes anything from
            # the hal0-owned Hermes release (ADR-0034 decision 6 amendment).
            if rest:
                raise UpdateError("hermes-gateway takes no arguments", details={"argv": rest})
            from hal0.agents.hermes_gateway_regen import (
                GatewayRegenError,
                regenerate_gateway_unit,
            )

            try:
                regen = regenerate_gateway_unit()
            except GatewayRegenError as exc:
                raise UpdateError(f"hermes gateway: {exc}", details={}) from exc
            print(f"hal0-update: {regen.message}", file=sys.stderr)
            _emit(regen.as_dict())
            return 0
        if verb == "refresh-api-unit":
            # No arguments cross this boundary. The template comes from the tree
            # `current` names, held to the same root-owned test as `activate`,
            # because root writes the result into /etc/systemd/system.
            if rest:
                raise UpdateError("refresh-api-unit takes no arguments", details={"argv": rest})
            target = _current_symlink().resolve()
            assert_trusted_release_dir(target)
            _emit({"api_unit": refresh_api_unit(target)})
            return 0
        if verb == "refresh-podman-forward":
            # No arguments cross this boundary, and the same root-owned test as
            # refresh-api-unit, because root writes the unit into
            # /etc/systemd/system and runs it.
            if rest:
                raise UpdateError(
                    "refresh-podman-forward takes no arguments", details={"argv": rest}
                )
            target = _current_symlink().resolve()
            assert_trusted_release_dir(target)
            _emit({"podman_forward_unit": refresh_podman_forward_unit(target)})
            return 0
        if verb == "refresh-openwebui-unit":
            # No arguments cross this boundary, and the same root-owned test as
            # refresh-api-unit, because root copies the unit from that tree into
            # /etc/systemd/system.
            if rest:
                raise UpdateError(
                    "refresh-openwebui-unit takes no arguments", details={"argv": rest}
                )
            target = _current_symlink().resolve()
            assert_trusted_release_dir(target)
            _emit({"openwebui_unit": refresh_openwebui_unit(target)})
            return 0
        if verb == "refresh-agent-skills":
            # No arguments cross this boundary, and nothing from the caller's
            # environment names a path: the source is the tree `current` names,
            # held to the same root-owned test as refresh-api-unit, and the
            # destination is the fixed ship root, because root writes into it.
            if rest:
                raise UpdateError("refresh-agent-skills takes no arguments", details={"argv": rest})
            from hal0.agents.bundled_skills import ship_bundled_skills

            target = _current_symlink().resolve()
            assert_trusted_release_dir(target)
            _emit({"agent_skills": ship_bundled_skills(target)})
            return 0
        if verb == "discard":
            if len(rest) != 1:
                raise UpdateError("discard takes exactly <dir-name>", details={"argv": rest})
            discard_release(_validate_dir_name(rest[0]))
            _emit({"ok": True})
            return 0
    except UpdateError as exc:
        log.error("updater.privileged_failed", verb=verb, error=exc.message, details=exc.details)
        print(f"hal0-update: {exc.message}", file=sys.stderr)
        return 1
    except Exception as exc:  # the root boundary logs a line, never a traceback
        log.error("updater.privileged_crashed", verb=verb, error=str(exc))
        print(f"hal0-update: {verb} failed: {exc}", file=sys.stderr)
        return 1

    print(f"hal0-update: unknown verb: {verb}", file=sys.stderr)
    return 64


__all__ = [
    "CHANNELS",
    "SEAM_BIN",
    "SEAM_SUDOERS",
    "UpdateSeam",
    "main",
]


if __name__ == "__main__":  # pragma: no cover — exercised via the wrapper
    _pin_logs_to_stderr()
    raise SystemExit(main())
