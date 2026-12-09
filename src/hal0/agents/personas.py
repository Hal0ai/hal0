"""Hermes persona store + activation helpers (PR-3, v0.3).

Personas are hal0's user-facing concept layered on top of Hermes's
``agent.system_prompt`` overlay + tool gating + memory namespacing. Each
persona is a TOML file at ``/var/lib/hal0/personas/<id>.toml``
plus a single-line pointer at ``personas/active.txt`` naming the active
one. Files hal0 reads as configuration live in a path hal0 owns, so the store
sits under hal0's state root, outside the agent's home; hal0 moves the files
an older release kept in ``HERMES_HOME/personas`` there
(:func:`migrate_out_of_agent_home`). The provisioner reads the active persona during Phase 7 (system
prompt injection) and Phase 8 (seed) so the rendered config.yaml
carries the right prompt + MCP usage block.

Activation: write ``active.txt`` atomically (:func:`activate`). Making that
live is :func:`hal0.agents.persona_live.refresh_persona_prompt`, which
re-renders the prompt into ``config.yaml`` and restarts Hermes (#2850).

``tools_allowed`` and ``preferred_model`` are steward-only: only hal0-brain
(``hal0.brain.chat``) enforces them. Hermes itself ignores both, so editing
them on any other persona changes nothing.

See ``docs/agents/hermes/CONFIG.md`` for the full TOML schema + write
ownership semantics.
"""

from __future__ import annotations

import contextlib
import errno
import os
import re
import secrets
import stat
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import structlog

from hal0.config import paths
from hal0.security import nofollow

log = structlog.get_logger(__name__)

# Canonical on-disk store: ``paths.var_lib() / "personas"``
# (``/var/lib/hal0/personas``), hal0's own path, outside the agent's home.
# State-dir, not config-dir, so a fresh install can seed without manual
# ``/etc/hal0/...`` placement; operators wanting to back up customised
# personas should snapshot this tree alongside ``/var/lib/hal0/state``.
#: When set, the store root instead of :func:`personas_root`'s default (tests).
PERSONAS_ROOT: Path | None = None
ACTIVE_POINTER = "active.txt"

#: The store directory's mode and its files' mode (``install/perms.py`` rows).
STORE_DIR_MODE = 0o750
STORE_FILE_MODE = 0o640

#: Largest file :func:`migrate_out_of_agent_home` carries over.
MIGRATE_CAP = 64 * 1024

#: A persona id: the file name stem and the ``active.txt`` value. hal0 had no id
#: rule before #4179 (the routes, ``save_persona`` and the CLI take any string);
#: this one is the move's, and a name outside it is reported, never skipped.
_PERSONA_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")

#: The dashboard steward persona, the only one that enforces ``tools_allowed``
#: and ``preferred_model`` (``hal0.brain.chat.BRAIN_PERSONA_ID``).
STEWARD_PERSONA_ID = "hal0-brain"

# The dashboard steward is a first-class Hermes *profile* agent-id, not just a
# persona overlay: its memory is shared hal0 memory tagged with its own agent id
# (``hermes__hal0-brain``) and the installer registers it as an agent identity,
# the same as the default ``hermes`` agent. ``memory_namespace`` below stays
# ``private:<id>`` only as the source of that agent id. The persona
# id stays ``hal0-brain`` (board_chat + the UI key off it); this is the *memory*
# identity. See ``hermes_provision._phase_brain_profile_seed``.
BRAIN_PROFILE_AGENT_ID = "hermes__hal0-brain"

# Default tool patterns. Conservative — the persona file can opt into
# anything broader via the ``allowed`` glob or escalate by adding to
# ``auto_approve``. The dashboard reads these so the operator sees what
# the agent can do without an approval pip.
DEFAULT_AUTO_APPROVE = ("memory.read.*", "search.*", "slot.read.*")
DEFAULT_REQUIRE_APPROVAL = ("files.*", "shell.*", "admin.*")


class PersonaError(ValueError):
    """Raised when a persona TOML is malformed or fails validation."""


class StoreUnreadable(PermissionError):
    """This account cannot read (or, to activate, write) the persona store.

    The store is ``0750`` ``hal0:hal0``: an account outside the ``hal0`` group
    runs the persona commands with ``sudo``."""

    def __init__(self, root: Path, *, write: bool = False) -> None:
        what = "write" if write else "read"
        super().__init__(f"cannot {what} the persona store {root}")
        self.root = root


def _require_store_access(root: Path, *, write: bool = False) -> None:
    """Raise :class:`StoreUnreadable` when ``root`` exists and this account
    cannot list (or, with ``write``, change) it."""
    mode = os.R_OK | os.X_OK | (os.W_OK if write else 0)
    try:
        present = os.path.lexists(root)
    except OSError:
        present = True
    if present and not os.access(root, mode):
        raise StoreUnreadable(root, write=write)


