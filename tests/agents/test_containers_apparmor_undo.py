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
import threading
from pathlib import Path

import pytest

from hal0.agents import containers_apparmor as ca

_STDERR = (
    "Error: default OCI runtime spec: install profile containers-default apparmor: exit status 243"
)
_LINE = 'apparmor_profile = "unconfined"'
#: Read at import: the suite's autouse fixtures fake ``os.geteuid`` later.
_IS_ROOT = os.geteuid() == 0
#: The undo believes a record owned by root or by the account running it. The
#: suite's autouse fixtures fake ``os.geteuid`` to 0 for these tests, so the
#: in-process tests name the real account through the ``record_owner`` parameter;
#: the tests of the default owner set fake ``geteuid`` themselves, and the command
#: line tests run in a real subprocess with no override at all.
_OWNER = os.geteuid()


def _undo(conf: Path, record: Path, **kw) -> ca.UndoResult:
    kw.setdefault("record_owner", _OWNER)
    return ca.undo_unconfined(conf, record, **kw)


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
    result = _undo(conf, record)
    assert result.outcome == "restored"
    assert conf.read_bytes() == _OTHER.encode()
    assert not record.exists()


def test_undo_removes_the_section_hal0_had_to_add(tmp_path: Path) -> None:
    original = '[engine]\nruntime = "crun"\n'
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    _install(conf, record, original)
    assert conf.read_text().endswith(f"[containers]\n{_LINE}\n")
    assert _undo(conf, record).outcome == "restored"
    assert conf.read_bytes() == original.encode()


def test_undo_removes_a_file_that_hal0_created_and_nobody_touched(tmp_path: Path) -> None:
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    _install(conf, record)
    assert conf.exists()
    result = _undo(conf, record)
    assert result.outcome == "removed_file"
    assert not conf.exists() and not record.exists()


def test_undo_keeps_a_file_hal0_created_once_the_person_added_to_it(tmp_path: Path) -> None:
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    _install(conf, record)
    with conf.open("a", encoding="utf-8") as fh:
        fh.write('[network]\ndns = ["9.9.9.9"]\n')
    assert _undo(conf, record).outcome == "restored"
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
    assert _undo(conf, record).outcome == "restored"
    assert conf.read_bytes() == original.encode()
    assert not record.exists()


def test_undo_leaves_a_value_the_person_changed_since(tmp_path: Path) -> None:
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    _install(conf, record, _OTHER)
    edited = conf.read_text().replace(_LINE, 'apparmor_profile = "my-profile"')
    conf.write_text(edited)
    result = _undo(conf, record)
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
    assert _undo(conf, record).outcome == "left_changed"
    assert conf.read_text() == edited
    assert not record.exists()


def test_undo_with_the_setting_already_removed_by_the_person_is_quiet(tmp_path: Path) -> None:
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    _install(conf, record, _OTHER)
    conf.write_text(_OTHER)
    result = _undo(conf, record)
    assert result.outcome == "stale_record_removed" and result.message == ""
    assert conf.read_text() == _OTHER and not record.exists()


def test_undo_without_a_record_changes_nothing_and_says_what_it_found(tmp_path: Path) -> None:
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    before = f'[containers]\n{_LINE}\nlog_driver = "journald"\n'
    conf.write_text(before)
    result = _undo(conf, record)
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
    result = _undo(conf, record)
    assert result.outcome == "nothing" and result.message == ""
    assert conf.read_text() == _OTHER
    assert _undo(tmp_path / "missing.conf", record).outcome == "nothing"


def test_a_second_undo_is_quiet_and_changes_nothing(tmp_path: Path) -> None:
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    _install(conf, record, _OTHER)
    _undo(conf, record)
    after = conf.read_bytes()
    second = _undo(conf, record)
    assert second.outcome == "nothing" and second.message == ""
    assert conf.read_bytes() == after


def test_undo_keeps_the_mode_of_the_conf(tmp_path: Path) -> None:
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    _install(conf, record, _OTHER)
    conf.chmod(0o640)
    _undo(conf, record)
    assert stat.S_IMODE(conf.stat().st_mode) == 0o640


_BEFORE = f"[containers]\n{_LINE}\n"


