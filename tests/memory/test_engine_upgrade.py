"""Unit tests for the memory-engine venv convergence pass.

``upgrade_memory_engine`` rebuilds the hindsight venv aside, snapshots the
embedded postgres dir, swaps, postchecks ``/health`` + ``/version`` and rolls
both back on failure. Everything privileged or slow is injected (seam, runner,
http_get, hs_dir) so the whole state machine runs against a tmp_path.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from hal0.memory.engine_upgrade import (
    HINDSIGHT_API_PIN,
    upgrade_memory_engine,
)

OLD_VERSION = "0.8.4"


class FakeSeam:
    """Record every systemctl verb; optionally fail a specific one."""

    def __init__(self, fail_verbs: set[str] | None = None, *, active: bool = True):
        self.calls: list[tuple[str, ...]] = []
        self.fail_verbs = fail_verbs or set()
        self.active = active

    def systemctl(self, *args: str, check: bool = True, timeout: float | None = None):
        self.calls.append(args)
        verb = args[1]
        if verb in self.fail_verbs and check:
            raise subprocess.CalledProcessError(1, list(args))
        if verb == "is-active":
            return subprocess.CompletedProcess(list(args), 0 if self.active else 3, "", "")
        return subprocess.CompletedProcess(list(args), 0, "", "")

    @property
    def verbs(self) -> list[str]:
        return [c[1] for c in self.calls]


def _make_venv_tree(venv: Path) -> None:
    (venv / "bin").mkdir(parents=True)
    for name in ("python", "pip", "hindsight-api"):
        f = venv / "bin" / name
        # Console scripts carry pip's ABSOLUTE shebang naming the venv they
        # were built in — the shape the shebang-retarget regression rides on.
        f.write_text(f"#!{venv}/bin/python3.13\n" if name != "python" else "#!/bin/sh\n")
        f.chmod(0o755)


class FakeRunner:
    """Dispatch the pass's subprocess calls against the tmp tree.

    * ``python -m venv X`` materialises a venv skeleton at X;
    * version probes answer by which venv's interpreter is asked;
    * pip installs return ``pip_rc``;
    * ``cp -a`` really copies (the rollback assertions depend on it).
    """

    def __init__(self, *, pip_rc: int = 0, new_version: str = HINDSIGHT_API_PIN):
        self.pip_rc = pip_rc
        self.new_version = new_version
        self.calls: list[list[str]] = []

    def __call__(self, args, **kwargs):
        args = [str(a) for a in args]
        self.calls.append(args)
        if len(args) >= 4 and args[1:3] == ["-m", "venv"]:
            _make_venv_tree(Path(args[3]))
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[0] == "cp" and args[1] == "-a":
            shutil.copytree(args[2], args[3])
            return subprocess.CompletedProcess(args, 0, "", "")
        if len(args) >= 3 and args[1] == "-c" and "importlib.metadata" in args[2]:
            version = self.new_version if ".venv.new" in args[0] else OLD_VERSION
            return subprocess.CompletedProcess(args, 0, f"{version}\n", "")
        if len(args) >= 3 and args[1] == "-c" and "version_info" in args[2]:
            return subprocess.CompletedProcess(args, 0, "3.12\n", "")
        if "pip" in Path(args[0]).name and "install" in args:
            if "wheel" in args:  # the pip/wheel bootstrap is always best-effort
                return subprocess.CompletedProcess(args, 0, "", "")
            return subprocess.CompletedProcess(args, self.pip_rc, "", "resolver says no")
        return subprocess.CompletedProcess(args, 0, "", "")


@pytest.fixture()
def hs(tmp_path: Path) -> Path:
    hs = tmp_path / "hindsight"
    _make_venv_tree(hs / ".venv")
    (hs / ".pg0").mkdir()
    (hs / ".pg0" / "PG_VERSION").write_text("18\n")
    return hs


def _healthy(url: str):
    if url.endswith("/version"):
        return {"api_version": HINDSIGHT_API_PIN}
    return {"status": "healthy"}


def test_skip_env_hatch(hs, monkeypatch):
    monkeypatch.setenv("HAL0_SKIP_HINDSIGHT", "1")
    result = upgrade_memory_engine(seam=FakeSeam(), runner=FakeRunner(), hs_dir=hs)
    assert result["status"] == "skipped"


def test_fresh_install_is_not_our_job(tmp_path):
    seam = FakeSeam()
    result = upgrade_memory_engine(seam=seam, runner=FakeRunner(), hs_dir=tmp_path / "empty")
    assert result["status"] == "skipped"
    assert seam.calls == []


def test_converged_prunes_all_but_newest_debris(hs):
    runner = FakeRunner()
    runner.new_version = HINDSIGHT_API_PIN

    def versioned(args, **kwargs):  # the existing venv already reports the pin
        args = [str(a) for a in args]
        if len(args) >= 3 and "importlib.metadata" in args[2]:
            return subprocess.CompletedProcess(args, 0, f"{HINDSIGHT_API_PIN}\n", "")
        return runner(args, **kwargs)

    for name, age in (
        (".venv.old-0.7.2", 100),
        (".venv.old-0.8.4", 50),
        (".pg0.pre-0.7.2", 100),
        (".pg0.pre-0.8.4", 50),
    ):
        d = hs / name
        d.mkdir()
        stamp = d.stat().st_mtime - age
        os.utime(d, (stamp, stamp))

    seam = FakeSeam()
    result = upgrade_memory_engine(seam=seam, runner=versioned, hs_dir=hs)
    assert result == {"status": "converged", "version": HINDSIGHT_API_PIN}
    assert seam.calls == []
    assert sorted(p.name for p in hs.glob(".venv.old-*")) == [".venv.old-0.8.4"]
    assert sorted(p.name for p in hs.glob(".pg0.pre-*")) == [".pg0.pre-0.8.4"]


def test_boot_mode_reports_stale_and_touches_nothing(hs):
    seam = FakeSeam()
    result = upgrade_memory_engine(upgrade=False, seam=seam, runner=FakeRunner(), hs_dir=hs)
    assert result["status"] == "stale"
    assert result["installed"] == OLD_VERSION
    assert result["pinned"] == HINDSIGHT_API_PIN
    assert seam.calls == []
    assert not (hs / ".venv.new").exists()


def _installed_as(version: str):
    """Runner whose existing venv reports ``version`` for the dist probe."""
    inner = FakeRunner()

    def runner(args, **kwargs):
        args = [str(a) for a in args]
        if (
            len(args) >= 3
            and args[1] == "-c"
            and "importlib.metadata" in args[2]
            and ".venv.new" not in args[0]
        ):
            return subprocess.CompletedProcess(args, 0, f"{version}\n", "")
        return inner(args, **kwargs)

    runner.inner = inner  # type: ignore[attr-defined]
    return runner


@pytest.mark.parametrize("upgrade", [True, False])
def test_engine_newer_than_pin_is_never_downgraded(hs, upgrade):
    """#2613: a rolled-back tree pinned below the installed engine must refuse."""
    seam = FakeSeam()
    runner = _installed_as("99.0.0")
    result = upgrade_memory_engine(
        upgrade=upgrade, seam=seam, runner=runner, http_get=_healthy, hs_dir=hs
    )
    assert result["status"] == "ahead"
    assert result["installed"] == "99.0.0"
    assert result["pinned"] == HINDSIGHT_API_PIN
    assert ".pg0.pre-" + HINDSIGHT_API_PIN in result["remedy"]
    assert seam.calls == []  # engine never stopped
    assert not (hs / ".venv.new").exists()  # nothing built
    assert not list(hs.glob(".pg0.pre-*"))  # nothing snapshotted
    assert not list(hs.glob(".venv.old-*"))
    assert not any("pip" in Path(c[0]).name for c in runner.inner.calls)


