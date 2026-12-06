"""#1689 — self-update never refreshed the privileged sudo wrappers.

``install.sh`` was the ONLY installer of ``${LIB_DIR}/bin/hal0-*``. Self-update
swapped the ``current`` symlink and re-pipped the venv but never touched the
wrappers, so a box upgraded exclusively through ``hal0 update`` kept running
every new hal0 release against whatever wrapper its last ``install.sh`` run
left behind — any seam verb added since (``stop-agent``/#453, the
``svc-<verb>`` family/#1590, ``write-hindsight-dropin``/#1641) was rejected
with ``hal0-systemctl: bad cmd: <verb>`` on such a box.

These tests pin :func:`hal0.updater.updater.refresh_privileged_wrappers`:
privileged-side only (a no-op unless euid 0), best-effort per seam, and the
sudoers drop-in reinstalled only on genuine content change and only after an
independent ``visudo -cf`` pass.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest

from hal0.updater.updater import refresh_privileged_wrappers


class FakeRun:
    """Recording stand-in for ``subprocess.run`` — never touches the real OS."""

    def __init__(self, *, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.calls: list[list[str]] = []
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        if kwargs.get("check") and self.returncode != 0:
            raise subprocess.CalledProcessError(self.returncode, argv, stderr=self.stderr)
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, self.stderr)


def _release_tree(tmp_path: Path, *, seams: tuple[str, ...], with_sudoers: bool = False) -> Path:
    target = tmp_path / "hal0-1.0.0"
    wrappers = target / "installer" / "wrappers"
    wrappers.mkdir(parents=True)
    for name in seams:
        (wrappers / name).write_text(f"#!/bin/sh\n# {name} v2\n", encoding="utf-8")
    if with_sudoers:
        sudoers = target / "packaging" / "sudoers"
        sudoers.mkdir(parents=True)
        for name in seams:
            (sudoers / name).write_text(
                f"hal0 ALL=(root) NOPASSWD: /usr/lib/hal0/bin/{name}\n", encoding="utf-8"
            )
    return target


@pytest.fixture
def seam_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Redirect the wrapper/sudoers destinations to a throwaway tree.

    ``refresh_privileged_wrappers`` locally imports ``SEAM_BIN_DIR`` /
    ``SUDOERS_DIR`` on every call, so patching the module attributes here is
    picked up fresh each time — no need to patch a cached binding.
    """
    bin_dir = tmp_path / "usr-lib-hal0-bin"
    sudoers_dir = tmp_path / "etc-sudoers.d"
    monkeypatch.setattr("hal0.system.seam_check.SEAM_BIN_DIR", bin_dir)
    monkeypatch.setattr("hal0.system.seam_check.SUDOERS_DIR", sudoers_dir)
    return bin_dir, sudoers_dir


def test_noop_when_not_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seam_dirs: tuple[Path, Path]
) -> None:
    """The unprivileged daemon must never write the wrapper tree itself."""
    monkeypatch.setattr("hal0.updater.updater.os.geteuid", lambda: 1000)
    fake_run = FakeRun()
    monkeypatch.setattr("hal0.updater.updater.subprocess.run", fake_run)
    target = _release_tree(tmp_path, seams=("hal0-systemctl",))

    result = refresh_privileged_wrappers(target)

    assert result == {"refreshed": [], "sudoers_refreshed": [], "errors": {}}
    assert fake_run.calls == []


def test_root_refreshes_every_wrapper_present_in_the_release_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seam_dirs: tuple[Path, Path]
) -> None:
    monkeypatch.setattr("hal0.updater.updater.os.geteuid", lambda: 0)
    fake_run = FakeRun()
    monkeypatch.setattr("hal0.updater.updater.subprocess.run", fake_run)
    target = _release_tree(
        tmp_path,
        seams=(
            "hal0-systemctl",
            "hal0-update",
            "hal0-agentenv",
            "hal0-benchctl",
            "hal0-podman-ro",
            "hal0-podman-rw",
            "hal0-flmctl",
        ),
    )

    result = refresh_privileged_wrappers(target, job_id="job-1")

    assert set(result["refreshed"]) == {
        "hal0-systemctl",
        "hal0-update",
        "hal0-agentenv",
        "hal0-benchctl",
        "hal0-podman-ro",
        "hal0-podman-rw",
        "hal0-flmctl",
    }
    assert result["errors"] == {}
    install_calls = [c for c in fake_run.calls if c[0] == "install"]
    assert len(install_calls) == 7
    for call in install_calls:
        assert call[:3] == ["install", "-m", "0755"]
        assert "-o" in call and "root" in call
        assert "-g" in call and "root" in call


