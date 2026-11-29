"""Convergent AppArmor preflight for podman on unconfined LXC (halo150 R4).

On a privileged LXC configured ``apparmor.profile: unconfined`` the container
CANNOT load podman's default AppArmor profile, so ``podman run`` dies with::

    install profile containers-default apparmor: exit status 243

and NO slot ever starts. The fix (halo150 R4, load-bearing) is to tell podman to
run containers unconfined via ``/etc/containers/containers.conf``::

    [containers]
    apparmor_profile = "unconfined"

This module makes that fix CONVERGENT and IDEMPOTENT and — critically — detects
the condition from the podman SMOKE FAILURE, never from blind OS/LXC sniffing
(the runbook's explicit instruction). A box whose podman smoke already passes is
left completely untouched; a box that fails with the apparmor signature gets the
config written (once) and the smoke retried.

Every subprocess is injected (``run``) so the whole detect→write→retry chain is
unit-tested against recorded fakes with no real podman or ``/etc`` writes.

#1563: this module is also invoked as a bare script (``python
containers_apparmor.py``, NOT ``python -m hal0.agents.containers_apparmor``)
from ``installer/lib/preflight.sh``'s ``_container_runtime_gate`` — the EARLY
hard podman preflight gate that runs before the venv exists / hal0 is
pip-installed. Bare-script invocation skips the ``hal0.agents`` package
``__init__`` (and its heavy transitive deps), but this file is still imported
directly, so ``structlog`` — the one third-party import here — is made
optional below with a stdlib fallback. Everything else is stdlib-only
(``tomllib`` has been stdlib since 3.11; hal0's floor is 3.12).

#3234: a SECOND, independent remediation lives here. On an UNPRIVILEGED
Ubuntu 24.04 LXC the guest's own AppArmor profiles for podman / crun / buildah
/ runc / rootlesskit / slirp4netns are ``flags=(unconfined)`` userns stubs that
deny every podman ``socket()`` (``socket: permission denied``) — and the
``apparmor_profile = "unconfined"`` fix above cannot help, because the denial
comes from the guest's own profiles, not podman's ``containers-default``. The
fix is the Ubuntu-documented one: symlink each such profile under
``/etc/apparmor.d/disable/`` and unload it with ``apparmor_parser -R``.

That fix is only safe inside a NESTED AppArmor policy namespace (an
unprivileged LXC: ``/sys/kernel/security/apparmor/.ns_level`` > 0). On bare
metal or a privileged container the very same stubs are the userns grant that
``kernel.apparmor_restrict_unprivileged_userns=1`` relies on; disabling them
would silently and persistently break the operator's own rootless podman. So
nothing is mutated unless ``.ns_level`` parses as an integer > 0. The denial
was reproduced on a Proxmox VE host running the 7.0 kernel (kernel
7.0.6-pve); it did NOT reproduce inside a 6.8 kernel, and Ubuntu 26.04 guests
were unaffected, so the fix is kernel-dependent and gated on the symptom, never
on the OS.

The disable symlink and ``apparmor_parser -R`` act on a WHOLE profile file, so a
file is only touched when EVERY profile block header in it carries
``flags=(unconfined)`` (see :func:`guest_unconfined_profiles_present`). And a
symlink is not proof the profile was unloaded: :class:`ApparmorPreflightResult`
records the profiles whose ``apparmor_parser -R`` failed in ``unload_failed``.

If the retry smoke still fails AND every profile unloaded cleanly (so the retry
is conclusive), the links this run created are removed again and the profiles
reloaded (``apparmor_parser -r``), so a false positive does not leave profiles
disabled for nothing; links that already existed are never touched
(``preexisting``). When an unload failed the links stay: that profile may still
be loaded and the retry proves nothing about it.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import stat
import subprocess  # nosec B404 — smoke-tests the local podman
import sys
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import structlog

    log = structlog.get_logger(__name__)
except ImportError:  # pragma: no cover - exercised by the early-installer path
    # structlog isn't on the interpreter yet when this runs as a bare script
    # before `pip install`. Fall back to a tiny stdlib logger with the same
    # `log.info(event, **kw)` call shape used below.
    import logging

    class _FallbackLog:
        _logger = logging.getLogger(__name__)

        def info(self, event: str, **kw: Any) -> None:
            extra = " ".join(f"{k}={v}" for k, v in kw.items())
            self._logger.info("%s", f"{event} {extra}".rstrip())

        def warning(self, event: str, **kw: Any) -> None:
            extra = " ".join(f"{k}={v}" for k, v in kw.items())
            self._logger.warning("%s", f"{event} {extra}".rstrip())

    log = _FallbackLog()  # type: ignore[assignment]

#: Canonical podman config the fix lands in (halo150 R4).
CONTAINERS_CONF = Path("/etc/containers/containers.conf")

#: Default smoke image. The apparmor profile load fails BEFORE the image is
#: pulled/run, so any image would do for detection — but on an air-gapped or
#: mirrored-registry host (installer/lib/preflight.sh's
#: HAL0_CONTAINER_SMOKE_IMAGE override) quay.io itself may be unreachable, in
#: which case a hardcoded quay.io image here would fail the PULL, get
#: misclassified as "unrelated", and skip the fix even on a genuinely
#: apparmor-broken host. `_default_smoke_argv()` below honours the same
#: HAL0_CONTAINER_SMOKE_IMAGE env var so the CLI entry (`_main`) always probes
#: with whatever image the rest of the installer is actually configured to
#: use. No trailing command override (e.g. `true`) — the default entrypoint
#: matches installer/lib/preflight.sh's own smoke shape and avoids a false
#: "unrelated" exec-not-found classification on a distroless image once the
#: real (apparmor) problem is already fixed.
_DEFAULT_SMOKE_IMAGE = "quay.io/podman/hello"
_SMOKE_ARGV: tuple[str, ...] = ("podman", "run", "--rm", _DEFAULT_SMOKE_IMAGE)


def _default_smoke_argv() -> tuple[str, ...]:
    """Smoke argv for the CLI entry, honouring HAL0_CONTAINER_SMOKE_IMAGE."""
    image = os.environ.get("HAL0_CONTAINER_SMOKE_IMAGE", _DEFAULT_SMOKE_IMAGE)
    return ("podman", "run", "--rm", image)


#: Substrings that mark the unconfined-LXC AppArmor profile-load failure in
#: `<rt> run`'s combined output. Requires "apparmor" AND at least one of the
#: more specific shapes below — mirrors (and must stay in lockstep with)
#: installer/lib/preflight.sh's `_is_apparmor_profile_load_failure`, which
#: runs this same classification a layer earlier (before the venv/this module
#: exist) on the raw shell smoke-test output. Two independent failure text
#: shapes are both real-world observed: the OCI-runtime wrapper message
#: ("install profile containers-default apparmor: exit status 243") and the
#: raw `apparmor_parser` failure ("apparmor_parser: ... Access denied").
_APPARMOR_REQUIRED_TOKEN = "apparmor"
_APPARMOR_SIGNATURE_ANY: tuple[str, ...] = (
    "install profile containers-default",
    "exit status 243",
)
#: ``apparmor_parser`` and ``access denied`` on the SAME line, in that order —
#: exactly preflight.sh's ``apparmor_parser.*access denied`` (grep is
#: line-based). A bare "access denied" elsewhere in the output does not count.
_APPARMOR_PARSER_DENIED_RE = re.compile(r"apparmor_parser.*access denied")

#: #3234 — guest AppArmor profiles that ship ``flags=(unconfined)`` on Ubuntu
#: 24.04 and, inside an UNPRIVILEGED LXC, deny every podman ``socket()``.
GUEST_UNCONFINED_PROFILES: tuple[str, ...] = (
    "podman",
    "crun",
    "buildah",
    "runc",
    "rootlesskit",
    "slirp4netns",
)
#: Only a profile whose text carries this token is touched — an operator who
#: switched one to enforce mode keeps it.
_UNCONFINED_FLAG_TOKEN = "flags=(unconfined)"
#: Smoke-output signature of the #3234 denial (matched case-insensitively).
#: Anchored on the ``: `` that precedes ``socket:`` in real output
#: (``dial udp 9.9.9.9:53: socket: permission denied``) so a path such as
#: ``open /run/podman/podman.socket: permission denied`` does not match.
_SOCKET_DENIED_TOKEN = ": socket: permission denied"
_NS_LEVEL_FILE_DEFAULT = "/sys/kernel/security/apparmor/.ns_level"


def apparmor_d_root() -> Path:
    """AppArmor profile dir; ``HAL0_APPARMOR_D`` overrides it (tests)."""
    return Path(os.environ.get("HAL0_APPARMOR_D", "/etc/apparmor.d"))


def apparmor_ns_level_file() -> Path:
    """AppArmor policy-namespace level file; ``HAL0_APPARMOR_NS_LEVEL_FILE`` overrides it (tests)."""
    return Path(os.environ.get("HAL0_APPARMOR_NS_LEVEL_FILE", _NS_LEVEL_FILE_DEFAULT))


def _apparmor_ns_level_raw() -> str:
    """Stripped text of the ns-level file, or ``"unreadable"`` if it cannot be read."""
    try:
        return apparmor_ns_level_file().read_text(encoding="utf-8").strip()
    except OSError:
        return "unreadable"


def _in_nested_apparmor_namespace() -> bool:
    """True iff ``.ns_level`` parses as a plain integer > 0 (a nested policy namespace)."""
    raw = _apparmor_ns_level_raw()
    return re.fullmatch(r"[0-9]+", raw) is not None and int(raw) > 0


@dataclass
class ApparmorPreflightResult:
    """Outcome of :func:`ensure_podman_apparmor_usable`.

    ``outcome`` is one of:

    * ``"ok"``          — the initial smoke passed; nothing written.
    * ``"fixed"``       — apparmor failure detected, config written, retry passed.
    * ``"already"``     — apparmor failure detected but the config was already
                          set (idempotent rerun); retry passed / attempted.
    * ``"unrelated"``   — the smoke failed for a NON-apparmor reason; untouched.
    * ``"retry_failed"``— config written but the retry smoke still failed.
    * ``"no_podman"``   — podman is not installed / not on PATH.
    * ``"write_refused"`` — the config is a symlink whose target is not a
                          root-owned file in a root-only directory, so nothing
                          was written (``detail`` says why).
    * ``"guest_profiles_disabled"`` — #3234: the smoke failed with
                          ``socket: permission denied`` inside a nested AppArmor
                          namespace and the guest's ``flags=(unconfined)``
                          profiles were disabled; ``disabled`` lists them,
                          ``fixed`` says whether the retry smoke passed,
                          ``unload_failed`` lists the ones whose
                          ``apparmor_parser -R`` failed (the disable symlink
                          is in place either way) and ``detail`` carries the
                          retry's error and/or the unload failures. When the
                          retry failed, the links THIS run created were removed
                          again and listed in ``rolled_back`` (and left out of
                          ``disabled``). (A root AppArmor namespace, or no such profile file,
                          yields ``"unrelated"`` with nothing changed.)
    """

    outcome: str
    wrote_config: bool = False
    detail: str | None = None
    #: ``guest_profiles_disabled`` only: did the retry smoke pass?
    fixed: bool = False
    #: ``guest_profiles_disabled`` only: the profile names that were disabled.
    disabled: list[str] = field(default_factory=list)
    #: ``guest_profiles_disabled`` only: the subset of ``disabled`` whose
    #: ``apparmor_parser -R`` failed or could not run, so the profile may still
    #: be loaded until the next profile reload / reboot.
    unload_failed: list[str] = field(default_factory=list)
    #: ``guest_profiles_disabled`` only: profiles that already had a
    #: ``disable/<name>`` entry before this run (the operator's own, or an earlier
    #: run's). Never rolled back, never offered in the revert command.
    preexisting: list[str] = field(default_factory=list)
    #: ``guest_profiles_disabled`` only: profiles this run disabled and then
    #: re-enabled because the retry smoke still failed.
    rolled_back: list[str] = field(default_factory=list)
    #: ``guest_profiles_disabled`` only: profiles whose disable link could not be
    #: created (``OSError``); the remaining profiles were still processed.
    link_failed: list[str] = field(default_factory=list)


def _smoke(run: Callable[..., Any], argv: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
    return run(  # nosec B603 — fixed argv from this module
        list(argv),
        capture_output=True,
        text=True,
        check=False,
    )


def _is_apparmor_failure(proc: subprocess.CompletedProcess[str]) -> bool:
    if proc.returncode == 0:
        return False
    blob = f"{proc.stdout or ''}\n{proc.stderr or ''}".lower()
    if _APPARMOR_REQUIRED_TOKEN not in blob:
        return False
    if any(sig in blob for sig in _APPARMOR_SIGNATURE_ANY):
        return True
    return any(_APPARMOR_PARSER_DENIED_RE.search(line) for line in blob.splitlines())


def _is_unconfined_profile_network_denial(proc: subprocess.CompletedProcess[str]) -> bool:
    """#3234 signature: ``: socket: permission denied`` and NOT the #1563 shape."""
    if proc.returncode == 0:
        return False
    blob = f"{proc.stdout or ''}\n{proc.stderr or ''}".lower()
    return _SOCKET_DENIED_TOKEN in blob and not _is_apparmor_failure(proc)


