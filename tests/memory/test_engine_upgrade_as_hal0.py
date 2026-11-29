"""Root runs the memory-engine pass as hal0, never inside hal0's directory (#3780).

The suite cannot run as root, so ``_dropping`` and ``hal0_service_account``
are seams. No test runs a real ``runuser``, ``setpriv`` or ``sudo``: the
runner is a recorder, and the one test that runs a real child runs it as the
test user, without any of the three. Every path is under ``tmp_path``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from hal0.memory import engine_upgrade as eu
from hal0.system import owner_fs
from hal0.system.seam import ServiceAccount

_ANSWER = {"status": "upgraded", "from": "0.8.4", "to": eu.HINDSIGHT_API_PIN}


def _no_chown(*args, **kwargs):
    raise AssertionError(f"chown called: {args}")


def _tree(root: Path) -> dict[str, tuple[int, bytes | str]]:
    """Every entry under ``root`` (links not followed): owner and content."""
    out: dict[str, tuple[int, bytes | str]] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in (*dirnames, *filenames):
            p = Path(dirpath) / name
            st = os.lstat(p)
            if p.is_symlink():
                out[str(p)] = (st.st_uid, "link:" + os.readlink(p))
            elif p.is_file():
                out[str(p)] = (st.st_uid, p.read_bytes())
            else:
                out[str(p)] = (st.st_uid, "dir")
    return out


class Recorder:
    """Stands in for ``subprocess.run``: records the argv, answers like a child."""

    def __init__(self, stdout: str = "", returncode: int = 0) -> None:
        self.calls: list[list[str]] = []
        self.kwargs: list[dict] = []
        self.stdout = stdout
        self.returncode = returncode

    def __call__(self, args, **kwargs):
        self.calls.append([str(a) for a in args])
        self.kwargs.append(kwargs)
        return subprocess.CompletedProcess(args, self.returncode, self.stdout, None)


def _answer_line(data: dict) -> str:
    return eu._RESULT_PREFIX + json.dumps(data) + "\n"


@pytest.fixture()
def hs(tmp_path: Path) -> Path:
    hs = tmp_path / "hindsight"
    (hs / ".venv" / "bin").mkdir(parents=True)
    (hs / ".venv" / "bin" / "hindsight-api").write_text("#!/bin/sh\n")
    (hs / ".venv" / "bin" / "hindsight-api").chmod(0o755)
    (hs / ".pg0").mkdir()
    (hs / ".pg0" / "PG_VERSION").write_text("18\n")
    return hs


@pytest.fixture()
def as_root(monkeypatch):
    """Root on a box whose hal0 account is the test user (so ownership checks
    see hal0's files), with ``runuser`` as the drop tool. Any chown fails."""
    me = ServiceAccount(os.getuid(), os.getgid(), ())
    monkeypatch.setattr(eu, "_dropping", lambda: True)
    monkeypatch.setattr(eu, "hal0_service_account", lambda: me)
    monkeypatch.setattr(eu, "hal0_service_home", lambda: "/nonexistent-hal0-home")
    monkeypatch.setattr(
        owner_fs.shutil,
        "which",
        lambda name, **kw: "/usr/sbin/runuser" if name == "runuser" else None,
    )
    monkeypatch.setattr(shutil, "chown", _no_chown)
    monkeypatch.setattr(os, "chown", _no_chown)
    monkeypatch.delenv("HAL0_SKIP_HINDSIGHT", raising=False)
    monkeypatch.delenv("HAL0_HINDSIGHT_PYTHON", raising=False)
    monkeypatch.setenv("HAL0_HOME", "/nonexistent-hal0-root")
    monkeypatch.delenv("LANG", raising=False)
    monkeypatch.delenv("LC_ALL", raising=False)
    return me


def test_root_hands_the_whole_pass_to_hal0_and_touches_nothing(hs, tmp_path, as_root, monkeypatch):
    # A link planted in the engine directory, pointing at a sentinel outside it.
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "sentinel").write_text("keep me\n")
    (hs / ".venv.new").symlink_to(outside, target_is_directory=True)
    before_hs, before_out = _tree(hs), _tree(outside)
    monkeypatch.setenv("HAL0_HINDSIGHT_PYTHON", "/usr/bin/python3.12")
    monkeypatch.setenv("HF_TOKEN", "hf_secret_value")
    runner = Recorder(stdout=_answer_line(_ANSWER))

    result = eu.upgrade_memory_engine(job_id="job-1", runner=runner, hs_dir=hs)

    assert result == _ANSWER
    assert len(runner.calls) == 1  # one re-exec, no venv, pip, cp or systemctl from root
    argv = runner.calls[0]
    assert argv[:4] == ["/usr/sbin/runuser", "-u", "hal0", "--"]
    assert argv[4:6] == ["env", "-i"]
    assert "HOME=/nonexistent-hal0-home" in argv
    assert "HAL0_HINDSIGHT_PYTHON=/usr/bin/python3.12" in argv
    tail = argv[argv.index(sys.executable) :]
    assert tail == [
        sys.executable, "-I", "-m", "hal0.memory.engine_upgrade",
        "--upgrade", "--hs-dir", str(hs), "--job-id", "job-1",
    ]  # fmt: skip
    assert not any("hf_secret_value" in a or a.startswith("HF_TOKEN=") for a in argv)
    assert runner.kwargs[0]["stdout"] == subprocess.PIPE
    assert _tree(hs) == before_hs and _tree(outside) == before_out