def test_skips_a_seam_missing_from_the_release_tree_without_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seam_dirs: tuple[Path, Path]
) -> None:
    """A release tree that only ships some wrapper sources (or none at all,
    e.g. a stripped-down channel) must not fail the activate over it."""
    monkeypatch.setattr("hal0.updater.updater.os.geteuid", lambda: 0)
    fake_run = FakeRun()
    monkeypatch.setattr("hal0.updater.updater.subprocess.run", fake_run)
    target = _release_tree(tmp_path, seams=("hal0-systemctl",))

    result = refresh_privileged_wrappers(target)

    assert result["refreshed"] == ["hal0-systemctl"]
    assert result["errors"] == {}


def test_install_failure_is_recorded_not_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seam_dirs: tuple[Path, Path]
) -> None:
    """A wrapper refresh failure must be fail-soft — the OLD wrapper stays in
    place, same degradation class as before this fix, never a new one; it
    must not tear down an otherwise-successful activate."""
    monkeypatch.setattr("hal0.updater.updater.os.geteuid", lambda: 0)
    fake_run = FakeRun(returncode=1, stderr="install: permission denied")
    monkeypatch.setattr("hal0.updater.updater.subprocess.run", fake_run)
    target = _release_tree(tmp_path, seams=("hal0-systemctl",))

    result = refresh_privileged_wrappers(target)

    assert result["refreshed"] == []
    assert "hal0-systemctl" in result["errors"]
    assert "permission denied" in result["errors"]["hal0-systemctl"]


def test_sudoers_dropin_reinstalled_only_on_content_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seam_dirs: tuple[Path, Path]
) -> None:
    _bin_dir, sudoers_dir = seam_dirs
    sudoers_dir.mkdir(parents=True)
    monkeypatch.setattr("hal0.updater.updater.os.geteuid", lambda: 0)
    fake_run = FakeRun()  # visudo -cf and install both "succeed"
    monkeypatch.setattr("hal0.updater.updater.subprocess.run", fake_run)
    target = _release_tree(tmp_path, seams=("hal0-systemctl",), with_sudoers=True)

    # Already-identical on-disk drop-in — visudo/install must not run for it.
    (sudoers_dir / "hal0-systemctl").write_text(
        (target / "packaging" / "sudoers" / "hal0-systemctl").read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    result = refresh_privileged_wrappers(target)

    assert result["sudoers_refreshed"] == []
    assert not any(c[0] == "visudo" for c in fake_run.calls)


def test_sudoers_dropin_reinstalled_when_content_differs_and_validates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seam_dirs: tuple[Path, Path]
) -> None:
    _bin_dir, sudoers_dir = seam_dirs
    sudoers_dir.mkdir(parents=True)
    monkeypatch.setattr("hal0.updater.updater.os.geteuid", lambda: 0)
    fake_run = FakeRun()
    monkeypatch.setattr("hal0.updater.updater.subprocess.run", fake_run)
    target = _release_tree(tmp_path, seams=("hal0-systemctl",), with_sudoers=True)
    (sudoers_dir / "hal0-systemctl").write_text("stale old grant\n", encoding="utf-8")

    result = refresh_privileged_wrappers(target)

    assert result["sudoers_refreshed"] == ["hal0-systemctl"]
    assert any(c[0] == "visudo" and c[1] == "-cf" for c in fake_run.calls)
    install_sudoers_calls = [c for c in fake_run.calls if c[0] == "install" and c[2] == "0440"]
    assert len(install_sudoers_calls) == 1


def test_sudoers_dropin_never_installed_when_visudo_rejects_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seam_dirs: tuple[Path, Path]
) -> None:
    """A malformed drop-in must never reach /etc/sudoers.d, corrupted
    release tree or not — visudo -cf is checked BEFORE install runs."""
    _bin_dir, sudoers_dir = seam_dirs
    sudoers_dir.mkdir(parents=True)
    monkeypatch.setattr("hal0.updater.updater.os.geteuid", lambda: 0)

    def selective_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[0] == "visudo":
            return subprocess.CompletedProcess(argv, 1, "", "syntax error near line 1")
        return subprocess.CompletedProcess(argv, 0, "", "")

    calls: list[list[str]] = []

    def recording_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        return selective_run(argv, **kwargs)

    monkeypatch.setattr("hal0.updater.updater.subprocess.run", recording_run)
    target = _release_tree(tmp_path, seams=("hal0-systemctl",), with_sudoers=True)
    (sudoers_dir / "hal0-systemctl").write_text("stale old grant\n", encoding="utf-8")

    result = refresh_privileged_wrappers(target)

    assert result["sudoers_refreshed"] == []
    assert any(c[0] == "visudo" for c in calls)
    assert not any(c[0] == "install" and "0440" in c for c in calls)


# ── #4003 (ADR-0067): the memory engine's start gate and its fixed drop-in ──

_GATE = "hal0-hs-start-gate"
_GATE_DROPIN = "zzzz-hal0-offline-gate.conf"
_TMPFILES = "hal0-hindsight.conf"


