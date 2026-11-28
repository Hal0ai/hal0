"""The uninstaller undoes the ``apparmor_profile = "unconfined"`` that hal0 set (#4008).

``containers_apparmor.py`` can write ``apparmor_profile = "unconfined"`` under
``[containers]`` in ``/etc/containers/containers.conf``, which applies to every
podman container on the host. It used to leave no record of whether it, or the
person, had set that, so an uninstall could do nothing about it.

Now the module writes a small record, only when it makes the change, holding
what was there before. ``undo_unconfined`` (and the ``--undo`` command line the
uninstaller calls) restores that state when the file still carries the line
hal0 wrote, leaves it alone when the person changed it, and, with no record at
all, only says what it found. Every path here goes through ``tmp_path``: the
conf and the record are passed in, and the command line is driven through the
same two environment overrides the tests of the installer use.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from hal0.agents import containers_apparmor as ca

_STDERR = (
    "Error: default OCI runtime spec: install profile containers-default apparmor: exit status 243"
)
_LINE = 'apparmor_profile = "unconfined"'
#: Read at import: the suite's autouse fixtures fake ``os.geteuid`` later.
_IS_ROOT = os.geteuid() == 0


def _proc(returncode: int, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout="", stderr=stderr)


def _install(conf: Path, record: Path, original: str | None = None) -> ca.ApparmorPreflightResult:
    """Run the module's own fix against a fake podman that fails once, then passes."""
    if original is not None:
        conf.write_bytes(original.encode("utf-8"))
    replies = iter([_proc(243, _STDERR), _proc(0)])
    return ca.ensure_podman_apparmor_usable(
        run=lambda argv, **_kw: next(replies), conf_path=conf, record_path=record
    )


_OTHER = (
    "# operator notes\n"
    "[engine]\n"
    'runtime = "crun"\n'
    "\n"
    "[containers]\n"
    'log_driver = "journald"\n'
    "pids_limit = 2048\n"
    "\n"
    "[network]\n"
    'dns = ["1.1.1.1"]\n'
)


# ── the record ───────────────────────────────────────────────────────────────


def test_record_is_written_when_the_module_writes_the_setting(tmp_path: Path) -> None:
    conf, record = tmp_path / "containers.conf", tmp_path / "etc" / "previous"
    result = _install(conf, record, _OTHER)
    assert result.outcome == "fixed" and result.wrote_config
    data = json.loads(record.read_text(encoding="utf-8"))
    assert data["previous"] == "absent"
    assert stat.S_IMODE(record.stat().st_mode) == 0o644
    assert [p.name for p in record.parent.iterdir()] == ["previous"]  # no temp file left


def test_record_keeps_the_previous_value(tmp_path: Path) -> None:
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    _install(conf, record, '[containers]\n  apparmor_profile = "containers-default" # mine\n')
    data = json.loads(record.read_text(encoding="utf-8"))
    assert data["previous"] == "line"
    assert data["line"] == '  apparmor_profile = "containers-default" # mine'


def test_no_record_when_the_setting_was_already_unconfined(tmp_path: Path) -> None:
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    result = _install(conf, record, f"[containers]\n{_LINE}\n")
    assert result.outcome == "already" and not result.wrote_config
    assert not record.exists()


@pytest.mark.parametrize("reply", [_proc(0), _proc(125, "Error: unable to pull image")])
def test_no_record_when_nothing_is_written(tmp_path: Path, reply) -> None:
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    ca.ensure_podman_apparmor_usable(
        run=lambda argv, **_kw: reply, conf_path=conf, record_path=record
    )
    assert not record.exists() and not conf.exists()


def test_a_failing_record_write_does_not_stop_the_fix(tmp_path: Path) -> None:
    """The record is a courtesy to the uninstaller; the install must still work."""
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    conf = tmp_path / "containers.conf"
    result = _install(conf, blocker / "previous")
    assert result.outcome == "fixed"
    assert ca._apparmor_already_unconfined(conf)


