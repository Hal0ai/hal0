"""Root-side work in a directory tree another account owns (#3613, #4024).

A root process that writes into a tree another account controls can be raced:
the owner swaps a directory in the path for a symlink between root's check and
root's write, and ``O_NOFOLLOW`` covers only the last component. So root never
does. Every caller hands the work to :func:`as_owner` (file work, in-process)
or :func:`owner_argv` (a command):

* not root: the work runs directly, as whoever this process is;
* root, in a tree owned by another account: the work runs as that account, in
  a forked child that has taken the account's own groups, gid and uid
  (:func:`run_as_owner`), or as a command behind ``runuser``/``setpriv``/
  ``sudo`` with an environment built from scratch (:func:`owner_argv`).
  Whatever the account swaps in, the work reaches only what that account
  could reach anyway, and what it creates is the account's;
* root, in a root-owned tree: root works directly, and only when every
  directory from the tree down to the target is root's, is no symlink root
  does not own, and is writable by nobody else (:func:`require_root_links`,
  :func:`require_root_tree`).

The file operations meant to run inside :func:`as_owner` are here too:
:func:`write_atomic`, :func:`read_regular` and :func:`remove_tree`. They follow
no link at the final component, and write through a fresh
``O_CREAT|O_EXCL|O_NOFOLLOW`` temporary name.
"""

from __future__ import annotations

import base64
import contextlib
import errno
import fcntl
import json
import os
import pwd
import secrets
import select
import shutil
import signal
import stat
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path


class UnsafePath(OSError):
    """A path root will not use: it leaves the tree, is not what it should be,
    or could be changed by an account other than root."""


def is_root() -> bool:
    """Module-level seam for tests (they cannot run as root)."""
    return os.geteuid() == 0


def check_tree_entry(tree: Path) -> None:
    """Refuse (:class:`UnsafePath`) a ``tree`` that is itself a symlink anyone
    but root could have put there: one root does not own, or one in a
    directory another account can write. A real directory, or root's own link
    in a root-only directory, passes. Checked before :func:`tree_owner` follows
    the entry."""
    entry = Path(os.path.abspath(tree))
    try:
        st = os.lstat(entry)
    except FileNotFoundError:
        return
    if not stat.S_ISLNK(st.st_mode):
        return
    parent = os.lstat(entry.parent)
    if (
        st.st_uid != 0
        or parent.st_uid != 0
        or stat.S_IMODE(parent.st_mode) & (stat.S_IWGRP | stat.S_IWOTH)
    ):
        raise UnsafePath(
            f"{entry} is a symlink another account could have placed; root does not follow it"
        )


def tree_owner(tree: Path) -> tuple[int, int]:
    """The owner of ``tree`` and that account's own primary gid.

    Not the directory's group: an admin may have given a tree a group its owner
    is not in, and a child running with that group could be steered into any
    directory the group can write. An owner uid with no account is refused."""
    uid = os.stat(tree).st_uid
    try:
        return uid, pwd.getpwuid(uid).pw_gid
    except KeyError:
        raise UnsafePath(f"{tree} belongs to uid {uid}, which has no account; not used") from None


def _pipe_above_std() -> tuple[int, int]:
    """A pipe whose two ends are numbered 3 or above (#4311 review).

    With the parent's standard streams closed, ``os.pipe`` hands out 0-2, and
    the child's ``dup2`` of ``/dev/null`` onto them would overwrite its answer
    pipe. Both ends are moved up with ``F_DUPFD_CLOEXEC``."""
    fds = list(os.pipe())
    try:
        for index, fd in enumerate(fds):
            if fd < 3:
                fds[index] = fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 3)
                os.close(fd)
    except BaseException:
        for fd in fds:
            with contextlib.suppress(OSError):
                os.close(fd)
        raise
    return fds[0], fds[1]