def test_boot_mode_is_handed_over_as_a_check(hs, as_root):
    runner = Recorder(stdout=_answer_line({"status": "converged", "version": "x"}))
    eu.upgrade_memory_engine(upgrade=False, runner=runner, hs_dir=hs)
    assert "--check" in runner.calls[0] and "--upgrade" not in runner.calls[0]


@pytest.mark.parametrize("tool", ["runuser", "setpriv", "sudo"])
def test_every_drop_tool_gets_the_same_built_environment(hs, as_root, monkeypatch, tool):
    """``sudo`` resets the environment and the other two keep it, so the
    command carries its variables itself behind ``env -i`` on all three."""
    found = {"runuser": None, "setpriv": None, "sudo": None, tool: f"/usr/bin/{tool}"}
    monkeypatch.setattr(owner_fs.shutil, "which", lambda name, **kw: found.get(name))
    monkeypatch.setenv("HAL0_SKIP_HINDSIGHT", "")
    monkeypatch.setenv("HAL0_HINDSIGHT_PYTHON", "/opt/py/bin/python3.13")
    runner = Recorder(stdout=_answer_line(_ANSWER))
    eu.upgrade_memory_engine(runner=runner, hs_dir=hs)
    argv = runner.calls[0]
    assert argv[0] == f"/usr/bin/{tool}"
    env_at = argv.index("env")
    assert argv[env_at + 1] == "-i"
    assignments = argv[env_at + 2 : argv.index(sys.executable)]
    names = [a.split("=", 1)[0] for a in assignments]
    assert names == [
        "HOME",
        "USER",
        "LOGNAME",
        "PATH",
        "HAL0_HOME",
        "HAL0_SKIP_HINDSIGHT",
        "HAL0_HINDSIGHT_PYTHON",
    ]
    path = dict(a.split("=", 1) for a in assignments)["PATH"]
    assert "/nonexistent-hal0-home" not in path and "/usr/bin" in path.split(":")


def test_a_child_with_no_answer_is_a_build_failure(hs, as_root):
    runner = Recorder(stdout="Traceback (most recent call last):\n", returncode=1)
    result = eu.upgrade_memory_engine(runner=runner, hs_dir=hs)
    assert result["status"] == "build_failed"
    assert "no answer (exit 1)" in result["error"]


def test_the_answer_is_found_among_other_output():
    noisy = (
        "Collecting pip\nhal0-engine-upgrade-result not json\n" + _answer_line(_ANSWER) + "done\n"
    )
    assert eu._parse_result(noisy) == _ANSWER
    assert eu._parse_result("no answer here\n") is None
    assert eu._parse_result(eu._RESULT_PREFIX + '{"no": "status"}\n') is None


