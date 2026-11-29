"""The Pi driver's writes into the profile home and hal0's data dir (#3616, #3749).

Root running the driver (``sudo hal0 agent install pi``, ``sudo HOME=<home>
hal0 update component pi``) must never write by path into a directory another
account controls. These tests plant links and check that nothing outside the
temp tree changes, and, with the root seam on, that every home-side operation
runs in the forked child that has dropped to the home's owner.

The suite cannot run as root: ``owner_fs.is_root`` is a seam, the child drops
to the test user's own ids, and the npm command is recorded, never run. Every
path, including the "outside" sentinels, is under ``tmp_path``.
"""

from __future__ import annotations

import json
import os
import pwd
import re
from pathlib import Path

import pytest

from hal0.agents.pi_coder import PiDriver
from hal0.agents.pi_coder import driver as driver_mod
from hal0.security import nofollow
from hal0.system import owner_fs


class _FakeRunner:
    """Stands in for subprocess: records argv, never spawns."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def run(self, argv, **kwargs):
        self.calls.append(list(argv))

        class _Done:
            returncode = 0

        return _Done()


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HOME", str(h))
    script = tmp_path / "installer" / "agents" / "pi.sh"
    script.parent.mkdir(parents=True)
    script.write_text("#!/bin/sh\nexit 0\n")
    monkeypatch.setattr(driver_mod, "installer_script_path", lambda name: script)
    monkeypatch.setattr(driver_mod._paths, "var_lib", lambda: tmp_path / "var_lib")
    monkeypatch.setattr(driver_mod, "_pi_binary_on_path", lambda: True)
    monkeypatch.setattr(driver_mod, "_known_homes", lambda: [])
    monkeypatch.setattr(owner_fs, "is_root", lambda: False)
    monkeypatch.setattr(
        PiDriver,
        "_managed_compat_key",
        lambda self, candidates: {"status": "minted", "key": "hal0bk_pi-coder.test"},
    )
    monkeypatch.delenv("HAL0_API_URL", raising=False)
    (tmp_path / "identity").mkdir()
    monkeypatch.setenv(
        "HAL0_AGENT_IDENTITY_SECRET_PATH", str(tmp_path / "identity" / "identity.bin")
    )
    return h


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    d = tmp_path / "outside"
    d.mkdir()
    (d / "sentinel").write_text("keep me\n")
    return d


def _intact(outside: Path) -> bool:
    return (
        sorted(p.name for p in outside.iterdir()) == ["sentinel"]
        and (outside / "sentinel").read_text() == "keep me\n"
    )


def _agent_dir(home: Path) -> Path:
    d = home / ".pi" / "agent"
    d.mkdir(parents=True, exist_ok=True)
    return d


# ── #3749: planted temporary names ─────────────────────────────────────────


def test_write_mcp_config_ignores_a_planted_temp_link(home, outside):
    agent = _agent_dir(home)
    (agent / "mcp.tmp").symlink_to(outside / "sentinel")
    PiDriver(runner=_FakeRunner())._write_mcp_config(bearer_token="tok")
    assert _intact(outside)
    data = json.loads((agent / "mcp.json").read_text())
    assert set(data["mcpServers"]) == {"hal0-admin", "hal0-memory"}
    assert (os.stat(agent / "mcp.json").st_mode & 0o777) == 0o600


def test_remove_mcp_config_ignores_a_planted_temp_link(home, outside):
    agent = _agent_dir(home)
    (agent / "mcp.json").write_text(json.dumps({"mcpServers": {"hal0-admin": {}, "mine": {}}}))
    (agent / "mcp.tmp").symlink_to(outside / "sentinel")
    PiDriver(runner=_FakeRunner())._remove_mcp_config()
    assert _intact(outside)
    assert json.loads((agent / "mcp.json").read_text()) == {"mcpServers": {"mine": {}}}


def test_settings_writers_ignore_a_planted_temp_link(home, outside):
    agent = _agent_dir(home)
    (agent / "settings.tmp").symlink_to(outside / "sentinel")
    drv = PiDriver(runner=_FakeRunner())
    drv._write_pi_settings()
    drv._revert_pi_settings()
    assert _intact(outside)
    assert json.loads((agent / "settings.json").read_text())["packages"] == []


def test_a_link_at_mcp_json_leading_out_is_neither_written_through_nor_replaced(home, outside):
    """#4292: a link leading out of the home cannot be read, so it is not
    taken for an absent file and replaced; the install stops and names it."""
    agent = _agent_dir(home)
    (agent / "mcp.json").symlink_to(outside / "sentinel")
    with pytest.raises(owner_fs.UnsafePath, match=re.escape("mcp.json")):
        PiDriver(runner=_FakeRunner())._write_mcp_config(bearer_token="tok")
    assert (agent / "mcp.json").is_symlink()
    assert _intact(outside)


def test_a_link_at_mcp_json_inside_the_home_is_replaced_not_written_through(home):
    """A write still replaces a link at the last component (read through it
    first), so the target in the dotfiles checkout is not rewritten."""
    agent = _agent_dir(home)
    target = home / "dotfiles-mcp.json"
    target.write_text(json.dumps({"mcpServers": {"mine": {}}}))
    (agent / "mcp.json").symlink_to(target)
    PiDriver(runner=_FakeRunner())._write_mcp_config(bearer_token="tok")
    assert not (agent / "mcp.json").is_symlink()
    assert json.loads(target.read_text()) == {"mcpServers": {"mine": {}}}


def test_a_profile_directory_leading_out_of_the_home_is_refused(home, outside):
    (home / ".pi").mkdir()
    (home / ".pi" / "agent").symlink_to(outside, target_is_directory=True)
    drv = PiDriver(runner=_FakeRunner())
    with pytest.raises(owner_fs.UnsafePath):
        drv._write_mcp_config(bearer_token="tok")
    with pytest.raises(owner_fs.UnsafePath):
        drv._deploy_theme()
    assert _intact(outside)


def test_an_extension_link_is_removed_not_followed(home, outside):
    agent = _agent_dir(home)
    (agent / "extensions").mkdir()
    (agent / "extensions" / "hindsight").symlink_to(outside, target_is_directory=True)
    drv = PiDriver(runner=_FakeRunner())
    drv._deploy_extension(driver_mod._HINDSIGHT_EXT_SRC, drv._hindsight_ext_dst())
    assert _intact(outside)
    assert (agent / "extensions" / "hindsight" / "index.ts").is_file()


# ── #3616: the profile marker in hal0's data dir ───────────────────────────


def test_the_marker_write_refuses_a_planted_data_dir_link(home, outside, tmp_path, monkeypatch):
    """As root, nothing under hal0's state tree is trusted, so no link there is
    followed (nofollow's walk). The suite user plays hal0 here."""
    monkeypatch.setattr(nofollow, "_trusted_uids", lambda: frozenset({0}))
    agents = tmp_path / "var_lib" / "agents"
    agents.mkdir(parents=True)
    (agents / "pi").symlink_to(outside, target_is_directory=True)
    with pytest.raises(nofollow.UnsafePathError):
        PiDriver(runner=_FakeRunner())._write_profile_marker()
    assert _intact(outside)


# ── #3616: root in someone else's home ─────────────────────────────────────


def test_root_does_every_home_operation_as_the_homes_owner(home, tmp_path, monkeypatch, outside):
    """With the root seam on, the profile home belongs to "another account"
    (the test user). Each read, write and removal under it must run in the
    child forked by owner_fs.run_as_owner, never in this process; npm is
    wrapped to run as that owner, found outside the owner's home."""
    me = pwd.getpwuid(os.getuid())
    monkeypatch.setattr(os, "geteuid", os.getuid)  # the child must not setgroups
    monkeypatch.setattr(owner_fs, "is_root", lambda: True)
    parent_pid = os.getpid()
    drops: list[int] = []
    real_run = owner_fs.run_as_owner

    def run(uid, gid, fn, *, timeout):
        drops.append(uid)
        return real_run(uid, gid, fn, timeout=timeout)

    monkeypatch.setattr(owner_fs, "run_as_owner", run)
    for name in ("write_atomic", "read_regular", "remove_tree"):
        real = getattr(owner_fs, name)

        def guarded(*a, _real=real, _name=name, **kw):
            # hal0's bundled tree is read in root's process on purpose; anything
            # under the profile home must be touched only in the child.
            if os.getpid() == parent_pid and Path(a[0]).is_relative_to(home):
                raise AssertionError(f"{_name} ran in root's own process: {a[0]}")
            return _real(*a, **kw)

        monkeypatch.setattr(owner_fs, name, guarded)
    # Stand-ins: drop tools and npm on a PATH outside the owner's home. They
    # fail loudly if anything ever executes them.
    bin_dir = tmp_path / "standin-bin"
    bin_dir.mkdir()
    for tool in ("runuser", "setpriv", "sudo", "npm"):
        f = bin_dir / tool
        f.write_text(f"#!/bin/sh\necho 'stand-in {tool} must never run' >&2\nexit 99\n")
        f.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setattr(owner_fs, "SYSTEM_PATH", str(bin_dir))
    runner = _FakeRunner()

    agent = _agent_dir(home)
    (agent / "mcp.tmp").symlink_to(outside / "sentinel")
    drv = PiDriver(runner=runner)
    drv._write_pi_settings()
    drv._write_mcp_config(bearer_token="tok")
    drv._deploy_extension(driver_mod._HINDSIGHT_EXT_SRC, drv._hindsight_ext_dst())
    drv._deploy_theme()
    drv._require_json_object_or_absent(drv._settings_file())
    drv._npm_install_hindsight_ext()
    drv._revert_pi_settings()
    drv._remove_mcp_config()
    for dst in (drv._provider_ext_dst(), drv._hindsight_ext_dst(), drv._theme_dst()):
        drv._home_remove(dst)

    assert drops and set(drops) == {me.pw_uid}
    assert _intact(outside)
    npm = runner.calls[-1]
    assert npm[:4] == [str(bin_dir / "runuser"), "-u", me.pw_name, "--"]
    assert f"HOME={me.pw_dir}" in npm
    assert npm[-5:] == [
        str(bin_dir / "npm"),
        "--prefix",
        str(home / ".pi" / "agent" / "extensions" / "hindsight"),
        "install",
        "--omit=dev",
    ]


def test_root_in_a_root_owned_home_refuses_a_directory_others_can_write(home, monkeypatch):
    """Default sudo (HOME=/root): root works itself, only along a root-only path."""
    real = os.lstat

    class _RootStat:
        def __init__(self, st):
            self._st = st

        def __getattr__(self, name):
            return 0 if name == "st_uid" else getattr(self._st, name)

    monkeypatch.setattr(owner_fs, "is_root", lambda: True)
    monkeypatch.setattr(owner_fs, "tree_owner", lambda tree: (0, 0))
    monkeypatch.setattr(owner_fs.os, "lstat", lambda p, **kw: _RootStat(real(p, **kw)))
    agent = _agent_dir(home)
    agent.chmod(0o777)
    try:
        with pytest.raises(owner_fs.UnsafePath, match="only root can write"):
            PiDriver(runner=_FakeRunner())._write_mcp_config(bearer_token="tok")
    finally:
        agent.chmod(0o755)
    assert not (agent / "mcp.json").exists()


def test_a_fresh_profile_stays_readable_for_the_status_check(home):
    """status() runs as the hal0 service account and looks inside the profile
    by path, so the directories the driver creates keep the 0755 that
    mkdir/copytree gave them."""
    old = os.umask(0o022)
    try:
        drv = PiDriver(runner=_FakeRunner())
        drv.install(bearer_token="tok")
    finally:
        os.umask(old)
    agent = home / ".pi" / "agent"
    for d in (
        home / ".pi",
        agent,
        agent / "extensions",
        agent / "extensions" / "hindsight",
        agent / "extensions" / "hal0-provider",
        agent / "themes",
    ):
        assert (os.stat(d).st_mode & 0o777) == 0o755, d
    assert drv.status() == "installed"


# ── #4292: a config file the driver cannot read is never "absent" ─────────


def _dotfiles(home: Path, name: str, body: dict) -> Path:
    d = home / "dotfiles" / "pi"
    d.mkdir(parents=True, exist_ok=True)
    target = d / name
    target.write_text(json.dumps(body))
    return target


def test_settings_linked_into_an_in_home_dotfiles_checkout_are_read(home):
    agent = _agent_dir(home)
    target = _dotfiles(home, "settings.json", {"packages": ["npm:mine"], "editor": "vim"})
    (agent / "settings.json").symlink_to(target)
    PiDriver(runner=_FakeRunner())._write_pi_settings()
    data = json.loads((agent / "settings.json").read_text())
    assert "npm:mine" in data["packages"]
    assert data["editor"] == "vim"
    assert data["defaultProvider"] == "hal0"


def test_mcp_json_linked_into_an_in_home_dotfiles_checkout_is_read(home):
    agent = _agent_dir(home)
    target = _dotfiles(home, "mcp.json", {"mcpServers": {"mine": {"url": "http://x"}}})
    (agent / "mcp.json").symlink_to(target)
    PiDriver(runner=_FakeRunner())._write_mcp_config(bearer_token="tok")
    servers = json.loads((agent / "mcp.json").read_text())["mcpServers"]
    assert servers["mine"] == {"url": "http://x"}
    assert {"hal0-admin", "hal0-memory"} <= set(servers)


def test_upgrade_preflight_accepts_an_in_home_linked_config(home):
    agent = _agent_dir(home)
    (agent / "settings.json").symlink_to(_dotfiles(home, "settings.json", {"packages": []}))
    (agent / "mcp.json").symlink_to(_dotfiles(home, "mcp.json", {"mcpServers": {}}))
    drv = PiDriver(runner=_FakeRunner())
    drv._require_json_object_or_absent(agent / "settings.json")
    drv._require_json_object_or_absent(agent / "mcp.json")


@pytest.mark.parametrize("name", ["settings.json", "mcp.json"])
def test_a_config_that_cannot_be_read_stops_the_install_and_is_kept(home, name):
    agent = _agent_dir(home)
    path = agent / name
    path.write_text(json.dumps({"mine": True}))
    path.chmod(0)
    drv = PiDriver(runner=_FakeRunner())
    write = (
        drv._write_pi_settings
        if name == "settings.json"
        else (lambda: drv._write_mcp_config(bearer_token="tok"))
    )
    try:
        with pytest.raises(driver_mod.AgentError, match=re.escape(str(path))):
            write()
    finally:
        path.chmod(0o600)
    assert json.loads(path.read_text()) == {"mine": True}


@pytest.mark.parametrize("name", ["settings.json", "mcp.json"])
def test_a_config_that_is_not_a_plain_file_stops_the_install(home, name):
    agent = _agent_dir(home)
    path = agent / name
    path.mkdir()
    drv = PiDriver(runner=_FakeRunner())
    write = (
        drv._write_pi_settings
        if name == "settings.json"
        else (lambda: drv._write_mcp_config(bearer_token="tok"))
    )
    with pytest.raises(owner_fs.UnsafePath, match=re.escape(str(path))):
        write()
    assert path.is_dir()


@pytest.mark.parametrize("name", ["settings.json", "mcp.json"])
def test_a_config_linked_out_of_the_home_stops_the_install_and_is_kept(home, outside, name):
    agent = _agent_dir(home)
    (agent / name).symlink_to(outside / "sentinel")
    drv = PiDriver(runner=_FakeRunner())
    write = (
        drv._write_pi_settings
        if name == "settings.json"
        else (lambda: drv._write_mcp_config(bearer_token="tok"))
    )
    with pytest.raises(owner_fs.UnsafePath, match=re.escape(name)):
        write()
    assert (agent / name).is_symlink()
    assert _intact(outside)


@pytest.mark.parametrize("name", ["settings.json", "mcp.json"])
def test_the_uninstall_leaves_a_config_it_cannot_read_as_it_is(home, outside, name):
    """The uninstall's edits write nothing back to a file they cannot read."""
    agent = _agent_dir(home)
    (agent / name).symlink_to(outside / "sentinel")
    drv = PiDriver(runner=_FakeRunner())
    drv._revert_pi_settings() if name == "settings.json" else drv._remove_mcp_config()
    assert (agent / name).is_symlink()
    assert _intact(outside)


def test_a_dangling_link_at_settings_json_is_not_taken_for_absent(home):
    agent = _agent_dir(home)
    (agent / "settings.json").symlink_to(home / "dotfiles" / "gone.json")
    with pytest.raises(owner_fs.UnsafePath, match=re.escape("missing file")):
        PiDriver(runner=_FakeRunner())._write_pi_settings()
    assert (agent / "settings.json").is_symlink()


# ── #4292 review round ─────────────────────────────────────────────────────


def test_uninstall_through_an_in_home_mcp_link_keeps_the_mode_and_the_target(home, capsys):
    """F1: the linked file was 0600 and held a token; uninstall must not leave a
    0644 copy behind, and the file the link pointed to is left as it was."""
    agent = _agent_dir(home)
    target = home / "dotfiles" / "mcp.json"
    target.parent.mkdir()
    original = {
        "mcpServers": {"hal0-admin": {"headers": {"Authorization": "Bearer t"}}, "mine": {}}
    }
    target.write_text(json.dumps(original))
    target.chmod(0o600)
    (agent / "mcp.json").symlink_to(target)
    PiDriver(runner=_FakeRunner())._remove_mcp_config()
    path = agent / "mcp.json"
    assert not path.is_symlink()
    assert (os.stat(path).st_mode & 0o777) == 0o600
    assert json.loads(path.read_text()) == {"mcpServers": {"mine": {}}}
    assert json.loads(target.read_text()) == original
    assert "was a link" in capsys.readouterr().err


def test_uninstall_leaves_a_linked_mcp_json_without_hal0_entries_alone(home):
    agent = _agent_dir(home)
    target = home / "dotfiles-mcp.json"
    target.write_text(json.dumps({"mcpServers": {"mine": {}}}))
    (agent / "mcp.json").symlink_to(target)
    PiDriver(runner=_FakeRunner())._remove_mcp_config()
    assert (agent / "mcp.json").is_symlink()


def test_uninstall_through_an_in_home_settings_link_keeps_the_mode(home, capsys):
    agent = _agent_dir(home)
    target = home / "dotfiles-settings.json"
    target.write_text(json.dumps({"defaultProvider": "hal0", "theme": "hal0", "editor": "vim"}))
    target.chmod(0o640)
    (agent / "settings.json").symlink_to(target)
    PiDriver(runner=_FakeRunner())._revert_pi_settings()
    path = agent / "settings.json"
    assert not path.is_symlink() and (os.stat(path).st_mode & 0o777) == 0o640
    data = json.loads(path.read_text())
    assert data["editor"] == "vim" and "theme" not in data
    assert "was a link" in capsys.readouterr().err


def test_uninstall_leaves_a_linked_settings_json_without_hal0_entries_alone(home):
    agent = _agent_dir(home)
    target = home / "dotfiles-settings.json"
    target.write_text(json.dumps({"editor": "vim"}))
    (agent / "settings.json").symlink_to(target)
    PiDriver(runner=_FakeRunner())._revert_pi_settings()
    assert (agent / "settings.json").is_symlink()


def test_install_through_an_in_home_link_says_the_link_was_replaced(home, capsys):
    agent = _agent_dir(home)
    target = home / "dotfiles-settings.json"
    target.write_text(json.dumps({"packages": ["npm:mine"]}))
    (agent / "settings.json").symlink_to(target)
    PiDriver(runner=_FakeRunner())._write_pi_settings()
    assert not (agent / "settings.json").is_symlink()
    assert json.loads(target.read_text()) == {"packages": ["npm:mine"]}
    err = capsys.readouterr().err
    assert "was a link" in err and "no longer the one pi reads" in err


def _refused(home: Path, outside: Path, kind: str) -> Path:
    agent = _agent_dir(home)
    path = agent / "mcp.json"
    if kind == "fifo":
        os.mkfifo(path)
    elif kind == "oversized":
        path.write_bytes(b" " * (owner_fs.MAX_READ_BYTES + 1))
    elif kind == "loop":
        (agent / "a").symlink_to(agent / "b")
        (agent / "b").symlink_to(agent / "a")
        path.symlink_to(agent / "a")
    elif kind == "parent-link-out":
        agent.rmdir()
        agent.symlink_to(outside, target_is_directory=True)
        path = agent / "mcp.json"
    elif kind == "parent-unreadable":
        path.write_text("{}")
        agent.chmod(0)
    return path


_REFUSED = ["fifo", "oversized", "loop", "parent-link-out", "parent-unreadable"]


@pytest.mark.parametrize("kind", _REFUSED)
def test_install_stops_before_anything_changes_on_a_refused_config(home, outside, kind):
    path = _refused(home, outside, kind)
    runner = _FakeRunner()
    try:
        with pytest.raises(driver_mod.AgentError, match="hal0 changed nothing"):
            PiDriver(runner=runner).install()
    finally:
        if kind == "parent-unreadable":
            path.parent.chmod(0o755)
    assert runner.calls == []
    agent = home / ".pi" / "agent"
    if kind != "parent-link-out":
        assert not (agent / "extensions").exists()
        assert not (agent / "settings.json").exists()
    assert _intact(outside)


@pytest.mark.parametrize("kind", _REFUSED)
def test_uninstall_leaves_a_refused_config_as_it_is(home, outside, kind):
    path = _refused(home, outside, kind)
    try:
        PiDriver(runner=_FakeRunner())._remove_mcp_config()
    finally:
        if kind == "parent-unreadable":
            path.parent.chmod(0o755)
    assert _intact(outside)


@pytest.mark.parametrize("kind", ["loop", "parent-link-out", "fifo"])
def test_a_refused_read_crosses_a_real_fork_as_unsafe_path(home, outside, kind, monkeypatch):
    """The root test patches run_as_owner away; this one forks for real, drops
    to the test's own ids, and checks that the refusal crosses the pipe as
    UnsafePath with its text."""
    monkeypatch.setattr(os, "geteuid", os.getuid)  # the child must not setgroups
    path = _refused(home, outside, kind)
    with pytest.raises(owner_fs.UnsafePath, match=re.escape(str(path.name))):
        owner_fs.run_as_owner(
            os.getuid(), os.getgid(), lambda: driver_mod._read_home_file(home, path)
        )
    assert _intact(outside)


@pytest.mark.parametrize("error", [RuntimeError, RecursionError, ValueError])
def test_a_path_resolve_cannot_handle_is_refused_not_raised_raw(home, monkeypatch, error):
    """F4: on Python 3.12 a link loop makes Path.resolve raise RuntimeError, not
    OSError. It becomes UnsafePath on install, and uninstall leaves the file."""
    agent = _agent_dir(home)
    (agent / "mcp.json").write_text(json.dumps({"mcpServers": {"hal0-admin": {}}}))

    def _broken(self, strict=False):
        raise error("cannot resolve")

    monkeypatch.setattr(Path, "resolve", _broken)
    drv = PiDriver(runner=_FakeRunner())
    with pytest.raises(owner_fs.UnsafePath, match="cannot be resolved"):
        drv._write_mcp_config(bearer_token="tok")
    drv._remove_mcp_config()  # no exception
    monkeypatch.undo()
    assert json.loads((agent / "mcp.json").read_text()) == {"mcpServers": {"hal0-admin": {}}}


def test_uninstall_narrows_a_wider_mcp_json_to_0600(home):
    """The clamp: a 0644 mcp.json that held a hal0 entry is written back 0600."""
    agent = _agent_dir(home)
    path = agent / "mcp.json"
    path.write_text(json.dumps({"mcpServers": {"hal0-admin": {}, "mine": {}}}))
    path.chmod(0o644)
    PiDriver(runner=_FakeRunner())._remove_mcp_config()
    assert (os.stat(path).st_mode & 0o777) == 0o600


def test_install_keeps_the_mode_settings_json_had(home):
    """Through an in-home link: the regular file that replaces the link gets
    the mode the linked file had, not write_atomic's 0644 for a link."""
    agent = _agent_dir(home)
    target = home / "dotfiles-settings.json"
    target.write_text(json.dumps({"editor": "vim"}))
    target.chmod(0o640)
    (agent / "settings.json").symlink_to(target)
    PiDriver(runner=_FakeRunner())._write_pi_settings()
    path = agent / "settings.json"
    assert not path.is_symlink()
    assert (os.stat(path).st_mode & 0o777) == 0o640


def test_a_refusal_names_the_file_that_was_asked_for(home):
    """mcp.json links to a FIFO in the home: the refusal is raised for the
    FIFO's path, and the message still names mcp.json."""
    agent = _agent_dir(home)
    fifo = home / "pipe"
    os.mkfifo(fifo)
    (agent / "mcp.json").symlink_to(fifo)
    with pytest.raises(owner_fs.UnsafePath) as caught:
        PiDriver(runner=_FakeRunner())._home_read(agent / "mcp.json")
    assert "mcp.json" in str(caught.value) and "pipe" in str(caught.value)


# ── #4293: a profile an earlier hal0 left root-owned ────────────────────────
# The suite cannot chown, so the profile's real owner is moved instead: the
# driver's own uid seam says "uid 4242", and every entry the test made reads
# as owned by someone else, as root's leftovers do on a real box.


def _profile_left_by_root(home: Path) -> Path:
    agent = _agent_dir(home)
    (agent / "mcp.json").write_text(json.dumps({"mcpServers": {"mine": {}}}))
    (agent / "settings.json").write_text(json.dumps({"packages": ["npm:mine"]}))
    ext = agent / "extensions" / "hal0-provider"
    ext.mkdir(parents=True)
    (ext / "index.ts").write_text("// hal0\n")
    return agent


def _as_other_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(driver_mod, "_own_uid", lambda: 4242)


def _snapshot(agent: Path) -> dict[str, bytes]:
    return {str(p.relative_to(agent)): p.read_bytes() for p in agent.rglob("*") if p.is_file()}


def _refusal(home: Path, action: str = "install") -> str:
    with pytest.raises(driver_mod.AgentError) as caught:
        PiDriver(runner=_FakeRunner())._require_profile_owned(action)
    return str(caught.value)


@pytest.mark.parametrize("action", ["install", "upgrade", "uninstall"])
def test_a_root_owned_profile_stops_the_run_before_anything_changes(home, monkeypatch, action):
    agent = _profile_left_by_root(home)
    before = _snapshot(agent)
    _as_other_owner(monkeypatch)
    runner = _FakeRunner()
    drv = PiDriver(runner=runner)
    if action == "upgrade":
        marker = drv._profile_marker_path()
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"home": str(home)}))
    with pytest.raises(driver_mod.AgentError) as caught:
        getattr(drv, action)()
    message = str(caught.value)
    assert f"the {action} stopped here" in message
    assert message.startswith("Root-owned entries were found in pi's profile")
    assert "most likely" not in message
    assert "hal0 changed nothing" in message
    for rel in (
        ".pi/agent/mcp.json",
        ".pi/agent/settings.json",
        ".pi/agent/extensions/hal0-provider",
        ".pi/agent/extensions/hal0-provider/index.ts",
    ):
        assert f"  {rel}" in message.splitlines()
    assert "  hal0 agent repair pi --user 4242" in message.splitlines()
    assert "chown" not in message and "HOME" not in message
    assert runner.calls == []  # neither the installer nor npm ran
    assert _snapshot(agent) == before