def _close_all_but(keep: int) -> None:
    """Close every descriptor above 2 but ``keep``. Meant for the forked child:
    it calls only os functions.

    The open descriptors are listed from ``/proc/self/fd``, so the cost does
    not grow with the descriptor limit and a descriptor numbered above the
    current soft limit is closed too. If the list is unavailable, refuse the
    work because the current limits cannot account for every inherited fd."""
    try:
        listed = os.listdir("/proc/self/fd")
    except OSError as exc:
        raise OSError(exc.errno, "cannot list inherited descriptors in /proc/self/fd") from exc
    for name in listed:
        try:
            fd = int(name)
        except ValueError:
            continue
        if fd > 2 and fd != keep:
            # The listing's own descriptor is already closed.
            try:
                os.close(fd)
            except OSError as exc:
                if exc.errno != errno.EBADF:
                    raise


class OwnerWorkTimeout(Exception):
    """Work done as a tree's owner took longer than its limit and was stopped
    (#4312).

    Deliberately not an :class:`OSError` (nor a ``TimeoutError``, which is
    one): many readers built on :func:`as_owner` turn an ``OSError`` into "the
    file is absent", and a stalled read read as absent would have install
    replace an operator's file with a hal0-only one, or uninstall report success
    with hal0's entries left in place. No ``except OSError`` can swallow this;
    it reaches the operator."""


#: How long work done as a tree's owner may take before it is stopped
#: (#4312). File work takes well under a second; a caller doing slower work
#: through the helper (a package manager, a memory engine upgrade) passes its
#: own ``timeout``.
OWNER_WORK_TIMEOUT_S = 120.0