def test_ahead_compares_versions_not_strings(hs):
    result = upgrade_memory_engine(
        seam=FakeSeam(), runner=_installed_as("1000.0.0"), http_get=_healthy, hs_dir=hs
    )
    assert result["status"] == "ahead"  # numeric, not lexical: "1000.0.0" < "1.0.0" as strings


def test_unparseable_installed_version_still_converges(hs):
    """'unknown'/garbage is not provably newer — keep the rebuild behaviour."""
    seam = FakeSeam()
    result = upgrade_memory_engine(
        seam=seam, runner=_installed_as("not-a-version"), http_get=_healthy, hs_dir=hs
    )
    assert result["status"] == "upgraded"
    assert seam.verbs == ["stop", "start"]


def test_build_failure_never_stops_the_engine(hs):
    seam = FakeSeam()
    result = upgrade_memory_engine(seam=seam, runner=FakeRunner(pip_rc=1), hs_dir=hs)
    assert result["status"] == "build_failed"
    assert seam.calls == []  # engine never stopped
    assert not (hs / ".venv.new").exists()  # partial build removed
    assert (hs / ".venv" / "bin" / "hindsight-api").exists()  # old venv intact


def test_wrong_built_version_is_a_build_failure(hs):
    seam = FakeSeam()
    runner = FakeRunner(new_version="0.9.1")  # pip "succeeded" but built the wrong thing
    result = upgrade_memory_engine(seam=seam, runner=runner, hs_dir=hs)
    assert result["status"] == "build_failed"
    assert seam.calls == []