def test_the_refusal_names_the_owner_by_numeric_id(home, monkeypatch):
    _profile_left_by_root(home)
    _as_other_owner(monkeypatch)
    assert "uid 4242" in _refusal(home)


def test_root_owned_directories_hal0_creates_are_named(home, monkeypatch):
    """The chain hal0 creates is examined, not only the files in it."""
    agent = _agent_dir(home)
    (agent / "themes").mkdir()
    (agent / "extensions").mkdir()
    _as_other_owner(monkeypatch)
    lines = _refusal(home).splitlines()
    for rel in (".pi", ".pi/agent", ".pi/agent/themes", ".pi/agent/extensions"):
        assert f"  {rel}" in lines


def test_a_directory_the_owner_cannot_look_into_is_named_not_skipped(home):
    """A 0700 root-owned tree top reads, to the owner, as a directory it
    cannot open; it is named as an entry, with no owner seam needed."""
    agent = _agent_dir(home)
    top = agent / "extensions" / "hindsight"
    (top / "deep").mkdir(parents=True)
    top.chmod(0)
    try:
        lines = _refusal(home).splitlines()
    finally:
        top.chmod(0o755)
    assert "  .pi/agent/extensions/hindsight" in lines


def test_a_deeper_directory_the_owner_cannot_open_is_named(home):
    agent = _agent_dir(home)
    deep = agent / "extensions" / "hindsight" / "node_modules" / "pkg"
    deep.mkdir(parents=True)
    (deep / "f").write_text("x")
    deep.chmod(0)
    try:
        lines = _refusal(home).splitlines()
    finally:
        deep.chmod(0o755)
    assert "  .pi/agent/extensions/hindsight/node_modules/pkg" in lines


