"""pi driver (spec 2026-08-31 pi-agent-installable, D1-D6).

pi (upstream `earendil-works/pi`, formerly `badlogic/pi-mono`) is a
third-party CLI/TUI coding agent (``kind="cli"`` — no daemon, no
systemd unit, no TCP health-check probe; status reflects on-disk
truth). hal0's shim wires it to run against hal0 with a deliberately
minimal profile (spec D2):

1. Installer shell script (``installer/agents/pi.sh``) — installs the
   pinned ``@earendil-works/pi-coding-agent`` CLI + ``pi-mcp-adapter``.
2. Model provider — deploys the ``hal0-provider`` extension
   (``plugins/hal0-provider/``), which auto-discovers active hal0 slots
   from ``/v1/models`` and registers them as an OpenAI-compatible pi
   provider. Set as the default provider/model in ``settings.json``.
3. Memory — two wires (spec D3/D4), not one:
   a. The builtin hal0 MCP servers (``hal0-admin`` + ``hal0-memory`` —
      the same pair Hermes wires via
      ``hermes_provision._default_mcp_servers()``) upserted into pi's
      global ``~/.pi/agent/mcp.json`` (Pi's own MCP config, read by the
      pinned ``pi-mcp-adapter`` package), pointed at hal0-api's admin
      and memory MCP mounts.
   b. The ``hindsight`` extension (``plugins/hindsight/``), a vendored
      wrapper around ``@vectorize-io/hindsight-coding-agents`` pinned
      in its own ``package.json`` — resolved via ``npm install`` inside
      the *deployed* copy at install time. ``~/.hindsight/coding-agent.json``
      is seeded iff absent (shared state with other harnesses on the
      box; never overwritten once an operator or another agent has
      written it). Pi's own section of it (``harnesses.pi``) points the
      client at hal0's ``/api/memory/compat`` with the hal0-managed
      ``pi-coder`` bridge key (ADR-0058 decision 4b), so Pi's memory
      goes through the write envelope instead of straight to the engine.
4. Theme — deploys the ``hal0`` theme and sets it as default.

``pi-memory-md`` (upstream's own project-scoped markdown memory) is left
untouched — different scope from hal0's memory MCP/REST surface
(CONTEXT.md "memory").

Idempotency: every write here is an atomic tmp+rename overwrite, safe
to re-run.

``upgrade()`` is the in-place path for a box that already has pi: it
re-pins both packages, redeploys hal0's own extensions and theme, and
re-points Pi's section of the client config at the memory endpoint —
without touching anything the operator added.

pi's own config tree (``~/.pi/agent/``) is resolved from ``Path.home()``
per call, NOT cached at import time — tests rely on this to redirect
writes under a temp ``HOME`` via ``monkeypatch.setenv``.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import stat
import subprocess  # nosec B404 — required for shim
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hal0.agents.manager import AgentDriver, AgentError, AgentRefusedError, installer_script_path
from hal0.agents.pi_coder.profile_owner import foreign_entries
from hal0.config import paths as _paths
from hal0.memory.compat_client import (
    compat_url,
    is_managed_section,
    read_client_config,
    write_client_config,
)
from hal0.security import nofollow
from hal0.system import owner_fs

# MCP endpoints. Both ride the existing hal0-api process per ADR-0004 §4
# (admin) and ADR-0005 (memory). 127.0.0.1 is intentional: the bundled
# agent runs on the same box as the API; LAN-exposed MCP is Phase 9
# ("MCP client side of hal0"). The memory server is mounted at
# ``/mcp/memory`` (src/hal0/api/mcp_mount.py) but the FastMCP
# streamable-HTTP transport it serves lives one level deeper, at
# ``<mount>/mcp`` — Hermes wires the identical server the same way
# (``hermes_provision.py:1424``: "http://127.0.0.1:8080/mcp/memory/mcp").
_HAL0_API_BASE_DEFAULT = "http://127.0.0.1:8080"
_MCP_ADMIN_PATH = "/mcp/admin/mcp"
_MCP_MEMORY_PATH = "/mcp/memory/mcp"

# Builtin hal0 MCP servers wired into pi's ``~/.pi/agent/mcp.json`` at
# install time — the same pair hermes_provision wires for a bundled
# Hermes agent (``_default_mcp_servers()``: hal0-admin + hal0-memory).
# hal0-agents is deliberately NOT here: it is a separate remote service,
# not a bundled local mount on hal0-api. Name → mount-path.
_MANAGED_MCP_SERVERS: dict[str, str] = {
    "hal0-admin": _MCP_ADMIN_PATH,
    "hal0-memory": _MCP_MEMORY_PATH,
}

# Vendored extension + theme sources, deployed into pi's config tree at
# install time. These live inside the hal0 repo, not the operator's
# home — safe as module-level constants.
_PLUGINS_DIR = Path(__file__).resolve().parent / "plugins"
_PROVIDER_EXT_SRC = _PLUGINS_DIR / "hal0-provider"
_HINDSIGHT_EXT_SRC = _PLUGINS_DIR / "hindsight"
_THEME_SRC = Path(__file__).resolve().parent / "themes" / "hal0.json"

# pi-mcp-adapter pin (spec D2) — the generic MCP proxy layer used for
# hal0-memory (and anything else the operator points it at). Bump in
# lockstep with installer/agents/pi.sh and scripts/smoke-pi.sh.
_ADAPTER_PIN = "npm:pi-mcp-adapter@7.0.1"

# Every version of the adapter hal0 manages, so a re-pin replaces an older
# entry rather than leaving two adapters in ``packages``.
_ADAPTER_PREFIX = _ADAPTER_PIN.rpartition("@")[0] + "@"

# Packages hal0 manages in pi's settings.json ``packages`` array.
# Dedup'd against operator entries on every install; removed (only
# these entries) on uninstall.
#
# The deployed extensions must NOT be listed here: pi (verified on
# 0.84.4, CT105 acceptance; auto-discovery re-confirmed on 1.2.0)
# auto-discovers every directory under
# ``~/.pi/agent/extensions/``, and an explicit ``extensions/<name>``
# packages entry loads the same extension a second time — the duplicate
# ``registerTool`` calls then fail the whole extension with
# "Tool ... conflicts with .../extensions/hindsight/index.ts".
_MANAGED_PACKAGES = (_ADAPTER_PIN,)

# Older installs (and the pre-fix revision of this driver) wrote these
# double-loading entries; strip them on install and uninstall.
_LEGACY_PACKAGE_ENTRIES = ("extensions/hal0-provider", "extensions/hindsight")

# The bridge client Pi's memory client authenticates to the endpoint as. ``pi``
# itself is a reserved bridge name (``hal0.bridge.keys.RESERVED_CLIENT_NAMES``),
# so the coding client has its own identity; it is minted and rotated only as a
# hal0-managed client (``created_by`` below), never an operator's.
_PI_BRIDGE_CLIENT = "pi-coder"
_PI_BRIDGE_CREATED_BY = "system:pi-coder"

# The harness name the pinned package's Pi binding resolves its per-harness
# config section under (``createPiExtension("pi")`` in dist/pi.js). hal0
# writes only that section (``harnesses.pi.apiUrl`` / ``apiToken``, which the
# package's ``applyLayer`` lays over the flat keys), so the other harnesses
# sharing the file keep whatever they have.
_HINDSIGHT_HARNESS = "pi"

# Older drivers seeded a flat ``banks`` alias renaming the hal0 repo's bank
# (``coding-agent::hal0``) to ``coding-agent::hal0-mono``. On the endpoint the
# bank name only carries the project, so Pi's section maps the id back to
# itself and Pi's writes are tagged ``project:hal0``; the flat alias is left
# for whatever else reads it.
_HINDSIGHT_ALIAS_ID = "coding-agent::hal0"
_HINDSIGHT_LEGACY_SHARED_BANK = "coding-agent::hal0-mono"

#: Outcomes of :meth:`PiDriver._wire_memory_compat`.
COMPAT_KEPT = "kept"
COMPAT_MINTED = "minted"
COMPAT_ROTATED = "rotated"
COMPAT_REUSED = "reused"
COMPAT_SKIPPED = "skipped"

# Upstream's own built-in defaults, restored on uninstall iff hal0 was
# the active default (mirrors the pre-hal0 factory settings).
_UPSTREAM_DEFAULT_PROVIDER = "openrouter"
_UPSTREAM_DEFAULT_MODEL = "deepseek/deepseek-v4-pro"

# Marker stamped into the (world-readable) data dir at install time. pi's
# profile lands in the INVOKING user's 0700 home (~root/.pi on a stock
# box), which the hal0-api daemon (User=hal0) can never read — the marker
# is what lets the daemon's status()/list() answer without that access.
_PROFILE_MARKER = "profile.json"


def _api_base() -> str:
    """Honour HAL0_API_URL the same way the CLI does."""
    return os.environ.get("HAL0_API_URL", _HAL0_API_BASE_DEFAULT).rstrip("/")


def _is_hal0_managed_package(entry: object) -> bool:
    """True for a ``packages`` entry hal0 rewrites: an old double-loading
    extension entry or any ``pi-mcp-adapter`` pin. Matches the string form and
    the object form's ``source``; anything else is the operator's."""
    source = entry.get("source") if isinstance(entry, dict) else entry
    return isinstance(source, str) and (
        source in _LEGACY_PACKAGE_ENTRIES or source.startswith(_ADAPTER_PREFIX)
    )


def _note(message: str) -> None:
    """One line for the operator running the install or update (stderr), as
    plain text: a path in it may be the home's owner's, so a control
    character never reaches root's terminal (#4292 review)."""
    safe = "".join(
        ch if ch == "\t" or (ch.isprintable() and not 0x80 <= ord(ch) < 0xA0) else "\ufffd"
        for ch in message.replace("\n", " \u23ce ")
    )
    print(safe, file=sys.stderr)