def test_happy_path_swaps_snapshots_and_postchecks(hs):
    seam = FakeSeam()
    result = upgrade_memory_engine(seam=seam, runner=FakeRunner(), http_get=_healthy, hs_dir=hs)
    assert result["status"] == "upgraded"
    assert result["from"] == OLD_VERSION and result["to"] == HINDSIGHT_API_PIN
    assert seam.verbs == ["stop", "start"]
    assert (hs / f".pg0.pre-{OLD_VERSION}" / "PG_VERSION").exists()  # snapshot taken
    assert (hs / f".venv.old-{OLD_VERSION}" / "bin" / "hindsight-api").exists()
    assert (hs / ".venv" / "bin" / "hindsight-api").exists()
    assert not (hs / ".venv.new").exists()


class _NoFreeDisk:
    free = 0


def test_swapped_scripts_shebang_points_at_the_final_venv(hs):
    """pip's absolute shebangs name .venv.new; after the rename swap they
    must name .venv or every entry point (systemd ExecStart included) execs
    a deleted interpreter — found by the component-updates engine gate."""
    result = upgrade_memory_engine(
        seam=FakeSeam(), runner=FakeRunner(), http_get=_healthy, hs_dir=hs
    )
    assert result["status"] == "upgraded"
    launcher = (hs / ".venv" / "bin" / "hindsight-api").read_text()
    assert ".venv.new" not in launcher
    assert f"#!{hs}/.venv/bin/python3.13" in launcher


def test_snapshot_disk_full_aborts_and_restarts_old_engine(hs, monkeypatch):
    monkeypatch.setattr("hal0.memory.engine_upgrade.shutil.disk_usage", lambda _: _NoFreeDisk())
    seam = FakeSeam()
    result = upgrade_memory_engine(seam=seam, runner=FakeRunner(), http_get=_healthy, hs_dir=hs)
    assert result["status"] == "snapshot_failed"
    assert seam.verbs == ["stop", "start"]  # old engine brought back
    assert not (hs / ".venv.new").exists()
    assert not (hs / f".pg0.pre-{OLD_VERSION}").exists()
    assert (hs / ".venv" / "bin" / "hindsight-api").exists()


def test_version_mismatch_after_start_rolls_back_venv_and_pg(hs):
    def wrong_version(url: str):
        if url.endswith("/version"):
            return {"api_version": "0.0.0"}
        return {"status": "healthy"}

    seam = FakeSeam()
    result = upgrade_memory_engine(
        seam=seam, runner=FakeRunner(), http_get=wrong_version, hs_dir=hs
    )
    assert result["status"] == "rolled_back"
    assert result["old_engine_healthy"] is True
    # stop, start (new engine), stop (rollback), start (old engine)
    assert seam.verbs == ["stop", "start", "stop", "start"]
    assert (hs / f".venv.failed-{HINDSIGHT_API_PIN}").exists()  # forensics kept
    assert (hs / ".venv" / "bin" / "hindsight-api").exists()  # old venv restored
    assert (hs / f".pg0.pre-{OLD_VERSION}").exists()  # snapshot preserved for retry
    assert (hs / ".pg0" / "PG_VERSION").exists()  # data dir restored by copy