def run_as_owner(
    uid: int,
    gid: int,
    fn: Callable[[], bytes],
    *,
    timeout: float | None = OWNER_WORK_TIMEOUT_S,
) -> bytes:
    """``fn()`` run in a forked child dropped to ``uid``/``gid``; its bytes.

    The child is given ``timeout`` seconds (``None``: no limit). Past it the
    child and its process group are killed and :class:`OwnerWorkTimeout` is
    raised (#4312), so the account whose tree the work is in cannot hold root's
    command indefinitely. The child is killed the same way when the wait
    itself is interrupted; the interruption then propagates as it was raised.
    The limit holds until the child has exited, not only until it answered:
    one that answered and then does not exit in time (given
    :data:`EXIT_GRACE_S` when it answered at the very edge) is ended too, and
    the call raises :class:`OwnerWorkTimeout` saying that it answered and that
    what it wrote may be in place. Its answer is not used.

    The child first starts a session of its own (so root's controlling
    terminal is not reachable through ``/dev/tty``), puts stdin, stdout and
    stderr on ``/dev/null``, and closes every other descriptor it inherited
    but the answer pipe (#4311). It still inherits root's working directory,
    umask and environment: ``fn`` is file work in-process, and no ``fn`` may
    run another program (a command goes through :func:`owner_command`). The
    kill past the time limit goes to the child's process group; a grandchild
    that starts a session of its own would escape it, which is one more reason
    ``fn`` must not start processes. It
    then takes the owner's own supplementary groups, then the gid, then the
    uid, runs ``fn`` and exits; the parent reads the answer from a pipe and
    waits. An ``OSError`` in the child is raised here with the same errno (as
    :class:`UnsafePath` when it was one); anything else as ``OSError``.
    Nothing is imported in the child: another thread may hold the import lock.
    Module-level seam for tests."""
    # The owner's own supplementary groups, looked up here: the child imports
    # and resolves nothing.
    try:
        groups = os.getgrouplist(pwd.getpwuid(uid).pw_name, gid)
    except KeyError:
        groups = [gid]
    rfd, wfd = _pipe_above_std()
    pid = os.fork()
    if pid == 0:  # pragma: no cover - the child's coverage is not collected
        code = 1
        try:
            os.close(rfd)
            try:
                # Start with only what the work is meant to have (#4311): a
                # session of its own, so root's controlling terminal is not
                # reachable through /dev/tty and a kill can go to the group;
                # the standard three on /dev/null; and the answer pipe. Every
                # other descriptor root held open at the fork is closed before
                # the drop.
                os.setsid()
                null = os.open(os.devnull, os.O_RDWR)
                for std in (0, 1, 2):
                    if std != null:
                        os.dup2(null, std)
                if null > 2:
                    os.close(null)
                _close_all_but(wfd)
                if os.geteuid() == 0:
                    os.setgroups(groups)
                os.setgid(gid)
                os.setuid(uid)
                out = {"ok": True, "data": base64.b64encode(fn()).decode("ascii")}
            except BaseException as exc:
                out = {
                    "ok": False,
                    "errno": getattr(exc, "errno", None),
                    "unsafe": isinstance(exc, UnsafePath),
                    "msg": str(exc) or type(exc).__name__,
                }
            payload = json.dumps(out).encode("utf-8")
            while payload:
                payload = payload[os.write(wfd, payload) :]
            code = 0
        finally:
            os._exit(code)
    os.close(wfd)
    chunks: list[bytes] = []
    deadline = None if timeout is None else time.monotonic() + timeout
    timed_out = False
    answered = False
    late_exit = False
    try:
        poller = select.poll()
        poller.register(rfd, select.POLLIN | select.POLLHUP | select.POLLERR)
        while True:
            if deadline is None:
                wait_ms = None
            else:
                left = deadline - time.monotonic()
                if left <= 0:
                    timed_out = True
                    break
                wait_ms = max(1, int(left * 1000))
            if not poller.poll(wait_ms):
                continue
            chunk = os.read(rfd, 65536)
            if not chunk:
                answered = True
                break
            chunks.append(chunk)
    finally:
        os.close(rfd)
        status: int | None = None
        if answered:
            # The answer is in; the deadline still holds until the child has
            # exited. One that answered and then does not exit in time (stuck
            # on its way out) is ended like one that never answered, and the
            # call raises: its answer is not used (#4312 review).
            exit_by = None if deadline is None else max(deadline, time.monotonic() + EXIT_GRACE_S)
            try:
                status = _wait_until(pid, exit_by)
            except BaseException:
                # This wait interrupted too (Ctrl-C, a signal handler): the
                # child is ended the same way, then the interruption goes on.
                _end_child(pid)
                raise
            if status is None:
                answered, timed_out, late_exit = False, True, True
        if not answered:
            # Past the limit, or the wait itself was interrupted.
            status = _end_child(pid)
    if late_exit:
        raise OwnerWorkTimeout(
            f"the work as uid {uid} answered, but its process did not end within "
            f"{timeout:g} s and was stopped; what it wrote may be in place"
        )
    if timed_out:
        raise OwnerWorkTimeout(
            f"the work as uid {uid} took longer than {timeout:g} s and was stopped"
        )
    try:
        answer = json.loads(b"".join(chunks) or b"{}")
    except ValueError:
        answer = {}
    if (
        status is None
        or os.waitstatus_to_exitcode(status) != 0
        or not isinstance(answer, dict)
        or not answer
    ):
        raise OSError(f"the work as uid {uid} did not finish")
    if not answer.get("ok"):
        msg = str(answer.get("msg") or "failed")
        if answer.get("unsafe"):
            raise UnsafePath(msg)
        err = answer.get("errno")
        raise OSError(err, msg) if isinstance(err, int) else OSError(msg)
    return base64.b64decode(answer.get("data") or "")