def test_a_noisy_child_still_answers_on_its_own_line(tmp_path):
    """The real child, run as the test user (no drop tool): what the pass, pip
    or logging prints goes to stderr, and the answer is the one prefixed
    stdout line."""
    script = (
        "import sys\n"
        "print('import-time noise', flush=True)\n"
        "import hal0.memory.engine_upgrade as m\n"
        "def fake(**kw):\n"
        "    print('pip says hello on stdout', flush=True)\n"
        "    print('and on stderr', file=sys.stderr, flush=True)\n"
        "    return {'status': 'upgraded', 'hs': kw['hs_dir'].name, 'upgrade': kw['upgrade']}\n"
        "m.upgrade_memory_engine = fake\n"
        "sys.exit(m.main(['--upgrade', '--hs-dir', sys.argv[1]]))\n"
    )
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "TMPDIR": str(tmp_path)}
    proc = subprocess.run(
        [sys.executable, "-I", "-c", script, str(tmp_path / "hs")],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "pip says hello on stdout" not in proc.stdout
    assert "pip says hello on stdout" in proc.stderr
    assert eu._parse_result(proc.stdout) == {"status": "upgraded", "hs": "hs", "upgrade": True}


def test_root_owned_leftovers_block_with_a_remedy_and_are_not_repaired(hs, as_root, monkeypatch):
    """An earlier root run that stopped half way left a file hal0 cannot
    touch: the pass names it and the fix, runs nothing, and chowns nothing."""
    leftover = hs / ".venv.new" / "bin" / "pip"
    leftover.parent.mkdir(parents=True)
    leftover.write_text("#!/bin/sh\n")
    real_lstat = os.lstat

    class _RootOwned:
        def __init__(self, st):
            self._st = st

        def __getattr__(self, name):
            return 0 if name == "st_uid" else getattr(self._st, name)

    def lstat(p, *a, **kw):
        st = real_lstat(p, *a, **kw)
        return _RootOwned(st) if Path(p) == leftover else st

    monkeypatch.setattr(eu.os, "lstat", lstat)
    runner = Recorder(stdout=_answer_line(_ANSWER))
    result = eu.upgrade_memory_engine(runner=runner, hs_dir=hs)

    assert result["status"] == "blocked"
    assert str(leftover) in result["reason"]
    assert "chown -hR hal0:hal0" in result["remedy"]
    assert runner.calls == []
    assert leftover.read_text() == "#!/bin/sh\n"


def test_an_engine_directory_hal0_does_not_own_blocks(hs, as_root, monkeypatch):
    other = ServiceAccount(os.getuid() + 4242, os.getgid(), ())
    monkeypatch.setattr(eu, "hal0_service_account", lambda: other)
    runner = Recorder(stdout=_answer_line(_ANSWER))
    result = eu.upgrade_memory_engine(runner=runner, hs_dir=hs)
    assert result["status"] == "blocked" and str(hs) in result["reason"]
    assert runner.calls == []


def test_the_skip_hatch_still_wins_before_any_drop(hs, as_root, monkeypatch):
    monkeypatch.setenv("HAL0_SKIP_HINDSIGHT", "1")
    runner = Recorder()
    assert eu.upgrade_memory_engine(runner=runner, hs_dir=hs)["status"] == "skipped"
    assert runner.calls == []


def test_dropping_needs_root_and_a_hal0_account(monkeypatch):
    acct = ServiceAccount(999, 999, ())
    monkeypatch.setattr(eu.os, "geteuid", lambda: 0)
    monkeypatch.setattr(eu, "hal0_service_account", lambda: acct)
    assert eu._dropping() is True
    monkeypatch.setattr(eu, "hal0_service_account", lambda: None)
    assert eu._dropping() is False
    monkeypatch.setattr(eu, "hal0_service_account", lambda: acct)
    monkeypatch.setattr(eu.os, "geteuid", lambda: 999)
    assert eu._dropping() is False