def test_health_timeout_rolls_back(hs, monkeypatch):
    monkeypatch.setattr("hal0.memory.engine_upgrade._HEALTH_POLL_TOTAL_S", 0)

    def old_engine_only(url: str):
        return {"status": "healthy"}  # answers once the OLD engine is back

    seam = FakeSeam()
    result = upgrade_memory_engine(
        seam=seam, runner=FakeRunner(), http_get=old_engine_only, hs_dir=hs
    )
    assert result["status"] == "rolled_back"
    assert "failed /health" in result["error"]
    assert (hs / ".venv" / "bin" / "hindsight-api").exists()


def test_midswap_crash_recovers_from_venv_old(hs):
    os.rename(hs / ".venv", hs / f".venv.old-{OLD_VERSION}")  # crash left no .venv
    seam = FakeSeam()
    result = upgrade_memory_engine(seam=seam, runner=FakeRunner(), http_get=_healthy, hs_dir=hs)
    assert result["status"] == "upgraded"  # restored, then upgraded normally


def test_root_without_a_hal0_account_does_the_work_itself_and_chowns_nothing(hs, monkeypatch):
    """A dev or CI box (no hal0 account): root keeps the direct path, and the
    recursive chown that followed links is gone (#3780)."""
    monkeypatch.setattr("hal0.memory.engine_upgrade.os.geteuid", lambda: 0)
    monkeypatch.setattr("hal0.memory.engine_upgrade.hal0_service_account", lambda: None)
    monkeypatch.setattr(shutil, "chown", _no_chown)
    monkeypatch.setattr(os, "chown", _no_chown)
    result = upgrade_memory_engine(
        seam=FakeSeam(), runner=FakeRunner(), http_get=_healthy, hs_dir=hs
    )
    assert result["status"] == "upgraded"


def _no_chown(*args, **kwargs):
    raise AssertionError(f"chown called: {args}")


def _wrong_version(url: str):
    if url.endswith("/version"):
        return {"api_version": "0.0.0"}
    return {"status": "healthy"}


def test_retry_replaces_a_stale_snapshot_from_an_earlier_failed_attempt(hs):
    # An earlier attempt failed and rolled back, leaving its snapshot; the
    # old engine then took writes. A second failed attempt must restore THOSE
    # writes, not the first attempt's copy (Codex review on #2612).
    stale = hs / f".pg0.pre-{OLD_VERSION}"
    stale.mkdir()
    (stale / "PG_VERSION").write_text("18\n")
    (stale / "marker").write_text("first attempt")
    (hs / ".pg0" / "marker").write_text("written after the first rollback")

    result = upgrade_memory_engine(
        seam=FakeSeam(), runner=FakeRunner(), http_get=_wrong_version, hs_dir=hs
    )
    assert result["status"] == "rolled_back"
    assert (stale / "marker").read_text() == "written after the first rollback"
    assert (hs / ".pg0" / "marker").read_text() == "written after the first rollback"
    assert not (hs / ".pg0.snapshot-new").exists()


class RestoreFails(FakeRunner):
    """``cp -a <snapshot> .pg0`` fails (the rollback restore); other copies work."""

    def __call__(self, args, **kwargs):
        args = [str(a) for a in args]
        if args[0] == "cp" and ".pg0.pre-" in args[2]:
            self.calls.append(args)
            return subprocess.CompletedProcess(args, 1, "", "Input/output error")
        return super().__call__(args, **kwargs)


def test_failed_restore_marks_the_db_and_leaves_the_engine_stopped(hs):
    # Starting an engine on a half-restored .pg0 could initialise an empty
    # database and serve it (Codex review on #2612).
    seam = FakeSeam()
    result = upgrade_memory_engine(
        seam=seam, runner=RestoreFails(), http_get=_wrong_version, hs_dir=hs
    )
    assert result["status"] == "rolled_back"
    assert result["old_engine_healthy"] is False
    assert seam.verbs == ["stop", "start", "stop"]  # no start on the bad .pg0
    marker = hs / ".pg0.restore-failed"
    assert marker.read_text().strip() == str(hs / f".pg0.pre-{OLD_VERSION}")
    assert (hs / f".pg0.pre-{OLD_VERSION}" / "PG_VERSION").exists()