def _valid(**changes: object) -> dict[str, object]:
    """A record the undo accepts (the one ``_write_record`` produces for a replaced line)."""
    record: dict[str, object] = {
        "version": 1,
        "setting": "apparmor_profile",
        "previous": "line",
        "line": 'apparmor_profile = "containers-default"',
        "file_created": False,
        "section_added": False,
    }
    record.update(changes)
    return record


@pytest.mark.parametrize(
    "content",
    [
        pytest.param("not json", id="not-json"),
        pytest.param("[]", id="not-an-object"),
        pytest.param(json.dumps(_valid(version=2)), id="version"),
        pytest.param(json.dumps(_valid(setting="log_driver")), id="setting"),
        pytest.param(json.dumps(_valid(file_created="yes")), id="file_created"),
        pytest.param(json.dumps(_valid(section_added="no")), id="section_added"),
        pytest.param(json.dumps(_valid(previous="sideways")), id="previous"),
        pytest.param(json.dumps(_valid(previous="absent")), id="absent-with-a-line"),
        pytest.param(json.dumps(_valid(line=None)), id="line-without-a-line"),
        pytest.param(json.dumps(_valid(line='log_driver = "x"')), id="not-the-setting"),
        pytest.param(
            json.dumps(_valid(line='apparmor_profile = "a"\nlog_driver = "x"')), id="newline"
        ),
        pytest.param(json.dumps(_valid(line='apparmor_profile = "a\x00"')), id="nul"),
        pytest.param(json.dumps(_valid(line='apparmor_profile = "a\x1b[0m"')), id="control"),
        pytest.param(
            json.dumps(_valid(line='apparmor_profile = "' + "x" * 401 + '"')), id="overlong-line"
        ),
        pytest.param(json.dumps(_valid(pad="x" * 5000)), id="oversize"),
        # json.dumps writes a lone surrogate as the escape \ud800; decoded, it cannot be
        # encoded to UTF-8 again when the line is put back.
        pytest.param(json.dumps(_valid(line='apparmor_profile = "a\ud800b"')), id="surrogate-low"),
        pytest.param(json.dumps(_valid(line='apparmor_profile = "a\udfffb"')), id="surrogate-high"),
    ],
)
def test_a_record_that_is_not_ours_is_not_acted_on(tmp_path: Path, content: str) -> None:
    """Every case is one valid record with exactly one thing wrong (see the control below)."""
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    conf.write_text(_BEFORE)
    record.write_text(content)
    result = _undo(conf, record)
    assert result.outcome == "bad_record"
    assert conf.read_text() == _BEFORE
    assert record.read_text() == content  # left for the person to look at


def test_the_unchanged_valid_record_is_acted_on(tmp_path: Path) -> None:
    """The control for the cases above: without the one fault, the undo goes ahead."""
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    conf.write_text(_BEFORE)
    record.write_text(json.dumps(_valid()))
    assert _undo(conf, record).outcome == "restored"
    assert conf.read_text() == '[containers]\napparmor_profile = "containers-default"\n'
    assert not record.exists()


def test_a_record_that_is_a_symlink_is_not_followed(tmp_path: Path) -> None:
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    target = tmp_path / "elsewhere"
    target.write_text(json.dumps(_valid()))  # fully valid: only the link makes it unwelcome
    record.symlink_to(target)
    conf.write_text(_BEFORE)
    assert _undo(conf, record).outcome == "bad_record"
    assert conf.read_text() == _BEFORE and target.exists()


def test_a_record_that_is_a_fifo_does_not_hang_the_undo(tmp_path: Path) -> None:
    """A blocking open of a FIFO would stall the uninstaller for its whole 60 s."""
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    conf.write_text(_BEFORE)
    os.mkfifo(record)
    box: list[ca.UndoResult] = []
    worker = threading.Thread(target=lambda: box.append(_undo(conf, record)), daemon=True)
    worker.start()
    try:
        worker.join(timeout=5)  # its own short limit: a regression fails fast
        assert not worker.is_alive(), "the undo blocked on the FIFO"
    finally:
        if worker.is_alive():  # let a blocked open return so the thread does not linger
            os.close(os.open(record, os.O_RDWR))
            worker.join(timeout=5)
    assert box and box[0].outcome == "bad_record"
    assert conf.read_text() == _BEFORE