def _ship_gate(
    target: Path, *, gate: bool = True, dropin: bool = True, tmpfiles: bool = True
) -> None:
    if gate:
        (target / "installer" / "wrappers" / _GATE).write_text("#!gate v2\n", encoding="utf-8")
    if dropin:
        d = target / "installer" / "systemd" / "hindsight-api.service.d"
        d.mkdir(parents=True, exist_ok=True)
        (d / _GATE_DROPIN).write_text("[Service]\n# v2\n", encoding="utf-8")
    if tmpfiles:
        t = target / "installer" / "tmpfiles.d"
        t.mkdir(parents=True, exist_ok=True)
        (t / _TMPFILES).write_text("d /run/hal0-hindsight 0755 root root -\n", encoding="utf-8")


@pytest.fixture
def unit_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The unit directory under tmp_path, on a box whose systemd is 259.

    The tmpfiles directory and the runtime directory are under tmp_path too;
    this test's own uid stands in for the one the runtime directory must have
    (root), so a directory it makes counts as root's.
    """
    path = tmp_path / "etc-systemd-system"
    monkeypatch.setattr("hal0.updater.updater.SYSTEMD_UNIT_DIR", path)
    monkeypatch.setattr("hal0.updater.updater.OFFLINE_TMPFILES_DIR", tmp_path / "etc-tmpfiles.d")
    monkeypatch.setattr("hal0.updater.updater.OFFLINE_RUNTIME_DIR", tmp_path / "run-hal0-hindsight")
    tool = tmp_path / "usr-bin" / "systemd-tmpfiles"
    tool.parent.mkdir()
    tool.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr("hal0.updater.updater.OFFLINE_TMPFILES_BINARIES", (str(tool),))
    monkeypatch.setattr("hal0.memory.offline_start.systemd_version", lambda: 259)
    return path


@pytest.mark.parametrize("version", [253, None], ids=["253", "unreadable"])
def test_below_systemd_254_the_gate_goes_in_but_the_drop_in_does_not(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    seam_dirs: tuple[Path, Path],
    unit_dir: Path,
    version: int | None,
) -> None:
    monkeypatch.setattr("hal0.updater.updater.os.geteuid", lambda: 0)
    monkeypatch.setattr("hal0.memory.offline_start.systemd_version", lambda: version)
    fake_run = FakeRun()
    monkeypatch.setattr("hal0.updater.updater.subprocess.run", fake_run)
    target = _release_tree(tmp_path, seams=())
    _ship_gate(target)

    result = refresh_privileged_wrappers(target)

    assert result["offline_gate"] == "needs_systemd_254"
    assert (seam_dirs[0] / _GATE).is_file()
    assert not (unit_dir / "hindsight-api.service.d" / _GATE_DROPIN).exists()
    assert ["systemctl", "daemon-reload"] not in fake_run.calls


def test_below_systemd_254_an_earlier_drop_in_is_removed_with_a_reload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    seam_dirs: tuple[Path, Path],
    unit_dir: Path,
) -> None:
    monkeypatch.setattr("hal0.updater.updater.os.geteuid", lambda: 0)
    monkeypatch.setattr("hal0.memory.offline_start.systemd_version", lambda: 252)
    fake_run = FakeRun()
    monkeypatch.setattr("hal0.updater.updater.subprocess.run", fake_run)
    target = _release_tree(tmp_path, seams=())
    _ship_gate(target)
    old = unit_dir / "hindsight-api.service.d" / _GATE_DROPIN
    old.parent.mkdir(parents=True)
    old.write_text("[Service]\n# v1\n", encoding="utf-8")

    assert refresh_privileged_wrappers(target)["offline_gate"] == "needs_systemd_254"
    assert not old.exists()
    assert ["systemctl", "daemon-reload"] in fake_run.calls


def test_at_systemd_254_the_drop_in_is_written(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    seam_dirs: tuple[Path, Path],
    unit_dir: Path,
) -> None:
    monkeypatch.setattr("hal0.updater.updater.os.geteuid", lambda: 0)
    monkeypatch.setattr("hal0.memory.offline_start.systemd_version", lambda: 254)
    monkeypatch.setattr("hal0.updater.updater.subprocess.run", FakeRun())
    target = _release_tree(tmp_path, seams=())
    _ship_gate(target)
    assert refresh_privileged_wrappers(target)["offline_gate"] == "refreshed"
    assert (unit_dir / "hindsight-api.service.d" / _GATE_DROPIN).is_file()


def test_doctor_wrappers_fix_runs_the_same_refresh_gate_first(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    seam_dirs: tuple[Path, Path],
    unit_dir: Path,
) -> None:
    """`sudo hal0 doctor wrappers --fix` is the command that turns offline start on now."""
    from typer.testing import CliRunner

    from hal0.cli import doctor_commands
    from hal0.updater import updater

    monkeypatch.setattr("hal0.updater.updater.os.geteuid", lambda: 0)
    monkeypatch.setattr("hal0.cli.doctor_commands.os.geteuid", lambda: 0)
    monkeypatch.setattr("hal0.updater.updater.subprocess.run", FakeRun())
    target = _release_tree(tmp_path, seams=())
    _ship_gate(target)
    monkeypatch.setattr(updater, "_editable_install_path", lambda: str(target))
    # The PATH links are refused from a venv that is not the installed one.
    monkeypatch.setattr(updater, "refresh_path_links", lambda *_a, **_k: {})
    calls: list[Path] = []
    real = updater._refresh_offline_gate

    def spy(tree: Path, *a: Any, **k: Any) -> str:
        calls.append(tree)
        return real(tree, *a, **k)

    monkeypatch.setattr(updater, "_refresh_offline_gate", spy)
    order: list[str] = []
    real_install = updater._install_root_file

    def recording(src: Path, dest: Path, mode: int) -> bool:
        order.append(dest.name)
        return real_install(src, dest, mode)

    monkeypatch.setattr(updater, "_install_root_file", recording)

    out = CliRunner().invoke(doctor_commands.app, ["wrappers", "--fix"])

    assert out.exit_code == 0, out.output
    assert calls == [target], "the update step's own function, not a copy"
    assert order == [_GATE, _TMPFILES, _GATE_DROPIN]
    assert (seam_dirs[0] / _GATE).is_file()
    assert (unit_dir / "hindsight-api.service.d" / _GATE_DROPIN).is_file()
    assert "start gate" in out.output


# ── the update's end summary names the command that turns it on ────────────


def _unit_installed(unit_dir: Path) -> None:
    unit_dir.mkdir(parents=True, exist_ok=True)
    (unit_dir / "hindsight-api.service").write_text("[Service]\n", encoding="utf-8")


def test_an_update_that_did_not_set_up_offline_start_says_how(
    monkeypatch: pytest.MonkeyPatch, seam_dirs: tuple[Path, Path], unit_dir: Path
) -> None:
    from hal0.updater import updater

    monkeypatch.setattr(updater, "_is_editable_install", lambda: False)
    _unit_installed(unit_dir)
    assert updater.note_offline_start(job_id="j") == "updater.offline_start_not_set_up"


def test_below_systemd_254_the_update_says_so(
    monkeypatch: pytest.MonkeyPatch, seam_dirs: tuple[Path, Path], unit_dir: Path
) -> None:
    from hal0.updater import updater

    monkeypatch.setattr(updater, "_is_editable_install", lambda: False)
    monkeypatch.setattr("hal0.memory.offline_start.systemd_version", lambda: 249)
    _unit_installed(unit_dir)
    assert updater.note_offline_start(job_id="j") == "updater.offline_start_needs_systemd_254"


def test_no_note_when_set_up_or_no_engine_or_dev(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    seam_dirs: tuple[Path, Path],
    unit_dir: Path,
) -> None:
    from hal0.updater import updater

    monkeypatch.setattr(updater, "_is_editable_install", lambda: False)
    assert updater.note_offline_start(job_id="j") is None  # no engine unit
    _unit_installed(unit_dir)
    seam_dirs[0].mkdir(parents=True)
    (seam_dirs[0] / _GATE).write_text("x", encoding="utf-8")
    (unit_dir / "hindsight-api.service.d").mkdir()
    (unit_dir / "hindsight-api.service.d" / _GATE_DROPIN).write_text("x", encoding="utf-8")
    assert updater.note_offline_start(job_id="j") is None  # set up
    (seam_dirs[0] / _GATE).unlink()
    monkeypatch.setattr(updater, "_is_editable_install", lambda: True)
    assert updater.note_offline_start(job_id="j") is None  # a dev checkout


def test_a_later_updates_summary_can_carry_the_notes_with_the_command() -> None:
    """Both halves, as this tree has them: the incoming release logs the note
    (``run_post_activation_migrations`` calls ``note_offline_start``) and the
    outgoing release's end summary scans the child's stderr for the events in
    ``_NON_FATAL_MIGRATION_FAILURE_EVENTS`` and names the command.

    That scan list is the outgoing release's. On the first update from a
    release without this code it has no such entry, so that update's summary
    cannot show the note: only the journal records it, and
    ``hal0 memory status`` names the command afterwards. Updates from a release
    that has this code show it in the summary.
    """
    import inspect

    from hal0.cli import update_commands
    from hal0.updater import updater

    for event in ("updater.offline_start_not_set_up", "updater.offline_start_needs_systemd_254"):
        assert event in updater._NON_FATAL_MIGRATION_FAILURE_EVENTS
    labels = update_commands._MIGRATION_PASS_LABELS
    assert "sudo hal0 doctor wrappers --fix" in labels["updater.offline_start_not_set_up"]
    assert "systemd 254" in labels["updater.offline_start_needs_systemd_254"]
    source = inspect.getsource(updater.run_post_activation_migrations)
    assert "note_offline_start(job_id=job_id)" in source


def test_the_gate_then_its_drop_in_are_written_and_systemd_reloaded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    seam_dirs: tuple[Path, Path],
    unit_dir: Path,
) -> None:
    from hal0.updater import updater

    monkeypatch.setattr("hal0.updater.updater.os.geteuid", lambda: 0)
    fake_run = FakeRun()
    monkeypatch.setattr("hal0.updater.updater.subprocess.run", fake_run)
    events: list[str] = []
    real_replace = os.replace

    def recording_replace(src: Any, dst: Any, *a: Any, **k: Any) -> None:
        events.append(f"rename {Path(dst).name} (from {Path(src).name})")
        real_replace(src, dst, *a, **k)

    monkeypatch.setattr(updater.os, "replace", recording_replace)
    target = _release_tree(tmp_path, seams=())
    _ship_gate(target)
    bin_dir, _ = seam_dirs

    result = refresh_privileged_wrappers(target)

    assert result["offline_gate"] == "refreshed"
    gate = bin_dir / _GATE
    dropin = unit_dir / "hindsight-api.service.d" / _GATE_DROPIN
    assert gate.read_text(encoding="utf-8") == "#!gate v2\n"
    assert stat.S_IMODE(gate.stat().st_mode) == 0o755
    assert dropin.read_text(encoding="utf-8") == "[Service]\n# v2\n"
    assert stat.S_IMODE(dropin.stat().st_mode) == 0o644
    assert events == [
        f"rename {_GATE} (from .{_GATE}.hal0-new)",
        f"rename {_TMPFILES} (from .{_TMPFILES}.hal0-new)",
        f"rename {_GATE_DROPIN} (from .{_GATE_DROPIN}.hal0-new)",
    ], "gate, then root's runtime directory file, then the drop-in; each by rename"
    assert ["systemctl", "daemon-reload"] in fake_run.calls
    assert sorted(os.listdir(bin_dir)) == [_GATE]
    assert sorted(os.listdir(dropin.parent)) == [_GATE_DROPIN]


def test_unchanged_files_are_not_rewritten_and_need_no_reload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    seam_dirs: tuple[Path, Path],
    unit_dir: Path,
) -> None:
    monkeypatch.setattr("hal0.updater.updater.os.geteuid", lambda: 0)
    fake_run = FakeRun()
    monkeypatch.setattr("hal0.updater.updater.subprocess.run", fake_run)
    target = _release_tree(tmp_path, seams=())
    _ship_gate(target)
    assert refresh_privileged_wrappers(target)["offline_gate"] == "refreshed"
    fake_run.calls.clear()

    assert refresh_privileged_wrappers(target)["offline_gate"] == "unchanged"
    assert ["systemctl", "daemon-reload"] not in fake_run.calls


@pytest.mark.parametrize(
    ("gate", "dropin"),
    [(False, False), (False, True), (True, False)],
    ids=["none", "no-gate", "no-dropin"],
)
def test_a_release_without_both_files_skips_them(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    seam_dirs: tuple[Path, Path],
    unit_dir: Path,
    gate: bool,
    dropin: bool,
) -> None:
    monkeypatch.setattr("hal0.updater.updater.os.geteuid", lambda: 0)
    fake_run = FakeRun()
    monkeypatch.setattr("hal0.updater.updater.subprocess.run", fake_run)
    target = _release_tree(tmp_path, seams=())
    _ship_gate(target, gate=gate, dropin=dropin)

    result = refresh_privileged_wrappers(target)

    assert result["offline_gate"] == "skipped"
    assert not (seam_dirs[0] / _GATE).exists()
    assert not (unit_dir / "hindsight-api.service.d" / _GATE_DROPIN).exists()
    assert fake_run.calls == []


def test_a_failed_gate_write_never_writes_the_drop_in(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    seam_dirs: tuple[Path, Path],
    unit_dir: Path,
) -> None:
    """The drop-in must never name a gate that is not there."""
    monkeypatch.setattr("hal0.updater.updater.os.geteuid", lambda: 0)
    fake_run = FakeRun()
    monkeypatch.setattr("hal0.updater.updater.subprocess.run", fake_run)
    target = _release_tree(tmp_path, seams=())
    _ship_gate(target)
    bin_dir, _ = seam_dirs
    bin_dir.parent.mkdir(parents=True, exist_ok=True)
    bin_dir.write_text("not a directory", encoding="utf-8")

    result = refresh_privileged_wrappers(target)

    assert result["offline_gate"] == "failed"
    assert _GATE in result["errors"]
    assert not (unit_dir / "hindsight-api.service.d" / _GATE_DROPIN).exists()
    assert ["systemctl", "daemon-reload"] not in fake_run.calls


def test_the_gate_refresh_does_not_follow_a_planted_temp_link(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    seam_dirs: tuple[Path, Path],
    unit_dir: Path,
) -> None:
    monkeypatch.setattr("hal0.updater.updater.os.geteuid", lambda: 0)
    monkeypatch.setattr("hal0.updater.updater.subprocess.run", FakeRun())
    target = _release_tree(tmp_path, seams=())
    _ship_gate(target)
    bin_dir, _ = seam_dirs
    bin_dir.mkdir(parents=True)
    victim = tmp_path / "victim"
    victim.write_text("keep\n", encoding="utf-8")
    (bin_dir / f".{_GATE}.hal0-new").symlink_to(victim)

    assert refresh_privileged_wrappers(target)["offline_gate"] == "refreshed"
    assert victim.read_text(encoding="utf-8") == "keep\n"
    assert (bin_dir / _GATE).read_text(encoding="utf-8") == "#!gate v2\n"


def test_the_gate_refresh_is_root_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    seam_dirs: tuple[Path, Path],
    unit_dir: Path,
) -> None:
    monkeypatch.setattr("hal0.updater.updater.os.geteuid", lambda: 1000)
    target = _release_tree(tmp_path, seams=())
    _ship_gate(target)
    refresh_privileged_wrappers(target)
    assert not (seam_dirs[0] / _GATE).exists()
    assert not unit_dir.exists()


def test_the_real_release_tree_ships_both_files() -> None:
    repo = Path(__file__).resolve().parents[2]
    assert (repo / "installer" / "wrappers" / _GATE).is_file()
    assert (repo / "installer" / "systemd" / "hindsight-api.service.d" / _GATE_DROPIN).is_file()
    assert (repo / "installer" / "tmpfiles.d" / _TMPFILES).is_file()


# ── root's runtime directory (the tmpfiles file, then systemd-tmpfiles --create) ──


def _refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: Any, **ship: bool
) -> dict[str, Any]:
    monkeypatch.setattr("hal0.updater.updater.os.geteuid", lambda: 0)
    monkeypatch.setattr("hal0.updater.updater.subprocess.run", fake)
    target = _release_tree(tmp_path, seams=())
    _ship_gate(target, **ship)
    return refresh_privileged_wrappers(target)


def test_the_tmpfiles_file_is_written_and_applied_before_the_drop_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seam_dirs: tuple[Path, Path], unit_dir: Path
) -> None:
    from hal0.updater import updater

    order: list[str] = []
    fake = FakeRun()

    def recording(argv: list[str], **kw: Any) -> Any:
        order.append(" ".join(argv[:2]))
        return fake(argv, **kw)

    def recording_replace(src: Any, dst: Any, *a: Any, **k: Any) -> None:
        order.append(Path(dst).name)
        os.rename(src, dst)

    monkeypatch.setattr(updater.os, "replace", recording_replace)
    result = _refresh(tmp_path, monkeypatch, recording)
    conf = tmp_path / "etc-tmpfiles.d" / _TMPFILES
    assert result["offline_gate"] == "refreshed"
    assert conf.read_text(encoding="utf-8") == "d /run/hal0-hindsight 0755 root root -\n"
    assert stat.S_IMODE(conf.stat().st_mode) == 0o644
    binary = str(tmp_path / "usr-bin" / "systemd-tmpfiles")
    names = (_TMPFILES, f"{binary} --create", _GATE_DROPIN)
    at = {name: order.index(name) for name in names}
    assert at[_TMPFILES] < at[f"{binary} --create"] < at[_GATE_DROPIN]
    assert [binary, "--create", str(conf)] in fake.calls


def test_a_failing_tmpfiles_leaves_the_drop_in_unwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seam_dirs: tuple[Path, Path], unit_dir: Path
) -> None:
    def fake(argv: list[str], **kw: Any) -> Any:
        rc = 1 if Path(argv[0]).name == "systemd-tmpfiles" else 0
        return subprocess.CompletedProcess(argv, rc, b"", b"nope")

    result = _refresh(tmp_path, monkeypatch, fake)
    assert result["offline_gate"] == "failed"
    assert not (unit_dir / "hindsight-api.service.d" / _GATE_DROPIN).exists()
    assert "systemd-tmpfiles" in result["errors"][_TMPFILES]


def test_systemd_tmpfiles_is_run_by_a_fixed_absolute_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seam_dirs: tuple[Path, Path], unit_dir: Path
) -> None:
    from hal0.updater import updater

    assert updater.OFFLINE_TMPFILES_BINARIES_DEFAULT == (
        "/usr/bin/systemd-tmpfiles",
        "/bin/systemd-tmpfiles",
    )
    fake = FakeRun()
    assert _refresh(tmp_path, monkeypatch, fake)["offline_gate"] == "refreshed"
    runs = [c for c in fake.calls if "--create" in c]
    assert len(runs) == 1 and os.path.isabs(runs[0][0])
    assert runs[0][0] == str(tmp_path / "usr-bin" / "systemd-tmpfiles")


def test_the_second_fixed_path_is_used_when_the_first_is_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seam_dirs: tuple[Path, Path], unit_dir: Path
) -> None:
    second = tmp_path / "bin2" / "systemd-tmpfiles"
    second.parent.mkdir()
    second.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(
        "hal0.updater.updater.OFFLINE_TMPFILES_BINARIES",
        (str(tmp_path / "absent" / "systemd-tmpfiles"), str(second)),
    )
    fake = FakeRun()
    assert _refresh(tmp_path, monkeypatch, fake)["offline_gate"] == "refreshed"
    assert [c[0] for c in fake.calls if "--create" in c] == [str(second)]


@pytest.mark.parametrize("kind", ["missing", "symlink", "directory"])
def test_no_regular_file_at_the_fixed_paths_is_an_error_and_runs_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    seam_dirs: tuple[Path, Path],
    unit_dir: Path,
    kind: str,
) -> None:
    path = tmp_path / "odd" / "systemd-tmpfiles"
    path.parent.mkdir()
    if kind == "symlink":
        real = tmp_path / "real-tool"
        real.write_text("#!/bin/sh\n", encoding="utf-8")
        path.symlink_to(real)
    elif kind == "directory":
        path.mkdir()
    monkeypatch.setattr("hal0.updater.updater.OFFLINE_TMPFILES_BINARIES", (str(path),))
    fake = FakeRun()
    result = _refresh(tmp_path, monkeypatch, fake)
    assert result["offline_gate"] == "failed"
    assert not [c for c in fake.calls if "--create" in c]
    assert "systemd-tmpfiles" in result["errors"][_TMPFILES]
    assert not (unit_dir / "hindsight-api.service.d" / _GATE_DROPIN).exists()


def test_nothing_is_done_when_the_release_ships_no_tmpfiles_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seam_dirs: tuple[Path, Path], unit_dir: Path
) -> None:
    result = _refresh(tmp_path, monkeypatch, FakeRun(), tmpfiles=False)
    assert result["offline_gate"] == "skipped"
    assert not (unit_dir / "hindsight-api.service.d" / _GATE_DROPIN).exists()


def _plant(runtime: Path, outside: Path) -> None:
    runtime.mkdir()
    (runtime / "offline.env").write_text("X=1\n", encoding="utf-8")
    (runtime / "link").symlink_to(outside)
    os.mkfifo(runtime / "fifo")
    (runtime / "sub" / "deeper").mkdir(parents=True)
    (runtime / "sub" / "deeper" / "f").write_text("y", encoding="utf-8")
    (runtime / "sub" / "dirlink").symlink_to(outside.parent)


def test_a_runtime_directory_the_service_account_owns_is_removed_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seam_dirs: tuple[Path, Path], unit_dir: Path
) -> None:
    """Whatever it holds (a file, a link out, a FIFO, a subdirectory), links not followed."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious").write_text("keep", encoding="utf-8")
    runtime = tmp_path / "run-hal0-hindsight"
    _plant(runtime, outside)
    monkeypatch.setattr("hal0.updater.updater.OFFLINE_RUNTIME_OWNER_UID", os.getuid() + 1)
    result = _refresh(tmp_path, monkeypatch, FakeRun())
    assert result["offline_gate"] == "refreshed"
    assert not runtime.exists()
    assert (outside / "precious").read_text(encoding="utf-8") == "keep"


