"""#4293: ``hal0 agent repair pi`` gives the root-owned entries hal0 manages in
a Pi profile back to the home's owner.

The suite cannot create root-owned files or chown to another account, so
seams stand in: ``profile_owner._ROOT_UID`` is set to this test account's uid
(so the files the test makes read as root's), the home's owner is a made-up
uid, the home-owner check on the opened home is relaxed where the made-up uid
is used, and the re-own call is recorded instead of made. The real re-own call
is exercised on the test account's own ids. What a real re-own as root does
to another account's files stays unproven here.
"""

from __future__ import annotations

import errno
import json
import os
import pwd
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hal0.agents.pi_coder import driver as driver_mod
from hal0.agents.pi_coder import profile_owner as po
from hal0.cli import agent_commands as ac

ME = os.getuid()
OWNER = 4242
_REAL_APPLY = po.apply_repair


@pytest.fixture
def home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    agent = home / ".pi" / "agent"
    (agent / "themes").mkdir(parents=True)
    (agent / "themes" / "hal0.json").write_text("{}")
    (agent / "settings.json").write_text("{}")
    ext = agent / "extensions" / "hal0-provider"
    ext.mkdir(parents=True)
    (ext / "index.ts").write_text("// hal0\n")
    return home


@pytest.fixture
def as_root_left_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every entry the test made reads as root's; the home's owner is OWNER."""
    monkeypatch.setattr(po, "_ROOT_UID", ME)
    real = po._open_home

    def _open_home(home: Path, uid: int) -> int:
        return real(home, ME if uid == OWNER else uid)

    monkeypatch.setattr(po, "_open_home", _open_home)


def _recorder() -> tuple[list[str], object]:
    done: list[str] = []

    def _record(s: po.Seen, uid: int, gid: int) -> None:
        assert (uid, gid) == (OWNER, OWNER)
        done.append(s.rel)

    return done, _record


EXPECTED = [
    ".pi",
    ".pi/agent",
    ".pi/agent/themes",
    ".pi/agent/extensions",
    ".pi/agent/settings.json",
    ".pi/agent/themes/hal0.json",
    ".pi/agent/extensions/hal0-provider",
    ".pi/agent/extensions/hal0-provider/index.ts",
]


def _rels(plan: po.RepairPlan) -> list[str]:
    return [e.rel for e in plan.changes]


def test_the_plan_lists_every_root_owned_managed_entry(home: Path, as_root_left_it: None) -> None:
    plan = po.plan_repair(home, OWNER, OWNER)
    assert plan.refusals == []
    assert _rels(plan) == EXPECTED
    st = os.lstat(home / ".pi")
    assert plan.changes[0] == po.Entry(".pi", st.st_dev, st.st_ino)


def test_the_plan_leaves_out_what_hal0_does_not_manage(home: Path, as_root_left_it: None) -> None:
    agent = home / ".pi" / "agent"
    (agent / "mine.json").write_text("{}")
    (agent / "extensions" / "my-own").mkdir()
    (home / "notes.txt").write_text("x")
    plan = po.plan_repair(home, OWNER, OWNER)
    assert not any("mine" in c or "my-own" in c or "notes" in c for c in _rels(plan))


def test_apply_reowns_exactly_the_plan(home: Path, as_root_left_it: None) -> None:
    plan = po.plan_repair(home, OWNER, OWNER)
    done, record = _recorder()
    assert po.apply_repair(plan, fchown_entry=record) == EXPECTED  # type: ignore[arg-type]
    assert done == EXPECTED


def test_a_profile_its_owner_already_owns_needs_nothing(home: Path) -> None:
    """The state after a repair: run again, nothing to change."""
    plan = po.plan_repair(home, ME, os.getgid())
    assert plan.changes == [] and plan.refusals == [] and plan.links_left == []
    done, record = _recorder()
    assert po.apply_repair(plan, fchown_entry=record) == []  # type: ignore[arg-type]
    assert done == []


def test_the_home_must_be_owned_by_the_account_being_repaired(home: Path) -> None:
    with pytest.raises(OSError) as caught:
        po.plan_repair(home, OWNER, OWNER)
    assert caught.value.errno == errno.EPERM
    assert f"owned by uid {ME}, not uid {OWNER}" in str(caught.value)


# ── links ─────────────────────────────────────────────────────────────────────


def test_a_root_owned_link_is_left_as_it_is_and_never_entered(
    home: Path, tmp_path: Path, as_root_left_it: None
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_text("x")
    (home / ".pi" / "agent" / "mcp.json").symlink_to(outside / "secret")
    plan = po.plan_repair(home, OWNER, OWNER)
    assert plan.links_left == [".pi/agent/mcp.json"]
    assert not any("mcp.json" in c for c in _rels(plan))
    assert not any("secret" in c for c in _rels(plan))
    done, record = _recorder()
    po.apply_repair(plan, fchown_entry=record)  # type: ignore[arg-type]
    assert "mcp.json" not in " ".join(done)


def test_the_real_reown_never_takes_a_link(home: Path, tmp_path: Path) -> None:
    link = home / ".pi" / "agent" / "mcp.json"
    link.symlink_to(tmp_path)
    fd = os.open(link.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        s = po.Seen(fd, "mcp.json", ".pi/agent/mcp.json", os.lstat(link), ME)
        with pytest.raises(OSError) as caught:
            po._fchown_entry(s, ME, os.getgid())
    finally:
        os.close(fd)
    assert caught.value.errno == errno.EINVAL


def _root_owned(*names: str):  # type: ignore[no-untyped-def]
    """A ``_stat_at`` that reports uid 0 for the named entries."""
    real = po._stat_at

    def _stat_at(name: str, dir_fd: int) -> os.stat_result:
        st = real(name, dir_fd)
        if name not in names:
            return st
        fields = list(st)
        fields[4] = 0
        return os.stat_result(fields)

    return _stat_at


def test_a_root_owned_link_in_the_owners_directory_does_not_stop_an_install(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owner can replace it itself, and hal0's writes replace by rename."""
    (home / ".pi" / "agent" / "mcp.json").symlink_to(tmp_path)
    monkeypatch.setattr(po, "_stat_at", _root_owned("mcp.json"))
    assert po.foreign_entries(home, ME) == []