def _end_child(pid: int) -> int | None:
    """End the owner child and its process group (it leads one, #4311), so a
    grandchild holding the pipe goes with it, then reap it within a bound;
    its wait status, or ``None`` (:func:`_reap`). The one cleanup for every
    way a wait for the child ends without its answer (#4312 review)."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGKILL)
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.kill(pid, signal.SIGKILL)
    return _reap(pid, killed=True)


#: Seconds a child that answered at the very edge of its time limit is
#: still given to exit, so an honest one is not stopped for answering late.
EXIT_GRACE_S = 3.0


def _wait_until(pid: int, deadline: float | None) -> int | None:
    """Wait for ``pid`` to exit by ``deadline`` (``time.monotonic``); its wait
    status, or ``None`` when the deadline passed first. With no deadline the
    wait has no limit, as the caller asked for none."""
    if deadline is None:
        return os.waitpid(pid, 0)[1]
    while True:
        done, status = os.waitpid(pid, os.WNOHANG)
        if done:
            return status
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.01)


def _reap(pid: int, *, killed: bool) -> int | None:
    """Wait for ``pid``; its wait status. A child that finished is waited for
    as before. One that was killed is given a few seconds to go; one stuck in
    the kernel past that (a hung filesystem) is not waited for (``None``): it
    stays this process's zombie until this process exits. The callers are
    root's CLI runs, so that is at most one short-lived zombie."""
    if not killed:
        return os.waitpid(pid, 0)[1]
    stop = time.monotonic() + 5
    while True:
        done, status = os.waitpid(pid, os.WNOHANG)
        if done:
            return status
        if time.monotonic() >= stop:
            return None
        time.sleep(0.01)


def require_root_tree(tree: Path, directory: Path) -> None:
    """Refuse (:class:`UnsafePath`) unless every existing directory from
    ``tree`` down to ``directory`` is root's, not a symlink, and writable by
    nobody else. Both are resolved and ``directory`` lies under ``tree``."""
    parts = directory.relative_to(tree).parts
    current = tree
    for part in (None, *parts):
        if part is not None:
            current = current / part
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            return
        if (
            not stat.S_ISDIR(st.st_mode)
            or st.st_uid != 0
            or stat.S_IMODE(st.st_mode) & (stat.S_IWGRP | stat.S_IWOTH)
        ):
            raise UnsafePath(
                f"{current} is not a root-owned directory only root can write; root does "
                "not write into a directory another user controls. Not written"
            )


def require_root_links(tree: Path, path: Path) -> None:
    """Refuse (:class:`UnsafePath`) unless nobody but root can change where
    ``path`` leads, walking it from ``tree`` one component at a time.

    Root in its own tree works by path, so the path must not change between
    this check and the work. A symlink is followed only when root owns it and
    every directory it was found in, or is walked through, is root's and
    writable by nobody else. Paths are not resolved up front: the directory
    holding each link is what is checked, which a resolved path no longer
    shows."""
    base = Path(os.path.abspath(tree))
    try:
        pending = list(Path(os.path.abspath(path)).relative_to(base).parts)
    except ValueError:
        raise UnsafePath(f"{path} is outside {base}; not used") from None

    def refuse(where: Path, why: str) -> UnsafePath:
        return UnsafePath(
            f"{where} {why}; root does not use a path another user could change. Not used"
        )

    current = base
    hops = 0
    while pending:
        part = pending.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            current = current.parent
            continue
        nxt = current / part
        try:
            st = os.lstat(nxt)
        except FileNotFoundError:
            return  # created later, by root, in ``current``: already checked
        if stat.S_ISLNK(st.st_mode):
            hops += 1
            if hops > 40:
                raise refuse(nxt, "is part of a symlink loop")
            if st.st_uid != 0:
                raise refuse(nxt, "is a symlink root does not own")
            target = Path(os.readlink(nxt))
            if target.is_absolute():
                current = Path(target.anchor)
                pending = list(target.parts[1:]) + pending
            else:
                pending = list(target.parts) + pending
            continue
        if not pending:
            return  # the target itself: the operation checks its type and owner
        if (
            not stat.S_ISDIR(st.st_mode)
            or st.st_uid != 0
            or stat.S_IMODE(st.st_mode) & (stat.S_IWGRP | stat.S_IWOTH)
        ):
            raise refuse(nxt, "is not a root-owned directory only root can write")
        current = nxt