@pytest.mark.parametrize("name", ["a file; rm -rf ~", "two\nlines", "-rf", "$(id)", "it's"])
def test_every_name_is_one_line_and_no_shell_command_is_printed(home, monkeypatch, name):
    agent = _agent_dir(home)
    odd = agent / "extensions" / "hal0-provider"
    odd.mkdir(parents=True)
    (odd / name).write_text("x")
    _as_other_owner(monkeypatch)
    message = _refusal(home)
    rel = f".pi/agent/extensions/hal0-provider/{name}"
    shown = rel if rel.isprintable() else repr(rel)
    assert f"  {shown}" in message.splitlines()
    assert "chown" not in message
    assert not any(line.startswith("lines") for line in message.splitlines())


def test_a_long_list_is_bounded(home, monkeypatch):
    agent = _agent_dir(home)
    tree = agent / "extensions" / "hindsight"
    tree.mkdir(parents=True)
    for i in range(driver_mod._NAMED_UP_TO + 7):
        (tree / f"f{i:02d}").write_text("x")
    _as_other_owner(monkeypatch)
    message = _refusal(home)
    assert "more" in message.splitlines()[-4] or any(
        line.strip().startswith("and ") and line.strip().endswith(" more")
        for line in message.splitlines()
    )


def test_the_repair_command_line_does_not_wrap(home, monkeypatch, capsys):
    """Through the real die() at 80 columns: the command is one line."""
    from rich.console import Console

    from hal0.cli import _shared

    _profile_left_by_root(home)
    _as_other_owner(monkeypatch)
    monkeypatch.setattr(_shared, "_console", Console(width=80, stderr=True))
    with pytest.raises(SystemExit):
        _shared.die(f"pi install failed: {_refusal(home)}", multiline=True)
    assert "  hal0 agent repair pi --user 4242" in capsys.readouterr().err.splitlines()