def _known_homes() -> list[Path]:
    """Homes besides the current one whose Pi section this process keeps in
    step: root's (``sudo hal0 agent install pi`` with the default ``HOME``).
    The hal0 service account's home is not one of them: from root, the
    hal0-side helper reads and writes that section itself
    (:func:`hal0.bridge.managed_mint.mint_and_share`), so root never writes
    into a tree hal0 controls; as hal0 it is the current home. Module-level
    seam for tests."""
    import pwd

    homes: list[Path] = []
    with contextlib.suppress(KeyError):
        homes.append(Path(pwd.getpwuid(0).pw_dir))
    return homes


def _ours(section: dict[str, Any]) -> bool:
    """A ``harnesses.pi`` section hal0 may rewrite: its ``apiUrl`` absent or
    hal0's endpoint, its ``apiToken`` absent or a ``pi-coder`` bridge key."""
    return is_managed_section(section, _PI_BRIDGE_CLIENT)


#: The lock file, in hal0's state dir, that serialises Pi's memory wiring.
_PI_WIRING_LOCK = ".pi-memory-wiring.lock"


@contextlib.contextmanager
def _pi_wiring_lock() -> Iterator[None]:
    """Hold an exclusive ``flock`` on :data:`_PI_WIRING_LOCK` in ``var_lib()``.

    Two root installs at once would otherwise both read a dead key, both have
    the helper rotate, and one would be left holding a key the other's rotate
    killed. The lock covers read, helper and write. The state directory is
    opened with ``O_NOFOLLOW`` and the lock file relative to it, never
    followed if it is a symlink, opened non-blocking (a FIFO cannot hang
    this) and used only when it is a regular file. Root that creates it hands
    it to the directory's owner, so the hal0 user can take it too; an
    existing file is never chowned. No state directory (a dev box) or a lock
    that cannot be opened means no lock, never a failed install."""
    import fcntl
    import stat as _stat

    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    try:
        dfd = os.open(_paths.var_lib(), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        yield
        return
    fd = -1
    try:
        try:
            fd = os.open(_PI_WIRING_LOCK, flags, dir_fd=dfd)
        except FileNotFoundError:
            try:
                fd = os.open(_PI_WIRING_LOCK, flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dfd)
                if os.geteuid() == 0:
                    owner = os.fstat(dfd)
                    os.fchown(fd, owner.st_uid, owner.st_gid)
            except FileExistsError:
                fd = os.open(_PI_WIRING_LOCK, flags, dir_fd=dfd)
        if not _stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            fd = -1
    except OSError:
        if fd >= 0:
            os.close(fd)
        fd = -1
    finally:
        os.close(dfd)
    if fd < 0:
        yield
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


#: Mode of the directories the driver creates in the profile home, as the
#: ``mkdir``/``copytree`` it replaced left them: :meth:`PiDriver.status`, run
#: by the hal0 service account, looks inside them by path.
_PROFILE_DIR_MODE = 0o755


#: What ``Path.resolve`` raises for a path it cannot resolve: a link loop is a
#: ``RuntimeError`` on Python 3.12 and an ``OSError`` later; a name with a NUL
#: byte is a ``ValueError`` (#4292 review, as in #4271).
_RESOLVE_ERRORS = (OSError, RuntimeError, RecursionError, ValueError)


def _resolved_in(home: Path, path: Path) -> Path:
    """``path`` with its directories resolved, refused when that leaves ``home``.

    The final component is left as it is: a link there is replaced by a write
    (the link is not written through) and removed by a removal, never followed."""
    try:
        parent = path.parent.resolve()
        inside = parent.is_relative_to(home.resolve())
    except _RESOLVE_ERRORS as exc:
        raise owner_fs.UnsafePath(
            f"{str(path)!r} cannot be resolved ({type(exc).__name__}); not used"
        ) from None
    if not inside:
        raise owner_fs.UnsafePath(f"{str(path)!r} resolves outside {str(home)!r}; not used")
    return parent / path.name


def _read_target_in(home: Path, path: Path) -> Path:
    """The file a read of ``path`` opens: fully resolved, refused when that
    leaves ``home``.

    A read follows a link inside the home, the last component included (a
    ``settings.json`` kept in a dotfiles checkout in the same home is read).
    A write still replaces such a link (:func:`_resolved_in`)."""
    try:
        target = path.resolve()
        inside = target.is_relative_to(home.resolve())
    except _RESOLVE_ERRORS as exc:
        raise owner_fs.UnsafePath(
            f"{str(path)!r} cannot be resolved ({type(exc).__name__}); not read"
        ) from None
    if not inside:
        raise owner_fs.UnsafePath(
            f"{str(path)!r} resolves to {str(target)!r}, outside {str(home)!r}; not read"
        )
    return target


def _read_home_file(home: Path, path: Path) -> bytes:
    """``path``'s mode, whether it is a link, and its bytes, read through
    :func:`_read_target_in`, packed as ``b"<octal mode> <0|1>\\n" + bytes``.
    Meant to run inside :func:`hal0.system.owner_fs.as_owner` (the answer
    crosses a pipe as bytes).

    Raises ``FileNotFoundError`` only when nothing is at ``path``: a link whose
    target is gone is something there, and raises
    :class:`~hal0.system.owner_fs.UnsafePath`."""
    try:
        target = _read_target_in(home, path)
        data = owner_fs.read_regular(target)
    except FileNotFoundError:
        if os.path.islink(path):
            raise owner_fs.UnsafePath(
                f"{str(path)!r} is a link to a missing file; not read"
            ) from None
        raise
    except owner_fs.UnsafePath as exc:
        if str(path) in str(exc):
            raise
        # The refusal names the resolved target; say which file was asked for.
        raise owner_fs.UnsafePath(f"{str(path)!r}: {exc}") from None
    mode = stat.S_IMODE(os.stat(target, follow_symlinks=False).st_mode)
    was_link = 1 if os.path.islink(path) else 0
    return f"{mode:o} {was_link}\n".encode("ascii") + data


def _own_uid() -> int:
    """This process's uid. Module-level seam for tests (they cannot chown)."""
    return os.getuid()


def _foreign_owned_entries(home: Path) -> bytes:
    """The managed profile entries this process's uid does not own, and the
    directories it cannot look into, as a JSON list of paths relative to the
    home (:func:`hal0.agents.pi_coder.profile_owner.foreign_entries`). Meant to
    run inside :func:`hal0.system.owner_fs.as_owner`, as the home's owner:
    read-only, by descriptor, following no link."""
    return json.dumps(foreign_entries(_read_target_in(home, home), _own_uid())).encode("utf-8")


def _account_label(uid: int) -> str:
    """``uid 1000 (alice)``: the numeric id always, the name when there is one."""
    import pwd

    try:
        name = pwd.getpwuid(uid).pw_name
    except KeyError:
        return f"uid {uid}"
    return f"uid {uid} ({name if name.isprintable() else repr(name)})"


#: How many root-owned entries a refusal names before "and N more".
_NAMED_UP_TO = 20


def _ownership_message(home: Path, uid: int, found: list[str], action: str) -> str:
    """What the install, upgrade or uninstall stops with when ``found`` is not
    empty: what was found, who should own it (``uid``, the home's owner), and
    the one hal0 command that repairs it, which names that account by its
    numeric id. Names are shown on one line each, in Python's quoted form when
    they hold a control character or a line break."""
    owner = _account_label(uid)

    def shown(p: str) -> str:
        return p if p.isprintable() else repr(p)

    named = found[:_NAMED_UP_TO]
    lines = [
        f"Root-owned entries were found in pi's profile in {shown(str(home))}: these are not "
        f"owned by the home's owner, {owner}, or are directories that account cannot look "
        f"into, so the {action} cannot replace them. hal0 changed nothing; the {action} "
        "stopped here.",
        "",
        *(f"  {shown(rel)}" for rel in named),
    ]
    if len(found) > len(named):
        lines.append(f"  and {len(found) - len(named)} more")
    lines += [
        "",
        "To give hal0's own entries there back to that owner, run as root:",
        f"  hal0 agent repair pi --user {int(uid)}",
        f"It lists what it will change and asks first. Then run the {action} again.",
    ]
    return "\n".join(lines)


#: The files whose presence makes a profile "installed" (#4313), relative
#: to ``~/.pi/agent``.
_DEPLOYED_MARKERS = (
    "extensions/hal0-provider/index.ts",
    "extensions/hindsight/index.ts",
    "themes/hal0.json",
)


def _deployed_files_present(home: Path) -> bytes:
    """``b"yes"`` when every deployed marker file is there, ``b"no"`` when one
    is missing, ``b"unreadable"`` when this process cannot look into ``home``
    (the hal0 daemon in an operator's 0700 home). Meant to run inside
    :func:`hal0.system.owner_fs.as_owner`, as the home's owner."""
    if not os.access(home, os.R_OK | os.X_OK):
        return b"unreadable"
    agent_dir = home / ".pi" / "agent"
    return b"yes" if all((agent_dir / rel).exists() for rel in _DEPLOYED_MARKERS) else b"no"


def _lexists_in_home(path: Path) -> bytes:
    """``b"1"`` when something (a link included) is at ``path``. Meant to run
    inside :func:`hal0.system.owner_fs.as_owner`."""
    return b"1" if os.path.lexists(path) else b"0"


def _bundle(src: Path) -> list[tuple[str, bytes, int]]:
    """Every regular file under hal0's bundled ``src`` as (relative path,
    bytes, mode), read in this process from hal0's own tree.

    Links are not followed, unlike the ``copytree`` this replaces: the walk
    does not descend through a linked directory, a linked file is skipped, and
    each file is opened ``O_NOFOLLOW``. The bundled extensions hold none."""
    files: list[tuple[str, bytes, int]] = []
    for dirpath, _dirnames, filenames in os.walk(src):
        for name in sorted(filenames):
            p = Path(dirpath) / name
            st = p.lstat()
            if stat.S_ISREG(st.st_mode):
                body = owner_fs.read_regular(p, limit=64 * 1024 * 1024)
                files.append((str(p.relative_to(src)), body, stat.S_IMODE(st.st_mode)))
    return files


def _unlink_nofollow(path: Path) -> None:
    """Remove ``path`` in hal0's state tree through its directory's descriptor."""
    try:
        dfd = nofollow.open_dir(path.parent)
    except FileNotFoundError:
        return
    try:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path.name, dir_fd=dfd)
    finally:
        os.close(dfd)