def as_owner(
    tree: Path,
    path: Path,
    fn: Callable[[], bytes],
    *,
    check: Callable[[Path], Path] | None = None,
    timeout: float | None = OWNER_WORK_TIMEOUT_S,
) -> bytes:
    """``fn()`` where it is safe for this process to touch ``path`` in ``tree``.

    Directly unless this is root in a tree owned by someone else, where it runs
    as that owner (:func:`run_as_owner`). Root in a root-owned tree also needs
    a path only root can change (:func:`require_root_links`) and a root-only
    tree (:func:`require_root_tree`). ``check`` maps ``path`` to the resolved
    target and refuses one the caller does not accept; by default the path
    must not leave ``tree`` once resolved. ``timeout`` bounds the work done as
    the owner (:func:`run_as_owner`)."""
    if not is_root():
        return fn()
    check_tree_entry(tree)
    uid, gid = tree_owner(tree)
    if uid != 0:
        try:
            return run_as_owner(uid, gid, fn, timeout=timeout)
        except OwnerWorkTimeout as exc:
            raise OwnerWorkTimeout(
                f"work on {path} in {tree} as its owner stopped: {exc}"
            ) from None
    require_root_links(tree, path)
    target = check(path) if check is not None else _inside(tree, path)
    require_root_tree(tree.resolve(), target.parent)
    return fn()


def _inside(tree: Path, path: Path) -> Path:
    target = path.resolve()
    if not target.is_relative_to(tree.resolve()):
        raise UnsafePath(f"{path} resolves to {target}, outside {tree}; not used")
    return target


# ── file operations, meant to run inside as_owner ───────────────────────────

#: Largest file :func:`read_regular` reads by default.
MAX_READ_BYTES = 4 * 1024 * 1024