def test_a_profile_owned_by_its_owner_passes_the_check(home):
    _profile_left_by_root(home)
    PiDriver(runner=_FakeRunner())._require_profile_owned("install")


def test_the_check_reads_through_no_link_and_nothing_outside(home, outside, monkeypatch):
    agent = _agent_dir(home)
    (agent / "extensions").mkdir()
    (agent / "extensions" / "hal0-provider").symlink_to(outside, target_is_directory=True)
    _as_other_owner(monkeypatch)
    message = _refusal(home)
    # The link itself is named; nothing under the outside directory is.
    assert "  .pi/agent/extensions/hal0-provider" in message.splitlines()
    assert "sentinel" not in message
    assert _intact(outside)


def test_root_runs_the_check_as_the_homes_owner(home, monkeypatch):
    calls: list[tuple[int, int]] = []

    def _record(uid, gid, fn, *, timeout):
        assert timeout is not None  # the check runs under the time limit
        calls.append((uid, gid))
        return fn()

    monkeypatch.setattr(owner_fs, "is_root", lambda: True)
    monkeypatch.setattr(owner_fs, "run_as_owner", _record)
    monkeypatch.setattr(owner_fs, "check_tree_entry", lambda tree: None)
    PiDriver(runner=_FakeRunner())._require_profile_owned("install")
    assert calls == [(os.getuid(), pwd.getpwuid(os.getuid()).pw_gid)]


