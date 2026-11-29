"""Root's work as the agent's account (ADR-0065 section 3, #4179).

A wrapper over :mod:`hal0.system.owner_fs`, which decides when work runs as a
tree's owner and how. A process dropped to that account here also gets:

* a clean environment: ``env -i`` for a command (``owner_fs.owner_argv``), and
  for in-process work an environment reset to ``HOME``, ``USER``, ``LOGNAME``,
  ``PATH`` and the variables the caller names;
* a new session with no controlling terminal: ``setsid --wait`` for a command,
  ``os.setsid()`` in the forked child for in-process work;
* ``no_new_privs``: ``setpriv --no-new-privs`` for a command,
  ``prctl(PR_SET_NO_NEW_PRIVS)`` in the forked child for in-process work;
* the account's own groups only (``owner_fs``).

``setsid`` and ``setpriv`` are taken from fixed system directories, never from
``PATH``. Work that is not dropped (this is not root, or the tree is root's)
is returned or run unchanged, exactly as ``owner_fs`` does.
"""

from __future__ import annotations

import ctypes
import os
import pwd
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from hal0.system import owner_fs
from hal0.system.owner_fs import UnsafePath

__all__ = ["SYSTEM_BIN_DIRS", "as_agent", "drop_argv", "drop_command", "system_binary"]

#: Where ``setsid`` and ``setpriv`` are looked for, in order.
SYSTEM_BIN_DIRS: tuple[str, ...] = ("/usr/bin", "/bin", "/usr/sbin", "/sbin")

PR_SET_NO_NEW_PRIVS = 38


def system_binary(name: str) -> str:
    """Absolute path of ``name`` in :data:`SYSTEM_BIN_DIRS`. Raises
    :class:`UnsafePath` when it is in none of them."""
    for directory in SYSTEM_BIN_DIRS:
        candidate = os.path.join(directory, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    raise UnsafePath(f"{name} not found in {':'.join(SYSTEM_BIN_DIRS)}; not run")


def _session_prefix() -> list[str]:
    return [system_binary("setsid"), "--wait", system_binary("setpriv"), "--no-new-privs", "--"]


def drop_argv(
    account: str,
    gid: int,
    home: str,
    argv: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
) -> list[str]:
    """``argv`` run as ``account`` from root: :func:`owner_fs.owner_argv` with
    ``setsid --wait`` and ``setpriv --no-new-privs`` between ``env -i`` and
    the command. ``argv[0]`` must be absolute: the command's ``PATH`` is
    :data:`owner_fs.SYSTEM_PATH` and is searched by nothing here."""
    if not argv or not os.path.isabs(argv[0]):
        raise UnsafePath(f"{argv[0] if argv else '(empty)'} is not an absolute path; not run")
    return owner_fs.owner_argv(account, gid, home, [*_session_prefix(), *argv], env=env)


def drop_command(tree: Path, argv: Sequence[str], *, keep_env: Sequence[str] = ()) -> list[str]:
    """``argv`` as it should run for work in ``tree``: :func:`owner_fs.owner_command`,
    and when that drops to the tree's owner, ``setsid --wait`` and
    ``setpriv --no-new-privs`` in front of the resolved command."""
    argv = list(argv)
    wrapped = owner_fs.owner_command(tree, argv, keep_env=keep_env)
    if wrapped == argv:
        return wrapped
    # owner_argv puts the command, with argv[0] resolved, at the end.
    at = len(wrapped) - len(argv)
    if at <= 0 or wrapped[at + 1 :] != argv[1:]:
        raise UnsafePath(f"unexpected command shape for {argv[0]}; not run")
    return [*wrapped[:at], *_session_prefix(), *wrapped[at:]]


# ── in-process ──────────────────────────────────────────────────────────────

# Loaded here, in the parent: the forked child imports and resolves nothing.
_libc = ctypes.CDLL(None, use_errno=True)

#: Module-level seams for tests (they never drop).
_getpid = os.getpid
_setsid = os.setsid


def _set_no_new_privs() -> None:
    if _libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        err = ctypes.get_errno()
        raise OSError(err, f"prctl(PR_SET_NO_NEW_PRIVS) failed: {os.strerror(err)}")


def _reset_environ(env: Mapping[str, str]) -> None:
    os.environ.clear()
    os.environ.update(env)


def _child_env(tree: Path, extra: Mapping[str, str] | None) -> dict[str, str] | None:
    """The dropped child's environment, worked out in the parent."""
    if not owner_fs.is_root():
        return None
    try:
        uid, _gid = owner_fs.tree_owner(tree)
        pw = pwd.getpwuid(uid)
    except (OSError, KeyError):
        return None  # as_owner refuses the tree itself
    return {
        "HOME": pw.pw_dir,
        "USER": pw.pw_name,
        "LOGNAME": pw.pw_name,
        "PATH": owner_fs.SYSTEM_PATH,
        **(extra or {}),
    }


def as_agent(
    tree: Path,
    path: Path,
    fn: Callable[[], bytes],
    *,
    check: Callable[[Path], Path] | None = None,
    env: Mapping[str, str] | None = None,
) -> bytes:
    """``fn()`` through :func:`owner_fs.as_owner`. When that runs it in a forked
    child dropped to the tree's owner, the child first starts a new session,
    sets ``no_new_privs`` and resets its environment (``env`` adds to it), and
    only then runs ``fn``. Any of those failing fails the work."""
    parent = _getpid()
    child_env = _child_env(tree, env)

    def guarded() -> bytes:
        if _getpid() != parent:
            _setsid()
            _set_no_new_privs()
            _reset_environ(child_env if child_env is not None else {"PATH": owner_fs.SYSTEM_PATH})
        return fn()

    return owner_fs.as_owner(tree, path, guarded, check=check)