def read_regular(path: Path, *, limit: int = MAX_READ_BYTES) -> bytes:
    """``path``'s bytes. Raises ``FileNotFoundError`` when it is missing and
    :class:`UnsafePath` when it is a symlink, not a regular file, or larger
    than ``limit``. Opened ``O_NOFOLLOW|O_NONBLOCK``, so a FIFO cannot block."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as exc:
        if exc.errno == errno.ELOOP:  # the final component is a symlink
            raise UnsafePath(f"{path} is a symlink; not read") from None
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise UnsafePath(f"{path} is not a regular file; not read")
        chunks: list[bytes] = []
        size = 0
        while chunk := os.read(fd, 65536):
            size += len(chunk)
            if size > limit:
                raise UnsafePath(f"{path} is larger than {limit} bytes; not read")
            chunks.append(chunk)
    finally:
        os.close(fd)
    return b"".join(chunks)


def write_atomic(
    path: Path, body: bytes, *, mode: int | None = None, dir_mode: int = 0o700
) -> bytes:
    """Replace ``path`` with ``body``; returns ``b""`` (the :func:`as_owner` shape).

    Missing parent directories are created with ``dir_mode`` (narrowed by the
    umask; existing ones are left as they are). The body goes to a fresh random name beside the target, opened
    ``O_CREAT|O_EXCL|O_NOFOLLOW`` at 0600, is fsynced, given its mode and
    renamed over the target: a symlink at the target is replaced, never
    written through. ``mode`` ``None`` keeps an existing regular file's mode,
    else 0644."""
    path = Path(path)
    missing = [d for d in (path.parent, *path.parent.parents) if not os.path.lexists(d)]
    for d in reversed(missing):
        with contextlib.suppress(FileExistsError):
            os.mkdir(d, dir_mode)
    if mode is None:
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            mode = 0o644
        else:
            mode = stat.S_IMODE(st.st_mode) if stat.S_ISREG(st.st_mode) else 0o644
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        view = memoryview(body)
        while view:
            view = view[os.write(fd, view) :]
        os.fchmod(fd, mode)
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    os.close(fd)
    try:
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    with contextlib.suppress(OSError):
        dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    return b""


def remove_tree(path: Path) -> bytes:
    """Remove ``path``: a symlink or file is unlinked (never its target), a
    directory removed with :func:`shutil.rmtree`, which on Linux walks by
    descriptor and does not follow links. Missing is fine. Returns ``b""``."""
    path = Path(path)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return b""
    if stat.S_ISDIR(st.st_mode):
        shutil.rmtree(path)
    else:
        os.unlink(path)
    return b""


# ── commands ────────────────────────────────────────────────────────────────

#: Directories a command run for another account may be found in, besides the
#: directory of its own resolved binary. Never anything from that account's
#: home or environment.
SYSTEM_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def owner_argv(
    account: str,
    gid: int,
    home: str,
    argv: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    path: str = SYSTEM_PATH,
) -> list[str]:
    """``argv`` wrapped to run as ``account`` from a root process.

    ``runuser``, else ``setpriv``, else ``sudo`` (the order
    ``installer/lib/run-as-hal0.sh`` uses). The three treat the environment
    differently (``sudo`` resets it, the other two keep it), so the command
    starts behind ``env -i`` with exactly ``HOME``, ``USER``, ``LOGNAME``,
    ``PATH`` and the ``env`` given: the same environment on all three, and
    nothing inherited. Values travel in argv, so ``env`` must hold nothing
    secret; a secret goes on stdin. The caller guarantees ``euid == 0``."""
    assigned = {"HOME": home, "USER": account, "LOGNAME": account, "PATH": path, **(env or {})}
    env_argv = ["env", "-i", *(f"{k}={v}" for k, v in assigned.items()), *argv]
    if runuser := shutil.which("runuser"):
        return [runuser, "-u", account, "--", *env_argv]
    if setpriv := shutil.which("setpriv"):
        # The numeric gid: the account's primary group need not share its name.
        return [setpriv, "--reuid", account, "--regid", str(gid), "--init-groups", "--", *env_argv]
    return [shutil.which("sudo") or "sudo", "-u", account, "--", *env_argv]


def owner_command(tree: Path, argv: Sequence[str], *, keep_env: Sequence[str] = ()) -> list[str]:
    """``argv`` as it should run for work in ``tree``: unchanged when this is
    not root or ``tree`` is root's, else wrapped (:func:`owner_argv`) to run as
    the tree's owner with that owner's own home.

    ``argv[0]`` is resolved here, from root's own ``PATH`` minus anything in
    the owner's home, and the command's ``PATH`` is that binary's directory
    plus :data:`SYSTEM_PATH`: the owner's environment chooses nothing.
    ``keep_env`` names variables of this process carried across. Raises
    :class:`UnsafePath` for an owner with no account, or a binary that cannot
    be found outside the owner's home."""
    if not is_root():
        return list(argv)
    check_tree_entry(tree)
    uid, _gid = tree_owner(tree)
    if uid == 0:
        return list(argv)
    pw = pwd.getpwuid(uid)  # tree_owner already proved the account exists
    owner_home = Path(pw.pw_dir).resolve()
    search = os.pathsep.join(
        d
        for d in os.environ.get("PATH", SYSTEM_PATH).split(os.pathsep)
        if d and os.path.isabs(d) and not Path(d).resolve().is_relative_to(owner_home)
    )
    binary = argv[0] if os.path.isabs(argv[0]) else shutil.which(argv[0], path=search)
    if binary is None or Path(binary).resolve().is_relative_to(owner_home):
        raise UnsafePath(f"{argv[0]} not found outside {owner_home}; not run as {pw.pw_name}")
    bin_dir = os.path.dirname(binary)
    path = SYSTEM_PATH if bin_dir in SYSTEM_PATH.split(":") else f"{bin_dir}:{SYSTEM_PATH}"
    env = {k: os.environ[k] for k in keep_env if k in os.environ}
    return owner_argv(pw.pw_name, pw.pw_gid, pw.pw_dir, [binary, *argv[1:]], env=env, path=path)
