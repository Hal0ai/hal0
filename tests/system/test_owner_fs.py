"""``hal0.system.owner_fs``: root's work in a tree another account owns (#4024).

The suite cannot run as root: ``is_root`` and ``tree_owner`` are seams, and
the forked child of ``run_as_owner`` is exercised for real as the test user
dropping to its own ids. No test runs ``runuser``, ``setpriv`` or ``sudo``.
Every path, including the "outside" sentinels links point at, is under
``tmp_path``.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from hal0.system import owner_fs


@pytest.fixture()
def outside(tmp_path: Path) -> Path:
    d = tmp_path / "outside"
    d.mkdir()
    (d / "sentinel").write_text("keep me\n")
    return d


def _sentinel_intact(outside: Path) -> bool:
    return (
        sorted(p.name for p in outside.iterdir()) == ["sentinel"]
        and (outside / "sentinel").read_text() == "keep me\n"
    )


# ── write_atomic ───────────────────────────────────────────────────────────


def test_write_replaces_a_link_at_the_target_instead_of_writing_through(tmp_path, outside):
    target = tmp_path / "home" / "mcp.json"
    target.parent.mkdir()
    target.symlink_to(outside / "sentinel")
    owner_fs.write_atomic(target, b"{}\n", mode=0o600)
    assert not target.is_symlink() and target.read_bytes() == b"{}\n"
    assert _sentinel_intact(outside)
    assert (target.stat().st_mode & 0o777) == 0o600


def test_write_never_uses_a_planted_fixed_temp_name(tmp_path, outside):
    """The old writers used ``<name>.tmp``; a link planted there is ignored."""
    target = tmp_path / "home" / "mcp.json"
    target.parent.mkdir()
    (target.parent / "mcp.tmp").symlink_to(outside / "sentinel")
    owner_fs.write_atomic(target, b"{}\n")
    assert target.read_bytes() == b"{}\n"
    assert _sentinel_intact(outside)
    assert not [
        p for p in target.parent.iterdir() if p.name.endswith(".tmp") and p.name != "mcp.tmp"
    ]


def test_write_keeps_an_existing_mode_or_uses_0644(tmp_path):
    f = tmp_path / "settings.json"
    owner_fs.write_atomic(f, b"a")
    assert (f.stat().st_mode & 0o777) == 0o644
    f.chmod(0o640)
    owner_fs.write_atomic(f, b"b")
    assert (f.stat().st_mode & 0o777) == 0o640 and f.read_bytes() == b"b"


# ── read_regular / remove_tree ─────────────────────────────────────────────


def test_read_refuses_a_link_a_fifo_and_an_oversized_file(tmp_path, outside):
    link = tmp_path / "link"
    link.symlink_to(outside / "sentinel")
    with pytest.raises(owner_fs.UnsafePath, match="symlink"):
        owner_fs.read_regular(link)
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    with pytest.raises(owner_fs.UnsafePath, match="not a regular file"):
        owner_fs.read_regular(fifo)  # O_NONBLOCK: returns at once, never blocks
    big = tmp_path / "big"
    big.write_bytes(b"x" * 101)
    with pytest.raises(owner_fs.UnsafePath, match="larger than 100"):
        owner_fs.read_regular(big, limit=100)
    with pytest.raises(FileNotFoundError):
        owner_fs.read_regular(tmp_path / "missing")


def test_remove_tree_unlinks_a_link_and_never_its_target(tmp_path, outside):
    link = tmp_path / "extensions" / "hindsight"
    link.parent.mkdir()
    link.symlink_to(outside, target_is_directory=True)
    owner_fs.remove_tree(link)
    assert not os.path.lexists(link) and _sentinel_intact(outside)
    real = tmp_path / "real"
    (real / "sub").mkdir(parents=True)
    (real / "sub" / "back").symlink_to(outside, target_is_directory=True)
    owner_fs.remove_tree(real)
    assert not real.exists() and _sentinel_intact(outside)
    owner_fs.remove_tree(tmp_path / "missing")  # fine


# ── as_owner ───────────────────────────────────────────────────────────────


def _root(monkeypatch, *, owner: tuple[int, int] | None, calls: list | None = None):
    monkeypatch.setattr(owner_fs, "is_root", lambda: True)
    if owner is not None:
        monkeypatch.setattr(owner_fs, "tree_owner", lambda tree: owner)
    if calls is not None:
        real = owner_fs.run_as_owner

        def run(uid, gid, fn, *, timeout):
            calls.append((uid, gid))
            return real(os.getuid(), os.getgid(), fn, timeout=timeout)

        monkeypatch.setattr(owner_fs, "run_as_owner", run)


def test_not_root_works_directly(tmp_path, monkeypatch):
    monkeypatch.setattr(owner_fs, "is_root", lambda: False)
    monkeypatch.setattr(owner_fs, "run_as_owner", lambda *a: pytest.fail("dropped"))
    assert owner_fs.as_owner(tmp_path, tmp_path / "f", lambda: b"ok") == b"ok"


def test_root_in_another_accounts_tree_always_works_in_the_child(tmp_path, monkeypatch):
    calls: list = []
    _root(monkeypatch, owner=(4242, 4243), calls=calls)
    target = tmp_path / "f"
    pid = owner_fs.as_owner(tmp_path, target, lambda: str(os.getpid()).encode())
    assert calls == [(4242, 4243)]
    assert int(pid) != os.getpid()  # really ran in a forked child


def test_the_childs_errors_come_back_with_their_kind(tmp_path, monkeypatch):
    _root(monkeypatch, owner=(4242, 4243), calls=[])

    def missing() -> bytes:
        return owner_fs.read_regular(tmp_path / "nope")

    with pytest.raises(FileNotFoundError):
        owner_fs.as_owner(tmp_path, tmp_path / "nope", missing)

    def unsafe() -> bytes:
        raise owner_fs.UnsafePath("refused here")

    with pytest.raises(owner_fs.UnsafePath, match="refused here"):
        owner_fs.as_owner(tmp_path, tmp_path / "x", unsafe)


def test_a_child_that_cannot_drop_is_an_error() -> None:
    with pytest.raises(OSError):
        owner_fs.run_as_owner(os.getuid() + 4242, os.getgid(), lambda: b"never")


class _RootStat:
    def __init__(self, st):
        self._st = st

    def __getattr__(self, name):
        return 0 if name == "st_uid" else getattr(self._st, name)


def _all_root_owned(monkeypatch):
    real = os.lstat
    monkeypatch.setattr(owner_fs.os, "lstat", lambda p, **kw: _RootStat(real(p, **kw)))


def test_root_in_its_own_tree_refuses_a_directory_others_can_write(tmp_path, monkeypatch):
    _root(monkeypatch, owner=(0, 0))
    _all_root_owned(monkeypatch)
    (tmp_path / "agent").mkdir()
    (tmp_path / "agent").chmod(0o777)
    with pytest.raises(owner_fs.UnsafePath, match="only root can write"):
        owner_fs.as_owner(tmp_path, tmp_path / "agent" / "f", lambda: b"")
    (tmp_path / "agent").chmod(0o755)


def test_root_in_its_own_tree_refuses_a_link_it_does_not_own(tmp_path, outside, monkeypatch):
    _root(monkeypatch, owner=(0, 0))
    (tmp_path / "agent").symlink_to(outside, target_is_directory=True)
    with pytest.raises(owner_fs.UnsafePath, match="symlink root does not own"):
        owner_fs.as_owner(tmp_path, tmp_path / "agent" / "f", lambda: b"")
    assert _sentinel_intact(outside)


def test_root_in_its_own_tree_refuses_a_path_resolving_outside(tmp_path, outside, monkeypatch):
    _root(monkeypatch, owner=(0, 0))
    _all_root_owned(monkeypatch)  # the link is "root's", but it leaves the tree
    home = tmp_path / "home"
    home.mkdir()
    (home / "agent").symlink_to(outside, target_is_directory=True)
    with pytest.raises(owner_fs.UnsafePath):
        owner_fs.as_owner(home, home / "agent" / "f", lambda: b"")
    assert _sentinel_intact(outside)


def test_tree_owner_refuses_an_owner_with_no_account(tmp_path, monkeypatch):
    class _NoAccount:
        @staticmethod
        def getpwuid(uid):
            raise KeyError(uid)

    monkeypatch.setattr(owner_fs, "pwd", _NoAccount)
    with pytest.raises(owner_fs.UnsafePath, match="no account"):
        owner_fs.tree_owner(tmp_path)


# ── commands ───────────────────────────────────────────────────────────────


@pytest.fixture()
def tools(monkeypatch):
    """Which drop tool exists, as owner_argv sees it. Never executed."""
    found: dict[str, str | None] = {"runuser": None, "setpriv": None, "sudo": None}
    real = owner_fs.shutil.which

    def which(name, path=None, **kw):
        if name in found:
            return found[name]
        return real(name, path=path)

    monkeypatch.setattr(owner_fs.shutil, "which", which)
    return found


@pytest.mark.parametrize("tool", ["runuser", "setpriv", "sudo"])
def test_owner_argv_builds_the_same_environment_on_every_tool(tools, tool):
    tools[tool] = f"/usr/sbin/{tool}"
    argv = owner_fs.owner_argv("op", 4243, "/home/op", ["/usr/bin/npm", "install"], env={"A": "1"})
    assert argv[0] == f"/usr/sbin/{tool}"
    at = argv.index("env")
    assert argv[at : at + 2] == ["env", "-i"]
    assert argv[at + 2 :] == [
        "HOME=/home/op",
        "USER=op",
        "LOGNAME=op",
        f"PATH={owner_fs.SYSTEM_PATH}",
        "A=1",
        "/usr/bin/npm",
        "install",
    ]


def test_owner_command_is_unchanged_when_not_root_or_in_roots_tree(tmp_path, monkeypatch):
    monkeypatch.setattr(owner_fs, "is_root", lambda: False)
    assert owner_fs.owner_command(tmp_path, ["npm", "install"]) == ["npm", "install"]
    monkeypatch.setattr(owner_fs, "is_root", lambda: True)
    monkeypatch.setattr(owner_fs, "tree_owner", lambda tree: (0, 0))
    assert owner_fs.owner_command(tmp_path, ["npm", "install"]) == ["npm", "install"]


def test_owner_command_runs_as_the_owner_with_the_owners_home_and_no_path_from_it(
    tmp_path, monkeypatch, tools
):
    """The binary is found on root's PATH minus the owner's home: an ``npm``
    planted in the owner's home is never chosen, and the child's PATH holds
    nothing from that home."""
    import pwd

    me = pwd.getpwuid(os.getuid())
    owner_home = Path(me.pw_dir)
    tools["runuser"] = "/usr/sbin/runuser"
    planted = tmp_path / "planted-bin"
    planted.mkdir()
    sysbin = tmp_path / "sysbin"
    sysbin.mkdir()
    for d in (planted, sysbin):
        npm = d / "npm"
        npm.write_text("#!/bin/sh\necho 'stand-in npm must never run' >&2\nexit 99\n")
        npm.chmod(0o755)
    monkeypatch.setattr(owner_fs, "is_root", lambda: True)
    monkeypatch.setattr(owner_fs, "tree_owner", lambda tree: (me.pw_uid, me.pw_gid))
    # The "owner's home" for this test is where the planted npm sits.
    monkeypatch.setattr(
        owner_fs.pwd,
        "getpwuid",
        lambda uid: type(
            "P",
            (),
            {"pw_name": me.pw_name, "pw_gid": me.pw_gid, "pw_dir": str(tmp_path / "planted-bin")},
        ),
    )
    monkeypatch.setenv("PATH", f"{planted}:{sysbin}")
    argv = owner_fs.owner_command(owner_home, ["npm", "install", "--omit=dev"])
    assert argv[:4] == ["/usr/sbin/runuser", "-u", me.pw_name, "--"]
    assert f"HOME={tmp_path / 'planted-bin'}" in argv
    assert argv[-3:] == [str(sysbin / "npm"), "install", "--omit=dev"]
    path = next(a for a in argv if a.startswith("PATH="))
    assert str(planted) not in path and str(sysbin) in path


def test_owner_command_refuses_when_the_binary_is_only_in_the_owners_home(
    tmp_path, monkeypatch, tools
):
    import pwd

    me = pwd.getpwuid(os.getuid())
    home = tmp_path / "home"
    (home / "bin").mkdir(parents=True)
    (home / "bin" / "npm").write_text("#!/bin/sh\nexit 99\n")
    (home / "bin" / "npm").chmod(0o755)
    monkeypatch.setattr(owner_fs, "is_root", lambda: True)
    monkeypatch.setattr(owner_fs, "tree_owner", lambda tree: (me.pw_uid, me.pw_gid))
    monkeypatch.setattr(
        owner_fs.pwd,
        "getpwuid",
        lambda uid: type(
            "P", (), {"pw_name": me.pw_name, "pw_gid": me.pw_gid, "pw_dir": str(home)}
        ),
    )
    monkeypatch.setenv("PATH", str(home / "bin"))
    with pytest.raises(owner_fs.UnsafePath, match="not found outside"):
        owner_fs.owner_command(home, ["npm", "install"])


def test_setpriv_gets_the_numeric_gid(tools):
    """The account's primary group need not share its name."""
    tools["setpriv"] = "/usr/bin/setpriv"
    argv = owner_fs.owner_argv("op", 4243, "/home/op", ["/bin/true"])
    assert argv[:7] == [
        "/usr/bin/setpriv",
        "--reuid",
        "op",
        "--regid",
        "4243",
        "--init-groups",
        "--",
    ]