#: First token of a profile block header, applied to a comment-stripped,
#: whitespace-stripped line that ends with ``{``: the ``profile`` keyword, a bare
#: attachment path (``/usr/bin/podman flags=(...) {``) or an attachment variable
#: (``@{exec_path} {``). ``^hat`` blocks are not profiles of their own (they
#: belong to the enclosing profile) and rules never end with ``{``.
_PROFILE_HEADER_START_RE = re.compile(r"(?:profile\s|/|@\{)")


def _profile_headers(text: str) -> list[str]:
    """Profile block headers in ``text``: comment-stripped lines that open a profile.

    A header is a line that, after dropping ``#``-to-end-of-line and surrounding
    whitespace, ends with ``{`` and starts with ``profile <name>``, a bare
    ``/path`` or an ``@{var}``. ``include`` / ``abi`` / rule lines and ``}``
    lines are not headers. The Ubuntu 24.04 stubs this module targets use
    ONE-LINE headers (``profile podman /usr/bin/podman flags=(unconfined) {``);
    a header whose ``{`` sits on a following line is deliberately not recognised
    (the caller then skips the file rather than guessing).
    """
    headers: list[str] = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if line.endswith("{") and _PROFILE_HEADER_START_RE.match(line):
            headers.append(line)
    return headers