def test_next_attempt_restores_the_marked_snapshot_before_anything_else(hs):
    good = hs / f".pg0.pre-{OLD_VERSION}"
    good.mkdir()
    (good / "PG_VERSION").write_text("18\n")
    (good / "marker").write_text("last known good")
    shutil.rmtree(hs / ".pg0")
    (hs / ".pg0").mkdir()  # half-restored debris
    (hs / ".pg0.restore-failed").write_text(f"{good}\n")
    runner = FakeRunner()

    result = upgrade_memory_engine(seam=FakeSeam(), runner=runner, http_get=_healthy, hs_dir=hs)
    assert result["status"] == "upgraded"
    assert not (hs / ".pg0.restore-failed").exists()
    assert (hs / ".pg0" / "marker").read_text() == "last known good"
    copies = [c for c in runner.calls if c[0] == "cp"]
    # restore first, then the fresh snapshot of the restored data dir
    assert copies[0][2:] == [str(good), str(hs / ".pg0")]
    assert copies[1][2] == str(hs / ".pg0")


def test_marked_db_with_no_snapshot_aborts_and_stays_stopped(hs):
    (hs / ".pg0.restore-failed").write_text(f"{hs / '.pg0.pre-gone'}\n")
    seam = FakeSeam()
    result = upgrade_memory_engine(seam=seam, runner=FakeRunner(), http_get=_healthy, hs_dir=hs)
    assert result["status"] == "snapshot_failed"
    assert "untrusted" in result["error"]
    assert seam.verbs == ["stop"]
    assert (hs / ".pg0.restore-failed").exists()
    assert not (hs / ".venv.new").exists()
    assert (hs / ".venv" / "bin" / "hindsight-api").exists()


def test_a_half_finished_snapshot_swap_is_recovered(hs):
    prev = hs / ".pg0.snapshot-prev"
    prev.mkdir()
    (prev / "marker").write_text("previous")
    result = upgrade_memory_engine(
        seam=FakeSeam(), runner=FakeRunner(), http_get=_wrong_version, hs_dir=hs
    )
    assert result["status"] == "rolled_back"
    assert not prev.exists()
    assert (hs / f".pg0.pre-{OLD_VERSION}" / "PG_VERSION").exists()  # fresh snapshot


def test_snapshot_copy_failure_keeps_the_previous_snapshot(hs):
    stale = hs / f".pg0.pre-{OLD_VERSION}"
    stale.mkdir()
    (stale / "marker").write_text("previous")

    class CpFails(FakeRunner):
        def __call__(self, args, **kwargs):
            if str(args[0]) == "cp":
                self.calls.append([str(a) for a in args])
                return subprocess.CompletedProcess(args, 1, "", "No space left on device")
            return super().__call__(args, **kwargs)

    seam = FakeSeam()
    result = upgrade_memory_engine(seam=seam, runner=CpFails(), http_get=_healthy, hs_dir=hs)
    assert result["status"] == "snapshot_failed"
    assert seam.verbs == ["stop", "start"]
    assert (stale / "marker").read_text() == "previous"
    assert not (hs / ".pg0.snapshot-new").exists()
    assert (hs / ".venv" / "bin" / "hindsight-api").exists()


def test_restore_marker_is_down_before_the_copy_and_gone_after_success(hs):
    seen: list[bool] = []

    class Watch(FakeRunner):
        def __call__(self, args, **kwargs):
            args = [str(a) for a in args]
            if args[0] == "cp" and ".pg0.pre-" in args[2]:
                seen.append((hs / ".pg0.restore-failed").exists())
            return super().__call__(args, **kwargs)

    result = upgrade_memory_engine(
        seam=FakeSeam(), runner=Watch(), http_get=_wrong_version, hs_dir=hs
    )
    assert result["status"] == "rolled_back"
    assert seen == [True]  # a crash mid-copy would leave the marker
    assert not (hs / ".pg0.restore-failed").exists()


# ── #3533: dependency constraints ──────────────────────────────────────────


