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
    monkeypatch.setattr(agent_drop, "_setsid", lambda: calls.append("setsid"))
    monkeypatch.setattr(agent_drop, "_set_no_new_privs", lambda: calls.append("nnp"))
    monkeypatch.setattr(agent_drop, "_reset_environ", lambda env: calls.append(("env", dict(env))))
    return calls


def test_as_agent_not_root_runs_directly(monkeypatch, tmp_path, child_steps):
    monkeypatch.setattr(owner_fs, "is_root", lambda: False)
    assert agent_drop.as_agent(tmp_path, tmp_path / "f", lambda: b"ok") == b"ok"
    assert child_steps == []


def test_as_agent_child_sets_session_nnp_env_before_work(monkeypatch, tmp_path, child_steps):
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

    def fake_run_as_owner(uid, gid, fn):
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
    assert child_steps[:2] == ["setsid", "nnp"]
    kind, env = child_steps[2]
    assert kind == "env"
    assert env == {
        "HOME": "/h/agent",
        "USER": "hal0-agent",
        "LOGNAME": "hal0-agent",
        "PATH": owner_fs.SYSTEM_PATH,
        "HERMES_HOME": "/h/agent/.hermes",
    }
    assert child_steps[3] == "work"


def test_as_agent_child_step_failure_fails_work(monkeypatch, tmp_path, child_steps):
    monkeypatch.setattr(owner_fs, "is_root", lambda: True)
    monkeypatch.setattr(owner_fs, "check_tree_entry", lambda tree: None)
    monkeypatch.setattr(owner_fs, "tree_owner", lambda tree: (4242, 4242))

    def boom():
        raise OSError(1, "prctl failed")

    monkeypatch.setattr(agent_drop, "_set_no_new_privs", boom)

    def fake_run_as_owner(uid, gid, fn):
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