def _unconfined_stub_verdict(text: str) -> tuple[bool, str | None]:
    """``(selected, reason)`` for one profile file's text.

    Selected only when at least one profile header exists and EVERY header
    carries ``flags=(unconfined)``: disabling acts on the whole file, so a file
    that also holds an enforced profile must be left alone. ``reason`` explains
    a skip worth warning about (the file does carry an uncommented
    ``flags=(unconfined)`` token); it is ``None`` for a selected file and for a
    plain enforced profile, which is the normal case and not worth a warning.
    """
    if not any(_UNCONFINED_FLAG_TOKEN in raw.split("#", 1)[0] for raw in text.splitlines()):
        return False, None
    headers = _profile_headers(text)
    if not headers:
        return False, "no one-line profile header found (the '{' must end the header line)"
    unflagged = [h for h in headers if _UNCONFINED_FLAG_TOKEN not in h]
    if unflagged:
        return False, (
            f"profile header without {_UNCONFINED_FLAG_TOKEN}: '{unflagged[0]}' "
            "(disabling the file would unload that profile too)"
        )
    return True, None


def guest_unconfined_profiles_present(apparmor_d: Path) -> list[str]:
    """Names from :data:`GUEST_UNCONFINED_PROFILES` still marked ``flags=(unconfined)``.

    A profile counts only if its file exists under ``apparmor_d`` and EVERY
    profile block header in it (comments stripped; ``#`` starts a comment to end
    of line, so a ``# was flags=(unconfined)`` note does not count) carries
    ``flags=(unconfined)`` — see :func:`_unconfined_stub_verdict`. The disable
    symlink and ``apparmor_parser -R`` act on the WHOLE file, so a customised
    file that holds an enforced profile next to an unconfined one is skipped
    (logged at warning with the reason) rather than losing the enforced one.
    Order follows ``GUEST_UNCONFINED_PROFILES``.
    """
    present: list[str] = []
    for name in GUEST_UNCONFINED_PROFILES:
        try:
            text = (apparmor_d / name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        selected, reason = _unconfined_stub_verdict(text)
        if selected:
            present.append(name)
        elif reason is not None:
            log.warning("containers_apparmor.profile_skipped", profile=name, reason=reason)
    return present


def _disable_guest_unconfined_profiles(
    apparmor_d: Path, run: Callable[..., Any], names: list[str] | None = None
) -> tuple[list[str], list[str], list[str]]:
    """Disable every present guest unconfined profile.

    Returns ``(names, unload_failed, link_failed)``.

    Per profile: ``<apparmor_d>/disable/<name>`` becomes a symlink to
    ``<apparmor_d>/<name>`` (an existing link or file is replaced), then
    ``apparmor_parser -R <profile>`` unloads it. A non-zero parser exit — or a
    missing ``apparmor_parser`` — is logged at warning, recorded in
    ``unload_failed`` and otherwise ignored: the symlink already makes the
    disable persistent across reboots, and the caller re-smokes. The link is
    created BEFORE the unload, so ``names`` alone does not prove the profile is
    no longer loaded; ``unload_failed`` is the subset that may still be. An
    ``OSError`` creating one profile's link (``mkdir`` / ``unlink`` /
    ``symlink``) is logged, recorded in ``link_failed`` and does not abort the
    rest; such a profile is left out of ``names``. Idempotent.
    """
    if names is None:
        names = guest_unconfined_profiles_present(apparmor_d)
    if not names:
        return [], [], []
    disable_dir = apparmor_d / "disable"
    handled: list[str] = []
    unload_failed: list[str] = []
    link_failed: list[str] = []
    for name in names:
        link = disable_dir / name
        try:
            disable_dir.mkdir(parents=True, exist_ok=True)
            if link.is_symlink() or link.exists():
                link.unlink()
            os.symlink(apparmor_d / name, link)
        except OSError as exc:
            log.warning("containers_apparmor.link_failed", profile=name, err=str(exc)[:200])
            link_failed.append(name)
            continue
        handled.append(name)
        try:
            proc = run(  # nosec B603 — fixed argv from this module
                ["apparmor_parser", "-R", str(apparmor_d / name)],
                capture_output=True,
                text=True,
            )
        except FileNotFoundError:
            log.warning("containers_apparmor.parser_missing", profile=name)
            unload_failed.append(name)
            continue
        if proc.returncode != 0:
            log.warning(
                "containers_apparmor.parser_remove_failed",
                profile=name,
                rc=proc.returncode,
                err=(proc.stderr or proc.stdout or "").strip()[:200],
            )
            unload_failed.append(name)
        else:
            log.info("containers_apparmor.disabled_guest_profile", profile=name)
    return handled, unload_failed, link_failed


def _rollback_guest_profiles(
    apparmor_d: Path, run: Callable[..., Any], names: list[str]
) -> list[str]:
    """Undo :func:`_disable_guest_unconfined_profiles` for ``names``; return those undone.

    Removes ``<apparmor_d>/disable/<name>`` (only when it is still a symlink —
    anything else is left alone) and reloads the profile with
    ``apparmor_parser -r``. A reload that fails or cannot run is logged; the
    link is gone either way, so the next profile reload / reboot restores it.
    """
    undone: list[str] = []
    for name in names:
        link = apparmor_d / "disable" / name
        try:
            if not link.is_symlink():
                continue
            link.unlink()
        except OSError as exc:
            log.warning(
                "containers_apparmor.rollback_unlink_failed", profile=name, err=str(exc)[:200]
            )
            continue
        undone.append(name)
        try:
            proc = run(  # nosec B603 — fixed argv from this module
                ["apparmor_parser", "-r", str(apparmor_d / name)],
                capture_output=True,
                text=True,
            )
        except FileNotFoundError:
            log.warning("containers_apparmor.rollback_parser_missing", profile=name)
            continue
        if proc.returncode != 0:
            log.warning(
                "containers_apparmor.rollback_reload_failed",
                profile=name,
                rc=proc.returncode,
                err=(proc.stderr or proc.stdout or "").strip()[:200],
            )
    return undone


def disable_guest_unconfined_profiles(apparmor_d: Path, run: Callable[..., Any]) -> list[str]:
    """Disable every present guest unconfined profile; return the names handled.

    See :func:`_disable_guest_unconfined_profiles` (which also reports the
    profiles whose unload failed). Idempotent.
    """
    return _disable_guest_unconfined_profiles(apparmor_d, run)[0]


#: Box mode: the pasta / passt user-mode networking helpers. Their stock
#: profiles are ENFORCING (no ``flags=(unconfined)``), so the unconfined-stub
#: guard above cannot select them; inside a nested AppArmor namespace they
#: still deny the helper's namespace setup. Named explicitly and only ever
#: acted on when ``ns_level`` > 0.
NESTED_BOX_PROFILES: tuple[str, ...] = ("usr.bin.pasta", "usr.bin.passt")


def nested_disable_list(apparmor_d: Path, ns_level: int) -> list[str]:
    """Profile file names to disable for a podman box on this host.

    ``ns_level`` <= 0 (bare metal, privileged container: the root AppArmor
    namespace) returns ``[]``: there those profiles are the host's own policy
    and nothing may be disabled. Nested, the list is the existing #3234 set
    (:func:`guest_unconfined_profiles_present`, ``flags=(unconfined)`` stubs
    only) plus any of :data:`NESTED_BOX_PROFILES` that exist as regular files
    under ``apparmor_d``. Fixed names only; never a glob.
    """
    if ns_level <= 0:
        return []
    names = guest_unconfined_profiles_present(apparmor_d)
    for name in NESTED_BOX_PROFILES:
        if (apparmor_d / name).is_file() and name not in names:
            names.append(name)
    return names


def _ns_level_value() -> int:
    """``.ns_level`` as an int; unreadable or malformed reads as 0 (not nested)."""
    raw = _apparmor_ns_level_raw()
    return int(raw) if re.fullmatch(r"[0-9]+", raw) else 0


def _nested_box_main(run: Callable[..., Any] = subprocess.run) -> int:
    """``--nested-box``: disable :func:`nested_disable_list`; exit 0 when not nested."""
    level = _ns_level_value()
    if level <= 0:
        print(f"apparmor-nested-box: root AppArmor namespace (.ns_level={level}); nothing changed")
        return 0
    root = apparmor_d_root()
    wanted = nested_disable_list(root, level)
    # Disabled before this run (by the operator, or by an earlier run that
    # already recorded it): never offered for revert, so the box launcher's
    # uninstall only undoes what it changed.
    already = {n for n in wanted if (root / "disable" / n).is_symlink()}
    names, unload_failed, link_failed = _disable_guest_unconfined_profiles(root, run, wanted)
    print(f"apparmor-nested-box: disabled {', '.join(names) or 'nothing'}")
    if link_failed:
        print(f"apparmor-nested-box: could not disable: {', '.join(link_failed)}")
    if unload_failed:
        print(f"apparmor-nested-box: unload failed (symlink in place): {', '.join(unload_failed)}")
    for n in names:
        if n not in already:
            print(f"revert: rm {root}/disable/{n} && apparmor_parser -r {root}/{n}")
    return 0


def _apparmor_already_unconfined(conf_path: Path) -> bool:
    """True iff ``containers.apparmor_profile`` is already ``"unconfined"``."""
    try:
        data = tomllib.loads(conf_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return False
    containers = data.get("containers")
    if not isinstance(containers, dict):
        return False
    return containers.get("apparmor_profile") == "unconfined"


#: Matches a TOML table header, tolerating an inline comment after the
#: closing bracket (e.g. ``[containers] # operator settings``). A naive
#: ``stripped.endswith("]")`` check misses that shape entirely, fails to
#: recognize an existing ``[containers]`` section, and appends a SECOND
#: ``[containers]`` header below — invalid TOML
#: (``Cannot declare ('containers',) twice``) that corrupts the host's
#: podman config.
_SECTION_HEADER_RE = re.compile(r"^\[([^\[\]]+)\]")


def _section_header(line: str) -> str | None:
    """Return the bracketed table name if ``line`` is a section header."""
    stripped = line.strip()
    if not stripped.startswith("["):
        return None
    m = _SECTION_HEADER_RE.match(stripped)
    return m.group(1).strip() if m else None


#: The one line this module writes. The uninstaller removes only a line that is
#: exactly this one (see :func:`undo_unconfined`).
_APPARMOR_LINE = 'apparmor_profile = "unconfined"'
#: First line of a ``containers.conf`` this module created from nothing.
_CREATED_HEADER = "# hal0-managed (halo150 R4) — unconfined-LXC apparmor fix.\n"

#: #4008: where the record of what the setting was before lives. ``/etc/hal0``
#: is hal0's own configuration directory (``hermes-python.env`` sits beside it).
APPARMOR_RECORD = Path("/etc/hal0/containers-apparmor-previous")


@dataclass(frozen=True)
class _PriorState:
    """What ``containers.conf`` held before :func:`_plan_apparmor_write` changed it."""

    #: The raw ``apparmor_profile`` line that was replaced, or ``None`` if absent.
    previous_line: str | None
    #: The file did not exist; this module created it.
    file_created: bool
    #: There was no ``[containers]`` table; this module appended one.
    section_added: bool


def _plan_apparmor_write(conf_path: Path) -> tuple[str, _PriorState]:
    """The text ``containers.conf`` should hold, and what it held before.

    Preserves any existing content: replaces an existing ``apparmor_profile``
    line inside ``[containers]``, inserts the key into an existing
    ``[containers]`` section, or appends a fresh section. Reads only.
    """
    line = _APPARMOR_LINE
    if not conf_path.exists():
        body = f"{_CREATED_HEADER}[containers]\n{line}\n"
        return body, _PriorState(previous_line=None, file_created=True, section_added=True)

    existing = conf_path.read_text(encoding="utf-8").splitlines()
    out: list[str] = []
    in_containers = False
    inserted = False
    replaced = False
    previous: str | None = None
    for raw in existing:
        section = _section_header(raw)
        if section is not None:
            # Leaving a section: if we were in [containers] and never inserted,
            # add the key just before the next section header.
            if in_containers and not inserted and not replaced:
                out.append(line)
                inserted = True
            in_containers = section == "containers"
            out.append(raw)
            continue
        stripped = raw.strip()
        if in_containers and stripped.startswith("apparmor_profile"):
            if previous is None:
                previous = raw
            out.append(line)
            replaced = True
            continue
        out.append(raw)
    if in_containers and not inserted and not replaced:
        out.append(line)
        inserted = True
    section_added = False
    if not in_containers and not inserted and not replaced:
        # No [containers] section anywhere — append a fresh one.
        out.append("[containers]")
        out.append(line)
        section_added = True

    prior = _PriorState(previous_line=previous, file_created=False, section_added=section_added)
    return "\n".join(out) + "\n", prior


class _LinkRefused(OSError):
    """``containers.conf`` is a symlink that this module will not write through."""


def _conf_target(path: Path, owners: frozenset[int] | None = None) -> Path:
    """Where a write for ``path`` goes: ``path`` itself, or the target of a symlink.

    A plain replace of a symlink swaps the link for a regular file, so an admin
    who keeps ``containers.conf`` in a managed location (a link into a
    configuration tree) would lose the link. Both the install-time writer and
    the undo write to the link's target instead, but only when that target is a
    regular file owned by a trusted account (:func:`_trusted_record_owners`) that
    others cannot write, in a directory such an account owns and others cannot
    write, and EVERY directory above it up to ``/`` must be owned by a trusted
    account too and not writable by group or others (a sticky directory such as
    ``/tmp`` is accepted above the target's own directory: an entry in it cannot
    be renamed or removed by a stranger): otherwise an account that can change the
    link, its directory or a directory above it could steer a root-run write.
    Anything else raises :class:`_LinkRefused` with a message that names the link
    and its target.
    """
    if not path.is_symlink():
        return path
    if owners is None:
        owners = _trusted_record_owners()
    real = Path(os.path.realpath(path))
    why = "which is not a root-owned file in a root-only directory"
    try:
        file_info, dir_info = real.stat(), real.parent.stat()
    except OSError as exc:
        raise _LinkRefused(
            f"{path} is a symlink to {real}, which cannot be read ({exc.strerror}); not written"
        ) from exc
    if (
        not stat.S_ISREG(file_info.st_mode)
        or file_info.st_uid not in owners
        or dir_info.st_uid not in owners
        or stat.S_IMODE(file_info.st_mode) & 0o022
        or stat.S_IMODE(dir_info.st_mode) & 0o022
    ):
        raise _LinkRefused(f"{path} is a symlink to {real}, {why}; not written")
    for ancestor in real.parent.parents:
        try:
            info = ancestor.stat()
        except OSError as exc:
            raise _LinkRefused(
                f"{path} is a symlink to {real}, whose directory {ancestor} cannot be read"
                f" ({exc.strerror}); not written"
            ) from exc
        loose = stat.S_IMODE(info.st_mode) & 0o022
        sticky = bool(info.st_mode & stat.S_ISVTX)
        if info.st_uid not in owners or (loose and not sticky):
            raise _LinkRefused(
                f"{path} is a symlink to {real}, whose parent directory {ancestor} is not owned"
                " by root or is writable by others; not written"
            )
    return real


def _write_apparmor_unconfined(conf_path: Path, *, record_path: Path | None = None) -> None:
    """Idempotently set ``[containers] apparmor_profile = "unconfined"``.

    Atomic (tmp+replace). When ``record_path`` is given, a record of what the
    setting was before is written FIRST, so a crash between the two leaves a
    record that the undo treats as stale rather than a change nobody can
    attribute. A record that cannot be written is logged and never stops the
    fix: the installer's job is to get podman working. A symlinked
    ``conf_path`` is written through to its target, or refused before anything
    is written (:func:`_conf_target`).
    """
    conf_path.parent.mkdir(parents=True, exist_ok=True)
    conf_path = _conf_target(conf_path)
    body, prior = _plan_apparmor_write(conf_path)
    record_written = False
    if record_path is not None:
        try:
            _write_record(record_path, prior)
            record_written = True
        except OSError as exc:
            log.warning(
                "containers_apparmor.record_failed", record=str(record_path), err=str(exc)[:200]
            )
    try:
        _atomic_write(conf_path, body)
    except OSError:
        # The setting was not written, so the record describes a change that
        # did not happen: a later uninstall would take an identical hand-added
        # line for hal0's. Drop it, then let the failure through as before.
        if record_written and record_path is not None:
            with contextlib.suppress(OSError):
                record_path.unlink(missing_ok=True)
        raise


def _atomic_write(path: Path, content: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(path)


def _record_path_for(conf_path: Path, explicit: Path | None) -> Path | None:
    """Where the record for ``conf_path`` goes; ``None`` means keep no record.

    An explicit path wins, then ``HAL0_APPARMOR_RECORD`` (tests). Otherwise the
    record is kept only for the real ``/etc/containers/containers.conf``: a run
    against any other file (a test, ``HAL0_APPARMOR_CONF``) must not leave
    something under ``/etc/hal0``.
    """
    if explicit is not None:
        return explicit
    env = os.environ.get("HAL0_APPARMOR_RECORD")
    if env:
        return Path(env)
    return APPARMOR_RECORD if conf_path == CONTAINERS_CONF else None


_RECORD_VERSION = 1
#: The record is written as UTF-8 (``ensure_ascii=False``), so the worst accepted
#: previous line costs 4 bytes per character: 400 characters * 4 bytes = 1600
#: bytes, plus the key and ``=`` (about 20) and the other fields and braces
#: (about 130), about 1750 bytes. 4096 leaves more than twice that, so an honest
#: record is never refused by the size check in :func:`_read_record`.
_RECORD_MAX_BYTES = 4096
#: The only shape a recorded previous line may have: one ``apparmor_profile``
#: assignment (blanks and tabs only around the key and the ``=``) with no
#: control character except tab: no line break, no NUL, no escape, no DEL, and
#: no lone surrogate (it cannot be encoded to UTF-8 when the line is put back).
#: Tabs and non-ASCII text (a comment) are what an operator's earlier line may
#: hold, and the owner check in :func:`_read_record` is the trust boundary, so
#: they are allowed. Anything else is not a record this module wrote.
_PREVIOUS_LINE_RE = re.compile(
    r"[ \t]*apparmor_profile[ \t]*=[^\x00-\x08\x0a-\x1f\x7f\ud800-\udfff]{0,400}"
)


def _trusted_record_owners() -> frozenset[int]:
    """Accounts whose record is believed: root, or whoever runs this.

    Mirrors ``hal0.security.nofollow._trusted_uids`` (this module also runs as a
    bare script, where ``hal0`` need not be importable). As root that is root
    only; as a test user it is that user's own files.
    """
    return frozenset({0, os.geteuid()})


def _write_record(path: Path, prior: _PriorState) -> None:
    """Write the record atomically, mode 0644. It holds a config line, no secrets."""
    payload = {
        "version": _RECORD_VERSION,
        "setting": "apparmor_profile",
        "previous": "absent" if prior.previous_line is None else "line",
        "line": prior.previous_line,
        "file_created": prior.file_created,
        "section_added": prior.section_added,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    try:
        try:
            os.fchmod(fd, 0o644)
            line = json.dumps(payload, sort_keys=True, ensure_ascii=False) + "\n"
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


@dataclass(frozen=True)
class _Record:
    previous_line: str | None
    file_created: bool
    section_added: bool


def _read_record(path: Path, owners: frozenset[int] | None = None) -> tuple[str, _Record | None]:
    """``("none", None)``, ``("bad", None)`` or ``("ok", record)``.

    The directory is writable by hal0's service account, and this runs as root,
    so the record is input from a less-privileged account. It is opened without
    following a symlink and without blocking (a FIFO would otherwise hang the
    open), and on the open descriptor it must be a small regular file owned by
    a trusted account (``owners``, default :func:`_trusted_record_owners`) with a
    single link, of exactly the shape :func:`_write_record` produces.

    Known limit (decision, #4008 follow-up): the record is not bound to one
    install. A root-written record can be renamed aside and back by the service
    account (it may write this directory) after a later install; the worst
    outcome is that an earlier recorded value is restored, or the unconfined line
    removed, in a file that still holds exactly the line this module writes.
    Binding it (an install id kept in a root-only place the undo compares) needs a
    second root-only store the installer does not have, so it is stated here and
    in ``docs/getting-started/install.mdx`` instead.
    """
    if owners is None:
        owners = _trusted_record_owners()
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return "none", None
    except OSError:
        return "bad", None
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid not in owners
            or info.st_nlink != 1
            or info.st_size > _RECORD_MAX_BYTES
        ):
            return "bad", None
        raw = os.read(fd, _RECORD_MAX_BYTES + 1)
    except OSError:
        return "bad", None
    finally:
        os.close(fd)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return "bad", None
    if (
        not isinstance(data, dict)
        or data.get("version") != _RECORD_VERSION
        or data.get("setting") != "apparmor_profile"
        or not isinstance(data.get("file_created"), bool)
        or not isinstance(data.get("section_added"), bool)
    ):
        return "bad", None
    previous, line = data.get("previous"), data.get("line")
    if previous == "absent" and line is None:
        previous_line = None
    elif previous == "line" and isinstance(line, str) and _PREVIOUS_LINE_RE.fullmatch(line):
        previous_line = line
    else:
        return "bad", None
    return "ok", _Record(previous_line, data["file_created"], data["section_added"])


@dataclass(frozen=True)
class UndoResult:
    """Outcome of :func:`undo_unconfined`; ``message`` is empty when there is nothing to say.

    ``outcome`` is one of ``restored``, ``removed_file``, ``left_link``, ``left_changed``,
    ``stale_record_removed``, ``no_record_unconfined``, ``nothing``,
    ``bad_record``, ``unreadable`` and ``write_failed``.
    """

    outcome: str
    message: str = ""


def unmanaged_unconfined_note(conf_path: Path) -> str:
    """The one sentence for an ``unconfined`` setting hal0 has no record of setting.

    Also printed, word for word, by ``installer/uninstall.sh`` when no usable
    Python is left to ask (a test holds the two together).
    """
    return (
        f"{conf_path} sets {_APPARMOR_LINE} under [containers], which hal0 may have set on an "
        "earlier install and which makes containers on this host run without AppArmor "
        "confinement; hal0 left it as it is, so delete that line from the file if you do not "
        "want it."
    )


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """Replace ``path`` with ``data``, keeping its mode and owner. ``OSError`` on failure."""
    info = path.stat()
    tmp = path.with_name(f".{path.name}.hal0-undo")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        try:
            os.fchmod(fd, stat.S_IMODE(info.st_mode))
            with contextlib.suppress(PermissionError):  # not root: the file is ours anyway
                os.fchown(fd, info.st_uid, info.st_gid)
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view) :]
            os.fsync(fd)  # the data is on disk before the rename makes it the file
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def _containers_key_lines(lines: list[str]) -> list[int]:
    """Indexes of ``apparmor_profile`` lines inside ``[containers]``."""
    found: list[int] = []
    in_containers = False
    for i, raw in enumerate(lines):
        section = _section_header(raw)
        if section is not None:
            in_containers = section == "containers"
        elif in_containers and raw.strip().startswith("apparmor_profile"):
            found.append(i)
    return found


def _put_back_note(where: str = "in that file") -> str:
    """What to say after the setting is gone: the cost, and the line to put back."""
    return (
        "podman is back to its default AppArmor profile on this host. hal0 had set that line "
        "because containers could not start here without it, so if you still use podman on this "
        f"host and it fails to start containers, put {_APPARMOR_LINE} back under [containers] "
        f"{where}."
    )


def _restored_value_note() -> str:
    """What to say after a previous value is back: podman may fail as it did before."""
    return (
        "podman now uses that earlier value on this host. hal0 had set "
        f"{_APPARMOR_LINE} because containers could not start here without it, so if you "
        "still use podman on this host and it fails to start containers, replace the "
        f"restored line with {_APPARMOR_LINE} (do not add a second apparmor_profile key: "
        "TOML rejects a repeated key)."
    )


def undo_unconfined(
    conf_path: Path | None = None,
    record_path: Path | None = None,
    *,
    record_owner: int | None = None,
) -> UndoResult:
    """Undo ``apparmor_profile = "unconfined"`` if, and only if, hal0 demonstrably set it.

    hal0 demonstrably set it when the record written at install time exists AND
    ``[containers]`` still holds exactly the line this module writes. Then the
    previous state is restored (the line removed, or the previous line put
    back) and the record removed; every other byte of the file stays. A value
    the person changed since is left alone (the record is removed: it no longer
    describes the file). With no record the file is never changed; if it holds
    the unconfined setting the result says so (:func:`unmanaged_unconfined_note`).

    The record is input from a less-privileged account (see :func:`_read_record`):
    only one owned by root or by the account running this (see
    :func:`_trusted_record_owners`; as root, root only) is believed. A direct
    call may name the one owning uid with ``record_owner`` instead.
    """
    conf = conf_path if conf_path is not None else CONTAINERS_CONF
    record = _record_path_for(conf, record_path)
    owners = None if record_owner is None else frozenset({record_owner})
    kind, rec = ("none", None) if record is None else _read_record(record, owners)

    try:
        text = conf.read_bytes().decode("utf-8")
    except FileNotFoundError:
        text = ""
    except (OSError, UnicodeDecodeError):
        if kind == "none":
            return UndoResult("nothing")  # no record: hal0 has nothing to say about this file
        return UndoResult("unreadable", f"{conf}: could not be read as text, so it was left alone.")
    lines = text.splitlines(keepends=True)
    keys = _containers_key_lines(lines)
    holds_unconfined = any(lines[i].strip() == _APPARMOR_LINE for i in keys)

    if kind == "bad":
        note = f"{record}: is not a record hal0 wrote, so it was left alone and {conf} was not changed."
        if holds_unconfined:
            note += " " + unmanaged_unconfined_note(conf)
        return UndoResult("bad_record", note)
    if rec is None or record is None:
        if holds_unconfined:
            return UndoResult("no_record_unconfined", unmanaged_unconfined_note(conf))
        return UndoResult("nothing")

    def done(outcome: str, message: str = "") -> UndoResult:
        """Remove the record (it no longer describes the file) and report."""
        try:
            record.unlink(missing_ok=True)
        except OSError:
            note = f"{record}: could not be removed; delete it by hand."
            message = f"{message} {note}" if message else note
        return UndoResult(outcome, message)

    if not keys:
        return done("stale_record_removed")  # the person already removed it
    if len(keys) != 1 or lines[keys[0]].strip() != _APPARMOR_LINE:
        return done(
            "left_changed",
            f"{conf}: apparmor_profile is no longer the {_APPARMOR_LINE!r} line hal0 wrote, "
            "so it was left as it is.",
        )

    idx = keys[0]
    raw = lines[idx]
    ending = raw[len(raw.rstrip("\r\n")) :]
    # What to do by hand if the write fails. The record is no promise of a later
    # try: the same uninstall removes the code that reads it, and --purge the
    # record itself, so the exact line goes in the message instead.
    if rec.previous_line is None:
        by_hand = f"delete the line {_APPARMOR_LINE} under [containers] in {conf}"
        if rec.file_created:
            by_hand += " (or the whole file, if nothing else is in it: hal0 created it)"
    else:
        by_hand = (
            f"replace the line {_APPARMOR_LINE} under [containers] with "
            f"{rec.previous_line.strip()} in {conf}"
        )
    try:
        if rec.previous_line is None:
            if rec.file_created and text == f"{_CREATED_HEADER}[containers]\n{_APPARMOR_LINE}\n":
                if conf.is_symlink():
                    # hal0 created a file but not this link: deleting the target
                    # would leave the person's link pointing at nothing and
                    # delete a file in another tree, so both stay.
                    real = os.path.realpath(conf)
                    return done(
                        "left_link",
                        f"{conf}: is a link to {real}, which holds only the {_APPARMOR_LINE} "
                        "hal0 set; hal0 did not create the link, so neither the link nor "
                        f"{real} was changed. To undo it by hand, delete the line "
                        f"{_APPARMOR_LINE} under [containers] in {real}, or remove {real} "
                        f"and the link {conf} if nothing else uses them.",
                    )
                conf.unlink()
                return done(
                    "removed_file",
                    f"{conf}: removed, because hal0 created it only to set {_APPARMOR_LINE}. "
                    + _put_back_note("in a new file there"),
                )
            drop = {idx}
            if (
                rec.section_added
                and idx == len(lines) - 1
                and idx > 0
                and lines[idx - 1].strip() == "[containers]"
            ):
                drop.add(idx - 1)
            new_lines = [ln for i, ln in enumerate(lines) if i not in drop]
            said = f"{conf}: removed {_APPARMOR_LINE}. " + _put_back_note()
        else:
            new_lines = [*lines[:idx], rec.previous_line + ending, *lines[idx + 1 :]]
            said = (
                f"{conf}: put the previous line back, {rec.previous_line.strip()}, "
                f"in place of the {_APPARMOR_LINE!r} hal0 had set. " + _restored_value_note()
            )
        target = _conf_target(conf, owners)  # a symlink is written through, if safe
        _atomic_write_bytes(target, "".join(new_lines).encode("utf-8"))
    except OSError as exc:
        return UndoResult(
            "write_failed",
            f"{conf}: could not be restored ({str(exc)[:400]}); to restore it by hand, {by_hand}.",
        )
    return done("restored", said)


def _remediate_guest_unconfined_profiles(
    first: subprocess.CompletedProcess[str],
    *,
    run: Callable[..., Any],
    smoke_argv: tuple[str, ...],
    apparmor_d: Path | None,
) -> ApparmorPreflightResult:
    """#3234 branch of :func:`ensure_podman_apparmor_usable`."""
    # Guard BEFORE any mutation: only a nested AppArmor policy namespace (an
    # unprivileged LXC) makes these profiles the cause. On the root namespace
    # they are the userns grant, and disabling them would break rootless podman.
    if not _in_nested_apparmor_namespace():
        return ApparmorPreflightResult(
            outcome="unrelated",
            detail=(
                "socket denial seen but AppArmor policy namespace is the root namespace "
                f"(.ns_level={_apparmor_ns_level_raw()}); not the nested-profile case, "
                "nothing changed"
            ),
        )
    root = apparmor_d if apparmor_d is not None else apparmor_d_root()
    candidates = guest_unconfined_profiles_present(root)
    preexisting = [n for n in candidates if (root / "disable" / n).is_symlink()]
    names, unload_failed, link_failed = _disable_guest_unconfined_profiles(root, run, candidates)
    if not names:
        why = (
            f"could not create the disable link for {', '.join(link_failed)}"
            if link_failed
            else "no unconfined guest AppArmor profiles "
            f"({', '.join(GUEST_UNCONFINED_PROFILES)}) found under {root}"
        )
        return ApparmorPreflightResult(
            outcome="unrelated",
            detail=f"socket denial seen, but {why}: "
            + (first.stderr or first.stdout or "").strip()[:150],
        )
    retry = _smoke(run, smoke_argv)
    fixed = retry.returncode == 0
    rolled_back: list[str] = []
    parts: list[str] = []
    if not fixed:
        parts.append((retry.stderr or retry.stdout or "").strip()[:200])
        # A false positive (the denial was not these profiles) must not leave
        # them disabled for nothing: undo only what THIS run created. Only when
        # the retry is CONCLUSIVE, i.e. every profile really unloaded: if an
        # ``apparmor_parser -R`` failed, that profile may still be loaded, the
        # retry says nothing about it, and the symlink is the operator's way
        # forward (the next reload / reboot or a manual -R), so keep it all.
        if not unload_failed:
            rolled_back = _rollback_guest_profiles(
                root, run, [n for n in names if n not in preexisting]
            )
        if rolled_back:
            parts.append(f"rolled back: {', '.join(rolled_back)}")
    if unload_failed:
        parts.append(f"unload failed: {', '.join(unload_failed)}")
    if link_failed:
        parts.append(f"could not disable: {', '.join(link_failed)}")
    return ApparmorPreflightResult(
        outcome="guest_profiles_disabled",
        detail="; ".join(p for p in parts if p) or None,
        fixed=fixed,
        disabled=[n for n in names if n not in rolled_back],
        unload_failed=[n for n in unload_failed if n not in rolled_back],
        preexisting=preexisting,
        rolled_back=rolled_back,
        link_failed=link_failed,
    )


def ensure_podman_apparmor_usable(
    *,
    run: Callable[..., Any] = subprocess.run,
    conf_path: Path = CONTAINERS_CONF,
    smoke_argv: tuple[str, ...] = _SMOKE_ARGV,
    apparmor_d: Path | None = None,
    record_path: Path | None = None,
) -> ApparmorPreflightResult:
    """Detect the unconfined-LXC apparmor failure and converge the fix.

    1. Smoke ``podman run``. Passes → ``ok`` (untouched).
    2. Failure WITHOUT the apparmor signature → ``unrelated`` (untouched).
    3. Failure WITH the signature → write ``apparmor_profile = "unconfined"``
       (skip the write if already set → ``already``) and retry the smoke.
       Retry passes → ``fixed`` / ``already``; still fails → ``retry_failed``.

    4. (#3234) Failure with ``: socket: permission denied`` and NOT the #1563
       signature → only when ``.ns_level`` (``HAL0_APPARMOR_NS_LEVEL_FILE`` /
       ``/sys/kernel/security/apparmor/.ns_level``) is an integer > 0, disable
       the guest's ``flags=(unconfined)`` podman-family AppArmor profiles under
       ``apparmor_d`` (default ``HAL0_APPARMOR_D`` / ``/etc/apparmor.d``) and
       retry once → ``guest_profiles_disabled`` (``fixed`` = retry passed;
       ``unload_failed`` = profiles whose ``apparmor_parser -R`` failed). A file
       is only disabled when EVERY profile header in it is ``flags=(unconfined)``.
       If the retry still fails and every unload succeeded, the links this run
       created are removed and the profiles reloaded (``rolled_back``); links
       that existed before, and runs with a failed unload, are kept.
       A root AppArmor namespace or no such profile present → ``unrelated``,
       nothing changed, no retry.

    Idempotent: a second call on a converged box re-smokes, passes, and returns
    ``ok`` without touching the config.

    #4008: when step 3 writes the setting itself (and only then) it first records
    what was there before in ``record_path`` (default :data:`APPARMOR_RECORD`, or
    ``HAL0_APPARMOR_RECORD``; none for a conf other than the real one), so the
    uninstaller can undo exactly that (:func:`undo_unconfined`).
    """
    try:
        first = _smoke(run, smoke_argv)
    except FileNotFoundError:
        return ApparmorPreflightResult(outcome="no_podman", detail="podman not on PATH")

    if first.returncode == 0:
        return ApparmorPreflightResult(outcome="ok")

    if not _is_apparmor_failure(first):
        if _is_unconfined_profile_network_denial(first):
            return _remediate_guest_unconfined_profiles(
                first, run=run, smoke_argv=smoke_argv, apparmor_d=apparmor_d
            )
        return ApparmorPreflightResult(
            outcome="unrelated",
            detail=(first.stderr or first.stdout or "").strip()[:200],
        )

    already = _apparmor_already_unconfined(conf_path)
    wrote = False
    if not already:
        try:
            _write_apparmor_unconfined(
                conf_path, record_path=_record_path_for(conf_path, record_path)
            )
        except _LinkRefused as exc:
            return ApparmorPreflightResult(outcome="write_refused", detail=str(exc)[:300])
        wrote = True
        log.info("containers_apparmor.wrote_unconfined", conf=str(conf_path))

    retry = _smoke(run, smoke_argv)
    if retry.returncode == 0:
        return ApparmorPreflightResult(outcome="fixed" if wrote else "already", wrote_config=wrote)
    return ApparmorPreflightResult(
        outcome="retry_failed",
        wrote_config=wrote,
        detail=(retry.stderr or retry.stdout or "").strip()[:200],
    )


#: ``_main`` exit code: the #3234 remediation ran to completion but the retry
#: smoke still failed. Distinct from 1 (``retry_failed`` / an uncaught crash);
#: preflight.sh maps it to ``_HAL0_APPARMOR_HELPER_STATE=unresolved``.
EXIT_GUEST_FIX_UNRESOLVED = 3

#: ``_main`` exit code: ``containers.conf`` is a link this module refused to
#: write through (``write_refused``), so NOTHING was written. Distinct from 1 so
#: preflight.sh can tell the person to edit the link's target by hand instead of
#: claiming a write that did not resolve the failure
#: (``_HAL0_APPARMOR_HELPER_STATE=write_refused``).
EXIT_WRITE_REFUSED = 4

__all__ = [
    "APPARMOR_RECORD",
    "CONTAINERS_CONF",
    "EXIT_GUEST_FIX_UNRESOLVED",
    "EXIT_WRITE_REFUSED",
    "GUEST_UNCONFINED_PROFILES",
    "NESTED_BOX_PROFILES",
    "ApparmorPreflightResult",
    "UndoResult",
    "apparmor_d_root",
    "apparmor_ns_level_file",
    "disable_guest_unconfined_profiles",
    "ensure_podman_apparmor_usable",
    "guest_unconfined_profiles_present",
    "nested_disable_list",
    "undo_unconfined",
    "unmanaged_unconfined_note",
]


def _undo_main() -> int:
    """``--undo`` (``installer/uninstall.sh``): undo what hal0 set, say what it found.

    Exit 0 unless the restore could not be written (1). Never runs the smoke
    test or any remediation. ``HAL0_APPARMOR_CONF`` / ``HAL0_APPARMOR_RECORD``
    override the two paths, as for the install-time run. The record must be owned
    by root or by the account running this.
    """
    conf_path = Path(os.environ.get("HAL0_APPARMOR_CONF", str(CONTAINERS_CONF)))
    result = undo_unconfined(conf_path)
    if result.message:
        # The message may quote a non-ASCII line; on a stream that cannot encode it, print
        # a replacement rather than raise after the conf was already restored.
        reconfigure = getattr(sys.stdout, "reconfigure", None)
        if reconfigure is not None:
            with contextlib.suppress(OSError, ValueError):
                reconfigure(errors="replace")
        with contextlib.suppress(UnicodeError, OSError):
            print(result.message)
    return 1 if result.outcome == "write_failed" else 0


def _main() -> int:
    """CLI entry — run both as ``python -m hal0.agents.containers_apparmor``
    (install.sh's post-install re-check) and as a bare script
    (``python containers_apparmor.py``, install.sh's early
    ``_container_runtime_gate`` remediation, #1563).

    ``--nested-box`` (podman box launcher, before hal0 or podman is usable)
    instead disables :func:`nested_disable_list` and exits 0; at ``.ns_level``
    0 it changes nothing. ``--undo`` (the uninstaller) runs
    :func:`undo_unconfined` and nothing else.

    Runs the convergent preflight and prints ``<outcome> wrote=<bool>``. Exit 0
    unless the fix did not take: ``retry_failed`` -> 1, ``write_refused`` (a
    link it will not write through, nothing written) ->
    :data:`EXIT_WRITE_REFUSED` (4), and a
    ``guest_profiles_disabled`` run whose retry smoke still failed
    (``fixed=False``) -> :data:`EXIT_GUEST_FIX_UNRESOLVED` (3), so the installer
    can surface a genuine, unresolved blocker. 3 is distinct from a crash
    (Python's own 1) so install.sh can tell "ran, did not help" from "died".

    ``HAL0_APPARMOR_CONF`` overrides the target config path — used by tests to
    point this at a throwaway file instead of the real
    ``/etc/containers/containers.conf``. ``HAL0_APPARMOR_D`` and
    ``HAL0_APPARMOR_NS_LEVEL_FILE`` likewise override the AppArmor profile dir
    (default ``/etc/apparmor.d``) and the policy-namespace level file for the
    #3234 guest-profile remediation. ``HAL0_CONTAINER_SMOKE_IMAGE`` (the
    same var installer/lib/preflight.sh's own smoke test honours) overrides
    the probe image, so an air-gapped/mirrored-registry install probes with
    an image it can actually reach instead of a hardcoded quay.io one.
    """
    if "--nested-box" in sys.argv[1:]:
        return _nested_box_main()
    if "--undo" in sys.argv[1:]:
        return _undo_main()
    conf_path = Path(os.environ.get("HAL0_APPARMOR_CONF", str(CONTAINERS_CONF)))
    result = ensure_podman_apparmor_usable(conf_path=conf_path, smoke_argv=_default_smoke_argv())
    print(f"apparmor-preflight: {result.outcome} wrote={result.wrote_config}")
    if result.detail:
        print(f"apparmor-preflight-detail: {result.detail}")
    if result.outcome == "guest_profiles_disabled":
        verdict = "retry passed" if result.fixed else "retry still failing"
        root = apparmor_d_root()
        # Only what THIS run disabled: a link that existed before is the
        # operator's, and the printed revert must not re-enable it.
        mine = [n for n in result.disabled if n not in result.preexisting]
        revert = "; ".join(f"rm {root}/disable/{n} && apparmor_parser -r {root}/{n}" for n in mine)
        notes = ""
        if result.rolled_back:
            notes += f"; rolled back (not disabled): {', '.join(result.rolled_back)}"
        if result.unload_failed:
            notes += f"; unload failed: {', '.join(result.unload_failed)}"
        if result.link_failed:
            notes += f"; could not disable: {', '.join(result.link_failed)}"
        # ASCII only: this prints before a UTF-8 stdout is guaranteed.
        print(
            f"apparmor remediation applied: disabled guest profiles {', '.join(result.disabled) or 'none'}"
            f" - {verdict}{notes}; .ns_level={_apparmor_ns_level_raw()}"
            + (f"; revert: {revert}" if revert else "")
        )
        if not result.fixed:
            return EXIT_GUEST_FIX_UNRESOLVED
    if result.outcome == "write_refused":
        return EXIT_WRITE_REFUSED
    return 1 if result.outcome == "retry_failed" else 0


if __name__ == "__main__":
    sys.exit(_main())