def test_a_tree_that_is_a_link_another_account_placed_is_refused(tmp_path, outside, monkeypatch):
    """The tree's own entry: a home that is itself a symlink the owner put
    there is never followed by root."""
    calls: list = []
    _root(monkeypatch, owner=None, calls=calls)
    home = tmp_path / "home"
    home.symlink_to(outside, target_is_directory=True)
    with pytest.raises(owner_fs.UnsafePath, match="symlink another account"):
        owner_fs.as_owner(home, home / "f", lambda: b"")
    with pytest.raises(owner_fs.UnsafePath, match="symlink another account"):
        owner_fs.owner_command(home, ["npm", "install"])
    assert calls == [] and _intact_dir(outside)


def test_roots_own_link_in_a_root_only_directory_is_followed(tmp_path, outside, monkeypatch):
    _root(monkeypatch, owner=(4242, 4243), calls=[])
    _all_root_owned(monkeypatch)
    home = tmp_path / "home"
    home.symlink_to(outside, target_is_directory=True)
    owner_fs.check_tree_entry(home)  # root's link, parent root-only (faked): passes


def test_a_real_directory_passes_the_entry_check(tmp_path):
    owner_fs.check_tree_entry(tmp_path)
    owner_fs.check_tree_entry(tmp_path / "missing")