# ── #4313: the last by-path spots run as the home's owner ──────────────────


#: Every path-taking call root's process could use to look at, open, list,
#: follow or change something in the home by path. A call relative to a
#: directory descriptor (``dir_fd=``) names no path in the home and passes.
_BY_PATH = (
    (os, ("stat", "lstat", "open", "scandir", "listdir", "readlink", "access")),
    (os.path, ("exists", "lexists", "isfile", "isdir", "islink", "realpath")),
    (Path, ("resolve", "exists", "is_symlink", "is_file", "is_dir", "stat", "lstat", "open")),
    (__import__("shutil"), ("rmtree", "copytree", "copy", "copy2", "copyfile", "move")),
)


def _forbid_root_by_path(monkeypatch, home: Path) -> None:
    """In the parent (root's process), any by-path look at, open of, listing
    of or change to a path in ``home`` fails the test; the forked child, which
    is the owner, may do all of it."""
    parent = os.getpid()
    home_s = str(home)

    def _wrap(real, name):  # type: ignore[no-untyped-def]
        def guarded(*args, **kwargs):  # type: ignore[no-untyped-def]
            if os.getpid() == parent and args and kwargs.get("dir_fd") is None:
                first = args[0]
                if isinstance(first, (str, Path)) and str(first).startswith(home_s):
                    raise AssertionError(f"root called {name}({first}) by path")
            return real(*args, **kwargs)

        return guarded

    for owner, names in _BY_PATH:
        for name in names:
            monkeypatch.setattr(owner, name, _wrap(getattr(owner, name), name))