def test_a_record_owned_by_another_account_is_not_acted_on(tmp_path: Path) -> None:
    """The fixture is owned by this account; the expected owner is passed as another uid."""
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    conf.write_text(_BEFORE)
    record.write_text(json.dumps(_valid()))
    result = _undo(conf, record, record_owner=_OWNER + 1)
    assert result.outcome == "bad_record"
    assert conf.read_text() == _BEFORE and record.exists()


def test_the_default_trusted_owners_are_root_and_the_account_running_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ca.os, "geteuid", lambda: 1234)
    assert ca._trusted_record_owners() == frozenset({0, 1234})
    monkeypatch.setattr(ca.os, "geteuid", lambda: 0)
    assert ca._trusted_record_owners() == frozenset({0})  # as root: root only


def test_by_default_a_record_owned_by_the_running_account_is_believed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No injected owner: the default set holds the account that wrote the fixture."""
    monkeypatch.setattr(ca.os, "geteuid", lambda: _OWNER)
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    conf.write_text(_BEFORE)
    record.write_text(json.dumps(_valid()))
    assert ca.undo_unconfined(conf, record).outcome == "restored"


@pytest.mark.skipif(_IS_ROOT, reason="as root the fixture's owner is root, which is trusted")
def test_by_default_a_record_owned_outside_the_trusted_set_is_not_acted_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The running account is faked to another uid, so this account's file is a stranger's."""
    monkeypatch.setattr(ca.os, "geteuid", lambda: _OWNER + 1)
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    conf.write_text(_BEFORE)
    record.write_text(json.dumps(_valid()))
    assert ca.undo_unconfined(conf, record).outcome == "bad_record"
    assert conf.read_text() == _BEFORE and record.exists()


# A previous line an operator may well have had: a tab, or a non-ASCII comment.
@pytest.mark.parametrize(
    "previous",
    [
        pytest.param('apparmor_profile\t=\t"containers-default"\t# tabbed', id="tabs"),
        pytest.param('apparmor_profile = "containers-default" # café — note', id="non-ascii"),
    ],
)
def test_a_previous_line_with_a_tab_or_non_ascii_text_survives_install_then_undo(
    tmp_path: Path, previous: str
) -> None:
    original = f'[containers]\nlog_driver = "journald"\n{previous}\n\n[engine]\n'
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    _install(conf, record, original)
    assert ca._apparmor_already_unconfined(conf)
    result = _undo(conf, record)
    assert result.outcome == "restored"
    assert conf.read_bytes() == original.encode("utf-8")
    assert not record.exists()


@pytest.mark.parametrize(
    "char",
    [
        pytest.param("\x00", id="nul"),
        pytest.param("\n", id="newline"),
        pytest.param("\r", id="carriage-return"),
        pytest.param("\x1b", id="escape"),
        pytest.param("\x7f", id="del"),
        pytest.param("\x0b", id="vertical-tab"),
        pytest.param("\x0c", id="form-feed"),
    ],
)
def test_a_record_line_with_a_control_character_other_than_tab_is_refused(
    tmp_path: Path, char: str
) -> None:
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    conf.write_text(_BEFORE)
    content = json.dumps(_valid(line=f'apparmor_profile = "a{char}b"'))
    record.write_text(content)
    assert _undo(conf, record).outcome == "bad_record"
    assert conf.read_text() == _BEFORE and record.read_text() == content


def test_a_record_line_with_next_line_is_one_in_line_character(tmp_path: Path) -> None:
    """U+0085 is not in the refused set (the other side of the rule): restored as one character."""
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    conf.write_text(_BEFORE)
    previous = 'apparmor_profile = "a\x85b"'
    record.write_text(json.dumps(_valid(line=previous)))
    result = _undo(conf, record)
    assert result.outcome == "restored"
    assert conf.read_bytes() == f"[containers]\n{previous}\n".encode()
    assert not record.exists()