def test_a_custom_conf_without_a_record_seam_never_writes_a_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default record path is under /etc/hal0: it only applies to the real conf."""
    monkeypatch.delenv("HAL0_APPARMOR_RECORD", raising=False)
    conf = tmp_path / "containers.conf"
    replies = iter([_proc(243, _STDERR), _proc(0)])
    ca.ensure_podman_apparmor_usable(run=lambda argv, **_kw: next(replies), conf_path=conf)
    assert ca._record_path_for(conf, None) is None
    assert ca._record_path_for(ca.CONTAINERS_CONF, None) == ca.APPARMOR_RECORD
    monkeypatch.setenv("HAL0_APPARMOR_RECORD", str(tmp_path / "r"))
    assert ca._record_path_for(conf, None) == tmp_path / "r"


# ── the undo ─────────────────────────────────────────────────────────────────


def test_undo_restores_a_file_that_had_no_setting_byte_for_byte(tmp_path: Path) -> None:
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    _install(conf, record, _OTHER)
    assert conf.read_text() != _OTHER
    result = ca.undo_unconfined(conf, record)
    assert result.outcome == "restored"
    assert conf.read_bytes() == _OTHER.encode()
    assert not record.exists()


def test_undo_removes_the_section_hal0_had_to_add(tmp_path: Path) -> None:
    original = '[engine]\nruntime = "crun"\n'
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    _install(conf, record, original)
    assert conf.read_text().endswith(f"[containers]\n{_LINE}\n")
    assert ca.undo_unconfined(conf, record).outcome == "restored"
    assert conf.read_bytes() == original.encode()


def test_undo_removes_a_file_that_hal0_created_and_nobody_touched(tmp_path: Path) -> None:
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    _install(conf, record)
    assert conf.exists()
    result = ca.undo_unconfined(conf, record)
    assert result.outcome == "removed_file"
    assert not conf.exists() and not record.exists()


def test_undo_keeps_a_file_hal0_created_once_the_person_added_to_it(tmp_path: Path) -> None:
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    _install(conf, record)
    with conf.open("a", encoding="utf-8") as fh:
        fh.write('[network]\ndns = ["9.9.9.9"]\n')
    assert ca.undo_unconfined(conf, record).outcome == "restored"
    text = conf.read_text()
    assert 'dns = ["9.9.9.9"]' in text and _LINE not in text


@pytest.mark.parametrize(
    "original",
    [
        '[containers]\napparmor_profile = "containers-default"\nlog_driver = "journald"\n',
        '[containers]\n  apparmor_profile = "custom" # mine\n[network]\ndns = []\n',
        '[containers] # operator\nlog_driver = "k8s-file"\napparmor_profile="x"\n\n[engine]\n',
    ],
)
def test_undo_puts_the_previous_value_back_byte_for_byte(tmp_path: Path, original: str) -> None:
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    _install(conf, record, original)
    assert ca._apparmor_already_unconfined(conf)
    assert ca.undo_unconfined(conf, record).outcome == "restored"
    assert conf.read_bytes() == original.encode()
    assert not record.exists()


def test_undo_leaves_a_value_the_person_changed_since(tmp_path: Path) -> None:
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    _install(conf, record, _OTHER)
    edited = conf.read_text().replace(_LINE, 'apparmor_profile = "my-profile"')
    conf.write_text(edited)
    result = ca.undo_unconfined(conf, record)
    assert result.outcome == "left_changed"
    assert conf.read_text() == edited
    assert not record.exists()
    assert "my-profile" in result.message or "no longer" in result.message


def test_undo_leaves_a_line_the_person_rewrote_even_if_it_still_says_unconfined(
    tmp_path: Path,
) -> None:
    """Only the exact line hal0 wrote is hal0's to remove."""
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    _install(conf, record, _OTHER)
    edited = conf.read_text().replace(_LINE, 'apparmor_profile="unconfined" # kept on purpose')
    conf.write_text(edited)
    assert ca.undo_unconfined(conf, record).outcome == "left_changed"
    assert conf.read_text() == edited
    assert not record.exists()


def test_undo_with_the_setting_already_removed_by_the_person_is_quiet(tmp_path: Path) -> None:
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    _install(conf, record, _OTHER)
    conf.write_text(_OTHER)
    result = ca.undo_unconfined(conf, record)
    assert result.outcome == "stale_record_removed" and result.message == ""
    assert conf.read_text() == _OTHER and not record.exists()


def test_undo_without_a_record_changes_nothing_and_says_what_it_found(tmp_path: Path) -> None:
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    before = f'[containers]\n{_LINE}\nlog_driver = "journald"\n'
    conf.write_text(before)
    result = ca.undo_unconfined(conf, record)
    assert result.outcome == "no_record_unconfined"
    assert conf.read_text() == before
    assert result.message == ca.unmanaged_unconfined_note(conf)
    assert "\n" not in result.message  # one plain sentence
    assert str(conf) in result.message
    assert "AppArmor" in result.message and "may have set" in result.message
    assert _LINE in result.message


def test_undo_without_a_record_and_without_the_setting_is_quiet(tmp_path: Path) -> None:
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    conf.write_text(_OTHER)
    result = ca.undo_unconfined(conf, record)
    assert result.outcome == "nothing" and result.message == ""
    assert conf.read_text() == _OTHER
    assert ca.undo_unconfined(tmp_path / "missing.conf", record).outcome == "nothing"