def test_a_link_where_the_runtime_directory_belongs_is_removed_not_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seam_dirs: tuple[Path, Path], unit_dir: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious").write_text("keep", encoding="utf-8")
    runtime = tmp_path / "run-hal0-hindsight"
    runtime.symlink_to(outside)
    monkeypatch.setattr("hal0.updater.updater.OFFLINE_RUNTIME_OWNER_UID", os.getuid())
    assert _refresh(tmp_path, monkeypatch, FakeRun())["offline_gate"] == "refreshed"
    assert not runtime.is_symlink() and not runtime.exists()
    assert (outside / "precious").read_text(encoding="utf-8") == "keep"


def test_a_plain_file_where_the_runtime_directory_belongs_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seam_dirs: tuple[Path, Path], unit_dir: Path
) -> None:
    """Right owner, no write for others: only its not being a directory is wrong."""
    runtime = tmp_path / "run-hal0-hindsight"
    runtime.write_text("not a directory\n", encoding="utf-8")
    runtime.chmod(0o600)
    monkeypatch.setattr("hal0.updater.updater.OFFLINE_RUNTIME_OWNER_UID", os.getuid())
    assert _refresh(tmp_path, monkeypatch, FakeRun())["offline_gate"] == "refreshed"
    assert not runtime.exists()