def _dateparser_runner(
    state: dict[str, str | None],
    *,
    pip_rc: int = 0,
    after: str | None = "1.4.3",
    import_rc: int = 0,
    order: list[str] | None = None,
):
    """At-pin engine whose dateparser version is ``state['dp']``.

    A successful pip install moves it to ``after`` (``None`` models an
    interrupted uninstall-then-install: the dist is gone).
    """
    inner = FakeRunner()
    calls: list[list[str]] = []

    def runner(args, **kwargs):
        args = [str(a) for a in args]
        calls.append(args)
        if len(args) >= 3 and args[1] == "-c" and "importlib.metadata" in args[2]:
            if "dateparser" in args[2]:
                dp = state["dp"]
                if dp is None:
                    return subprocess.CompletedProcess(args, 1, "", "not found")
                return subprocess.CompletedProcess(args, 0, f"{dp}\n", "")
            return subprocess.CompletedProcess(args, 0, f"{HINDSIGHT_API_PIN}\n", "")
        if args[1:3] == ["-I", "-c"] and "import hindsight_api" in args[3]:
            return subprocess.CompletedProcess(args, import_rc, "", "")
        if "pip" in Path(args[0]).name and "install" in args:
            if order is not None:
                order.append("pip")
            if pip_rc == 0:
                state["dp"] = after
            return subprocess.CompletedProcess(args, pip_rc, "", "no")
        return inner(args, **kwargs)

    runner.calls = calls  # type: ignore[attr-defined]
    return runner


def _pips(runner) -> list[list[str]]:
    return [c for c in runner.calls if "pip" in Path(c[0]).name]


#: The ceiling hindsight-api 1.2.0 needed (#3533). The tests below run the
#: mechanism against this one; the shipped tuple has its own tests.
_CEILING = ("dateparser<1.5",)


@pytest.fixture()
def no_constraints(monkeypatch):
    monkeypatch.setattr("hal0.memory.engine_upgrade.ENGINE_DEP_CONSTRAINTS", ())


@pytest.fixture()
def dateparser_ceiling(monkeypatch):
    monkeypatch.setattr("hal0.memory.engine_upgrade.ENGINE_DEP_CONSTRAINTS", _CEILING)


def test_shipped_constraints_are_real_specifiers():
    from packaging.requirements import Requirement

    from hal0.memory.engine_upgrade import ENGINE_DEP_CONSTRAINTS

    for spec in ENGINE_DEP_CONSTRAINTS:
        assert Requirement(spec).specifier, spec


def test_shipped_constraints_leave_the_pinned_engine_installable():
    """hindsight-api 1.2.3 requires ``dateparser>=1.5.0``: no ceiling may exclude it."""
    from packaging.requirements import Requirement

    from hal0.memory.engine_upgrade import ENGINE_DEP_CONSTRAINTS

    for spec in ENGINE_DEP_CONSTRAINTS:
        req = Requirement(spec)
        if req.name == "dateparser":
            assert req.specifier.contains("1.5.0"), spec
        if req.name == "openai":
            assert req.specifier.contains("1.66.0"), spec


def test_shipped_constraints_hold_openai_below_3():
    """#4416: openai 3.x refuses the ``httpx.Timeout`` hindsight-api 1.2.3 passes."""
    from packaging.requirements import Requirement

    from hal0.memory.engine_upgrade import ENGINE_DEP_CONSTRAINTS

    caps = [Requirement(s) for s in ENGINE_DEP_CONSTRAINTS if Requirement(s).name == "openai"]
    assert caps, "the engine venv must hold openai below 3"
    assert not caps[0].specifier.contains("3.0.0")
    assert caps[0].specifier.contains("2.54.0")


@pytest.mark.usefixtures("no_constraints")
def test_rebuild_without_constraints_installs_only_the_pin(hs):
    runner = FakeRunner()
    upgrade_memory_engine(seam=FakeSeam(), runner=runner, http_get=_healthy, hs_dir=hs)
    installs = [c for c in runner.calls if "pip" in Path(c[0]).name and "wheel" not in c]
    assert installs
    assert installs[0][2:] == [f"hindsight-api=={HINDSIGHT_API_PIN}", "-q"]