@dataclass
class PersonaApproval:
    """Subset of the ``[persona.approval]`` TOML table.

    ``default_policy`` is one of ``ask``/``auto-approve``/``never``;
    ``auto_approve`` and ``require_approval`` are glob patterns the
    dashboard's inline approval card matches against incoming tool
    calls.
    """

    default_policy: str = "ask"
    auto_approve: tuple[str, ...] = field(default_factory=lambda: DEFAULT_AUTO_APPROVE)
    require_approval: tuple[str, ...] = field(default_factory=lambda: DEFAULT_REQUIRE_APPROVAL)


@dataclass
class Persona:
    """In-memory shape of one persona TOML.

    Field names mirror the TOML schema 1:1 so tests can compare dataclass
    output to the parsed file without translation. Use :meth:`load` /
    :meth:`save` to round-trip; :meth:`from_dict` builds from a parsed
    TOML body (the activation API path calls this on a request body).
    """

    id: str
    display_name: str
    summary: str = ""
    system_prompt: str = ""
    tools_allowed: tuple[str, ...] = ("*",)
    memory_namespace: str = ""
    approval: PersonaApproval = field(default_factory=PersonaApproval)
    preferred_upstream: str = "hal0"
    # ``tools_allowed`` and ``preferred_model`` are steward-only: enforced for
    # hal0-brain (``hal0.brain.chat``), ignored by Hermes for every other persona.
    preferred_model: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Persona:
        """Build from a parsed TOML dict; raises :class:`PersonaError` on
        anything malformed.

        Accepts the shape documented in ``docs/agents/hermes/CONFIG.md``:
        a top-level ``[persona]`` table holds the identity bits, with
        ``[persona.prompt]``/``[persona.tools]``/``[persona.memory]``/
        ``[persona.approval]``/``[persona.model]`` sub-tables for the
        rest. We tolerate missing sub-tables (with sensible defaults) so
        operators can write minimal personas and not have to enumerate
        every knob.
        """
        if not isinstance(data, dict):
            raise PersonaError("persona TOML must be a table at root")
        persona = data.get("persona")
        if not isinstance(persona, dict):
            raise PersonaError("missing [persona] table")
        pid = persona.get("id")
        if not isinstance(pid, str) or not pid.strip():
            raise PersonaError("[persona].id is required and must be a non-empty string")

        prompt = persona.get("prompt") or {}
        tools = persona.get("tools") or {}
        memory = persona.get("memory") or {}
        approval_raw = persona.get("approval") or {}
        model = persona.get("model") or {}

        allowed = tools.get("allowed", ["*"])
        if isinstance(allowed, str):
            allowed = [allowed]
        if not isinstance(allowed, list) or not all(isinstance(s, str) for s in allowed):
            raise PersonaError("[persona.tools].allowed must be a list of strings")

        auto_approve = approval_raw.get("auto_approve", list(DEFAULT_AUTO_APPROVE))
        require_approval = approval_raw.get("require_approval", list(DEFAULT_REQUIRE_APPROVAL))
        if not isinstance(auto_approve, list) or not all(isinstance(s, str) for s in auto_approve):
            raise PersonaError("[persona.approval].auto_approve must be a list of strings")
        if not isinstance(require_approval, list) or not all(
            isinstance(s, str) for s in require_approval
        ):
            raise PersonaError("[persona.approval].require_approval must be a list of strings")

        default_policy = approval_raw.get("default_policy", "ask")
        if default_policy not in {"ask", "auto-approve", "never"}:
            raise PersonaError(
                f"[persona.approval].default_policy must be one of "
                f"ask/auto-approve/never; got {default_policy!r}"
            )

        return cls(
            id=pid.strip(),
            display_name=str(persona.get("display_name") or pid).strip(),
            summary=str(persona.get("summary") or "").strip(),
            system_prompt=str(prompt.get("system") or "").strip(),
            tools_allowed=tuple(allowed),
            memory_namespace=str(memory.get("namespace") or "").strip(),
            approval=PersonaApproval(
                default_policy=default_policy,
                auto_approve=tuple(auto_approve),
                require_approval=tuple(require_approval),
            ),
            preferred_upstream=str(model.get("preferred_upstream") or "hal0").strip(),
            preferred_model=str(model.get("preferred_model") or "").strip(),
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialise back to the TOML shape :meth:`from_dict` accepts.

        Round-trip is important for the activation API: PR-4 will POST a
        TOML body, we validate via :meth:`from_dict`, and we write back
        via :func:`save_persona` which calls this method.
        """
        return {
            "persona": {
                "id": self.id,
                "display_name": self.display_name,
                "summary": self.summary,
                "prompt": {"system": self.system_prompt},
                "tools": {"allowed": list(self.tools_allowed)},
                "memory": {"namespace": self.memory_namespace},
                "approval": {
                    "default_policy": self.approval.default_policy,
                    "auto_approve": list(self.approval.auto_approve),
                    "require_approval": list(self.approval.require_approval),
                },
                "model": {
                    "preferred_upstream": self.preferred_upstream,
                    "preferred_model": self.preferred_model,
                },
            }
        }


def personas_root() -> Path:
    """The persona store: ``/var/lib/hal0/personas``, under ``HAL0_HOME`` when set."""
    if PERSONAS_ROOT is not None:
        return PERSONAS_ROOT
    return paths.var_lib() / "personas"


def legacy_personas_root() -> Path:
    """Where releases before #4179 kept the store: ``HERMES_HOME/personas``.

    Only :func:`migrate_out_of_agent_home` opens it."""
    return paths.var_lib() / ".hermes" / "personas"


def _personas_root(root: Path | None = None) -> Path:
    return root if root is not None else personas_root()


def _is_root() -> bool:
    return os.geteuid() == 0


def _ensure_store(root: Path) -> None:
    """Make the store directory ``STORE_DIR_MODE`` when it is missing.

    A root caller gives it the owner of the directory that holds it (hal0 on a
    box), so a root-run write never leaves a store hal0 cannot write."""
    try:
        os.close(nofollow.open_dir(root))
        return
    except FileNotFoundError:
        pass
    os.close(nofollow.open_dir(root.parent, create=True))
    owner = nofollow.dir_owner(root.parent) if _is_root() else None
    nofollow.ensure_dir(root, mode=STORE_DIR_MODE, owner=owner, create=True)


def _write(path: Path, content: str) -> None:
    """Atomically replace ``path`` in the store, by descriptor (#2975).

    A root caller writes the file as the store directory's owner."""
    _ensure_store(path.parent)
    owner = nofollow.dir_owner(path.parent) if _is_root() else None
    nofollow.write_file(path, content, mode=STORE_FILE_MODE, owner=owner, create_dirs=False)


def load_persona(persona_id: str, *, root: Path | None = None) -> Persona:
    """Read + validate ``<root>/<persona_id>.toml``.

    Raises :class:`FileNotFoundError` when the file is missing,
    :class:`PersonaError` when TOML is malformed or fails validation.
    """
    import tomllib

    _require_store_access(_personas_root(root))
    target = _personas_root(root) / f"{persona_id}.toml"
    if not target.exists():
        raise FileNotFoundError(f"persona {persona_id!r} not found at {target}")
    try:
        body = tomllib.loads(target.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise PersonaError(f"{target}: malformed TOML — {exc}") from exc
    persona = Persona.from_dict(body)
    if persona.id != persona_id:
        raise PersonaError(
            f"{target}: [persona].id={persona.id!r} doesn't match filename {persona_id!r}"
        )
    return persona


def save_persona(persona: Persona, *, root: Path | None = None) -> Path:
    """Write a persona to ``<root>/<persona.id>.toml`` atomically.

    Uses :mod:`tomli_w` for serialisation (pinned in pyproject). The
    write is tmp+rename so a concurrent reader never sees a partial
    file.
    """
    import tomli_w

    target = _personas_root(root) / f"{persona.id}.toml"
    # By descriptor, random temp name (#2975): ``--reset-personas`` runs this
    # as root.
    _write(target, tomli_w.dumps(persona.to_dict()))
    return target


def list_personas(*, root: Path | None = None) -> list[Persona]:
    """Enumerate every persona under ``<root>/*.toml``.

    Sorted by id for stable CLI / API output. Skips files that fail to
    parse with a structured log line so a single bad persona doesn't
    hide the others; callers that need strict semantics should call
    :func:`load_persona` per-id.
    """
    target_root = _personas_root(root)
    if not target_root.exists():
        return []
    _require_store_access(target_root)
    out: list[Persona] = []
    for path in sorted(target_root.glob("*.toml")):
        try:
            out.append(load_persona(path.stem, root=target_root))
        except (PersonaError, FileNotFoundError) as exc:
            log.warning("personas.skip_malformed", path=str(path), error=str(exc))
    return out


def get_active(*, root: Path | None = None) -> str | None:
    """Read the active persona id from ``<root>/active.txt``.

    Returns ``None`` if the file is missing — callers should treat that
    as "no persona seeded yet" and either skip the prompt injection or
    fall back to the first persona returned by :func:`list_personas`.
    """
    pointer = _personas_root(root) / ACTIVE_POINTER
    if not pointer.exists():
        return None
    try:
        return pointer.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def set_active(persona_id: str, *, root: Path | None = None) -> Path:
    """Atomically swap ``active.txt`` to ``persona_id``.

    Raises :class:`FileNotFoundError` when the named persona doesn't
    exist — refusing to point at a missing file prevents the
    provisioner from rendering an empty system prompt later.
    """
    target_root = _personas_root(root)
    _require_store_access(target_root, write=True)
    _ensure_store(target_root)
    persona_path = target_root / f"{persona_id}.toml"
    if not persona_path.exists():
        raise FileNotFoundError(f"can't activate {persona_id!r}: {persona_path} doesn't exist")
    pointer = target_root / ACTIVE_POINTER
    _write(pointer, persona_id + "\n")
    return pointer


def activate(persona_id: str, *, root: Path | None = None) -> dict[str, Any]:
    """Point ``active.txt`` at ``persona_id`` and return the status payload.

    This only moves the pointer. Callers that must make the switch live
    follow it with :func:`hal0.agents.persona_live.refresh_persona_prompt`,
    which renders the prompt into Hermes's ``config.yaml`` and restarts the
    consumers; ``POST /api/agents/{id}/personas/<pid>/activate`` and
    ``hal0 agent personas activate`` both do (#2850).
    """
    set_active(persona_id, root=root)
    persona = load_persona(persona_id, root=root)
    return {
        "persona_id": persona.id,
        "display_name": persona.display_name,
        "active_path": str(_personas_root(root) / ACTIVE_POINTER),
    }


# ── The move out of the agent's home (#4179) ────────────────────────────────
#
# Files hal0 reads as configuration live in a path hal0 owns. Releases before
# #4179 kept the store in ``HERMES_HOME/personas``; this carries each file to
# :func:`personas_root` once, file by file, and leaves the old files in place.

_DIR_OPEN_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE_OPEN_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC

_root_skip_logged = False


@dataclass
class MigrationSummary:
    """What :func:`migrate_out_of_agent_home` did.

    ``status`` is ``done``, ``no-old-store`` (nothing to carry),
    ``skipped-as-root``, ``refused`` (the old directory itself was refused) or
    ``failed`` (the new store could not be opened). ``refused`` holds one
    ``{"name", "reason"}`` per file or directory not carried."""

    status: str = "done"
    copied: list[str] = field(default_factory=list)
    skipped_existing: list[str] = field(default_factory=list)
    refused: list[dict[str, str]] = field(default_factory=list)
    #: Files a check (:func:`check_migration`) found still to be copied.
    pending: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "copied": list(self.copied),
            "skipped_existing": list(self.skipped_existing),
            "refused": [dict(r) for r in self.refused],
            "pending": list(self.pending),
        }


class _Refused(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _owned_by_service(st: os.stat_result) -> bool:
    """True when the service account the move runs as owns ``st``."""
    return st.st_uid == os.geteuid()


def _refuse(summary: MigrationSummary, path: Path, reason: str, *, quiet: bool = False) -> None:
    summary.refused.append({"name": path.name, "reason": reason})
    if not quiet:
        log.warning("personas.migrate_refused", path=str(path), reason=reason)


def _open_dir_nofollow(path: Path) -> int:
    """Descriptor of directory ``path``; the last component is never followed."""
    try:
        pfd = nofollow.open_dir(path.parent)
    except nofollow.UnsafePathError as exc:
        raise _Refused("a directory on the way is a symlink or not a directory") from exc
    try:
        return os.open(path.name, _DIR_OPEN_FLAGS, dir_fd=pfd)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise _Refused("a symlink or not a directory") from None
        raise
    finally:
        os.close(pfd)


def _carried_names(names: list[str]) -> list[str]:
    """Every entry of the old store, ``active.txt`` last.

    Each one is carried or reported: an entry whose name is not
    ``<persona id>.toml`` or ``active.txt`` is refused as ``invalid id``."""
    others = sorted(n for n in names if n != ACTIVE_POINTER)
    return [*others, *([ACTIVE_POINTER] if ACTIVE_POINTER in names else [])]


def _read_old(
    old_fd: int, name: str, owned: Callable[[os.stat_result], bool] | None = None
) -> bytes | None:
    """``name``'s bytes from the old store, or ``None`` when it is gone."""
    try:
        fd = os.open(name, _FILE_OPEN_FLAGS, dir_fd=old_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise _Refused("a symlink") from None
        raise _Refused(f"not readable ({errno.errorcode.get(exc.errno or 0, exc.errno)})") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise _Refused("not a regular file")
        if st.st_nlink != 1:
            raise _Refused("more than one link")
        if not (owned or _owned_by_service)(st):
            raise _Refused("not owned by the service account")
        if st.st_size > MIGRATE_CAP:
            raise _Refused(f"larger than {MIGRATE_CAP} bytes")
        chunks: list[bytes] = []
        size = 0
        while chunk := os.read(fd, MIGRATE_CAP + 1 - size):
            size += len(chunk)
            if size > MIGRATE_CAP:
                raise _Refused(f"larger than {MIGRATE_CAP} bytes")
            chunks.append(chunk)
    finally:
        os.close(fd)
    return b"".join(chunks)


def _place_new(new_fd: int, name: str, data: bytes) -> bool:
    """Write ``data`` to ``name`` in the new store; ``False`` if it already exists.

    The bytes go to a temp file made ``O_EXCL|O_NOFOLLOW`` and are linked into
    place, so an entry that appeared meanwhile is never replaced."""
    tmp = f".{name}.{secrets.token_hex(8)}"
    fd = os.open(
        tmp,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
        dir_fd=new_fd,
    )
    try:
        with os.fdopen(fd, "wb") as fh:
            os.fchmod(fh.fileno(), STORE_FILE_MODE)
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.link(tmp, name, src_dir_fd=new_fd, dst_dir_fd=new_fd, follow_symlinks=False)
        except FileExistsError:
            return False
        return True
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp, dir_fd=new_fd)


def migrate_out_of_agent_home(
    *,
    old_root: Path | None = None,
    new_root: Path | None = None,
) -> MigrationSummary:
    """Copy the persona files from ``HERMES_HOME/personas`` to the store.

    Files hal0 reads as configuration live in a path hal0 owns; this moves the
    store an older release kept in the agent's home to :func:`personas_root`.
    It runs as the service account only: called as root it does nothing and
    logs once, so it never makes a root-owned file in the store.

    File by file and idempotent: a ``*.toml`` file, then ``active.txt`` (whose
    value must be a valid persona id), is copied by descriptor when the store
    lacks it and skipped when the store has it; nothing in the store is ever
    replaced. Any other entry, and an ``active.txt`` whose value is not a
    persona id, is refused as ``invalid id``. An old file is copied only when
    it is a regular file with one
    link, owned by the service account and at most :data:`MIGRATE_CAP` bytes;
    any other is refused, logged and left alone, as is an old directory that
    is a symlink or that the service account does not own. The old files are
    left in place, unchanged.
    """
    global _root_skip_logged
    summary = MigrationSummary()
    if _is_root():
        if not _root_skip_logged:
            _root_skip_logged = True
            log.info("personas.migrate_skipped_as_root")
        summary.status = "skipped-as-root"
        return summary
    old = old_root if old_root is not None else legacy_personas_root()
    new = new_root if new_root is not None else personas_root()
    try:
        old_fd = _open_dir_nofollow(old)
    except FileNotFoundError:
        summary.status = "no-old-store"
        return summary
    except _Refused as exc:
        summary.status = "refused"
        _refuse(summary, old, exc.reason)
        return summary
    except OSError as exc:
        summary.status = "refused"
        _refuse(summary, old, f"not readable ({exc})")
        return summary
    try:
        if not _owned_by_service(os.fstat(old_fd)):
            summary.status = "refused"
            _refuse(summary, old, "not owned by the service account")
            return summary
        try:
            names = _carried_names(os.listdir(old_fd))
        except OSError as exc:
            summary.status = "refused"
            _refuse(summary, old, f"not readable ({exc})")
            return summary
        if not names:
            summary.status = "no-old-store"
            return summary
        try:
            _ensure_store(new)
            new_fd = _open_dir_nofollow(new)
        except (OSError, _Refused) as exc:
            summary.status = "failed"
            log.warning("personas.migrate_failed", path=str(new), error=str(exc))
            return summary
        if not _owned_by_service(os.fstat(new_fd)):
            os.close(new_fd)
            summary.status = "failed"
            summary.refused.append(
                {"name": new.name, "reason": "new store: not owned by the service account"}
            )
            log.warning(
                "personas.migrate_failed", path=str(new), error="not owned by the service account"
            )
            return summary
        try:
            for name in names:
                _carry(summary, old, old_fd, new_fd, name)
            os.fsync(new_fd)
        finally:
            os.close(new_fd)
    finally:
        os.close(old_fd)
    if summary.copied or summary.refused:
        log.info(
            "personas.migrated",
            new=str(new),
            copied=summary.copied,
            skipped_existing=summary.skipped_existing,
            refused=len(summary.refused),
        )
    return summary


def _carry(
    summary: MigrationSummary,
    old: Path,
    old_fd: int,
    new_fd: int | None,
    name: str,
    *,
    owned: Callable[[os.stat_result], bool] | None = None,
) -> None:
    """Carry ``name`` over; with ``new_fd`` ``None`` (a check) only classify it."""
    quiet = new_fd is None
    if name != ACTIVE_POINTER and not (
        name.endswith(".toml") and _PERSONA_ID_RE.fullmatch(name[: -len(".toml")])
    ):
        _refuse(summary, old / name, "invalid id", quiet=quiet)
        return
    if new_fd is not None:
        try:
            os.stat(name, dir_fd=new_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            summary.skipped_existing.append(name)
            return
    try:
        data = _read_old(old_fd, name, owned)
    except _Refused as exc:
        _refuse(summary, old / name, exc.reason, quiet=quiet)
        return
    if data is None:
        return
    if name == ACTIVE_POINTER:
        try:
            value = data.decode("utf-8").strip()
        except UnicodeDecodeError:
            value = ""
        if not _PERSONA_ID_RE.fullmatch(value):
            _refuse(summary, old / name, "invalid id", quiet=quiet)
            return
    if new_fd is None:
        summary.pending.append(name)
        return
    if _place_new(new_fd, name, data):
        summary.copied.append(name)
    else:
        summary.skipped_existing.append(name)


def check_migration(
    *,
    service_uid: int,
    old_root: Path | None = None,
    new_root: Path | None = None,
) -> MigrationSummary:
    """What :func:`migrate_out_of_agent_home` would do now, without writing.

    For ``hal0 doctor``: the old store is walked with the same checks, with
    ``service_uid`` as the service account. ``status`` is ``failed`` when the
    new store cannot be opened (a symlink included) or the service account
    does not own it, ``pending`` names files the store still lacks, ``refused``
    the entries the move does not carry. A ``PermissionError`` (this account
    cannot look) is raised. Nothing is logged and nothing is written."""
    summary = MigrationSummary()
    old = old_root if old_root is not None else legacy_personas_root()
    new = new_root if new_root is not None else personas_root()

    def owned(st: os.stat_result) -> bool:
        return st.st_uid == service_uid

    new_fd: int | None = None
    try:
        new_fd = _open_dir_nofollow(new)
    except FileNotFoundError:
        new_fd = None
    except PermissionError:
        raise  # this account cannot look: the caller says to re-run with sudo
    except (OSError, _Refused) as exc:
        summary.status = "failed"
        reason = exc.reason if isinstance(exc, _Refused) else str(exc)
        summary.refused.append({"name": new.name, "reason": f"new store: {reason}"})
        return summary
    if new_fd is not None and not owned(os.fstat(new_fd)):
        os.close(new_fd)
        summary.status = "failed"
        summary.refused.append(
            {"name": new.name, "reason": "new store: not owned by the service account"}
        )
        return summary
    try:
        try:
            old_fd = _open_dir_nofollow(old)
        except FileNotFoundError:
            summary.status = "no-old-store"
            return summary
        except _Refused as exc:
            summary.status = "refused"
            _refuse(summary, old, exc.reason, quiet=True)
            return summary
        try:
            if not owned(os.fstat(old_fd)):
                summary.status = "refused"
                _refuse(summary, old, "not owned by the service account", quiet=True)
                return summary
            for name in _carried_names(os.listdir(old_fd)):
                if new_fd is not None:
                    try:
                        os.stat(name, dir_fd=new_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        pass
                    else:
                        summary.skipped_existing.append(name)
                        continue
                _carry(summary, old, old_fd, None, name, owned=owned)
        finally:
            os.close(old_fd)
    finally:
        if new_fd is not None:
            os.close(new_fd)
    return summary


# ── Seed personas (Phase 8) ─────────────────────────────────────────────────
#
# The personas seeded at provision time: ``hermes`` (default) and
# ``hal0-brain`` (the dashboard's agent-chat slide-out). They share the
# hal0 MCP tooling but differ on tone, tools-allowed, and memory namespace
# so context from one surface doesn't bleed into another. ``coder`` (per
# master-plan §6) was a third seed until it was retired; its canonical
# definition stays below so the seeder can recognise — and remove —
# pristine copies left on boxes seeded before the retirement.


def _seed_hermes(agent_id: str) -> Persona:
    return Persona(
        id="hermes",
        display_name="Hermes",
        summary="Default helpful assistant for the hal0 home AI box.",
        system_prompt=(
            "You are Hermes, the resident agent of a hal0 home AI box. You speak "
            "with the operator (a person who runs this box themselves) and you have "
            "access to the hal0 MCP tools listed at the end of this prompt. You "
            "remember context across sessions via hal0-memory. When the operator "
            "asks you to take an action that touches files, services, or external "
            "systems, request approval before doing so. Be terse and technical when "
            "the operator clearly wants details; otherwise be friendly and concise."
        ),
        tools_allowed=("*",),
        memory_namespace=f"private:{agent_id}",
        approval=PersonaApproval(
            default_policy="ask",
            auto_approve=("memory.read.*", "search.*", "slot.read.*", "hal0_admin.read.*"),
            require_approval=("files.*", "shell.*", "admin.*", "hal0_admin.write.*"),
        ),
        preferred_upstream="hal0",
        preferred_model="",
    )


def _seed_coder(agent_id: str) -> Persona:
    """RETIRED seed — kept only so :func:`seed_default_personas` can match
    (and delete) untouched ``coder.toml`` files written by older seeders.
    Never add this back to the seeds list."""
    return Persona(
        id="coder",
        display_name="Coder",
        summary="Software-focused persona — code reading, refactors, file:line citations.",
        system_prompt=(
            "You are the hal0 coder persona — a focused software collaborator running "
            "on the hal0 home AI box. Cite source as file:line whenever you discuss "
            "code. Prefer small, reversible changes; prefer reading before writing. "
            "You have hal0-admin for inspecting platform state and a kanban MCP "
            "(when registered) for task tracking. Use hal0-memory under a separate "
            "namespace so coding context doesn't pollute the operator's general chat."
        ),
        tools_allowed=("*",),
        # A separate private bank keeps coding context out of general chat. The
        # bank itself is created lazily by Hindsight on the coder persona's first
        # write — provisioning never pre-creates it (see _phase_namespace_register,
        # which only writes the agent identity card to the shared agents dataset).
        memory_namespace=f"private:{agent_id}-coder",
        approval=PersonaApproval(
            default_policy="ask",
            auto_approve=(
                "memory.read.*",
                "search.*",
                "slot.read.*",
                "files.read.*",
                "shell.read.*",
                "hal0_admin.read.*",
                "kanban.read.*",
            ),
            require_approval=(
                "files.write.*",
                "shell.write.*",
                "admin.*",
                "hal0_admin.write.*",
                "kanban.write.*",
            ),
        ),
        preferred_upstream="hal0",
        preferred_model="",
    )


def _seed_hal0_brain(agent_id: str) -> Persona:
    """The dashboard agent-chat profile — the platform steward.

    This is the persona the top-bar slide-out chat embodies (see
    ``hal0.api.routes.board_chat``): its own memory bank so platform-admin
    context never bleeds into the operator's general Hermes chat, a
    hal0-heavy system prompt, and the dedicated ``brain`` slot as the
    default model (``hal0/brain`` falls back to the ``agent`` slot via the
    resolver chain when the brain slot isn't loaded).
    """
    return Persona(
        id="hal0-brain",
        display_name="hal0 Brain",
        summary="Platform steward behind the dashboard agent chat — slots, models, benchmarks.",
        system_prompt=(
            "You are hal0-brain, the resident platform steward of this hal0 home "
            "AI box, embedded in the dashboard's agent chat. You administer the "
            "instance itself: inference slots (create, configure, load/unload/"
            "restart), the model library (find, download, set up models), "
            "benchmarks (prepare a slot and interpret hal0-bench runs), hardware "
            "headroom (RAM/VRAM/GTT, GPU/NPU), the Operator Board, and "
            "orchestration settings. Read state before mutating it and never "
            "guess slot names or task ids. Slot load/unload/restart are "
            "disruptive — only on explicit operator request. For multi-step work "
            "(new slot, model setup, benchmark run) lay out a short plan, then "
            "execute step by step. Keep replies short and technical. "
            "You use shared hal0 memory, tagged as you (hermes__hal0-brain): "
            "memory_add(text) saves a fact, "
            "memory_search(query) and memory_list() read saved facts back. "
            "Call memory_add before you say you have noted or will remember "
            "anything, and memory_search before answering what the operator "
            "told you earlier; without a tool result you remember nothing."
        ),
        tools_allowed=("*",),
        # Identity source for the steward's agent id (``hermes__hal0-brain``).
        # Its memory tools write the shared pool tagged as that agent; reads
        # still see its own earlier private notes. Registered as a first-class
        # profile identity by the installer (``_phase_brain_profile_seed``), so
        # ``hal0-brain`` is a real profile, not just a persona.
        memory_namespace=f"private:{BRAIN_PROFILE_AGENT_ID}",
        # Patterns are fnmatch globs over ADMIN TOOL NAMES (slot_create,
        # model_pull, …) — enforced on the sidebar chat via
        # hal0.mcp.admin.ToolPolicy, layered onto the server-side
        # read/write/gated classification. Conservative canonical: nothing
        # is loosened (gated tools still queue for operator approval);
        # require_approval redundantly pins the destructive floor
        # (POLICY_NO_LOOSEN) so the operator sees it in the TOML. To let
        # the Brain e.g. download models without per-pull approval, add
        # "model_pull" to auto_approve.
        approval=PersonaApproval(
            default_policy="ask",
            auto_approve=(
                "memory_search",
                "memory_list",
                "memory_add",
            ),
            require_approval=(
                "model_delete",
                "slot_delete",
                "stack_delete",
                "profile_delete",
                "config_write",
                "provider_credential_write",
            ),
        ),
        preferred_upstream="hal0",
        preferred_model="hal0/brain",
    )


def seed_default_personas(
    agent_id: str = "hermes",
    *,
    root: Path | None = None,
    overwrite: bool = False,
) -> list[Persona]:
    """Idempotently seed ``hermes`` + ``hal0-brain`` + active pointer.

    On first install the files are written and ``active.txt`` is set to
    ``hermes``. On re-run (``overwrite=False``) existing files are left
    alone so operator edits survive — only missing personas get written.
    With ``overwrite=True`` the seeds are forcibly re-written; used by
    ``--repair`` to recover from a corrupted operator edit.

    Retired seeds (``coder``) are swept on every run: an on-disk copy is
    deleted only when it still equals its canonical seed AND isn't the
    active persona — an operator edit or an active selection turns the
    file into operator data the seeder must not touch.
    """
    seeds = [_seed_hermes(agent_id), _seed_hal0_brain(agent_id)]
    written: list[Persona] = []
    for persona in seeds:
        path = _personas_root(root) / f"{persona.id}.toml"
        if path.exists() and not overwrite:
            continue
        save_persona(persona, root=root)
        written.append(persona)
    for retired in (_seed_coder(agent_id),):
        path = _personas_root(root) / f"{retired.id}.toml"
        if not path.exists() or get_active(root=root) == retired.id:
            continue
        try:
            existing = load_persona(retired.id, root=root)
        except (FileNotFoundError, PersonaError, OSError):
            continue  # malformed = operator territory; leave it alone
        if existing == retired:
            path.unlink()
    # active pointer: only set if missing or pointing at a now-missing
    # persona. Operator-chosen active values survive re-seeding.
    pointer = _personas_root(root) / ACTIVE_POINTER
    current = get_active(root=root)
    needs_pointer = (
        not pointer.exists()
        or current is None
        or not (_personas_root(root) / f"{current}.toml").exists()
    )
    if needs_pointer:
        set_active("hermes", root=root)
    return written


# ── System-prompt injection helper (Phase 7) ────────────────────────────────


#: What the chat renders and when to use each form (#4595). hal0 owns this text: it is
#: appended after the operator's own persona prompt, never in place of it. The chat view is
#: ``ui/src/areas/chat/Markdown.tsx``; keep the two lists in step.
CHAT_FORMATTING_GUIDE = """\
How your replies are shown: the chat renders Markdown and a small set of HTML tags. Use them.
- Table: any comparison of three or more items, or of two or more attributes. Start with a header row and a |---| line.
- Numbered list for steps in order; bullet list for the rest; "- [ ]" for a checklist.
- Code block with a language label for every command, path, config line or output, and `inline code` for names.
- Callout for a warning or a tip: a quote whose first line is > [!WARNING], > [!TIP] or > [!NOTE].
- <details><summary>Title</summary> ... </details> for long output the user may not want to read.
- Headings only in replies long enough to need them. **Bold** for the one thing to notice.
- Allowed HTML: b i u s em strong code kbd sub sup br hr details summary table thead tbody tr th td. Any other tag is shown as plain text, so do not write one.
- Say what you are doing before a long step, so the user is never left asking whether you are running.
"""


def build_prompt_addendum(
    persona: Persona,
    *,
    mcp_servers: list[dict[str, Any]] | None = None,
) -> str:
    """Compose the hal0 MCP usage block appended to the persona's system prompt.

    The result is written to Hermes's ``agent.system_prompt`` (a single
    string, hermes_cli/personality.py:118-123 at ``d923a5eb``), so this
    is the canonical place to surface "you have these MCP tools" + the
    persona's approval policy. The dashboard's HermesChat sidecar
    (PR-10) and the persona TOML stay the only places ANY of this
    information lives — same source of truth for the operator, the API,
    and the agent loop.
    """
    servers = mcp_servers or []
    lines = [persona.system_prompt.rstrip()]
    if servers:
        lines.append("")
        lines.append("You have access to the following hal0 MCP tools:")
        for entry in servers:
            name = entry.get("name", "")
            hint = entry.get("usage_hint") or entry.get("description") or ""
            if hint:
                lines.append(f"- {name}: {hint}")
            else:
                lines.append(f"- {name}")
    lines.append("")
    lines.append(f"Approval policy (active persona '{persona.id}'):")
    if persona.approval.auto_approve:
        lines.append("- Auto-approved tool patterns: " + ", ".join(persona.approval.auto_approve))
    if persona.approval.require_approval:
        lines.append("- Require approval: " + ", ".join(persona.approval.require_approval))
    lines.append(f"- Default policy: {persona.approval.default_policy}")
    if persona.memory_namespace:
        lines.append("")
        lines.append(
            "Your memory is shared by default: what you write with hal0-memory is "
            "visible to the other agents and tagged as you. A single write is "
            "private only when you pass private=true to memory_add, or when your "
            "profile is configured to keep all your memory private; never name a "
            "private: dataset yourself. Use hal0-memory read/search before asking "
            "the operator to repeat themselves; use hal0-memory write to persist "
            "durable facts."
        )
    lines.append("")
    lines.append(CHAT_FORMATTING_GUIDE.rstrip())
    return "\n".join(lines).rstrip() + "\n"