def test_a_runtime_directory_that_is_already_root_s_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seam_dirs: tuple[Path, Path], unit_dir: Path
) -> None:
    runtime = tmp_path / "run-hal0-hindsight"
    runtime.mkdir(mode=0o755)
    (runtime / "offline.env").write_text("", encoding="utf-8")
    monkeypatch.setattr("hal0.updater.updater.OFFLINE_RUNTIME_OWNER_UID", os.getuid())
    assert _refresh(tmp_path, monkeypatch, FakeRun())["offline_gate"] == "refreshed"
    assert (runtime / "offline.env").exists()


def test_a_runtime_directory_others_can_write_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seam_dirs: tuple[Path, Path], unit_dir: Path
) -> None:
    runtime = tmp_path / "run-hal0-hindsight"
    runtime.mkdir()
    runtime.chmod(0o777)
    monkeypatch.setattr("hal0.updater.updater.OFFLINE_RUNTIME_OWNER_UID", os.getuid())
    assert _refresh(tmp_path, monkeypatch, FakeRun())["offline_gate"] == "refreshed"
    assert not runtime.exists()


def test_activate_release_includes_wrappers_refreshed_key(
    tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch, seam_dirs: tuple[Path, Path]
) -> None:
    """Integration: activate_release surfaces the refresh result. Under test
    (non-root) it must be an empty list, not a missing key or a crash."""
    from hal0.updater.updater import _usr_lib_root, activate_release

    monkeypatch.setattr("hal0.updater.updater._is_editable_install", lambda: True)
    root = _usr_lib_root()
    root.mkdir(parents=True, exist_ok=True)
    new = root / "hal0-1.0.0"
    new.mkdir()

    result = activate_release("hal0-1.0.0")

    assert result["wrappers_refreshed"] == []
    assert result["path_links_refreshed"] == {}