@pytest.mark.usefixtures("no_constraints")
def test_at_pin_engine_without_constraints_is_never_repaired(hs):
    """The 1.2.3 engine brings dateparser 1.5; an update must not pull it back."""
    runner, seam = _dateparser_runner({"dp": "1.5.1"}), FakeSeam()
    result = upgrade_memory_engine(seam=seam, runner=runner, http_get=_healthy, hs_dir=hs)
    assert result == {"status": "converged", "version": HINDSIGHT_API_PIN}
    assert seam.calls == []
    assert not _pips(runner)


def test_rebuild_installs_the_shipped_openai_ceiling_with_the_pin(hs):
    """#4416: a rebuilt engine venv must not resolve openai 3."""
    runner = FakeRunner()
    upgrade_memory_engine(seam=FakeSeam(), runner=runner, http_get=_healthy, hs_dir=hs)
    installs = [c for c in runner.calls if "pip" in Path(c[0]).name and "wheel" not in c]
    assert installs
    assert installs[0][2:] == [f"hindsight-api=={HINDSIGHT_API_PIN}", "openai<3", "-q"]


@pytest.mark.usefixtures("dateparser_ceiling")
def test_rebuild_installs_constraints_with_the_pin(hs):
    runner = FakeRunner()
    upgrade_memory_engine(seam=FakeSeam(), runner=runner, http_get=_healthy, hs_dir=hs)
    installs = [c for c in runner.calls if "pip" in Path(c[0]).name and "wheel" not in c]
    assert installs
    assert installs[0][2:4] == [f"hindsight-api=={HINDSIGHT_API_PIN}", "dateparser<1.5"]


@pytest.mark.usefixtures("dateparser_ceiling")
def test_at_pin_engine_with_bad_dateparser_is_repaired_and_try_restarted(hs):
    order: list[str] = []
    runner = _dateparser_runner({"dp": "1.5.0"}, order=order)

    class OrderedSeam(FakeSeam):
        def systemctl(self, *args, **kwargs):
            order.append(args[1])
            return super().systemctl(*args, **kwargs)

    seam = OrderedSeam()
    result = upgrade_memory_engine(seam=seam, runner=runner, http_get=_healthy, hs_dir=hs)
    assert result["status"] == "converged"
    assert result["constraints"] == "repaired"
    assert result["restarted"] is True
    assert any(c[2:] == ["dateparser<1.5", "-q"] for c in _pips(runner))
    # try-restart, never restart (a stopped unit must not be started), and
    # only after pip finished.
    assert "restart" not in seam.verbs and "start" not in seam.verbs
    assert order.index("pip") < order.index("try-restart")


@pytest.mark.usefixtures("dateparser_ceiling")
def test_stopped_unit_is_repaired_but_never_started(hs):
    runner, seam = _dateparser_runner({"dp": "1.5.0"}), FakeSeam(active=False)
    result = upgrade_memory_engine(seam=seam, runner=runner, http_get=_healthy, hs_dir=hs)
    assert result["constraints"] == "repaired"
    assert result["restarted"] is False
    assert seam.verbs == ["is-active"]


@pytest.mark.usefixtures("dateparser_ceiling")
def test_second_run_after_repair_is_idempotent(hs):
    state: dict[str, str | None] = {"dp": "1.5.0"}
    runner, seam = _dateparser_runner(state), FakeSeam()
    upgrade_memory_engine(seam=seam, runner=runner, http_get=_healthy, hs_dir=hs)
    seam2 = FakeSeam()
    before = len(_pips(runner))
    again = upgrade_memory_engine(seam=seam2, runner=runner, http_get=_healthy, hs_dir=hs)
    assert again == {"status": "converged", "version": HINDSIGHT_API_PIN}
    assert seam2.calls == []
    assert len(_pips(runner)) == before


@pytest.mark.usefixtures("dateparser_ceiling")
def test_at_pin_engine_with_good_dateparser_is_untouched(hs):
    runner, seam = _dateparser_runner({"dp": "1.4.3"}), FakeSeam()
    result = upgrade_memory_engine(seam=seam, runner=runner, hs_dir=hs)
    assert result == {"status": "converged", "version": HINDSIGHT_API_PIN}
    assert seam.calls == []
    assert not _pips(runner)