def _intact_dir(outside: Path) -> bool:
    return _sentinel_intact(outside)


def test_write_atomic_creates_missing_directories_with_the_given_mode(tmp_path):
    old = os.umask(0o022)
    try:
        owner_fs.write_atomic(tmp_path / "a" / "b" / "f", b"x", dir_mode=0o755)
        owner_fs.write_atomic(tmp_path / "c" / "f", b"x")
    finally:
        os.umask(old)
    assert (os.stat(tmp_path / "a").st_mode & 0o777) == 0o755
    assert (os.stat(tmp_path / "a" / "b").st_mode & 0o777) == 0o755
    assert (os.stat(tmp_path / "c").st_mode & 0o777) == 0o700


# ── #4311: the child starts without root's descriptors ─────────────────────


def _child_fds() -> bytes:
    """Run in the child: every open descriptor and what it points at."""
    import json as _json

    out = {}
    for name in os.listdir("/proc/self/fd"):
        try:
            out[name] = os.readlink(f"/proc/self/fd/{name}")
        except OSError:
            out[name] = "?"
    return _json.dumps(out).encode()


def test_the_child_keeps_no_descriptor_root_opened(tmp_path: Path) -> None:
    """A directory and a file the parent holds open are not reachable in the
    child; only the standard three (now /dev/null) and the answer pipe are."""
    import json

    held_dir = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    held_file = os.open(tmp_path / "secret", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fds = json.loads(owner_fs.run_as_owner(os.getuid(), os.getgid(), _child_fds))
    finally:
        os.close(held_dir)
        os.close(held_file)
    targets = set(fds.values())
    assert str(tmp_path) not in targets
    assert str(tmp_path / "secret") not in targets
    assert {fds[k] for k in ("0", "1", "2")} == {"/dev/null"}
    # The rest: the answer pipe, and the descriptor listdir itself opened
    # (closed by the time readlink looks at it, so it reads back "?").
    others = {k: v for k, v in fds.items() if k not in ("0", "1", "2")}
    assert sum(1 for v in others.values() if v.startswith("pipe:")) == 1
    assert [v for v in others.values() if not v.startswith("pipe:")] in ([], ["?"])


def test_the_child_cannot_reach_roots_terminal(tmp_path: Path) -> None:
    """stdin, stdout and stderr are /dev/null in the child, so work done as
    the owner cannot write to, read from or inject into root's terminal."""
    import json

    fds = json.loads(owner_fs.run_as_owner(os.getuid(), os.getgid(), _child_fds))
    assert fds["0"] == fds["1"] == fds["2"] == "/dev/null"


def test_the_answer_still_arrives_after_the_descriptors_are_closed(tmp_path: Path) -> None:
    held = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        assert (
            owner_fs.run_as_owner(os.getuid(), os.getgid(), lambda: b"x" * 200_000)
            == b"x" * 200_000
        )
        with pytest.raises(owner_fs.UnsafePath, match="still refused"):
            owner_fs.run_as_owner(
                os.getuid(),
                os.getgid(),
                lambda: (_ for _ in ()).throw(owner_fs.UnsafePath("still refused")),
            )
    finally:
        os.close(held)


def test_a_descriptor_above_a_lowered_soft_limit_is_closed(tmp_path: Path) -> None:
    """A descriptor root opened at a high number, then the soft limit lowered:
    the child still closes it (a closerange up to the limit would not)."""
    import fcntl
    import json
    import resource

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft != resource.RLIM_INFINITY and soft < 16:
        pytest.skip("the descriptor limit leaves too little room for the child")
    target = 4000 if soft == resource.RLIM_INFINITY else min(soft - 1, 4000)
    held = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        high = fcntl.fcntl(held, fcntl.F_DUPFD, target)
    finally:
        os.close(held)
    try:
        resource.setrlimit(resource.RLIMIT_NOFILE, (high, hard))
        fds = json.loads(owner_fs.run_as_owner(os.getuid(), os.getgid(), _child_fds))
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
        os.close(high)
    assert str(high) not in fds
    assert str(tmp_path) not in fds.values()


def test_pipe_relocation_failure_closes_both_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    import errno
    from unittest.mock import Mock

    close = Mock()
    duplicate = Mock(side_effect=[3, OSError(errno.EMFILE, "too many open files")])
    with monkeypatch.context() as patch:
        patch.setattr(owner_fs.os, "pipe", lambda: (0, 1))
        patch.setattr(owner_fs.os, "close", close)
        patch.setattr(owner_fs.fcntl, "fcntl", duplicate)
        with pytest.raises(OSError) as exc:
            owner_fs._pipe_above_std()
    assert exc.value.errno == errno.EMFILE
    assert sorted(call.args[0] for call in close.call_args_list) == [0, 1, 3]


def test_the_child_refuses_work_when_descriptors_cannot_be_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listdir = os.listdir

    def without_proc(path):
        if path == "/proc/self/fd":
            raise FileNotFoundError(path)
        return listdir(path)

    monkeypatch.setattr(os, "listdir", without_proc)
    with pytest.raises(OSError, match="cannot list inherited descriptors"):
        owner_fs.run_as_owner(os.getuid(), os.getgid(), lambda: b"unexpected result")


def test_a_parent_with_its_standard_streams_closed_still_gets_its_answer(tmp_path: Path) -> None:
    """With 0, 1 and 2 closed, os.pipe would hand out 0-2 and the child's
    dup2 of /dev/null would overwrite the answer pipe (#4311 review)."""
    import subprocess
    import sys

    script = tmp_path / "closed.py"
    script.write_text(
        "import os, sys\n"
        "from hal0.system import owner_fs\n"
        "for fd in (0, 1, 2):\n"
        "    os.close(fd)\n"
        "out = owner_fs.run_as_owner(os.getuid(), os.getgid(), lambda: b'answer')\n"
        "fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT, 0o600)\n"
        "os.write(fd, out)\n"
    )
    result_file = tmp_path / "result"
    subprocess.run(
        [sys.executable, str(script), str(result_file)],
        stdin=subprocess.DEVNULL,
        check=False,
        timeout=60,
    )
    assert result_file.read_bytes() == b"answer"


def test_the_child_has_a_session_of_its_own() -> None:
    import json

    def ids() -> bytes:
        return json.dumps([os.getpid(), os.getsid(0), os.getpgid(0)]).encode()

    pid, sid, pgid = json.loads(owner_fs.run_as_owner(os.getuid(), os.getgid(), ids))
    assert pid == sid == pgid
    assert sid != os.getsid(0)


# ── #4312: work done as a home's owner has a time limit ────────────────────


def _start_time(pid: int) -> str | None:
    """The process's start time in clock ticks since boot (``/proc/<pid>/stat``
    field 22), or None when there is no such process."""
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().rsplit(") ", 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def _record_self(path: Path) -> None:
    """Written by a child: its pid and start time, for :func:`_kill_recorded`.
    Written to a temporary name and renamed, so a reader never sees it half
    written (the parent may kill the child at any moment)."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(f"{os.getpid()} {_start_time(os.getpid())}")
    os.replace(tmp, path)


def _recorded_pid(path: Path) -> int:
    return int(path.read_text().split()[0])


def _kill_recorded(path: Path) -> None:
    """Test hygiene: if a broken kill left the 30 s child running, end it, so a
    regression cannot leave children on a CI runner. Only the process that
    wrote the record is killed: a pid reused since (many sessions share this
    uid) has a different start time and is left alone."""
    import signal

    try:
        pid_text, started = path.read_text().split()
        pid = int(pid_text)
    except (OSError, ValueError):
        return
    if _start_time(pid) != started:
        return
    with __import__("contextlib").suppress(ProcessLookupError, PermissionError):
        os.kill(pid, signal.SIGKILL)


def test_work_past_its_time_limit_is_stopped_and_named(tmp_path: Path) -> None:
    import time

    started = time.monotonic()

    def slow() -> bytes:
        time.sleep(30)
        return b"late"

    with pytest.raises(owner_fs.OwnerWorkTimeout, match=r"0\.5 s"):
        owner_fs.run_as_owner(os.getuid(), os.getgid(), slow, timeout=0.5)
    assert time.monotonic() - started < 10


def test_the_time_limit_is_not_an_oserror() -> None:
    """No reader's ``except OSError`` may take a stalled read for "absent"."""
    assert not issubclass(owner_fs.OwnerWorkTimeout, OSError)


def test_the_stopped_child_is_reaped(tmp_path: Path) -> None:
    import time

    def slow() -> bytes:
        _record_self(tmp_path / "pid")
        time.sleep(30)
        return b""

    try:
        with pytest.raises(owner_fs.OwnerWorkTimeout):
            owner_fs.run_as_owner(os.getuid(), os.getgid(), slow, timeout=1.0)
        pid = _recorded_pid(tmp_path / "pid")
        # Already waited for by run_as_owner: no child of this process by that pid.
        with pytest.raises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)
    finally:
        _kill_recorded(tmp_path / "pid")


def test_a_grandchild_holding_the_pipe_is_killed_with_the_child(tmp_path: Path) -> None:
    """The kill goes to the child's process group, so a grandchild that kept
    the answer pipe does not run on as the account."""
    import time

    def forks() -> bytes:
        _record_self(tmp_path / "child")
        pid = os.fork()
        if pid == 0:
            _record_self(tmp_path / "grandchild")
            time.sleep(30)
            os._exit(0)
        time.sleep(30)
        return b""

    try:
        with pytest.raises(owner_fs.OwnerWorkTimeout):
            owner_fs.run_as_owner(os.getuid(), os.getgid(), forks, timeout=1.0)
    finally:
        _kill_recorded(tmp_path / "child")
    grandchild = _recorded_pid(tmp_path / "grandchild")
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(grandchild, 0)
        except ProcessLookupError:
            break
        # A killed grandchild is init's zombie for a moment; it can also be
        # reaped between the two reads, which means it is gone.
        try:
            with open(f"/proc/{grandchild}/stat") as fh:
                if fh.read().split(") ", 1)[1].startswith("Z"):
                    break
        except FileNotFoundError:
            break
        time.sleep(0.05)
    else:
        _kill_recorded(tmp_path / "grandchild")
        pytest.fail("the grandchild is still running")


def test_an_interrupted_wait_kills_the_child(tmp_path: Path, monkeypatch) -> None:
    """Ctrl-C (or any exception) in the parent's wait ends the child too,
    instead of a blocking wait for it to finish by itself."""
    import time

    real_poll = owner_fs.select.poll

    class _Interrupting:
        def __init__(self) -> None:
            self._real = real_poll()

        def register(self, *a):  # type: ignore[no-untyped-def]
            self._real.register(*a)

        def poll(self, *a):  # type: ignore[no-untyped-def]
            # Interrupt only once the child is known to be running (it has
            # written its record), so the assertions below always run.
            deadline = time.monotonic() + 10
            while not (tmp_path / "pid").exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            raise KeyboardInterrupt

    monkeypatch.setattr(owner_fs.select, "poll", _Interrupting)

    def slow() -> bytes:
        _record_self(tmp_path / "pid")
        time.sleep(30)
        return b""

    started = time.monotonic()
    try:
        with pytest.raises(KeyboardInterrupt):
            owner_fs.run_as_owner(os.getuid(), os.getgid(), slow, timeout=None)
        assert time.monotonic() - started < 15
        # The child was killed, not left to finish: it is reaped and gone.
        pid = _recorded_pid(tmp_path / "pid")
        with pytest.raises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)
        assert _start_time(pid) != (tmp_path / "pid").read_text().split()[1]
    finally:
        _kill_recorded(tmp_path / "pid")