def test_a_record_that_is_not_valid_utf8_is_a_bad_record(tmp_path: Path) -> None:
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    conf.write_text(_BEFORE)
    content = json.dumps(_valid(line='apparmor_profile = "a@b"')).encode().replace(b"@", b"\xff")
    record.write_bytes(content)
    assert _undo(conf, record).outcome == "bad_record"
    assert conf.read_text() == _BEFORE and record.read_bytes() == content


def test_the_longest_accepted_previous_line_of_four_byte_characters_survives(
    tmp_path: Path,
) -> None:
    """400 characters of 4 bytes each, written as UTF-8, fit the record cap and come back."""
    tail = "\U0001f600" * 400
    previous = f"apparmor_profile ={tail}"
    original = f"[containers]\n{previous}\n"
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    _install(conf, record, original)
    assert record.exists()
    assert record.stat().st_size <= ca._RECORD_MAX_BYTES
    result = _undo(conf, record)
    assert result.outcome == "restored"
    assert conf.read_bytes() == original.encode("utf-8")
    assert not record.exists()


def test_a_hard_linked_record_is_not_acted_on(tmp_path: Path) -> None:
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    conf.write_text(_BEFORE)
    record.write_text(json.dumps(_valid()))
    os.link(record, tmp_path / "alias")
    assert _undo(conf, record).outcome == "bad_record"
    assert conf.read_text() == _BEFORE and record.exists()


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
        result = _undo(conf, record)
    finally:
        confdir.chmod(0o755)
    assert result.outcome == "write_failed"
    assert conf.read_bytes() == installed and record.exists()


def test_the_success_message_says_what_podman_does_now_and_the_line_to_put_back(
    tmp_path: Path,
) -> None:
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    _install(conf, record, _OTHER)
    message = _undo(conf, record).message
    assert "confines containers again" not in message
    assert "default AppArmor profile" in message
    assert f"put {_LINE} back under [containers]" in message
    assert "could not start" in message


def test_the_restored_message_shows_the_line_it_put_back(tmp_path: Path) -> None:
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    _install(conf, record, '[containers]\n  apparmor_profile = "containers-default" # mine\n')
    message = _undo(conf, record).message
    assert 'apparmor_profile = "containers-default" # mine' in message


def test_the_restored_message_says_what_podman_does_now_and_the_line_to_put_back(
    tmp_path: Path,
) -> None:
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    _install(conf, record, '[containers]\napparmor_profile = "containers-default"\n')
    message = _undo(conf, record).message
    assert "podman now uses that earlier value" in message
    assert "could not start" in message
    # The restored line is still in the file: the person must replace it, not add a second key.
    assert f"replace the restored line with {_LINE}" in message
    assert "back under [containers]" not in message
    assert "default AppArmor profile" not in message  # that is the removal wording


def test_without_a_record_an_unreadable_conf_is_not_mentioned(tmp_path: Path) -> None:
    conf = tmp_path / "containers.conf"
    conf.mkdir()  # exists, cannot be read as text
    result = _undo(conf, tmp_path / "previous")
    assert result.outcome == "nothing" and result.message == ""


def test_with_a_record_an_unreadable_conf_is_still_reported(tmp_path: Path) -> None:
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    conf.mkdir()
    record.write_text(json.dumps(_valid()))
    assert _undo(conf, record).outcome == "unreadable"


def test_a_record_that_cannot_be_removed_is_one_line_not_a_traceback(tmp_path: Path) -> None:
    if _IS_ROOT:
        pytest.skip("root ignores directory permissions")
    recdir = tmp_path / "etc-hal0"
    recdir.mkdir()
    conf, record = tmp_path / "containers.conf", recdir / "previous"
    _install(conf, record, _OTHER)
    recdir.chmod(0o555)
    try:
        result = _undo(conf, record)
    finally:
        recdir.chmod(0o755)
    assert result.outcome == "restored"
    assert conf.read_bytes() == _OTHER.encode()  # the conf was restored before the record
    assert "could not be removed" in result.message and str(record) in result.message
    assert "\nTraceback" not in result.message


def test_the_restore_is_synced_to_disk_before_the_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    _install(conf, record, _OTHER)
    events: list[str] = []
    real_fsync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(os, "fsync", lambda fd: (events.append("fsync"), real_fsync(fd))[1])
    monkeypatch.setattr(
        os, "replace", lambda src, dst: (events.append("replace"), real_replace(src, dst))[1]
    )
    assert _undo(conf, record).outcome == "restored"
    assert events[:2] == ["fsync", "replace"]