@pytest.mark.usefixtures("dateparser_ceiling")
def test_failed_pip_never_restarts_the_engine(hs):
    runner, seam = _dateparser_runner({"dp": "1.5.0"}, pip_rc=1), FakeSeam()
    result = upgrade_memory_engine(seam=seam, runner=runner, http_get=_healthy, hs_dir=hs)
    assert result["status"] == "converged"
    assert result["constraints"] == "failed"
    assert seam.calls == []


@pytest.mark.usefixtures("dateparser_ceiling")
def test_pip_ok_but_still_violating_is_a_failure(hs):
    runner, seam = _dateparser_runner({"dp": "1.5.0"}, after="1.5.0"), FakeSeam()
    result = upgrade_memory_engine(seam=seam, runner=runner, http_get=_healthy, hs_dir=hs)
    assert result["constraints"] == "failed"
    assert "still violates" in result["constraints_error"]
    assert seam.calls == []


@pytest.mark.usefixtures("dateparser_ceiling")
def test_dateparser_missing_after_repair_is_a_failure(hs):
    runner, seam = _dateparser_runner({"dp": "1.5.0"}, after=None), FakeSeam()
    result = upgrade_memory_engine(seam=seam, runner=runner, http_get=_healthy, hs_dir=hs)
    assert result["constraints"] == "failed"
    assert "missing" in result["constraints_error"]
    assert seam.calls == []


@pytest.mark.usefixtures("dateparser_ceiling")
def test_engine_not_importable_after_repair_is_a_failure(hs):
    runner, seam = _dateparser_runner({"dp": "1.5.0"}, import_rc=1), FakeSeam()
    result = upgrade_memory_engine(seam=seam, runner=runner, http_get=_healthy, hs_dir=hs)
    assert result["constraints"] == "failed"
    assert "import hindsight_api" in result["constraints_error"]
    assert seam.calls == []


@pytest.mark.usefixtures("dateparser_ceiling")
def test_restart_raising_is_its_own_status_with_the_manual_remedy(hs):
    runner = _dateparser_runner({"dp": "1.5.0"})
    seam = FakeSeam(fail_verbs={"try-restart"})
    result = upgrade_memory_engine(seam=seam, runner=runner, http_get=_healthy, hs_dir=hs)
    assert result["status"] == "converged"
    assert result["constraints"] == "restart_failed"
    assert result["repaired"] == ["dateparser<1.5"]
    assert result["remedy"] == "systemctl restart hindsight-api"


@pytest.mark.usefixtures("dateparser_ceiling")
def test_restart_unhealthy_is_restart_failed(hs, monkeypatch):
    monkeypatch.setattr("hal0.memory.engine_upgrade._HEALTH_POLL_TOTAL_S", 0)
    runner, seam = _dateparser_runner({"dp": "1.5.0"}), FakeSeam()
    result = upgrade_memory_engine(seam=seam, runner=runner, http_get=lambda url: None, hs_dir=hs)
    assert result["constraints"] == "restart_failed"
    assert "/health" in result["restart_error"]


@pytest.mark.usefixtures("dateparser_ceiling")
def test_root_repair_without_a_hal0_account_chowns_nothing(hs, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr("hal0.memory.engine_upgrade.hal0_service_account", lambda: None)
    monkeypatch.setattr(shutil, "chown", _no_chown)
    monkeypatch.setattr(os, "chown", _no_chown)
    runner = _dateparser_runner({"dp": "1.5.0"})
    upgrade_memory_engine(seam=FakeSeam(), runner=runner, http_get=_healthy, hs_dir=hs)


@pytest.mark.usefixtures("dateparser_ceiling")
def test_boot_mode_only_reports_bad_dateparser(hs):
    runner, seam = _dateparser_runner({"dp": "1.5.0"}), FakeSeam()
    result = upgrade_memory_engine(upgrade=False, seam=seam, runner=runner, hs_dir=hs)
    assert result == {"status": "converged", "version": HINDSIGHT_API_PIN}
    assert seam.calls == []
    assert not _pips(runner)