@pytest.mark.parametrize("root", [True, False])
def test_activation_repairs_only_registry_locks(
    tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch, root: bool
) -> None:
    from hal0.config import paths
    from hal0.install import perms
    from hal0.updater import updater

    monkeypatch.setattr(updater, "_is_editable_install", lambda: True)
    monkeypatch.setattr(os, "geteuid", lambda: 0 if root else 12345)
    monkeypatch.setattr(updater, "refresh_privileged_wrappers", lambda *a, **k: {"refreshed": []})
    monkeypatch.setattr(updater, "refresh_path_links", lambda *a, **k: {})
    monkeypatch.setattr(updater, "refresh_gpu_perms_unit", lambda *a, **k: "skipped")
    monkeypatch.setattr(updater, "remove_retired_artifacts", lambda **k: [])
    target = updater._usr_lib_root() / "hal0-1.0.0"
    target.mkdir(parents=True)
    registry = paths.var_lib() / "registry"
    registry.mkdir(parents=True)
    lock = registry / "ignored-paths.json.lock"
    lock.touch()
    plans: list[perms.OwnershipPlan] = []
    monkeypatch.setattr(perms, "commit", lambda plan: plans.append(plan))

    updater.activate_release(target.name)

    # Root also hands the Hermes plugin trees back to hal0 (#3852), nothing else.
    assert len(plans) == 2 * int(root)
    if root:
        assert {diff.path for diff in plans[0].diffs} == {registry, lock}
        lock_diff = next(diff for diff in plans[0].diffs if diff.path == lock)
        assert (lock_diff.owner, lock_diff.group, lock_diff.mode) == ("hal0", "hal0", 0o664)
        plugins = paths.var_lib() / ".hermes" / "plugins"
        assert plans[1].diffs
        assert all(d.path == plugins or plugins in d.path.parents for d in plans[1].diffs)


def test_a_rollback_to_a_release_without_the_offline_module_still_activates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#4437: activation runs after the previous release is reinstalled, so a
    first import of ``hal0.memory.offline_start`` at that point fails on a
    release from before #4003. The updater must already hold the module."""
    import sys

    import hal0.memory
    from hal0.updater import updater

    monkeypatch.delattr(hal0.memory, "offline_start", raising=False)
    monkeypatch.setitem(sys.modules, "hal0.memory.offline_start", None)
    with pytest.raises(ImportError):
        from hal0.memory import offline_start  # noqa: F401

    errors: dict[str, str] = {}
    older_release = tmp_path / "hal0-older"
    older_release.mkdir()
    assert (
        updater._refresh_offline_gate(older_release, tmp_path / "bin", errors, job_id=None)
        == "skipped"
    )
    assert errors == {}
    monkeypatch.setattr(updater, "_is_editable_install", lambda: True)
    assert updater.note_offline_start(job_id="j") is None