def test_as_owner_names_the_tree_and_path_when_the_limit_passes(tmp_path, monkeypatch):
    import time

    monkeypatch.setattr(owner_fs, "is_root", lambda: True)
    monkeypatch.setattr(owner_fs, "tree_owner", lambda tree: (os.getuid(), os.getgid()))
    monkeypatch.setattr(owner_fs, "check_tree_entry", lambda tree: None)
    target = tmp_path / "the-target-file"
    with pytest.raises(owner_fs.OwnerWorkTimeout) as caught:
        owner_fs.as_owner(tmp_path, target, lambda: time.sleep(30) or b"", timeout=0.5)
    assert str(target) in str(caught.value) and str(tmp_path) in str(caught.value)


def test_a_child_that_answers_and_then_does_not_exit_is_stopped(tmp_path: Path) -> None:
    """The limit holds until the child is reaped: one that answered, closed the
    pipe and then hangs on its way out is ended within the bound, and the call
    raises OwnerWorkTimeout saying it answered, never returns its answer."""
    import time

    def answers_then_hangs() -> bytes:
        _record_self(tmp_path / "pid")
        real_exit = os._exit

        def hanging_exit(code: int) -> None:
            os.closerange(3, 65536)  # the answer pipe is closed: it has answered
            time.sleep(30)
            real_exit(code)

        os._exit = hanging_exit  # type: ignore[assignment]
        return b"the answer"

    started = time.monotonic()
    try:
        with pytest.raises(
            owner_fs.OwnerWorkTimeout, match="answered, but its process did not end"
        ):
            owner_fs.run_as_owner(os.getuid(), os.getgid(), answers_then_hangs, timeout=1.0)
        assert time.monotonic() - started < 1.0 + owner_fs.EXIT_GRACE_S + 6
        pid = _recorded_pid(tmp_path / "pid")
        with pytest.raises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)
    finally:
        _kill_recorded(tmp_path / "pid")


