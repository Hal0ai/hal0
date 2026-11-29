"""agent_drop: root's work as the agent account (#4179). Nothing here drops."""

from __future__ import annotations

import pwd
from pathlib import Path

import pytest

from hal0.agents import agent_drop
from hal0.system import owner_fs
from hal0.system.owner_fs import UnsafePath


@pytest.fixture
def bins(monkeypatch):
    """setsid and setpriv found in fixed directories, whatever PATH says."""
    found = {"setsid": "/usr/bin/setsid", "setpriv": "/usr/bin/setpriv"}
    monkeypatch.setattr(agent_drop, "system_binary", lambda name: found[name])
    return found


def test_system_binary_ignores_path(monkeypatch, tmp_path):
    fake = tmp_path / "setsid"
    fake.write_text("#!/bin/sh\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(agent_drop, "SYSTEM_BIN_DIRS", ("/nonexistent-a", str(tmp_path / "x")))
    with pytest.raises(UnsafePath):
        agent_drop.system_binary("setsid")


def test_system_binary_takes_first_fixed_dir(monkeypatch, tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    for d in (a, b):
        exe = d / "setpriv"
        exe.write_text("#!/bin/sh\n")
        exe.chmod(0o755)
    monkeypatch.setattr(agent_drop, "SYSTEM_BIN_DIRS", (str(a), str(b)))
    assert agent_drop.system_binary("setpriv") == str(a / "setpriv")


def test_drop_argv_chain(monkeypatch, bins):
    monkeypatch.setattr(owner_fs.shutil, "which", lambda n, **_: f"/usr/sbin/{n}")
    argv = agent_drop.drop_argv(
        "hal0-agent", 990, "/var/lib/hal0-agent", ["/opt/hermes/bin/hermes", "config", "migrate"]
    )
    assert argv[:4] == ["/usr/sbin/runuser", "-u", "hal0-agent", "--"]
    i = argv.index("env")
    assert argv[i + 1] == "-i"
    assert "HOME=/var/lib/hal0-agent" in argv
    assert f"PATH={owner_fs.SYSTEM_PATH}" in argv
    tail = argv[argv.index("/usr/bin/setsid") :]
    assert tail == [
        "/usr/bin/setsid",
        "--wait",
        "/usr/bin/setpriv",
        "--no-new-privs",
        "--",
        "/opt/hermes/bin/hermes",
        "config",
        "migrate",
    ]
    # env -i comes before the session and privilege wrappers.
    assert i < argv.index("/usr/bin/setsid")


def test_drop_argv_needs_absolute_command(bins):
    with pytest.raises(UnsafePath):
        agent_drop.drop_argv("hal0-agent", 990, "/home/x", ["hermes"])
    with pytest.raises(UnsafePath):
        agent_drop.drop_argv("hal0-agent", 990, "/home/x", [])


def test_drop_command_unchanged_when_not_dropped(monkeypatch, bins, tmp_path):
    monkeypatch.setattr(owner_fs, "is_root", lambda: False)
    assert agent_drop.drop_command(tmp_path, ["/usr/bin/true", "x"]) == ["/usr/bin/true", "x"]


def test_drop_command_inserts_wrappers(monkeypatch, bins, tmp_path):
    wrapped = [
        "/usr/sbin/runuser",
        "-u",
        "hal0-agent",
        "--",
        "env",
        "-i",
        "HOME=/h",
        "USER=hal0-agent",
        "LOGNAME=hal0-agent",
        "PATH=/usr/bin",
        "/usr/bin/hermes",
        "config",
        "migrate",
    ]
    monkeypatch.setattr(owner_fs, "owner_command", lambda tree, argv, keep_env=(): list(wrapped))
    out = agent_drop.drop_command(tmp_path, ["hermes", "config", "migrate"])
    assert out == [
        *wrapped[:10],
        "/usr/bin/setsid",
        "--wait",
        "/usr/bin/setpriv",
        "--no-new-privs",
        "--",
        "/usr/bin/hermes",
        "config",
        "migrate",
    ]


def test_drop_command_refuses_unexpected_shape(monkeypatch, bins, tmp_path):
    monkeypatch.setattr(
        owner_fs, "owner_command", lambda tree, argv, keep_env=(): ["/x", "y", "other", "args"]
    )
    with pytest.raises(UnsafePath):
        agent_drop.drop_command(tmp_path, ["hermes", "config", "migrate"])


# ── in-process ──────────────────────────────────────────────────────────────


@pytest.fixture
def child_steps(monkeypatch):
    calls: list[object] = []
    monkeypatch.setattr(agent_drop, "_set_no_new_privs", lambda: calls.append("nnp"))
    monkeypatch.setattr(agent_drop, "_reset_environ", lambda env: calls.append(("env", dict(env))))
    monkeypatch.setattr(agent_drop, "_reset_process", lambda umask: calls.append(("reset", umask)))
    return calls


def test_as_agent_not_root_runs_directly(monkeypatch, tmp_path, child_steps):
    monkeypatch.setattr(owner_fs, "is_root", lambda: False)
    assert agent_drop.as_agent(tmp_path, tmp_path / "f", lambda: b"ok") == b"ok"
    assert child_steps == []


def test_as_agent_child_sets_nnp_and_environment_before_work(monkeypatch, tmp_path, child_steps):
    monkeypatch.setattr(owner_fs, "is_root", lambda: True)
    monkeypatch.setattr(owner_fs, "check_tree_entry", lambda tree: None)
    monkeypatch.setattr(owner_fs, "tree_owner", lambda tree: (4242, 4242))
    monkeypatch.setattr(
        agent_drop.pwd,
        "getpwuid",
        lambda uid: pwd.struct_passwd(
            ("hal0-agent", "x", uid, uid, "", "/h/agent", "/sbin/nologin")
        ),
    )
    seen: dict[str, object] = {}

    def fake_run_as_owner(uid, gid, fn, *, timeout):
        seen["ids"] = (uid, gid)
        # A forked child has another pid.
        monkeypatch.setattr(agent_drop, "_getpid", lambda: -1)
        return fn()

    monkeypatch.setattr(owner_fs, "run_as_owner", fake_run_as_owner)

    def work() -> bytes:
        child_steps.append("work")
        return b"done"

    out = agent_drop.as_agent(
        tmp_path, tmp_path / "f", work, env={"HERMES_HOME": "/h/agent/.hermes"}
    )
    assert out == b"done"
    assert seen["ids"] == (4242, 4242)
    assert child_steps[0] == "nnp"
    kind, env = child_steps[1]
    assert kind == "env"
    assert env == {
        "HOME": "/h/agent",
        "USER": "hal0-agent",
        "LOGNAME": "hal0-agent",
        "PATH": owner_fs.SYSTEM_PATH,
        "HERMES_HOME": "/h/agent/.hermes",
    }
    assert child_steps[2:] == [("reset", 0o077), "work"]


def test_as_agent_runs_in_the_owner_childs_new_session(monkeypatch, tmp_path):
    import os

    uid, gid = os.getuid(), os.getgid()
    monkeypatch.setattr(os, "geteuid", lambda: uid)

    def fork_owner(tree, path, fn, *, check, timeout):
        assert timeout is not None  # as_agent passes the time limit on
        return owner_fs.run_as_owner(uid, gid, fn, timeout=timeout)

    monkeypatch.setattr(owner_fs, "as_owner", fork_owner)

    def work() -> bytes:
        return b"new session" if os.getsid(0) == os.getpid() else b"old session"

    assert agent_drop.as_agent(tmp_path, tmp_path / "f", work) == b"new session"


def test_as_agent_child_step_failure_fails_work(monkeypatch, tmp_path, child_steps):
    monkeypatch.setattr(owner_fs, "is_root", lambda: True)
    monkeypatch.setattr(owner_fs, "check_tree_entry", lambda tree: None)
    monkeypatch.setattr(owner_fs, "tree_owner", lambda tree: (4242, 4242))

    def boom():
        raise OSError(1, "prctl failed")

    monkeypatch.setattr(agent_drop, "_set_no_new_privs", boom)

    def fake_run_as_owner(uid, gid, fn, *, timeout):
        monkeypatch.setattr(agent_drop, "_getpid", lambda: -1)
        return fn()

    monkeypatch.setattr(owner_fs, "run_as_owner", fake_run_as_owner)
    ran: list[bool] = []
    with pytest.raises(OSError, match="prctl"):
        agent_drop.as_agent(tmp_path, tmp_path / "f", lambda: ran.append(True) or b"")
    assert ran == []


def test_set_no_new_privs_calls_prctl(monkeypatch):
    calls: list[tuple] = []

    class FakeLibc:
        def prctl(self, *args):
            calls.append(args)
            return 0

    monkeypatch.setattr(agent_drop, "_libc", FakeLibc())
    agent_drop._set_no_new_privs()
    assert calls == [(agent_drop.PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)]


def test_set_no_new_privs_raises_on_failure(monkeypatch):
    class FakeLibc:
        def prctl(self, *args):
            return -1

    monkeypatch.setattr(agent_drop, "_libc", FakeLibc())
    with pytest.raises(OSError):
        agent_drop._set_no_new_privs()


def test_root_owned_tree_runs_directly(monkeypatch, tmp_path, child_steps):
    monkeypatch.setattr(owner_fs, "is_root", lambda: True)
    monkeypatch.setattr(owner_fs, "check_tree_entry", lambda tree: None)
    monkeypatch.setattr(owner_fs, "tree_owner", lambda tree: (0, 0))
    monkeypatch.setattr(owner_fs, "require_root_links", lambda tree, path: None)
    monkeypatch.setattr(owner_fs, "require_root_tree", lambda tree, d: None)
    assert agent_drop.as_agent(tmp_path, tmp_path / "f", lambda: b"x") == b"x"
    assert child_steps == []
    assert Path(tmp_path).exists()


# ── the dropped process: stdin, cwd, umask, descriptors ────────────────────


def test_run_dropped_gives_devnull_stdin_root_cwd_umask_and_no_extra_fds(tmp_path):
    import os

    leaked_r, leaked_w = os.pipe()
    os.set_inheritable(leaked_r, True)
    try:
        out = agent_drop.run_dropped(
            ["/bin/sh", "-c", "umask; pwd; readlink /proc/self/fd/0; ls /proc/self/fd; cat"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    finally:
        os.close(leaked_r)
        os.close(leaked_w)
    lines = out.stdout.split()
    assert lines[0] == "0077"
    assert lines[1] == "/"
    assert lines[2] == "/dev/null"
    fds = {int(x) for x in lines[3:]}
    # 0-2, plus the descriptor ls opens on /proc/self/fd itself.
    assert leaked_r not in fds or leaked_r <= 2
    assert len(fds - {0, 1, 2}) == 1


def test_run_dropped_takes_an_umask_and_input(tmp_path):
    out = agent_drop.run_dropped(
        ["/bin/sh", "-c", "umask; cat"],
        umask=0o007,
        input="secret",
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert out.stdout.split() == ["0007", "secret"]


def test_the_forked_child_resets_stdin_cwd_and_umask(monkeypatch, tmp_path):
    import json
    import os

    real_euid = os.getuid()
    monkeypatch.setattr(os, "geteuid", lambda: real_euid)

    def probe() -> bytes:
        agent_drop._reset_process(0o077)
        mask = os.umask(0o077)
        return json.dumps(
            {"umask": mask, "cwd": os.getcwd(), "stdin": os.readlink("/proc/self/fd/0")}
        ).encode()

    data = json.loads(owner_fs.run_as_owner(os.getuid(), os.getgid(), probe))
    assert data == {"umask": 0o077, "cwd": "/", "stdin": "/dev/null"}


def test_as_agent_passes_its_time_limit_on(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """#4312: as_agent hands its timeout to as_owner unchanged."""
    seen: dict = {}

    def fake_as_owner(tree, path, fn, *, check=None, timeout):  # type: ignore[no-untyped-def]
        seen["timeout"] = timeout
        return b"ok"

    monkeypatch.setattr(owner_fs, "as_owner", fake_as_owner)
    assert agent_drop.as_agent(tmp_path, tmp_path / "f", lambda: b"ok", timeout=900) == b"ok"
    assert seen["timeout"] == 900
    agent_drop.as_agent(tmp_path, tmp_path / "f", lambda: b"ok")
    assert seen["timeout"] == owner_fs.OWNER_WORK_TIMEOUT_S