def test_a_second_undo_is_quiet_and_changes_nothing(tmp_path: Path) -> None:
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    _install(conf, record, _OTHER)
    ca.undo_unconfined(conf, record)
    after = conf.read_bytes()
    second = ca.undo_unconfined(conf, record)
    assert second.outcome == "nothing" and second.message == ""
    assert conf.read_bytes() == after


def test_undo_keeps_the_mode_of_the_conf(tmp_path: Path) -> None:
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    _install(conf, record, _OTHER)
    conf.chmod(0o640)
    ca.undo_unconfined(conf, record)
    assert stat.S_IMODE(conf.stat().st_mode) == 0o640


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        "[]",
        json.dumps({"previous": "line", "line": 'log_driver = "x"'}),
        json.dumps({"previous": "line", "line": 'apparmor_profile = "a"\nlog = 1'}),
        json.dumps({"previous": "sideways"}),
        "x" * 100_000,
    ],
)
def test_a_record_that_is_not_ours_is_not_acted_on(tmp_path: Path, content: str) -> None:
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    before = f"[containers]\n{_LINE}\n"
    conf.write_text(before)
    record.write_text(content)
    result = ca.undo_unconfined(conf, record)
    assert result.outcome == "bad_record"
    assert conf.read_text() == before
    assert record.read_text() == content  # left for the person to look at


def test_a_record_that_is_a_symlink_is_not_followed(tmp_path: Path) -> None:
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    target = tmp_path / "elsewhere"
    target.write_text(json.dumps({"previous": "absent"}))
    record.symlink_to(target)
    before = f"[containers]\n{_LINE}\n"
    conf.write_text(before)
    assert ca.undo_unconfined(conf, record).outcome == "bad_record"
    assert conf.read_text() == before and target.exists()


def test_a_failing_write_keeps_the_record_and_the_conf(tmp_path: Path) -> None:
    if _IS_ROOT:
        pytest.skip("root ignores directory permissions")
    confdir = tmp_path / "etc"
    confdir.mkdir()
    conf, record = confdir / "containers.conf", tmp_path / "previous"
    _install(conf, record, _OTHER)
    installed = conf.read_bytes()
    confdir.chmod(0o555)
    try:
        result = ca.undo_unconfined(conf, record)
    finally:
        confdir.chmod(0o755)
    assert result.outcome == "write_failed"
    assert conf.read_bytes() == installed and record.exists()


# ── the command line the uninstaller calls ───────────────────────────────────


def _cli(
    tmp_path: Path, *args: str, conf: Path, record: Path | None
) -> subprocess.CompletedProcess:
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "HAL0_APPARMOR_CONF": str(conf)}
    if record is not None:
        env["HAL0_APPARMOR_RECORD"] = str(record)
    return subprocess.run(
        [sys.executable, "-I", ca.__file__, *args],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def test_cli_undo_restores_and_prints_one_line(tmp_path: Path) -> None:
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    _install(conf, record, _OTHER)
    proc = _cli(tmp_path, "--undo", conf=conf, record=record)
    assert proc.returncode == 0, proc.stderr
    assert conf.read_bytes() == _OTHER.encode() and not record.exists()
    assert len(proc.stdout.strip().splitlines()) == 1
    assert "apparmor_profile" in proc.stdout
    again = _cli(tmp_path, "--undo", conf=conf, record=record)
    assert again.returncode == 0 and again.stdout == "" and again.stderr == ""


def test_cli_undo_without_a_record_prints_the_sentence_and_changes_nothing(tmp_path: Path) -> None:
    conf = tmp_path / "containers.conf"
    conf.write_text(f"[containers]\n{_LINE}\n")
    proc = _cli(tmp_path, "--undo", conf=conf, record=tmp_path / "none")
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == ca.unmanaged_unconfined_note(conf)
    assert conf.read_text() == f"[containers]\n{_LINE}\n"


def test_cli_undo_never_runs_the_podman_fix(tmp_path: Path) -> None:
    """``--undo`` must not fall through to the smoke test and its remediation."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    marker = tmp_path / "podman-ran"
    podman = bin_dir / "podman"
    podman.write_text(f"#!/bin/sh\necho ran > '{marker}'\nexit 1\n")
    podman.chmod(0o755)
    conf = tmp_path / "containers.conf"
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "HAL0_APPARMOR_CONF": str(conf),
        "HAL0_APPARMOR_RECORD": str(tmp_path / "previous"),
    }
    proc = subprocess.run(
        [sys.executable, "-I", ca.__file__, "--undo"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert not marker.exists() and not conf.exists()