def _as_root_in_own_home(monkeypatch) -> None:
    monkeypatch.setattr(owner_fs, "is_root", lambda: True)
    monkeypatch.setattr(owner_fs, "check_tree_entry", lambda tree: None)
    monkeypatch.setattr(owner_fs, "tree_owner", lambda tree: (os.getuid(), os.getgid()))
    monkeypatch.setattr(os, "geteuid", os.getuid)  # the child must not setgroups


def test_status_looks_into_the_home_as_its_owner(home, monkeypatch):
    drv = PiDriver(runner=_FakeRunner())
    drv._write_profile_marker()
    agent = _agent_dir(home)
    deployed = (
        "extensions/hal0-provider/index.ts",
        "extensions/hindsight/index.ts",
        "themes/hal0.json",
    )
    for rel in deployed:
        (agent / rel).parent.mkdir(parents=True, exist_ok=True)
        (agent / rel).write_text("x")
    monkeypatch.setattr(driver_mod, "_pi_binary_on_path", lambda: True)
    _as_root_in_own_home(monkeypatch)
    _forbid_root_by_path(monkeypatch, home)
    assert drv.status() == "installed"
    (agent / deployed[0]).unlink()
    assert drv.status() == "broken"


def test_the_hindsight_config_check_runs_as_the_homes_owner(home, monkeypatch):
    existing = home / ".hindsight" / "coding-agent.json"
    existing.parent.mkdir()
    existing.write_text('{"mine": true}')
    _as_root_in_own_home(monkeypatch)
    _forbid_root_by_path(monkeypatch, home)
    PiDriver(runner=_FakeRunner())._write_hindsight_config()
    monkeypatch.undo()  # the test's own read is by path
    assert existing.read_text() == '{"mine": true}'


def test_npm_starts_outside_the_home_and_names_the_package_dir(home):
    runner = _FakeRunner()
    calls: list[dict] = []
    real_run = runner.run

    def run(argv, **kwargs):
        calls.append(kwargs)
        return real_run(argv, **kwargs)

    runner.run = run  # type: ignore[method-assign]
    drv = PiDriver(runner=runner)
    drv._npm_install_hindsight_ext()
    assert calls[0]["cwd"] == "/"
    assert runner.calls[0] == [
        "npm",
        "--prefix",
        str(drv._hindsight_ext_dst()),
        "install",
        "--omit=dev",
    ]