def test_an_interrupted_exit_wait_ends_the_child(tmp_path: Path, monkeypatch) -> None:
    """Ctrl-C (or any exception) while waiting for a child that has answered
    to exit ends the child too, and the interruption propagates as raised."""
    import time

    def answers_then_hangs() -> bytes:
        _record_self(tmp_path / "pid")
        real_exit = os._exit

        def hanging_exit(code: int) -> None:
            os.closerange(3, 65536)  # the answer pipe is closed: it has answered
            time.sleep(30)
            real_exit(code)

        os._exit = hanging_exit  # type: ignore[assignment]
        return b"the answer"

    def interrupted(pid: int, deadline: float | None) -> int | None:
        raise KeyboardInterrupt

    monkeypatch.setattr(owner_fs, "_wait_until", interrupted)
    started = time.monotonic()
    try:
        with pytest.raises(KeyboardInterrupt):
            owner_fs.run_as_owner(os.getuid(), os.getgid(), answers_then_hangs, timeout=10.0)
        assert time.monotonic() - started < 10
        pid = _recorded_pid(tmp_path / "pid")
        with pytest.raises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)
        assert _start_time(pid) != (tmp_path / "pid").read_text().split()[1]
    finally:
        _kill_recorded(tmp_path / "pid")


def test_an_answer_at_the_edge_of_the_limit_is_kept() -> None:
    """A child that answers just before the limit and exits at once is not
    stopped: it gets EXIT_GRACE_S to exit."""
    import time

    def late_but_honest() -> bytes:
        time.sleep(0.8)
        return b"ok"

    assert owner_fs.run_as_owner(os.getuid(), os.getgid(), late_but_honest, timeout=1.0) == b"ok"


def test_quick_work_and_a_long_limit_are_unaffected() -> None:
    assert owner_fs.run_as_owner(os.getuid(), os.getgid(), lambda: b"ok", timeout=60) == b"ok"
    assert owner_fs.run_as_owner(os.getuid(), os.getgid(), lambda: b"ok") == b"ok"


def test_no_limit_waits_for_slow_work() -> None:
    import time

    def slowish() -> bytes:
        time.sleep(1.5)
        return b"done"

    assert owner_fs.run_as_owner(os.getuid(), os.getgid(), slowish, timeout=None) == b"done"


def test_the_default_limit_is_a_parameter_with_a_finite_default() -> None:
    import inspect

    default = inspect.signature(owner_fs.run_as_owner).parameters["timeout"].default
    assert default == owner_fs.OWNER_WORK_TIMEOUT_S and 0 < default < 3600
    assert (
        inspect.signature(owner_fs.as_owner).parameters["timeout"].default
        == owner_fs.OWNER_WORK_TIMEOUT_S
    )