def _pi_binary_on_path() -> bool:
    """Module-level seam so tests can monkeypatch the PATH probe."""
    return shutil.which("pi") is not None


class PiDriver(AgentDriver):
    """Driver for the pi bundled agent."""

    name = "pi"

    def __init__(self, *, runner: object | None = None) -> None:
        # Tests inject a fake subprocess module to assert correct argv +
        # avoid spawning real shells. Default = real subprocess module.
        self._runner = runner if runner is not None else subprocess

    # ── AgentDriver protocol ────────────────────────────────────────────

    def install(self, *, bearer_token: str | None = None) -> None:
        # Before anything runs: files an earlier hal0 left root-owned in the
        # profile cannot be replaced by the owner (#4293).
        self._require_profile_owned("install")
        # Before anything runs: a settings.json or mcp.json that is there but
        # cannot be read stops the install here, not after the extensions are
        # deployed (#4292 review).
        self._require_usable_or_absent(self._settings_file(), "install")
        self._require_usable_or_absent(self._mcp_config_path(), "install")
        self._run_installer_script("install", bearer_token=bearer_token)

        # Model provider (autodiscovers hal0 slots) + hindsight memory
        # extensions, and the hal0 theme.
        self._deploy_extension(_PROVIDER_EXT_SRC, self._provider_ext_dst())
        self._deploy_extension(_HINDSIGHT_EXT_SRC, self._hindsight_ext_dst())
        self._npm_install_hindsight_ext()
        self._deploy_theme()

        # Default provider/model/theme/packages — a single
        # source-of-truth JSON upsert so we have full control over the
        # shape (the shell script can't easily serialise nested JSON
        # without jq, and jq isn't a hard dep).
        self._write_pi_settings()

        # hal0-memory MCP server (rides the pinned pi-mcp-adapter).
        self._write_mcp_config(bearer_token=bearer_token)

        # Hindsight client config — seeded iff absent (spec D4), then Pi's
        # own section pointed at hal0's memory endpoint with its bridge key.
        self._write_hindsight_config()
        self._ensure_hindsight_auto_update_off()
        self._wire_memory_compat()

        # Last: stamp the daemon-readable marker (see _write_profile_marker).
        # Ordering matters — the marker asserts the profile above landed.
        self._write_profile_marker()

    def upgrade(self) -> dict[str, str]:
        """Re-pin pi on a box that already has it, without an uninstall.

        Runs the installer again (it installs the exact pins, so a box on an
        older pi or adapter converges), redeploys hal0's own two extensions
        and the theme, replaces the managed ``pi-mcp-adapter`` entry, and
        refreshes the MCP entry, Pi's memory-endpoint section and the marker.
        Extensions the operator added under ``~/.pi/agent/extensions`` are
        never touched — only the two hal0 directories are replaced — and the
        default provider, model and theme in ``settings.json`` are left as
        the operator has them.

        Refuses to run as a different user than the one the marker names:
        the profile lives in that user's home, and redeploying into another
        one would leave a second, half-wired profile behind. A
        ``settings.json`` or ``mcp.json`` that is not a JSON object is refused
        too, before anything runs, rather than replaced the way ``install``
        would.

        Returns ``{"memory_compat": <outcome>}`` (:data:`COMPAT_KEPT`,
        :data:`COMPAT_MINTED`, :data:`COMPAT_ROTATED` or :data:`COMPAT_SKIPPED`)
        so the caller can tell the operator what changed in the shared
        Hindsight config."""
        marker = self._profile_marker_path()
        try:
            marker_home = Path(json.loads(nofollow.read_text(marker) or "")["home"])
        except (OSError, json.JSONDecodeError, KeyError, TypeError) as exc:
            raise AgentError(
                f"pi is not installed (no readable profile marker at {marker}). "
                "Install it first; there is nothing to upgrade."
            ) from exc
        if marker_home != Path.home():
            raise AgentError(
                f"pi was installed for {marker_home}, but this process runs as "
                f"{Path.home()}: run this as the user who installed pi — re-run as "
                "the user whose home holds the profile, e.g. "
                f"`sudo HOME={marker_home} hal0 update component pi`, or uninstall "
                "and reinstall pi."
            )
        self._require_profile_owned("upgrade")
        # install() starts over from an unusable settings.json / mcp.json; an
        # upgrade would discard what the operator had in it, so refuse first.
        self._require_json_object_or_absent(self._settings_file())
        self._require_json_object_or_absent(self._mcp_config_path())

        self._run_installer_script("upgrade", bearer_token=None)
        self._deploy_extension(_PROVIDER_EXT_SRC, self._provider_ext_dst())
        self._deploy_extension(_HINDSIGHT_EXT_SRC, self._hindsight_ext_dst())
        try:
            self._npm_install_hindsight_ext()
        except (subprocess.CalledProcessError, OSError) as exc:
            raise AgentError(
                f"npm install for the hindsight extension failed ({exc}); re-run "
                "`sudo hal0 update component pi` once the registry is reachable"
            ) from exc
        self._deploy_theme()
        # Packages only: the default provider/model/theme are the operator's
        # to change after install, and an upgrade must not revert them.
        self._write_pi_settings(defaults=False)
        self._write_mcp_config(bearer_token=None)
        self._ensure_hindsight_auto_update_off()
        compat = self._wire_memory_compat()
        # Last, as in install(): the marker asserts the profile above landed.
        self._write_profile_marker()
        return {"memory_compat": compat}

    def uninstall(self) -> None:
        # Stops with the same message as install before anything runs, so a
        # profile left root-owned is not half removed (#4293). The command it
        # prints makes the uninstall possible.
        self._require_profile_owned("uninstall")
        # Best-effort: run the uninstall companion installer/agents/pi.sh
        # wrote into the data dir at install time (npm uninstall -g of
        # both packages). Must happen BEFORE the config teardown below —
        # the manager rmtree's the data dir (and this companion script
        # with it) right after this method returns, so this is the only
        # chance to invoke it. A missing/failing companion (e.g. a
        # half-uninstalled agent, or npm gone from PATH) must not block
        # the rest of uninstall — the on-disk config truth still has to
        # come clean.
        with contextlib.suppress(Exception):
            self._runner.run(  # type: ignore[attr-defined]
                ["sh", str(self._data_dir() / "uninstall.sh")],
                check=False,
            )

        # Extensions + theme deployed at install time.
        for dst in (self._provider_ext_dst(), self._hindsight_ext_dst(), self._theme_dst()):
            self._home_remove(dst)

        # Revert pi settings: remove hal0 provider/theme defaults +
        # managed packages, restore upstream's built-in defaults if
        # hal0 was active.
        self._revert_pi_settings()

        # Drop the hal0-memory MCP server, preserving every other
        # server the operator configured.
        self._remove_mcp_config()

        # NOTE: ~/.hindsight/coding-agent.json is intentionally left
        # untouched — it's shared state with other harnesses on the box,
        # not exclusively hal0's to remove.

        # Marker last: its absence is what flips status() to "broken",
        # so it only disappears once the teardown above ran. The manager
        # rmtree's the whole data dir right after, but a driver-only
        # uninstall (tests, partial recovery) must converge too.
        _unlink_nofollow(self._profile_marker_path())

    def status(self) -> str:
        """Return ``"installed"`` when the profile marker is present, the
        ``pi`` binary is on PATH, and — where the profiled home is
        readable — the deployed files are all still there.

        The marker indirection exists because status() runs in two
        privilege contexts: the root CLI, and the hal0-api daemon
        (``User=hal0``), whose ``Path.home()`` is /var/lib/hal0 and who
        cannot read the operator's 0700 home. The marker (in the
        world-readable data dir) plus the PATH probe is the daemon-side
        contract; the deep file check only runs when the profiled home is
        actually readable (see :meth:`_write_profile_marker`)."""
        if not _pi_binary_on_path():
            return "broken"
        try:
            home = Path(json.loads(nofollow.read_text(self._profile_marker_path()) or "")["home"])
        except (OSError, json.JSONDecodeError, KeyError, TypeError):
            return "broken"
        # The deep check looks into the profiled home as its owner (#4313):
        # root never stats a path there itself.
        try:
            present = owner_fs.as_owner(
                home,
                home / ".pi" / "agent",
                lambda: _deployed_files_present(home),
                check=lambda p: _read_target_in(home, p),
            )
        except (OSError, owner_fs.OwnerWorkTimeout):
            # Cannot look (or looking took too long): marker + binary is the
            # contract, as in the daemon's context. A status is not a write,
            # so nothing is taken for absent here.
            return "installed"
        if present == b"unreadable":
            return "installed"  # daemon context — marker + binary is the contract
        return "installed" if present == b"yes" else "broken"

    # ── pi config-tree path helpers ──────────────────────────────────────
    #
    # Resolved from Path.home() on every call (not cached at import time)
    # so tests can redirect writes under a temp HOME via monkeypatch.

    def _pi_agent_dir(self) -> Path:
        return Path.home() / ".pi" / "agent"

    def _provider_ext_dst(self) -> Path:
        return self._pi_agent_dir() / "extensions" / "hal0-provider"

    def _hindsight_ext_dst(self) -> Path:
        return self._pi_agent_dir() / "extensions" / "hindsight"

    def _theme_dst(self) -> Path:
        return self._pi_agent_dir() / "themes" / "hal0.json"

    def _settings_file(self) -> Path:
        return self._pi_agent_dir() / "settings.json"

    def _mcp_config_path(self) -> Path:
        return self._pi_agent_dir() / "mcp.json"

    def _hindsight_client_config(self) -> Path:
        return Path.home() / ".hindsight" / "coding-agent.json"

    # ── Work in the profile home ────────────────────────────────────────
    #
    # Every read, write and removal under the home goes through
    # hal0.system.owner_fs.as_owner (#3616, #3749): as the home's owner when
    # root works in someone else's home (``sudo HOME=<home> hal0 update
    # component pi``), and in a root-owned home only along a path nobody but
    # root can change. A symlink inside the home is followed (a dotfiles
    # checkout), the last component included for a read; a write replaces a
    # link there rather than writing through it. One leading out of the home
    # is refused.

    def _in_home(self, path: Path, fn: Any, *, check: Any = None) -> bytes:
        home = Path.home()
        return owner_fs.as_owner(home, path, fn, check=check or (lambda p: _resolved_in(home, p)))

    def _home_read_meta(self, path: Path) -> tuple[bytes, int, bool] | None:
        """``path``'s bytes, its mode and whether it is a link; ``None`` only
        when nothing is there. Raises ``OSError``
        (:class:`~hal0.system.owner_fs.UnsafePath` for a path that cannot be
        resolved, a link leading out of the home or to a missing file, or a
        path that is not a regular file)."""
        home = Path.home()
        try:
            raw = self._in_home(
                path,
                lambda: _read_home_file(home, path),
                check=lambda p: _read_target_in(home, p),
            )
        except FileNotFoundError:
            return None
        head, _, data = raw.partition(b"\n")
        mode_text, _, link_flag = head.decode("ascii").partition(" ")
        return data, int(mode_text, 8), link_flag == "1"

    def _home_read(self, path: Path) -> bytes | None:
        """``path``'s bytes, ``None`` only when nothing is there (see
        :meth:`_home_read_meta`)."""
        meta = self._home_read_meta(path)
        return None if meta is None else meta[0]

    def _home_json_meta(
        self, path: Path, *, strict: bool = True
    ) -> tuple[dict[str, Any] | None, int, bool] | None:
        """``path`` as ``(JSON object or None, mode, was a link)``; ``None``
        when nothing is there. The object is ``None`` when the file does not
        hold a JSON object.

        A file that is there but cannot be read (no permission, not a regular
        file, a path that cannot be resolved, a link leading out of the home
        or to a missing file) is never taken for absent: the caller would
        replace it with a managed-only file (#4292). A refused path raises
        :class:`~hal0.system.owner_fs.UnsafePath`, which names it; any other
        read error raises :class:`AgentError` naming the file.

        ``strict=False`` is for the uninstall's edits, which write nothing back
        when they cannot read the file: there it reads as ``None`` and the file
        is left exactly as it is."""
        try:
            meta = self._home_read_meta(path)
        except OSError as exc:
            if not strict:
                return None
            if isinstance(exc, owner_fs.UnsafePath):
                raise  # names the path and why it is refused
            raise AgentError(
                f"{path} is there but cannot be read ({exc}); hal0 did not replace it. "
                "Fix it, then run the install or upgrade again."
            ) from exc
        if meta is None:
            return None
        raw, mode, was_link = meta
        try:
            data = json.loads(raw.decode("utf-8"))
        except ValueError:
            data = None
        return (data if isinstance(data, dict) else None), mode, was_link

    def _home_json(self, path: Path, *, strict: bool = True) -> dict[str, Any] | None:
        """``path`` as a JSON object, or ``None`` (see :meth:`_home_json_meta`)."""
        meta = self._home_json_meta(path, strict=strict)
        return None if meta is None else meta[0]

    def _require_usable_or_absent(self, path: Path, action: str) -> None:
        """Stop the ``action`` before anything changes when ``path`` is there
        but cannot be read (#4292 review: the install wrote extensions and
        ``settings.json`` before it found ``mcp.json`` refused)."""
        try:
            self._home_read_meta(path)
        except OSError as exc:
            raise AgentError(
                f"{path} cannot be used ({exc}); hal0 changed nothing. Fix it, then run "
                f"the {action} again."
            ) from exc

    @staticmethod
    def _note_link_replaced(path: Path) -> None:
        _note(
            f"pi: {path} was a link; it is now a regular file with the merged content. "
            "The file it pointed to is unchanged and is no longer the one pi reads."
        )

    def _require_profile_owned(self, action: str) -> None:
        """Stop before anything changes when a file or directory hal0 manages
        in the profile is not owned by the home's owner (#4293).

        A profile an earlier hal0 installed as root left root-owned files that
        the owner, whom every write now runs as, cannot replace. Root does not
        change their owner: the check is read-only, made as the owner by
        descriptor (:func:`_foreign_owned_entries`), and the error names the
        paths and the hal0 command that repairs them (``hal0 agent repair pi``)."""

        home = Path.home()
        agent_dir = self._pi_agent_dir()
        try:
            raw = self._in_home(
                home,
                lambda: _foreign_owned_entries(home),
                check=lambda p: _read_target_in(home, p),
            )
        except OSError as exc:
            raise AgentRefusedError(
                f"{str(agent_dir)!r} cannot be checked ({exc}); hal0 changed nothing. Fix it, "
                f"then run the {action} again."
            ) from exc
        found = json.loads(raw.decode("utf-8"))
        if not found:
            return
        uid = owner_fs.tree_owner(home)[0] if owner_fs.is_root() else _own_uid()
        raise AgentRefusedError(_ownership_message(home, uid, found, action))

    def _home_write(self, path: Path, body: bytes, *, mode: int | None = None) -> None:
        self._in_home(
            path,
            lambda: owner_fs.write_atomic(
                _resolved_in(Path.home(), path), body, mode=mode, dir_mode=_PROFILE_DIR_MODE
            ),
        )

    def _home_remove(self, path: Path) -> None:
        self._in_home(path, lambda: owner_fs.remove_tree(_resolved_in(Path.home(), path)))

    # ── Internals ───────────────────────────────────────────────────────

    def _data_dir(self) -> Path:
        return _paths.var_lib() / "agents" / self.name

    def marker_home(self) -> str | None:
        """The home pi's profile marker in hal0's state tree names, as
        written, or ``None`` when there is no readable marker. Another account
        can write that tree, so this is shown, never acted on, by
        ``hal0 agent repair pi``."""
        try:
            home = json.loads(nofollow.read_text(self._profile_marker_path()) or "")["home"]
        except (OSError, json.JSONDecodeError, KeyError, TypeError):
            return None
        return home if isinstance(home, str) else None

    def _profile_marker_path(self) -> Path:
        return self._data_dir() / _PROFILE_MARKER

    def _require_json_object_or_absent(self, path: Path) -> None:
        """Raise :class:`AgentError` unless ``path`` is absent or holds a JSON
        object — the one case where rewriting it cannot lose operator data."""
        try:
            raw = self._home_read(path)
            if raw is None:
                return
            data = json.loads(raw.decode("utf-8"))
        except UnicodeDecodeError:
            data = None
        except OSError as exc:
            raise AgentError(
                f"{path} cannot be read ({exc}); fix it, then re-run the upgrade"
            ) from exc
        except json.JSONDecodeError:
            data = None
        if not isinstance(data, dict):
            raise AgentError(
                f"{path} is not a JSON object; fix or remove it, then re-run the upgrade"
            )

    def _run_installer_script(self, action: str, *, bearer_token: str | None) -> None:
        """Run ``installer/agents/pi.sh`` (npm global install of both pins).
        ``install`` and ``upgrade`` share it so the script always sees the
        same environment; ``action`` only words the failure message."""
        script = installer_script_path(self.name)
        if not script.is_file():
            raise AgentError(
                f"installer script missing at {script}. This hal0 install looks "
                "packaged without the bundled-agent scripts — reinstall hal0 from "
                "a release tarball or git clone."
            )

        # The shell script needs the data dir to exist. We export it +
        # the API URL so the script is tomli-w-free POSIX shell.
        env = os.environ.copy()
        data_dir = self._data_dir()
        # hal0's state tree: walked by descriptor, no planted link followed.
        os.close(nofollow.open_dir(data_dir, create=True, mkdir_mode=0o755))
        env["HAL0_AGENT_DATA_DIR"] = str(data_dir)
        env["HAL0_API_URL"] = _api_base()
        if bearer_token:
            # Passed through for any manual/operator invocation of the
            # script that wants it; installer/agents/pi.sh itself no
            # longer consults it — the driver owns all token wiring
            # (see _write_mcp_config / _resolve_service_token below).
            env["HAL0_BEARER_TOKEN"] = bearer_token

        try:
            self._runner.run(  # type: ignore[attr-defined]
                ["bash", str(script)],
                env=env,
                check=True,
            )
        except Exception as exc:  # subprocess.CalledProcessError or others
            raise AgentError(
                f"pi {action} failed ({type(exc).__name__}: {exc}). "
                "installer/agents/pi.sh pins exact upstream versions (see its "
                "header for the pin policy) — this is not a track-latest "
                "surface, so a failure here usually means the pinned "
                "package itself is broken or unreachable, not a new "
                "upstream release. Check npm registry status / connectivity "
                "before bumping the pin."
            ) from exc

    def _write_profile_marker(self) -> None:
        """Stamp the data dir with where the profile was written.

        The data dir is world-readable while the profiled home (~root on
        a stock box) is 0700 — this marker is what lets the hal0-api
        daemon (``User=hal0``) answer :meth:`status` without read access
        to the operator's home. Holds no secret: just the home path and
        a timestamp."""
        payload = {
            "version": 1,
            "home": str(Path.home()),
            "profiled_at": datetime.now(UTC).isoformat(),
        }
        # The data dir sits in hal0's state tree, which root does not own:
        # written by descriptor, following no link planted on the way.
        nofollow.write_file(
            self._profile_marker_path(),
            json.dumps(payload, indent=2) + "\n",
            mode=0o644,
            mkdir_mode=0o755,
        )

    def _npm_install_hindsight_ext(self) -> None:
        """Resolve the pinned @vectorize-io/hindsight-coding-agents dependency
        inside the DEPLOYED extension copy. Deep-imports in index.ts ride the
        package's ./dist/* export map (internal API — hence the exact pin in
        the vendored package.json)."""
        # As the home's owner when root works in someone else's home: npm
        # runs package scripts, and the directory is the owner's.
        # The package directory is named with --prefix and the process starts
        # in /, so root's process never enters a directory in the home before
        # it drops to the owner (#4313).
        self._runner.run(  # type: ignore[attr-defined]
            owner_fs.owner_command(
                Path.home(),
                ["npm", "--prefix", str(self._hindsight_ext_dst()), "install", "--omit=dev"],
            ),
            cwd="/",
            check=True,
        )

    def _deploy_extension(self, src: Path, dst: Path) -> None:
        """Replace ``dst`` with a copy of hal0's bundled ``src``. The files are
        read here, from hal0's own tree; the removal and the writes happen in
        the home (:meth:`_in_home`), so the home's owner need not be able to
        read hal0's install tree."""
        if not src.exists():
            return
        files = _bundle(src)

        def deploy() -> bytes:
            target = _resolved_in(Path.home(), dst)
            owner_fs.remove_tree(target)
            for rel, body, mode in files:
                owner_fs.write_atomic(target / rel, body, mode=mode, dir_mode=_PROFILE_DIR_MODE)
            return b""

        self._in_home(dst, deploy)

    def _deploy_theme(self) -> None:
        if not _THEME_SRC.exists():
            return
        self._home_write(self._theme_dst(), _THEME_SRC.read_bytes(), mode=0o644)

    def _write_pi_settings(self, *, defaults: bool = True) -> None:
        """Upsert hal0 into pi's settings.json as the default
        provider/model/theme, plus the managed packages. Preserves all
        other existing settings (operator packages, subagent overrides,
        etc). Creates a minimal file if none exists yet.

        ``defaults=False`` writes only the managed packages and leaves the
        default provider/model/theme as they are — what an upgrade wants,
        since the operator may have switched them after install."""
        settings_file = self._settings_file()
        meta = self._home_json_meta(settings_file)
        existing = (meta[0] if meta else None) or {}

        if defaults:
            existing["defaultProvider"] = "hal0"
            existing["defaultModel"] = "agent"
            existing["theme"] = "hal0"
        # Entries are a string or, in pi's object form, ``{"source": ...}``
        # carrying per-package options: the operator's, kept whole. Only a
        # double-loading extension entry or an older adapter pin (replaced below)
        # is dropped.
        packages = [p for p in existing.get("packages", []) if not _is_hal0_managed_package(p)]
        for managed in _MANAGED_PACKAGES:
            if managed not in packages:
                packages.append(managed)
        existing["packages"] = packages

        self._home_write(
            settings_file,
            (json.dumps(existing, indent=2) + "\n").encode("utf-8"),
            mode=meta[1] if meta else None,
        )
        if meta and meta[2]:
            self._note_link_replaced(settings_file)

    def _revert_pi_settings(self) -> None:
        """Remove hal0-specific defaults + managed packages from pi
        settings.json, restoring upstream's built-in defaults. Only
        touches provider/model if hal0 is the current default (don't
        clobber an operator's own later override)."""
        settings_file = self._settings_file()
        meta = self._home_json_meta(settings_file, strict=False)
        if meta is None or meta[0] is None:
            return
        settings, mode, was_link = meta
        assert settings is not None  # checked above
        before = json.dumps(settings, sort_keys=True)

        if settings.get("defaultProvider") == "hal0":
            settings["defaultProvider"] = _UPSTREAM_DEFAULT_PROVIDER
            settings["defaultModel"] = _UPSTREAM_DEFAULT_MODEL
        if settings.get("theme") == "hal0":
            settings.pop("theme", None)
        packages = settings.get("packages")
        if isinstance(packages, list):
            settings["packages"] = [
                p
                for p in packages
                if p not in _MANAGED_PACKAGES and p not in _LEGACY_PACKAGE_ENTRIES
            ]

        # Written only when something of hal0's was removed, with the mode of
        # the file that was read (never wider) (#4292 review).
        if json.dumps(settings, sort_keys=True) == before:
            return
        self._home_write(
            settings_file, (json.dumps(settings, indent=2) + "\n").encode("utf-8"), mode=mode
        )
        if was_link:
            self._note_link_replaced(settings_file)

    def _resolve_service_token(self) -> str | None:
        """Best-effort self-resolve the box service key when the caller
        (``POST /api/agents/install``) didn't pass one — the production
        path currently never does (src/hal0/api/routes/agents.py). Same
        helper Hermes provisioning uses to wire its own MCP servers
        (``hermes_provision.py`` around ``_probe_mcp_server`` / the
        overlay-build ``bearer = service_key(prefer="admin")`` call).
        Tolerates absence — dev boxes with auth disabled, a missing key
        file — by returning ``None``; the caller then writes the MCP
        entry without an Authorization header rather than failing the
        install."""
        try:
            from hal0.service_identity import service_key

            return service_key(prefer="admin")
        except Exception:
            return None

    def _write_mcp_config(self, *, bearer_token: str | None) -> None:
        """Upsert the builtin hal0 MCP servers (hal0-admin + hal0-memory)
        into ~/.pi/agent/mcp.json (Pi's own global MCP file; ``pi-mcp-adapter``
        >= 5.0 reads it on Pi >= 0.99, and the entry shape — ``url`` +
        ``headers`` — is the same one Pi's built-in MCP uses) — the same pair
        hermes_provision wires for a bundled Hermes agent. Preserves every
        other server the operator configured.

        Identity always rides the ``X-hal0-Agent`` header (mirrors
        ``hermes_provision.py``'s MCP wiring and the ``_AGENT_HEADER`` the
        memory mount reads — src/hal0/api/mcp_mount.py:44-46), independent
        of whether a bearer token is available. When ``bearer_token`` is
        falsy, best-effort self-resolve the box service token via
        :meth:`_resolve_service_token` before giving up on
        Authorization.

        The file may hold a bearer token, so the tmp file is created
        with mode 0600 before the atomic rename — never world-readable,
        even momentarily.
        """
        path = self._mcp_config_path()
        meta = self._home_json_meta(path)
        existing = (meta[0] if meta else None) or {}
        servers = existing.setdefault("mcpServers", {})
        token = bearer_token or self._resolve_service_token()
        # The identity key backs the X-hal0-Agent claim (#3569): without it hal0
        # treats ``pi`` (a reserved name) as unproven and refuses the memory
        # mount with 403. Derived from the box secret, so a re-run writes the
        # same value; ``None`` only where the secret is unreadable.
        from hal0.agent_identity import identity_headers

        identity = identity_headers(self.name)
        for name, mount_path in _MANAGED_MCP_SERVERS.items():
            headers: dict[str, str] = dict(identity)
            if token:
                headers["Authorization"] = f"Bearer {token}"
            servers[name] = {"url": f"{_api_base()}{mount_path}", "headers": headers}
        self._home_write(path, (json.dumps(existing, indent=2) + "\n").encode("utf-8"), mode=0o600)
        if meta and meta[2]:
            self._note_link_replaced(path)

    def _remove_mcp_config(self) -> None:
        """Drop the managed hal0 MCP entries from ~/.pi/agent/mcp.json,
        preserving every other server. Tolerates a missing or corrupt
        file (nothing to do)."""
        path = self._mcp_config_path()
        meta = self._home_json_meta(path, strict=False)
        if meta is None or meta[0] is None:
            return
        existing, mode, was_link = meta
        assert existing is not None  # checked above
        servers = existing.get("mcpServers")
        removed = False
        if isinstance(servers, dict):
            for name in _MANAGED_MCP_SERVERS:
                removed = servers.pop(name, None) is not None or removed
        # Written only when a hal0 entry was removed, never wider than the
        # file that was read (it may hold a bearer token) (#4292 review).
        if not removed:
            return
        self._home_write(
            path, (json.dumps(existing, indent=2) + "\n").encode("utf-8"), mode=mode & 0o600
        )
        if was_link:
            self._note_link_replaced(path)

    def _write_hindsight_config(self) -> None:
        """Seed ~/.hindsight/coding-agent.json iff absent — an existing
        file is operator/agent-shared state (other harnesses read it
        too) and is never overwritten. It names no flat ``apiUrl``: Pi's
        address and key go in its own section (:meth:`_wire_memory_compat`),
        and nothing here points a harness at the engine directly. Created
        0600 through :func:`~hal0.memory.compat_client.write_client_config`
        (no symlinked temporary file, nothing outside the home), since Pi's
        section will carry a bridge key."""
        path = self._hindsight_client_config()
        # Looked at as the home's owner, not by root (#4313).
        if self._in_home(path, lambda: _lexists_in_home(path)) == b"1":
            return
        payload: dict[str, Any] = {
            "serverMode": "self-hosted",
            "retainTags": ["project:{gitProject}"],
            "retainMetadata": {"repo": "{gitProject}"},
            # Pi-scoped: the package's daily self-update would otherwise replace
            # the version hal0 pins (#3165). Other harnesses' settings are untouched.
            "harnesses": {_HINDSIGHT_HARNESS: {"autoUpdate": False}},
        }
        try:
            write_client_config(path, payload, home=Path.home())
        except OSError as exc:
            _note(f"pi memory: could not create {path} ({exc})")

    # ── memory through /api/memory/compat ─────────────────────────────────

    def _wire_memory_compat(self) -> str:
        """Point Pi's memory client at hal0's engine-compatible endpoint, under
        :func:`_pi_wiring_lock`. See :meth:`_wire_memory_compat_locked`."""
        with _pi_wiring_lock():
            return self._wire_memory_compat_locked()

    def _wire_memory_compat_locked(self) -> str:
        """Point Pi's memory client at hal0's engine-compatible endpoint.

        Writes ``harnesses.pi.apiUrl`` (``<hal0-api>/api/memory/compat``) and
        ``harnesses.pi.apiToken`` (the ``pi-coder`` bridge key) into the shared
        client config; the flat keys and every other harness are left alone.

        Whether a held key still works is asked of the bridge store, as the
        hal0 user (:mod:`hal0.bridge.managed_mint`), never of hal0-api over
        HTTP: hal0-api answers 401 for a valid key when it cannot read
        ``bridge.db`` or predates ``[bridge] enabled``.

        * ``harnesses.pi`` holding an ``apiUrl`` or ``apiToken`` hal0 did not
          write (not the endpoint, not a ``pi-coder`` key) is the operator's:
          left as it is, with a warning.
        * The keys held are Pi's own and any ``pi-coder`` key in root's home
          when this is another one (:func:`_known_homes`). From root, the
          hal0-side helper adds the key in the hal0 account's own Pi section
          and, after deciding, writes the settled key there itself, so root
          never writes into hal0's home. The first key the store verifies is
          used, so an install as root and one from the UI share one key
          instead of rotating each other's away.
        * No client: it is minted. An active client none of those keys
          verifies: root rotates it; the hal0 user does not (it cannot see
          root's copy, which may be the live one) and warns instead, naming
          ``sudo hal0 agent install pi``.
        * The key used is then written into root's Pi section when this is
          another home and hal0 manages it, so a rotate never strands it.
        * The helper failing after it was allowed to rotate (a timeout, a
          broken answer) is reported as "the key may have been rotated";
          hal0's own section, written by the helper, is then the record a
          re-run of ``sudo hal0 agent install pi`` picks the key up from.
        * The store cannot be asked (no hal0 user, the bridge off, a store
          error): a held key is kept as it is; with none, a warning, and Pi
          stays on the memory config it has. Never raises, never fails the
          install.

        The file is narrowed to 0600 and keeps its owner. The key is never
        logged or printed.
        """
        loaded = self._load_hindsight_config()
        if loaded is None:
            _note(
                f"pi memory: {self._hindsight_client_config()} is missing, unreadable or not "
                "safe to write; Pi's memory client was not pointed at hal0"
            )
            return COMPAT_SKIPPED
        path, data = loaded
        harnesses = data.setdefault("harnesses", {})
        if not isinstance(harnesses, dict):
            _note(f"pi memory: 'harnesses' in {path} is not an object; left as it is")
            return COMPAT_SKIPPED
        section = harnesses.setdefault(_HINDSIGHT_HARNESS, {})
        if not isinstance(section, dict):
            _note(f"pi memory: 'harnesses.pi' in {path} is not an object; left as it is")
            return COMPAT_SKIPPED
        token = section.get("apiToken")
        if not _ours(section):
            _note(
                f"pi memory: 'harnesses.pi' in {path} sets an apiUrl or apiToken hal0 did not "
                "write; left as it is, so Pi keeps that memory server. Remove both keys "
                "there and re-run `sudo hal0 update component pi` to use hal0's."
            )
            return COMPAT_SKIPPED
        url = compat_url(_api_base())
        own = token if isinstance(token, str) and token else None
        others = self._other_pi_sections()
        candidates = [own] if own else []
        candidates += [t for _h, _p, _d, t in others if t and t not in candidates]

        answer = self._managed_compat_key(candidates)
        status = answer.get("status")
        detail = answer.get("detail") or "no detail"
        index = answer.get("index")
        key = answer.get("key")
        if status == "valid" and isinstance(index, int) and 0 <= index < len(candidates):
            key = candidates[index]
            outcome = COMPAT_KEPT if key == own else COMPAT_REUSED
        elif status == "valid" and isinstance(key, str) and key:
            # The helper's own copy (hal0's section) is the one that verified.
            outcome = COMPAT_KEPT if key == own else COMPAT_REUSED
        elif status in ("minted", "rotated") and isinstance(key, str) and key:
            outcome = COMPAT_ROTATED if status == "rotated" else COMPAT_MINTED
        elif status == "existing":
            _note(
                f"pi memory: bridge client {_PI_BRIDGE_CLIENT!r} exists and no key this "
                "process can read verifies against it; Pi stays on its current memory "
                "config. Run `sudo hal0 agent install pi`: it reuses the client's key, or "
                "replaces it, and writes it into this profile too."
            )
            return COMPAT_SKIPPED
        elif status == "revoked":
            # hal0 never revives a revoked client on its own (#3622): the
            # operator does, explicitly, and this run then issues the key.
            _note(
                f"pi memory: bridge client {_PI_BRIDGE_CLIENT!r} is revoked, so Pi stays on its "
                "current memory config. To bring it back, run `hal0 bridge revive "
                f"{_PI_BRIDGE_CLIENT}`, then `sudo hal0 agent install pi`: it issues a new key "
                "and writes it into Pi's profile. The revoked key never works again."
            )
            return COMPAT_SKIPPED
        elif answer.get("maybe_rotated"):
            # The helper ran with --rotate and gave no usable answer: it may
            # have rotated, so the key held here may be dead.
            _note(
                f"pi memory: the hal0-side helper failed ({detail}) after it was allowed to "
                f"rotate the bridge client {_PI_BRIDGE_CLIENT!r}, so its key may have been "
                "rotated and the one held here may no longer work. Re-running "
                "`sudo hal0 agent install pi` fixes it: it picks the key up from the hal0 "
                "account's copy, or replaces it. Pi's memory config was left as it is."
            )
            return COMPAT_SKIPPED
        elif own and status in ("error", "disabled"):
            # The store could not be asked: a held key is never replaced on that.
            key, outcome = own, COMPAT_KEPT
            _note(
                f"pi memory: could not check Pi's key against the bridge store "
                f"({status}: {detail}); kept it"
            )
        else:
            _note(
                f"pi memory: no key for bridge client {_PI_BRIDGE_CLIENT!r} "
                f"({status}: {detail}); Pi stays on its current memory config. Re-run "
                "`sudo hal0 update component pi` once that is fixed."
            )
            return COMPAT_SKIPPED
        shared = answer.get("shared")
        if isinstance(shared, str) and shared.startswith("failed"):
            _note(
                f"pi memory: the hal0 account's Pi section was not updated ({shared}); the "
                "Pi profile there keeps its old key"
            )

        section["serverMode"] = "self-hosted"
        section["apiUrl"] = url
        section["apiToken"] = key
        banks = data.get("banks")
        alias = banks.get(_HINDSIGHT_ALIAS_ID) if isinstance(banks, dict) else None
        if isinstance(alias, dict) and alias.get("bank") == _HINDSIGHT_LEGACY_SHARED_BANK:
            own_banks = section.setdefault("banks", {})
            if isinstance(own_banks, dict):
                own_banks[_HINDSIGHT_ALIAS_ID] = {"bank": _HINDSIGHT_ALIAS_ID}
        try:
            self._store_hindsight_config(path, data, max_mode=0o600)
        except OSError as exc:
            if outcome == COMPAT_ROTATED:
                _note(
                    f"pi memory: rotated the bridge client {_PI_BRIDGE_CLIENT!r} but could not "
                    f"write the new key to {path} ({exc}). The old key no longer works, so "
                    "Pi's memory calls fail until you re-run `sudo hal0 agent install pi`."
                )
            else:
                _note(f"pi memory: could not write {path} ({exc}); Pi stays on its current config")
            return COMPAT_SKIPPED
        if outcome == COMPAT_ROTATED:
            _note(
                f"pi memory: rotated the hal0-managed bridge client {_PI_BRIDGE_CLIENT!r} "
                "(no key held on this box verified)"
            )
        self._share_compat_key(others, url, key)
        return outcome

    def _other_pi_sections(self) -> list[tuple[Path, Path, dict[str, Any], str | None]]:
        """``(home, path, config, token)`` for each other home's client config
        whose ``harnesses.pi`` hal0 manages (:func:`_ours`). A file this process
        cannot read safely is skipped."""
        own = Path.home().resolve()
        seen = {own}
        found: list[tuple[Path, Path, dict[str, Any], str | None]] = []
        for home in _known_homes():
            try:
                resolved = home.resolve()
            except OSError:
                continue
            if resolved in seen:
                continue
            seen.add(resolved)
            path = home / ".hindsight" / "coding-agent.json"
            data = read_client_config(path, home)
            harnesses = data.get("harnesses") if data is not None else None
            section = harnesses.get(_HINDSIGHT_HARNESS) if isinstance(harnesses, dict) else None
            if not isinstance(section, dict) or data is None:
                continue
            token = section.get("apiToken")
            if not _ours(section):
                continue
            found.append((home, path, data, token if isinstance(token, str) and token else None))
        return found

    def _share_compat_key(
        self, others: list[tuple[Path, Path, dict[str, Any], str | None]], url: str, key: str
    ) -> None:
        """Write ``key`` into the other homes' hal0-managed Pi sections that hold
        another key or none. Best effort: a failure is one warning line."""
        for home, path, data, token in others:
            if token == key:
                continue
            section = data["harnesses"][_HINDSIGHT_HARNESS]
            section["serverMode"] = "self-hosted"
            section["apiUrl"] = url
            section["apiToken"] = key
            try:
                write_client_config(path, data, home=home, max_mode=0o600)
            except OSError as exc:
                _note(
                    f"pi memory: could not write Pi's key into {path} ({exc}); the Pi "
                    "profile there keeps its old key"
                )

    def _managed_compat_key(self, candidates: list[str]) -> dict[str, Any]:
        """Verify ``candidates``, or mint or rotate ``pi-coder``, as the hal0
        user; the answer of :func:`hal0.bridge.managed_mint.mint`. Never raises.

        In-process when this process is the hal0 user, which never rotates
        (it cannot see a key root holds). From root, the helper re-run as hal0
        (:func:`hal0.system.seam.as_hal0_argv`) with ``--rotate`` and
        ``--harness pi``: the candidates go to it on stdin, a new key comes
        back on the stdout pipe, and neither is put anywhere else; the helper
        also reads and writes the hal0 account's Pi section itself. Any
        failure of that run is an ``error`` marked ``maybe_rotated``: the
        helper may have rotated before it failed. Any other user cannot ask."""
        from hal0.bridge import managed_mint
        from hal0.system.seam import as_hal0_argv, hal0_service_account, is_hal0_service_user

        if hal0_service_account() is None:
            return {"status": "error", "detail": "this box has no hal0 service user"}
        if is_hal0_service_user():
            return managed_mint.mint(
                _PI_BRIDGE_CLIENT, _PI_BRIDGE_CREATED_BY, rotate=False, candidates=candidates
            )
        if os.geteuid() != 0:
            return {"status": "error", "detail": "only root or the hal0 user can check the key"}
        argv = as_hal0_argv(
            [
                sys.executable,
                "-I",
                "-m",
                "hal0.bridge.managed_mint",
                _PI_BRIDGE_CLIENT,
                _PI_BRIDGE_CREATED_BY,
                "--rotate",
                "--keys-on-stdin",
                "--harness",
                _HINDSIGHT_HARNESS,
                "--api-url",
                compat_url(_api_base()),
            ]
        )
        try:
            proc = self._runner.run(  # type: ignore[attr-defined]
                argv,
                input=json.dumps({"keys": candidates}),
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return {
                "status": "error",
                "detail": f"could not run as hal0 ({type(exc).__name__})",
                "maybe_rotated": True,
            }
        lines = (proc.stdout or "").strip().splitlines()
        try:
            answer = json.loads(lines[-1]) if lines else None
        except json.JSONDecodeError:
            answer = None
        if not isinstance(answer, dict):
            # stderr only: stdout is where a key would be.
            stderr = (proc.stderr or "").strip()[-200:] or "no output"
            return {
                "status": "error",
                "detail": f"the hal0-side helper exited {proc.returncode}: {stderr}",
                "maybe_rotated": True,
            }
        if answer.get("status") == "error":
            answer["maybe_rotated"] = True
        return answer

    def _ensure_hindsight_auto_update_off(self) -> bool:
        """Turn the package's daily self-update off for Pi only, in an EXISTING
        coding-agent.json; return True iff the file was changed (#3165).

        The package reads ``autoUpdate`` (default on) from the flat file and
        lets ``harnesses.pi.autoUpdate`` override it for the Pi binding alone,
        so the key goes under ``harnesses.pi`` and the other tools sharing the
        file keep their setting. An operator who set ``autoUpdate`` at either
        level made a choice that is not ours to override, so the file is only
        written when neither is present. Same safety as
        :meth:`_wire_memory_compat`: nothing else is touched, and a
        missing, unreadable or non-object file is left alone."""
        loaded = self._load_hindsight_config()
        if loaded is None:
            return False
        path, data = loaded
        if "autoUpdate" in data:
            return False
        harnesses = data.setdefault("harnesses", {})
        if not isinstance(harnesses, dict):
            return False
        section = harnesses.setdefault(_HINDSIGHT_HARNESS, {})
        if not isinstance(section, dict) or "autoUpdate" in section:
            return False
        section["autoUpdate"] = False
        try:
            self._store_hindsight_config(path, data)
        except OSError as exc:
            _note(f"pi memory: could not write {path} ({exc}); Pi's autoUpdate left as it is")
            return False
        return True

    def _load_hindsight_config(self) -> tuple[Path, dict[str, Any]] | None:
        """The shared client config as ``(path, parsed object)``, or None when
        it is missing, unreadable, invalid JSON, not an object, or not safe to
        rewrite (:func:`~hal0.memory.compat_client.checked_config_path`)."""
        path = self._hindsight_client_config()
        data = read_client_config(path, Path.home())
        return None if data is None else (path, data)

    def _store_hindsight_config(
        self, path: Path, data: dict[str, Any], *, max_mode: int | None = None
    ) -> None:
        """Rewrite the shared client config in place. Keeps the file's mode and
        owner and writes through a symlink that stays in the home (a
        dotfiles-managed file; for root in its own home, only a link root owns
        in directories only root can write); refuses one leaving it, or a file owned by
        someone other than this user or the home's owner. ``max_mode`` narrows
        the mode (never widens it), for a write that puts a key in the file.
        Raises ``OSError`` (:func:`~hal0.memory.compat_client.write_client_config`)."""
        write_client_config(path, data, home=Path.home(), max_mode=max_mode)
