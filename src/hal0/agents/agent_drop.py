"""Root's work as the agent's account (ADR-0065 section 3, #4179).

A wrapper over :mod:`hal0.system.owner_fs`, which decides when work runs as a
tree's owner and how. A process dropped to that account here also gets:

* a clean environment: ``env -i`` for a command (``owner_fs.owner_argv``), and
  for in-process work an environment reset to ``HOME``, ``USER``, ``LOGNAME``,
  ``PATH`` and the variables the caller names;
* a new session with no controlling terminal: ``setsid --wait`` for a command,
  ``os.setsid()`` in the forked child for in-process work;
* ``no_new_privs``: ``setpriv --no-new-privs`` for a command,
  ``prctl(PR_SET_NO_NEW_PRIVS)`` in the forked child for in-process work. It is
  set in the dropped process, after the switch to the account and before the
  work runs: in a command's argv ``setpriv --no-new-privs`` comes after
  ``runuser``/``setpriv``/``sudo``, and the forked child sets it after
  ``setuid``, as ADR-0065 section 3 records;
* the account's own groups only (``owner_fs``);
* stdin from ``/dev/null``, the working directory ``/`` and the umask
  :data:`DEFAULT_UMASK` (``0o077``). A command run through :func:`run_dropped`
  also inherits no descriptor beyond 0-2 (``close_fds=True``, no
  ``pass_fds``). In-process work keeps every descriptor the forked child
  inherited, because the pipe its result goes back on is one of them.

Before the first use of this module, two gaps must be closed:

* the in-process path must close every descriptor but its result pipe: pass
  the pipe's number down to the child and ``os.closerange`` around it
  (``closerange(3, pipe)`` and ``closerange(pipe + 1, max)``);
* :func:`run_dropped` leaves the child with root's stdout and stderr unless
  the caller captures them (``capture_output=True``).

``0o077`` is the default because nothing the dropped work creates needs to be
readable by another account unless the caller says so; a caller whose work
must leave a file the ``hal0`` group reads in ``HERMES_HOME`` (``2770``) passes
``umask=0o007``.

The prefix tools, ``setsid`` and the ``setpriv`` that sets ``no_new_privs``,
are taken from fixed system directories (:data:`SYSTEM_BIN_DIRS`), never from
``PATH``. The drop itself, ``runuser``, else ``setpriv``, else ``sudo``, is
found by :func:`owner_fs.owner_argv` on root's ``PATH``. Work that is not dropped (this is not root, or the tree is root's)
is returned or run unchanged, exactly as ``owner_fs`` does.
"""

from __future__ import annotations

import ctypes
import os
import pwd
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from hal0.system import owner_fs
from hal0.system.owner_fs import UnsafePath

__all__ = [
    "DEFAULT_UMASK",
    "SYSTEM_BIN_DIRS",
    "as_agent",
    "drop_argv",
    "drop_command",
    "run_dropped",
    "system_binary",
]

#: Where ``setsid`` and ``setpriv`` are looked for, in order.
SYSTEM_BIN_DIRS: tuple[str, ...] = ("/usr/bin", "/bin", "/usr/sbin", "/sbin")

PR_SET_NO_NEW_PRIVS = 38

#: The umask the dropped work runs under unless the caller names another.
DEFAULT_UMASK = 0o077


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


def run_dropped(
    argv: Sequence[str],
    *,
    umask: int = DEFAULT_UMASK,
    input: bytes | str | None = None,
    timeout: float | None = None,
    capture_output: bool = False,
    text: bool = False,
    check: bool = False,
) -> subprocess.CompletedProcess[Any]:
    """Run ``argv`` (from :func:`drop_argv` or :func:`drop_command`) with stdin
    from ``/dev/null`` (or ``input``, for a secret), cwd ``/``, ``umask``, and
    no inherited descriptor beyond 0-2."""
    return subprocess.run(
        list(argv),
        stdin=subprocess.DEVNULL if input is None else None,
        input=input,
        cwd="/",
        umask=umask,
        close_fds=True,
        pass_fds=(),
        timeout=timeout,
        capture_output=capture_output,
        text=text,
        check=check,
    )


# ── in-process ──────────────────────────────────────────────────────────────

# Loaded here, in the parent: the forked child imports and resolves nothing.
_libc = ctypes.CDLL(None, use_errno=True)

#: Module-level seams for tests (they never drop).
_getpid = os.getpid


def _set_no_new_privs() -> None:
    if _libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        err = ctypes.get_errno()
        raise OSError(err, f"prctl(PR_SET_NO_NEW_PRIVS) failed: {os.strerror(err)}")


def _reset_environ(env: Mapping[str, str]) -> None:
    os.environ.clear()
    os.environ.update(env)


def _reset_process(umask: int) -> None:
    """stdin from ``/dev/null``, cwd ``/`` and ``umask``, in the forked child."""
    devnull = os.open(os.devnull, os.O_RDONLY)
    try:
        os.dup2(devnull, 0)
    finally:
        if devnull != 0:
            os.close(devnull)
    os.chdir("/")
    os.umask(umask)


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
    umask: int = DEFAULT_UMASK,
    timeout: float | None = owner_fs.OWNER_WORK_TIMEOUT_S,
) -> bytes:
    """``fn()`` through :func:`owner_fs.as_owner`. When that runs it in a forked
    child, :func:`owner_fs.run_as_owner` creates the session and drops to the
    tree's owner. The child then sets ``no_new_privs``, resets its environment
    (``env`` adds to it), takes stdin from ``/dev/null``, cwd ``/`` and ``umask``,
    and only then runs ``fn``. Any of those failing fails the work. ``timeout`` bounds the
    work (:func:`owner_fs.run_as_owner`); slow work passes a longer one."""
    parent = _getpid()
    child_env = _child_env(tree, env)

    def guarded() -> bytes:
        if _getpid() != parent:
            _set_no_new_privs()
            _reset_environ(child_env if child_env is not None else {"PATH": owner_fs.SYSTEM_PATH})
            _reset_process(umask)
        return fn()

    return owner_fs.as_owner(tree, path, guarded, check=check, timeout=timeout)