def test_a_failed_conf_write_takes_the_record_with_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A record for a change that never happened would make a later undo trust a look-alike."""
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"

    def boom(path: Path, content: str) -> None:
        assert record.exists()  # the record is written first
        raise OSError("disk full")

    monkeypatch.setattr(ca, "_atomic_write", boom)
    with pytest.raises(OSError, match="disk full"):
        ca._write_apparmor_unconfined(conf, record_path=record)
    assert not record.exists()
    assert not conf.exists()


# ── a failed restore says what to do by hand ─────────────────────────────────


def _unwritable_undo(tmp_path: Path, original: str) -> ca.UndoResult:
    confdir = tmp_path / "etc"
    confdir.mkdir()
    conf, record = confdir / "containers.conf", tmp_path / "previous"
    _install(conf, record, original)
    confdir.chmod(0o555)
    try:
        return _undo(conf, record)
    finally:
        confdir.chmod(0o755)


@pytest.mark.skipif(_IS_ROOT, reason="root ignores directory permissions")
def test_a_failed_restore_names_the_line_to_delete_and_promises_no_retry(tmp_path: Path) -> None:
    result = _unwritable_undo(tmp_path, _OTHER)
    assert result.outcome == "write_failed"
    assert "later uninstall" not in result.message and "try again" not in result.message
    assert f"delete the line {_LINE} under [containers]" in result.message


@pytest.mark.skipif(_IS_ROOT, reason="root ignores directory permissions")
def test_a_failed_restore_names_the_line_to_put_back(tmp_path: Path) -> None:
    previous = 'apparmor_profile = "containers-default"'
    result = _unwritable_undo(tmp_path, f"[containers]\n{previous}\n")
    assert result.outcome == "write_failed"
    assert f"replace the line {_LINE} under [containers] with {previous}" in result.message
    assert "later uninstall" not in result.message


# ── containers.conf that is a symlink ────────────────────────────────────────


def _linked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: int = 0o755
) -> tuple[Path, Path]:
    """conf is a link to a real file in a directory of ``mode``; the suite's account is trusted."""
    monkeypatch.setattr(ca.os, "geteuid", lambda: _OWNER)
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    real = real_dir / "containers.conf"
    real.write_text(_OTHER)
    real_dir.chmod(mode)
    conf = tmp_path / "containers.conf"
    conf.symlink_to(real)
    return conf, real


def test_install_and_undo_write_through_a_link_to_a_root_only_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conf, real = _linked(tmp_path, monkeypatch)
    record = tmp_path / "previous"
    _install(conf, record)
    assert conf.is_symlink() and conf.resolve() == real.resolve()
    assert _LINE in real.read_text()
    assert ca.undo_unconfined(conf, record).outcome == "restored"
    assert conf.is_symlink()
    assert real.read_bytes() == _OTHER.encode()


def test_install_refuses_a_link_whose_target_directory_others_can_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conf, real = _linked(tmp_path, monkeypatch, mode=0o777)
    record = tmp_path / "previous"
    with pytest.raises(OSError, match="symlink"):
        ca._write_apparmor_unconfined(conf, record_path=record)
    assert conf.is_symlink() and real.read_text() == _OTHER
    assert not record.exists()