def test_a_root_owned_link_in_a_root_owned_directory_is_named(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (home / ".pi" / "agent" / "mcp.json").symlink_to(tmp_path)
    monkeypatch.setattr(po, "_stat_at", _root_owned("mcp.json", "agent"))
    assert po.foreign_entries(home, ME) == [".pi/agent", ".pi/agent/mcp.json"]


def test_hal0_replaces_a_tree_holding_a_link_and_leaves_the_target(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The extension tree's removal and redeploy succeed with a link in it,
    as they do for a root-owned link in a directory the owner owns: removing
    or renaming over a name needs only the directory."""
    from hal0.system import owner_fs

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("x")
    tree = home / ".pi" / "agent" / "extensions" / "hal0-provider"
    (tree / "node_modules").mkdir()
    (tree / "node_modules" / "bin").symlink_to(outside, target_is_directory=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(owner_fs, "is_root", lambda: False)
    driver_mod.PiDriver()._home_remove(tree)
    assert not tree.exists()
    assert (outside / "keep").read_text() == "x"


# ── a profile reached through a link ──────────────────────────────────────────


@pytest.fixture
def dotfiles(home: Path) -> Path:
    """``.pi/agent`` replaced by a link to a directory inside the home."""
    agent = home / ".pi" / "agent"
    target = home / "dotfiles" / "agent"
    target.parent.mkdir()
    agent.rename(target)
    agent.symlink_to(target, target_is_directory=True)
    return target


def test_detection_looks_behind_a_profile_link_inside_the_home(
    home: Path, dotfiles: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert po.foreign_entries(home, ME) == []
    monkeypatch.setattr(po, "_stat_at", _root_owned("settings.json"))
    assert po.foreign_entries(home, ME) == [".pi/agent/settings.json"]


def test_detection_names_a_profile_link_whose_target_is_not_the_owners(
    home: Path, dotfiles: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert po.foreign_entries(home, ME) == []
    # "." is how the walk stats the opened link target.
    monkeypatch.setattr(po, "_stat_at", _root_owned("."))
    assert po.foreign_entries(home, ME) == [".pi/agent"]


def test_a_linked_tree_root_is_not_followed_and_a_dangling_one_blocks_nothing(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The install removes the link itself and writes a real directory, so the
    owner can replace a link at a tree root, dangling or not (#4360 review)."""
    tree = home / ".pi" / "agent" / "extensions" / "hal0-provider"
    tree.rename(home / "gone")
    tree.symlink_to(home / "nowhere")
    assert po.foreign_entries(home, ME) == []
    tree.unlink()
    tree.symlink_to(home / "gone", target_is_directory=True)
    monkeypatch.setattr(po, "_stat_at", _root_owned("index.ts"))
    assert po.foreign_entries(home, ME) == []  # nothing behind the root is looked at


def test_detection_looks_behind_a_linked_directory_inside_a_tree_path(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ext = home / ".pi" / "agent" / "extensions"
    ext.rename(home / "ext")
    ext.symlink_to(home / "ext", target_is_directory=True)
    monkeypatch.setattr(po, "_stat_at", _root_owned("index.ts"))
    assert po.foreign_entries(home, ME) == [".pi/agent/extensions/hal0-provider/index.ts"]


def test_a_profile_link_behind_a_search_only_directory_is_followed(home: Path) -> None:
    """The climb back to the home needs search permission, not read."""
    agent = home / ".pi" / "agent"
    dotfiles = home / "dotfiles"
    dotfiles.mkdir()
    agent.rename(dotfiles / "agent")
    agent.symlink_to(dotfiles / "agent", target_is_directory=True)
    dotfiles.chmod(0o111)
    try:
        assert po.foreign_entries(home, ME) == []
    finally:
        dotfiles.chmod(0o755)


def test_a_directory_over_the_entry_budget_is_refused_before_it_is_all_read(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = home / ".pi" / "agent" / "extensions" / "hal0-provider"
    for i in range(200):
        (tree / f"f{i}").write_text("x")
    monkeypatch.setattr(po, "MAX_ENTRIES", 20)
    pulled: list[str] = []
    real = po.os.scandir

    class _Spy:
        def __init__(self, fd: int) -> None:
            self.inner = real(fd)

        def __enter__(self) -> _Spy:
            return self

        def __exit__(self, *exc: object) -> None:
            self.inner.close()

        def __iter__(self):  # type: ignore[no-untyped-def]
            for e in self.inner:
                pulled.append(e.name)
                yield e

    monkeypatch.setattr(po.os, "scandir", _Spy)

    def no_listdir(*a: object, **k: object) -> list[str]:
        raise AssertionError("a whole directory was read")

    monkeypatch.setattr(po.os, "listdir", no_listdir)
    with pytest.raises(po.ProfileWalkRefused):
        po.foreign_entries(home, ME)
    assert len(pulled) <= 21


def test_detection_looks_behind_a_linked_dot_pi(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (home / ".pi").rename(home / "dotpi")
    (home / ".pi").symlink_to(home / "dotpi", target_is_directory=True)
    monkeypatch.setattr(po, "_stat_at", _root_owned("mcp.json", "themes"))
    (home / "dotpi" / "agent" / "mcp.json").write_text("{}")
    assert po.foreign_entries(home, ME) == [".pi/agent/themes", ".pi/agent/mcp.json"]


def test_a_profile_link_leaving_the_home_is_named(home: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    (home / ".pi" / "agent").rename(outside)
    (home / ".pi" / "agent").symlink_to(outside, target_is_directory=True)
    assert po.foreign_entries(home, ME) == [".pi/agent"]


def test_a_profile_link_to_a_file_or_nowhere_is_named(home: Path) -> None:
    agent = home / ".pi" / "agent"
    (agent / "extensions").rename(home / "ext")
    (agent / "extensions").symlink_to(home / "nowhere")
    (agent / "themes").rename(home / "th")
    (agent / "themes").symlink_to(home / "ext" / "hal0-provider" / "index.ts")
    assert po.foreign_entries(home, ME) == [
        ".pi/agent/themes",
        ".pi/agent/extensions",
    ]


def test_a_profile_link_cycle_ends_in_a_name_not_a_hang(home: Path) -> None:
    agent = home / ".pi" / "agent"
    (home / "a").symlink_to(home / "b")
    (home / "b").symlink_to(home / "a")
    for name in ("themes", "extensions"):
        (agent / name).rename(home / f"moved-{name}")
    (agent / "themes").symlink_to(home / "a")
    (agent / "extensions").symlink_to(agent / "extensions")
    assert po.foreign_entries(home, ME) == [".pi/agent/themes", ".pi/agent/extensions"]


def test_the_repair_refuses_a_profile_behind_a_link_and_changes_nothing(
    home: Path, dotfiles: Path, as_root_left_it: None
) -> None:
    plan = po.plan_repair(home, OWNER, OWNER)
    assert [r for r in plan.refusals if r.startswith(".pi/agent: ")] == [
        f".pi/agent: {po.LINK_NOT_FOLLOWED}"
    ]
    done, record = _recorder()
    with pytest.raises(OSError) as caught:
        po.apply_repair(plan, fchown_entry=record)  # type: ignore[arg-type]
    assert caught.value.errno == errno.EPERM
    assert done == []
    assert not any("settings.json" in c for c in _rels(plan))


def test_the_repair_leaves_a_linked_tree_root_as_a_link(home: Path, as_root_left_it: None) -> None:
    tree = home / ".pi" / "agent" / "extensions" / "hindsight"
    (home / "dotfiles").mkdir()
    tree.symlink_to(home / "dotfiles", target_is_directory=True)
    plan = po.plan_repair(home, OWNER, OWNER)
    assert plan.refusals == []
    assert ".pi/agent/extensions/hindsight" in plan.links_left


def test_the_cli_says_why_it_refuses_a_linked_profile(
    cli: list[str], home: Path, dotfiles: Path
) -> None:
    result = CliRunner().invoke(ac.app, ["repair", "pi", "--user", "alice", "--yes"])
    assert result.exit_code == 1
    assert "nothing was changed" in result.output
    assert ".pi/agent: is a link to a directory; hal0 does not change owners" in result.output
    assert cli == []


@pytest.mark.parametrize("pw_dir", ["", "home/alice"])
def test_repair_refuses_an_account_home_that_is_not_absolute(
    cli: list[str], monkeypatch: pytest.MonkeyPatch, pw_dir: str
) -> None:
    alice = pwd.struct_passwd(("alice", "x", OWNER, OWNER, "", pw_dir, "/bin/sh"))
    monkeypatch.setattr(pwd, "getpwnam", lambda n: alice)
    result = CliRunner().invoke(ac.app, ["repair", "pi", "--user", "alice", "--yes"])
    assert result.exit_code == 1
    assert "no absolute home directory" in result.output
    assert cli == []


# ── refusals and bounds ───────────────────────────────────────────────────────


@pytest.mark.parametrize("kind", ["fifo", "hardlink"])
def test_a_fifo_or_a_hardlinked_file_is_refused(
    home: Path, tmp_path: Path, as_root_left_it: None, kind: str
) -> None:
    tree = home / ".pi" / "agent" / "extensions" / "hal0-provider"
    if kind == "fifo":
        os.mkfifo(tree / "odd")
        reason = "not a regular file, a directory or a link"
    else:
        os.link(tree / "index.ts", tmp_path / "second-name")
        reason = "a regular file with 2 links"
    plan = po.plan_repair(home, OWNER, OWNER)
    assert any(reason in r for r in plan.refusals), plan.refusals
    done, record = _recorder()
    with pytest.raises(OSError) as caught:
        po.apply_repair(plan, fchown_entry=record)  # type: ignore[arg-type]
    assert caught.value.errno == errno.EPERM
    assert done == []  # nothing is changed when anything is refused


def test_an_entry_owned_by_a_third_account_is_refused(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Owned by neither root (uid 0 here) nor the home's owner."""
    monkeypatch.setattr(po, "_ROOT_UID", 0)
    monkeypatch.setattr(po, "_open_home", lambda h, uid: os.open(h, os.O_RDONLY | os.O_DIRECTORY))
    plan = po.plan_repair(home, OWNER, OWNER)
    assert plan.changes == []
    assert f".pi: owned by uid {ME}, neither root nor the home's owner" in plan.refusals


def test_another_filesystem_inside_the_profile_is_refused_and_named(
    home: Path, as_root_left_it: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = po._stat_at

    def _stat_at(name: str, dir_fd: int) -> os.stat_result:
        st = real(name, dir_fd)
        if name != "hal0-provider":
            return st
        fields = list(st)
        fields[2] = st.st_dev + 1
        return os.stat_result(fields)

    monkeypatch.setattr(po, "_stat_at", _stat_at)
    plan = po.plan_repair(home, OWNER, OWNER)
    assert f".pi/agent/extensions/hal0-provider: {po.OTHER_FILESYSTEM}" in plan.refusals
    assert ".pi/agent/extensions/hal0-provider/index.ts" not in _rels(plan)
    monkeypatch.setattr(po, "_ROOT_UID", 0)
    assert ".pi/agent/extensions/hal0-provider" in po.foreign_entries(home, ME)


def test_a_directory_with_read_but_no_search_permission_is_named(home: Path) -> None:
    top = home / ".pi" / "agent" / "extensions" / "hal0-provider"
    top.chmod(0o444)
    try:
        found = po.foreign_entries(home, ME)
    finally:
        top.chmod(0o755)
    assert found == [".pi/agent/extensions/hal0-provider"]


def test_the_walk_is_bounded_in_depth(
    home: Path, as_root_left_it: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(po, "MAX_DEPTH", 8)
    deep = home / ".pi" / "agent" / "extensions" / "hal0-provider"
    for i in range(6):
        deep = deep / f"d{i}"
    deep.mkdir(parents=True)
    with pytest.raises(po.ProfileWalkRefused, match="deeper than 8 levels"):
        po.plan_repair(home, OWNER, OWNER)
    with pytest.raises(po.ProfileWalkRefused):
        po.foreign_entries(home, ME)


def test_a_deep_tree_is_walked_without_recursion(home: Path) -> None:
    """Deeper than Python's recursion limit would allow a recursive walk, and
    within the bound: no RecursionError."""
    import sys

    deep = home / ".pi" / "agent" / "extensions" / "hindsight"
    depth = po.MAX_DEPTH - 5
    deep = deep.joinpath(*(["d"] * depth))
    deep.mkdir(parents=True)
    old = sys.getrecursionlimit()
    sys.setrecursionlimit(max(150, depth + 120))
    try:
        assert po.foreign_entries(home, ME) == []
    finally:
        sys.setrecursionlimit(old)


def test_the_walk_is_bounded_in_entries(
    home: Path, as_root_left_it: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(po, "MAX_ENTRIES", 5)
    with pytest.raises(po.ProfileWalkRefused, match="more than 5 entries"):
        po.plan_repair(home, OWNER, OWNER)


# ── plan and apply ────────────────────────────────────────────────────────────


def test_a_file_that_appeared_after_the_listing_stops_the_apply(
    home: Path, as_root_left_it: None
) -> None:
    plan = po.plan_repair(home, OWNER, OWNER)
    (home / ".pi" / "agent" / "extensions" / "hal0-provider" / "late.ts").write_text("x")
    done, record = _recorder()
    with pytest.raises(po.RepairStopped) as caught:
        po.apply_repair(plan, fchown_entry=record)  # type: ignore[arg-type]
    assert "late.ts changed since the listing; nothing more was changed" in str(caught.value)
    assert "late.ts" not in " ".join(done)
    assert caught.value.done == done


def test_an_entry_replaced_after_the_listing_stops_the_apply(
    home: Path, as_root_left_it: None
) -> None:
    """Same path, another inode: not the entry the operator approved."""
    plan = po.plan_repair(home, OWNER, OWNER)
    settings = home / ".pi" / "agent" / "settings.json"
    # Written beside it and moved over it, so the new inode exists before the
    # old one is freed and cannot reuse its number.
    fresh = settings.with_name("settings.json.new")
    fresh.write_text("{}")
    os.replace(fresh, settings)
    done, record = _recorder()
    with pytest.raises(po.RepairStopped, match=r"settings\.json changed since the listing"):
        po.apply_repair(plan, fchown_entry=record)  # type: ignore[arg-type]
    assert ".pi/agent/settings.json" not in done


def test_a_walk_error_after_changes_reports_what_was_reowned(
    home: Path, as_root_left_it: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = po.plan_repair(home, OWNER, OWNER)
    done, record = _recorder()
    enter = po._Walk._enter

    def stop_on_extensions(self, dfd, name, st):
        if name == "extensions":
            raise OSError(errno.ESTALE, "extensions changed while it was looked at")
        return enter(self, dfd, name, st)

    monkeypatch.setattr(po._Walk, "_enter", stop_on_extensions)
    with pytest.raises(
        po.RepairStopped, match="extensions changed while it was looked at"
    ) as caught:
        po.apply_repair(plan, fchown_entry=record)  # type: ignore[arg-type]

    assert done
    assert caught.value.done == done


def test_an_entry_that_turned_bad_after_the_plan_stops_the_apply(
    home: Path, as_root_left_it: None
) -> None:
    plan = po.plan_repair(home, OWNER, OWNER)
    os.mkfifo(home / ".pi" / "agent" / "extensions" / "hal0-provider" / "late")
    done, record = _recorder()
    with pytest.raises(po.RepairStopped, match="late: not a regular file"):
        po.apply_repair(plan, fchown_entry=record)  # type: ignore[arg-type]
    assert "late" not in " ".join(done)


def test_a_file_swapped_after_it_was_seen_is_not_reowned(home: Path, as_root_left_it: None) -> None:
    path = home / ".pi" / "agent" / "settings.json"
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        s = po.Seen(fd, "settings.json", ".pi/agent/settings.json", os.lstat(path), ME)
        fresh = path.with_name("settings.json.new")
        fresh.write_text("{}")
        os.replace(fresh, path)  # a new inode under the same name, never a reused number
        with pytest.raises(OSError) as caught:
            po._fchown_entry(s, ME, os.getgid())
    finally:
        os.close(fd)
    assert caught.value.errno == errno.ESTALE


def test_the_real_reown_changes_a_file_on_its_descriptor(home: Path, as_root_left_it: None) -> None:
    path = home / ".pi" / "agent" / "settings.json"
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        s = po.Seen(fd, "settings.json", ".pi/agent/settings.json", os.lstat(path), ME)
        po._fchown_entry(s, ME, os.getgid())
    finally:
        os.close(fd)
    assert os.lstat(path).st_uid == ME


# ── the CLI ───────────────────────────────────────────────────────────────────


def _account(name: str, uid: int, home: Path) -> pwd.struct_passwd:
    return pwd.struct_passwd((name, "x", uid, uid, "", str(home), "/bin/sh"))


@pytest.fixture
def cli(home: Path, monkeypatch: pytest.MonkeyPatch, as_root_left_it: None) -> list[str]:
    """Root, an account 'alice' (uid OWNER) whose home is ``home``."""
    alice = _account("alice", OWNER, home)
    monkeypatch.setattr(ac.os, "geteuid", lambda: 0)
    monkeypatch.delenv("SUDO_UID", raising=False)
    monkeypatch.setattr(
        pwd, "getpwnam", lambda n: alice if n == "alice" else (_ for _ in ()).throw(KeyError(n))
    )
    monkeypatch.setattr(
        pwd, "getpwuid", lambda u: alice if u == OWNER else (_ for _ in ()).throw(KeyError(u))
    )
    monkeypatch.setattr(driver_mod.PiDriver, "marker_home", lambda self: None)
    done, record = _recorder()
    real = po.apply_repair
    monkeypatch.setattr(po, "apply_repair", lambda plan: real(plan, fchown_entry=record))  # type: ignore[arg-type]
    return done


def test_repair_needs_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ac.os, "geteuid", lambda: 1000)
    result = CliRunner().invoke(ac.app, ["repair", "pi"])
    assert result.exit_code == 1 and "run it as root" in result.output


def test_repair_is_for_pi_only() -> None:
    result = CliRunner().invoke(ac.app, ["repair", "hermes"])
    assert result.exit_code == 1 and "pi only" in result.output


def test_repair_without_an_account_refuses_to_guess(cli: list[str]) -> None:
    result = CliRunner().invoke(ac.app, ["repair", "pi", "--yes"])
    assert result.exit_code == 1 and "--user NAME" in result.output
    assert cli == []


def test_repair_takes_the_account_that_ran_sudo(
    cli: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SUDO_UID", str(OWNER))
    result = CliRunner().invoke(ac.app, ["repair", "pi", "--yes"])
    assert result.exit_code == 0, result.output
    assert cli == EXPECTED


@pytest.mark.parametrize("user", ["bob", "0"])
def test_repair_refuses_an_unknown_account_and_root(cli: list[str], user: str, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    if user == "0":
        monkeypatch.setattr(pwd, "getpwuid", lambda u: _account("root", 0, Path("/root")))
    result = CliRunner().invoke(ac.app, ["repair", "pi", "--user", user, "--yes"])
    assert result.exit_code == 1
    assert cli == []


def test_repair_lists_and_asks_and_a_no_changes_nothing(cli: list[str], home: Path) -> None:
    result = CliRunner().invoke(ac.app, ["repair", "pi", "--user", "alice"], input="n\n")
    assert result.exit_code == 1
    # One line, however long the home's path: nothing wraps.
    head = (
        f"pi's profile in {home}: these root-owned entries go to alice "
        f"(uid {OWNER}, gid {OWNER}):\n"
    )
    assert head in result.output
    for rel in EXPECTED:
        assert f"  {rel}\n" in result.output
    assert "Nothing was changed." in result.output
    assert cli == []


def test_repair_with_yes_reowns_and_names_each_change(cli: list[str]) -> None:
    result = CliRunner().invoke(ac.app, ["repair", "pi", "--user", str(OWNER), "--yes"])
    assert result.exit_code == 0, result.output
    assert "Re-own them?" not in result.output
    assert cli == EXPECTED
    for rel in EXPECTED:
        assert f"Re-owned {rel}\n" in result.output


def test_repair_that_stops_names_what_it_changed_first(
    cli: list[str], home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_plan = po.plan_repair

    def plan_then_add(h, uid, gid):  # type: ignore[no-untyped-def]
        plan = real_plan(h, uid, gid)
        (home / ".pi" / "agent" / "extensions" / "hal0-provider" / "late.ts").write_text("x")
        return plan

    monkeypatch.setattr(po, "plan_repair", plan_then_add)
    result = CliRunner().invoke(ac.app, ["repair", "pi", "--user", "alice", "--yes"])
    assert result.exit_code == 1
    assert "Re-owned .pi\n" in result.output
    assert "late.ts changed since the listing; nothing more was changed" in result.output


def test_repair_refuses_and_names_what_it_will_not_touch(cli: list[str], home: Path) -> None:
    os.mkfifo(home / ".pi" / "agent" / "extensions" / "hal0-provider" / "odd")
    result = CliRunner().invoke(ac.app, ["repair", "pi", "--user", "alice", "--yes"])
    assert result.exit_code == 1
    assert "nothing was changed" in result.output
    assert "  .pi/agent/extensions/hal0-provider/odd: not a regular file" in result.output
    assert cli == []


def test_repair_lists_root_owned_links_as_left(cli: list[str], home: Path, tmp_path: Path) -> None:
    (home / ".pi" / "agent" / "mcp.json").symlink_to(tmp_path)
    result = CliRunner().invoke(ac.app, ["repair", "pi", "--user", "alice", "--yes"])
    assert result.exit_code == 0, result.output
    assert "left as they are:\n  .pi/agent/mcp.json\n" in result.output
    assert ".pi/agent/mcp.json" not in cli


def test_repair_with_nothing_root_owned_says_so(
    cli: list[str], home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    me = _account("me", ME, home)
    monkeypatch.setattr(pwd, "getpwnam", lambda n: me)
    result = CliRunner().invoke(ac.app, ["repair", "pi", "--user", "me", "--yes"])
    assert result.exit_code == 0, result.output
    assert "nothing to repair" in result.output
    assert cli == []


def test_a_marker_naming_another_home_is_shown_on_one_line_and_not_used(
    cli: list[str], home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hostile = "/elsewhere\nError: forged \x1b[31mred"
    monkeypatch.setattr(driver_mod.PiDriver, "marker_home", lambda self: hostile)
    result = CliRunner().invoke(ac.app, ["repair", "pi", "--user", "alice", "--yes"])
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert not any(line.startswith("Error: forged") for line in lines)
    assert "\x1b" not in result.output
    [note] = [line for line in lines if "marker names another home" in line]
    assert "/elsewhere ⏎ Error: forged" in note and f"Repairing {home}." in note
    assert cli == EXPECTED  # alice's home, not the marker's


def test_a_deep_profile_ends_the_repair_with_an_error_line(
    cli: list[str], home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(po, "MAX_DEPTH", 6)
    (home / ".pi" / "agent" / "extensions" / "hal0-provider" / "a" / "b" / "c").mkdir(parents=True)
    result = CliRunner().invoke(ac.app, ["repair", "pi", "--user", "alice", "--yes"])
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "deeper than 6 levels" in result.output
    assert cli == []


# ── the marker and the status fallback ────────────────────────────────────────


def test_marker_home_is_what_the_marker_says_or_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "self"))
    drv = driver_mod.PiDriver()
    assert drv.marker_home() is None
    marker = drv._profile_marker_path()
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"home": "/x"}))
    assert drv.marker_home() == "/x"
    marker.write_text(json.dumps({"home": 3}))
    assert drv.marker_home() is None
    marker.write_bytes(b'{"home": "\xff\xfe"}')
    assert drv.marker_home() is None


def test_status_is_installed_when_the_profiled_home_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The daemon's view: marker and binary, the home not readable."""
    monkeypatch.setenv("HOME", str(tmp_path / "self"))
    monkeypatch.setattr(driver_mod, "_pi_binary_on_path", lambda: True)
    closed = tmp_path / "closed"
    closed.mkdir()
    drv = driver_mod.PiDriver()
    marker = drv._profile_marker_path()
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"home": str(closed)}))
    closed.chmod(0)
    try:
        assert drv.status() == "installed"
    finally:
        closed.chmod(0o755)


# ── after the read of 8ac272cd1 ──────────────────────────────────────────────


def test_a_stop_inside_the_reown_still_names_what_was_changed(
    cli: list[str], home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """settings.json is replaced by a new inode at the moment it is re-owned,
    after earlier entries were changed: those are printed, then the stop."""
    settings = home / ".pi" / "agent" / "settings.json"
    changed: list[str] = []

    def reown(s: po.Seen, uid: int, gid: int) -> None:
        if s.rel == ".pi/agent/settings.json":
            # Written beside it and moved over it, so the new inode exists before
            # the old one is freed: unlink-then-write can get the same number back.
            fresh = settings.with_name("settings.json.new")
            fresh.write_text("{}")
            os.replace(fresh, settings)
            po._fchown_entry(s, ME, os.getgid())  # sees the new inode: ESTALE
        changed.append(s.rel)

    monkeypatch.setattr(po, "apply_repair", lambda plan: _REAL_APPLY(plan, fchown_entry=reown))
    result = CliRunner().invoke(ac.app, ["repair", "pi", "--user", "alice", "--yes"])
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    out = result.output
    assert changed  # earlier entries were changed before the stop
    for rel in changed:
        assert f"Re-owned {rel}\n" in out
    assert ".pi/agent/settings.json" not in changed
    assert "settings.json: " in out and "nothing more was changed" in out
    assert out.index("Re-owned .pi\n") < out.index("pi repair stopped")


def test_a_file_from_another_filesystem_is_refused_and_named(
    home: Path, as_root_left_it: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = po._stat_at

    def _stat_at(name: str, dir_fd: int) -> os.stat_result:
        st = real(name, dir_fd)
        if name != "settings.json":
            return st
        fields = list(st)
        fields[2] = st.st_dev + 1
        return os.stat_result(fields)

    monkeypatch.setattr(po, "_stat_at", _stat_at)
    plan = po.plan_repair(home, OWNER, OWNER)
    assert f".pi/agent/settings.json: {po.OTHER_FILESYSTEM}" in plan.refusals
    assert ".pi/agent/settings.json" in po.foreign_entries(home, ME)


@pytest.mark.parametrize("user", ["\uff11\uff12", "\u0661", "9" * 40])
def test_a_user_that_is_not_an_ascii_uid_or_a_known_name_is_refused(
    cli: list[str], user: str
) -> None:
    result = CliRunner().invoke(ac.app, ["repair", "pi", "--user", user, "--yes"])
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "no account" in result.output
    assert cli == []