def test_install_refuses_a_link_when_a_directory_above_the_target_is_writable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The target's own directory is root-only, but whoever can write the one
    above it can rename that directory away and put their own in its place."""
    monkeypatch.setattr(ca.os, "geteuid", lambda: _OWNER)
    outer = tmp_path / "outer"
    inner = outer / "inner"
    inner.mkdir(parents=True)
    real = inner / "containers.conf"
    real.write_text(_OTHER)
    conf = tmp_path / "containers.conf"
    conf.symlink_to(real)
    outer.chmod(0o775)  # group-writable, not sticky
    try:
        with pytest.raises(OSError, match=r"symlink.*parent directory .*outer"):
            ca._write_apparmor_unconfined(conf, record_path=tmp_path / "previous")
    finally:
        outer.chmod(0o755)
    assert conf.is_symlink() and real.read_text() == _OTHER
    # The same layout with the directory above locked down is written through.
    ca._write_apparmor_unconfined(conf)
    assert _LINE in real.read_text()


def test_a_sticky_directory_above_the_target_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """/tmp-style: world-writable but sticky, so a stranger cannot swap the entry."""
    monkeypatch.setattr(ca.os, "geteuid", lambda: _OWNER)
    outer = tmp_path / "outer"
    inner = outer / "inner"
    inner.mkdir(parents=True)
    real = inner / "containers.conf"
    real.write_text(_OTHER)
    conf = tmp_path / "containers.conf"
    conf.symlink_to(real)
    outer.chmod(0o1777)
    try:
        assert ca._conf_target(conf) == real.resolve()
    finally:
        outer.chmod(0o755)


def test_install_refuses_a_link_to_a_file_another_account_owns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conf, real = _linked(tmp_path, monkeypatch)
    monkeypatch.setattr(ca.os, "geteuid", lambda: _OWNER + 1)  # the file is now a stranger's
    with pytest.raises(OSError, match="symlink"):
        ca._write_apparmor_unconfined(conf, record_path=tmp_path / "previous")
    assert conf.is_symlink() and real.read_text() == _OTHER


def test_install_refuses_a_dangling_link(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ca.os, "geteuid", lambda: _OWNER)
    conf = tmp_path / "containers.conf"
    conf.symlink_to(tmp_path / "gone")
    with pytest.raises(OSError, match="symlink"):
        ca._write_apparmor_unconfined(conf, record_path=tmp_path / "previous")
    assert conf.is_symlink() and not (tmp_path / "gone").exists()


def test_undo_leaves_a_file_hal0_created_alone_when_it_is_reached_through_a_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """hal0 did not create the link: deleting its target would leave the
    person's link pointing at nothing, and delete a file in another tree."""
    monkeypatch.setattr(ca.os, "geteuid", lambda: _OWNER)
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    _install(conf, record)  # record: hal0 created the file
    created = conf.read_bytes()
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    real = real_dir / "containers.conf"
    real.write_bytes(created)
    conf.unlink()
    conf.symlink_to(real)
    result = _undo(conf, record)
    assert conf.is_symlink() and real.read_bytes() == created
    assert result.outcome == "left_link", result.message
    assert str(real) in result.message and str(conf) in result.message
    assert _LINE in result.message
    assert not record.exists()


def test_undo_refuses_a_link_that_became_unsafe_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conf, real = _linked(tmp_path, monkeypatch)
    record = tmp_path / "previous"
    _install(conf, record)
    installed = real.read_bytes()
    real.parent.chmod(0o777)
    try:
        result = _undo(conf, record)
    finally:
        real.parent.chmod(0o755)
    assert result.outcome == "write_failed"
    assert "symlink" in result.message
    assert conf.is_symlink() and real.read_bytes() == installed


# ── the command line the uninstaller calls ───────────────────────────────────


def _cli(
    tmp_path: Path, *args: str, conf: Path, record: Path | None
) -> subprocess.CompletedProcess:
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "HAL0_APPARMOR_CONF": str(conf),
    }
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


def test_cli_undo_on_an_ascii_only_stdout_still_exits_zero(tmp_path: Path) -> None:
    """The message may carry non-ASCII; a failing print must not turn a done undo into exit 1."""
    original = '[containers]\napparmor_profile = "containers-default" # café — note\n'
    conf, record = tmp_path / "containers.conf", tmp_path / "previous"
    _install(conf, record, original)
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "HAL0_APPARMOR_CONF": str(conf),
        "HAL0_APPARMOR_RECORD": str(record),
        "PYTHONIOENCODING": "ascii",  # ignored under -I, so run the script by path from -c
    }
    code = (
        "import runpy, sys; sys.argv = [sys.argv[1], '--undo']; "
        "runpy.run_path(sys.argv[0], run_name='__main__')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code, ca.__file__],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        check=False,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert conf.read_bytes() == original.encode("utf-8")
    assert not record.exists()
    assert b"apparmor_profile" in proc.stdout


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
