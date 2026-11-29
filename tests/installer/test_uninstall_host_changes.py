"""``uninstall.sh`` undoes the two host-wide changes the installer made (#4008).

The installer leaves two changes outside hal0's own directories, on files that
belong to the whole host:

* Avahi: ``/etc/avahi/services/hal0.service`` and ``hal0-addon-*.service``, a
  ``host-name=`` pin (under a marker comment) in ``avahi-daemon.conf``, and the
  group and mode of the services directory;
* podman: ``apparmor_profile = "unconfined"`` in ``containers.conf``, written by
  ``containers_apparmor.py``, which applies to every container on the host.

The rule is "undo only what hal0 demonstrably did". A system-mode uninstall
needs root, so these lift the two functions out of the script by text anchor
(the technique ``test_avahi_hostname.py`` uses for the installer) and run them
in bash against ``tmp_path``, with every path coming from an environment
override and every program a stub on PATH. Nothing here can reach ``/etc``;
the module also skips itself under root, where a wrong path could.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from hal0.agents import containers_apparmor as ca

_IS_ROOT = os.geteuid() == 0  # read at import: the suite's fixtures fake geteuid later
pytestmark = pytest.mark.skipif(_IS_ROOT, reason="a wrong path could reach the real /etc as root")

_REPO = Path(__file__).resolve().parents[2]
_UNINSTALL = _REPO / "installer" / "uninstall.sh"
_INSTALL = _REPO / "installer" / "install.sh"

_LINE = 'apparmor_profile = "unconfined"'


def _function(path: Path, name: str) -> str:
    text = path.read_text(encoding="utf-8")
    start = text.index(f"\n{name}() {{") + 1
    return text[start : text.index("\n}\n", start) + 3]


def _marker() -> str:
    """The installer's marker comment, read from the installer itself."""
    match = re.search(r'local marker="([^"\n]+)"', _function(_INSTALL, "sync_avahi_hostname"))
    assert match, "marker not found in install.sh"
    return match.group(1)


def _exec(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return path


class Box:
    """A throwaway host: Avahi files, containers.conf, a record and stub programs."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.services = root / "avahi" / "services"
        self.avahi_conf = root / "avahi" / "avahi-daemon.conf"
        self.containers_conf = root / "containers" / "containers.conf"
        self.record = root / "hal0" / "containers-apparmor-previous"
        self.lib = root / "lib"
        self.bin = root / "bin"
        self.calls = root / "calls.log"
        self.services.mkdir(parents=True)
        self.containers_conf.parent.mkdir()
        self.bin.mkdir()
        _exec(self.bin / "systemctl", f'echo "systemctl $*" >> "{self.calls}"\nexit 0')
        # Any chgrp/chown/chmod aimed at the services dir is logged and a test
        # fails on it: hal0 has no record of the original group and mode.
        _exec(self.bin / "chgrp", f'echo "chgrp $*" >> "{self.calls}"\nexit 0')
        _exec(self.bin / "chown", f'echo "chown $*" >> "{self.calls}"\nexit 0')
        _exec(self.bin / "hostname", "echo testbox")
        _exec(
            self.bin / "stat",
            'case "$*" in *%G*) echo hal0 ;; *) exec /usr/bin/stat "$@" ;; esac',
        )

    # -- fixtures
    def service(self, name: str, text: str = "<service-group/>\n") -> Path:
        path = self.services / name
        path.write_text(text, encoding="utf-8")
        return path

    def venv_python(self) -> None:
        """The interpreter the uninstaller finds under the lib dir: the suite's own."""
        _exec(self.lib / "venv" / "bin" / "python", f'exec "{sys.executable}" "$@"')

    def set_calls(self) -> list[str]:
        return self.calls.read_text(encoding="utf-8").splitlines() if self.calls.exists() else []

    # -- driving
    def env(self) -> dict[str, str]:
        return {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "HOME": str(self.root),
            "HAL0_AVAHI_CONF": str(self.avahi_conf),
            "HAL0_AVAHI_SERVICES_DIR": str(self.services),
            "HAL0_APPARMOR_CONF": str(self.containers_conf),
            "HAL0_APPARMOR_RECORD": str(self.record),
        }

    def run(self, body: str) -> subprocess.CompletedProcess[str]:
        script = self.root / "drive.sh"
        script.write_text(
            "#!/bin/bash\nset -uo pipefail\nIFS=$'\\n\\t'\n"
            "SOFT_FAILURES=0\n"
            "info() { printf '%s\\n' \"$*\"; }\n"
            "warn() { printf '%s\\n' \"$*\" >&2; }\n"
            'soft_fail() { warn "$*"; SOFT_FAILURES=$((SOFT_FAILURES + 1)); }\n'
            f"LIB_DIR={self.lib}\n"
            f"{_function(_UNINSTALL, 'rm_path')}\n"
            f"{_function(_UNINSTALL, 'undo_avahi_changes')}\n"
            f"{_function(_UNINSTALL, 'undo_containers_apparmor')}\n"
            f"{body}\n",
            encoding="utf-8",
        )
        return subprocess.run(
            ["bash", str(script)],
            env=self.env(),
            cwd=self.root,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )

    def undo_avahi(self) -> subprocess.CompletedProcess[str]:
        return self.run('undo_avahi_changes\necho "soft=${SOFT_FAILURES}"')

    def undo_apparmor(self) -> subprocess.CompletedProcess[str]:
        return self.run('undo_containers_apparmor\necho "soft=${SOFT_FAILURES}"')


@pytest.fixture
def box(tmp_path: Path) -> Box:
    return Box(tmp_path)


def _out(proc: subprocess.CompletedProcess[str]) -> str:
    return proc.stdout + proc.stderr


_CONF = (
    "# avahi-daemon.conf of the distribution\n"
    "[server]\n"
    "#host-name=foo\n"
    "use-ipv4=yes\n"
    "\n"
    "[wide-area]\n"
    "enable-wide-area=yes\n"
)


# ── Avahi service files ──────────────────────────────────────────────────────


def test_removes_hal0_service_and_addon_services_and_keeps_anything_else(box: Box) -> None:
    box.service("hal0.service")
    box.service("hal0-addon-openwebui.service")
    box.service("hal0-addon-comfyui.service")
    other = box.service("ssh.service", "third party\n")
    lookalike = box.service("hal0-other.service", "not an addon name\n")
    proc = box.undo_avahi()
    assert proc.returncode == 0, _out(proc)
    assert sorted(p.name for p in box.services.iterdir()) == ["hal0-other.service", "ssh.service"]
    assert other.read_text() == "third party\n"
    assert lookalike.read_text() == "not an addon name\n"
    assert "soft=0" in proc.stdout


def test_a_service_file_that_is_a_dangling_symlink_is_removed(box: Box) -> None:
    (box.services / "hal0-addon-x.service").symlink_to(box.root / "gone")
    box.undo_avahi()
    assert not (box.services / "hal0-addon-x.service").is_symlink()


# ── the host-name pin ────────────────────────────────────────────────────────


def test_removes_the_marker_and_the_pin_and_nothing_else(box: Box) -> None:
    pinned = _CONF.replace("[server]\n", f"[server]\n{_marker()}\nhost-name=jarvis\n")
    box.avahi_conf.write_text(pinned, encoding="utf-8")
    proc = box.undo_avahi()
    assert proc.returncode == 0, _out(proc)
    assert box.avahi_conf.read_text(encoding="utf-8") == _CONF
    assert "systemctl try-restart avahi-daemon.service" in box.set_calls()
    said = [ln for ln in proc.stdout.splitlines() if "host-name" in ln]
    assert len(said) == 1
    assert str(box.avahi_conf) in said[0] and "system" in said[0] and "default" in said[0]


def test_the_pin_the_installer_writes_is_removed_byte_for_byte(box: Box) -> None:
    """Round trip with the real ``sync_avahi_hostname``: the conf comes back as it was."""
    box.avahi_conf.write_text(_CONF, encoding="utf-8")
    sync = (
        f"{_function(_INSTALL, 'sync_avahi_hostname')}\n"
        'sync_avahi_hostname "jarvis"\n'
        'grep -q "^host-name=jarvis$" "${HAL0_AVAHI_CONF}" || echo "PIN-MISSING"\n'
    )
    proc = box.run(sync)
    assert proc.returncode == 0, _out(proc)
    assert "PIN-MISSING" not in proc.stdout
    assert box.avahi_conf.read_text(encoding="utf-8") != _CONF
    box.undo_avahi()
    assert box.avahi_conf.read_bytes() == _CONF.encode()


def test_a_conf_the_installer_created_from_nothing_is_removed_not_left_with_a_bare_header(
    box: Box,
) -> None:
    """With no avahi-daemon.conf the installer writes [server], the marker and the pin."""
    _exec(box.bin / "avahi-daemon", "exit 0")  # sync_avahi_hostname needs avahi to exist
    assert not box.avahi_conf.exists()
    sync = f"{_function(_INSTALL, 'sync_avahi_hostname')}\nsync_avahi_hostname jarvis\n"
    proc = box.run(sync)
    assert proc.returncode == 0, _out(proc)
    assert (
        box.avahi_conf.read_text(encoding="utf-8") == f"[server]\n{_marker()}\nhost-name=jarvis\n"
    )
    box.calls.unlink(missing_ok=True)
    proc = box.undo_avahi()
    assert proc.returncode == 0, _out(proc)
    assert not box.avahi_conf.exists()
    assert "systemctl try-restart avahi-daemon.service" in box.set_calls()
    assert "soft=0" in proc.stdout
    again = box.undo_avahi()
    assert _out(again).strip() == "soft=0"


def test_a_conf_with_anything_else_in_it_keeps_its_header(box: Box) -> None:
    box.avahi_conf.write_text(
        f"[server]\n{_marker()}\nhost-name=jarvis\n# written by the person\n", encoding="utf-8"
    )
    box.undo_avahi()
    assert box.avahi_conf.read_text(encoding="utf-8") == "[server]\n# written by the person\n"


def test_a_host_name_without_the_marker_is_left_alone_and_silently(box: Box) -> None:
    text = _CONF.replace("[server]\n", "[server]\nhost-name=mine\n")
    box.avahi_conf.write_text(text, encoding="utf-8")
    proc = box.undo_avahi()
    assert box.avahi_conf.read_text(encoding="utf-8") == text
    assert "host-name" not in _out(proc)
    assert box.set_calls() == []


def test_commented_host_name_examples_are_left_alone(box: Box) -> None:
    text = _CONF + "# host-name=example\n#host-name=another\n"
    box.avahi_conf.write_text(text, encoding="utf-8")
    box.undo_avahi()
    assert box.avahi_conf.read_text(encoding="utf-8") == text


def test_a_marker_that_is_not_directly_above_a_host_name_removes_nothing(box: Box) -> None:
    text = _CONF.replace("[server]\n", f"[server]\n{_marker()}\nuse-ipv6=no\nhost-name=mine\n")
    box.avahi_conf.write_text(text, encoding="utf-8")
    proc = box.undo_avahi()
    assert box.avahi_conf.read_text(encoding="utf-8") == text
    assert "host-name" not in _out(proc)


def test_a_commented_host_name_under_the_marker_is_not_the_pin(box: Box) -> None:
    text = _CONF.replace("[server]\n", f"[server]\n{_marker()}\n#host-name=jarvis\n")
    box.avahi_conf.write_text(text, encoding="utf-8")
    box.undo_avahi()
    assert box.avahi_conf.read_text(encoding="utf-8") == text


def test_the_conf_keeps_its_mode(box: Box) -> None:
    box.avahi_conf.write_text(
        _CONF.replace("[server]\n", f"[server]\n{_marker()}\nhost-name=jarvis\n"), encoding="utf-8"
    )
    box.avahi_conf.chmod(0o640)
    box.undo_avahi()
    assert stat.S_IMODE(box.avahi_conf.stat().st_mode) == 0o640


# ── the services directory's group and mode ──────────────────────────────────


def test_group_and_mode_are_reported_and_not_reset(box: Box) -> None:
    """The installer keeps no record of the original group and mode, so none is reset."""
    box.service("hal0.service")
    box.services.chmod(0o775)
    proc = box.undo_avahi()
    assert proc.returncode == 0, _out(proc)
    assert stat.S_IMODE(box.services.stat().st_mode) == 0o775
    assert not any(c.startswith(("chgrp", "chown")) for c in box.set_calls())
    said = [ln for ln in _out(proc).splitlines() if ln.startswith("avahi: ")]
    assert len(said) == 1
    assert "group hal0 and group write access" in said[0] and str(box.services) in said[0]
    assert "chmod g-w" in said[0]


def test_group_write_is_only_claimed_when_the_directory_has_it(box: Box) -> None:
    box.service("hal0.service")
    box.services.chmod(0o755)
    proc = box.undo_avahi()
    said = [ln for ln in _out(proc).splitlines() if ln.startswith("avahi: ")]
    assert len(said) == 1
    assert "group hal0" in said[0] and "write access" not in said[0]
    assert "chmod" not in said[0] and f"chgrp root {box.services}" in said[0]


def test_under_purge_the_group_that_goes_on_confirmation_is_named(box: Box) -> None:
    box.service("hal0.service")
    box.services.chmod(0o775)
    proc = box.run('PURGE=1\nundo_avahi_changes\necho "soft=${SOFT_FAILURES}"')
    said = [ln for ln in _out(proc).splitlines() if ln.startswith("avahi: ")]
    assert len(said) == 1
    assert (
        "if you confirm --purge, the hal0 group is removed, so give the directory back to root"
        in said[0]
    )
    assert "about to" not in said[0]
    assert stat.S_IMODE(box.services.stat().st_mode) == 0o775  # still not reset


def test_a_services_dir_that_is_not_hal0s_group_is_not_mentioned(box: Box) -> None:
    box.service("hal0.service")
    _exec(box.bin / "stat", 'case "$*" in *%G*) echo root ;; *) exec /usr/bin/stat "$@" ;; esac')
    proc = box.undo_avahi()
    assert "avahi: " not in _out(proc)


# ── restart and quiet re-runs ────────────────────────────────────────────────


def test_avahi_is_restarted_after_a_change_and_not_otherwise(box: Box) -> None:
    box.service("hal0.service")
    box.undo_avahi()
    assert box.set_calls() == ["systemctl try-restart avahi-daemon.service"]
    box.calls.unlink()
    second = box.undo_avahi()
    assert box.set_calls() == []
    assert _out(second).strip() == "soft=0"  # the driver's own tally line, nothing else


def test_a_second_run_is_quiet_and_changes_nothing(box: Box) -> None:
    box.service("hal0.service")
    box.service("hal0-addon-a.service")
    box.service("ssh.service")
    box.avahi_conf.write_text(
        _CONF.replace("[server]\n", f"[server]\n{_marker()}\nhost-name=jarvis\n"), encoding="utf-8"
    )
    box.undo_avahi()
    state = (box.avahi_conf.read_bytes(), sorted(p.name for p in box.services.iterdir()))
    box.calls.unlink()
    second = box.undo_avahi()
    assert _out(second).strip() == "soft=0"
    assert (box.avahi_conf.read_bytes(), sorted(p.name for p in box.services.iterdir())) == state
    assert box.set_calls() == []


def test_a_host_without_avahi_is_quiet(box: Box) -> None:
    (box.root / "avahi" / "services").rmdir()
    proc = box.undo_avahi()
    assert proc.returncode == 0
    assert _out(proc).strip() == "soft=0"
    assert box.set_calls() == []


def test_a_file_that_cannot_be_removed_is_a_soft_failure_not_an_abort(box: Box) -> None:
    box.service("hal0.service")
    box.service("hal0-addon-a.service")
    box.services.chmod(0o555)
    try:
        proc = box.undo_avahi()
    finally:
        box.services.chmod(0o755)
    assert proc.returncode == 0, _out(proc)
    assert "soft=2" in proc.stdout
    assert "Could not remove" in proc.stderr


# ── containers.conf ──────────────────────────────────────────────────────────

_OTHER = (
    '# notes\n[engine]\nruntime = "crun"\n\n[containers]\nlog_driver = "journald"\n\n[network]\n'
)


def _install_setting(box: Box, original: str | None) -> None:
    """Let the module itself write the setting and its record, as the installer does."""
    if original is not None:
        box.containers_conf.write_text(original, encoding="utf-8")
    err = "install profile containers-default apparmor: exit status 243"
    replies = iter(
        [
            subprocess.CompletedProcess([], 243, "", err),
            subprocess.CompletedProcess([], 0, "", ""),
        ]
    )
    ca.ensure_podman_apparmor_usable(
        run=lambda argv, **_kw: next(replies),
        conf_path=box.containers_conf,
        record_path=box.record,
    )
    assert box.record.exists()


def test_uninstall_restores_containers_conf_through_the_modules_own_command(box: Box) -> None:
    box.venv_python()
    _install_setting(box, _OTHER)
    proc = box.undo_apparmor()
    assert proc.returncode == 0, _out(proc)
    assert box.containers_conf.read_bytes() == _OTHER.encode()
    assert not box.record.exists()
    assert "soft=0" in proc.stdout
    assert _LINE in proc.stdout


def test_uninstall_puts_a_previous_value_back(box: Box) -> None:
    box.venv_python()
    original = '[containers]\napparmor_profile = "containers-default"\nlog_driver = "x"\n'
    _install_setting(box, original)
    box.undo_apparmor()
    assert box.containers_conf.read_bytes() == original.encode()


def test_uninstall_leaves_a_value_the_person_changed(box: Box) -> None:
    box.venv_python()
    _install_setting(box, _OTHER)
    edited = box.containers_conf.read_text().replace(_LINE, 'apparmor_profile = "mine"')
    box.containers_conf.write_text(edited)
    box.undo_apparmor()
    assert box.containers_conf.read_text() == edited
    assert not box.record.exists()


def test_without_a_record_nothing_changes_and_the_sentence_is_printed(box: Box) -> None:
    box.venv_python()
    before = f'[containers]\n{_LINE}\nlog_driver = "journald"\n'
    box.containers_conf.write_text(before)
    proc = box.undo_apparmor()
    assert box.containers_conf.read_text() == before
    assert ca.unmanaged_unconfined_note(box.containers_conf) in proc.stdout
    assert "soft=0" in proc.stdout


def test_without_a_usable_python_the_same_sentence_is_printed(box: Box) -> None:
    """No venv left: the uninstaller says what it found rather than editing in shell."""
    before = f"[containers]\n{_LINE}\n"
    box.containers_conf.write_text(before)
    proc = box.undo_apparmor()  # no venv python created
    assert box.containers_conf.read_text() == before
    assert ca.unmanaged_unconfined_note(box.containers_conf) in proc.stdout


def test_without_a_usable_python_and_no_setting_it_is_quiet(box: Box) -> None:
    box.containers_conf.write_text(_OTHER)
    proc = box.undo_apparmor()
    assert _out(proc).strip() == "soft=0"
    assert box.containers_conf.read_text() == _OTHER


def test_an_old_module_without_the_undo_is_never_asked_to_run_it(box: Box) -> None:
    """A module from before this change would ignore ``--undo`` and run its podman fix."""
    ran = box.root / "old-python-ran"
    _exec(
        box.lib / "venv" / "bin" / "python",
        f'case "$*" in *-c*) exit 1 ;; esac\necho "$*" > "{ran}"\nexit 0',
    )
    before = f"[containers]\n{_LINE}\n"
    box.containers_conf.write_text(before)
    proc = box.undo_apparmor()
    assert not ran.exists()
    assert ca.unmanaged_unconfined_note(box.containers_conf) in proc.stdout
    assert box.containers_conf.read_text() == before


def test_a_failing_undo_is_a_soft_failure_and_keeps_the_record(box: Box) -> None:
    box.venv_python()
    _install_setting(box, _OTHER)
    installed = box.containers_conf.read_bytes()
    box.containers_conf.parent.chmod(0o555)
    try:
        proc = box.undo_apparmor()
    finally:
        box.containers_conf.parent.chmod(0o755)
    assert proc.returncode == 0, _out(proc)
    assert "soft=1" in proc.stdout
    assert box.containers_conf.read_bytes() == installed and box.record.exists()


def test_a_timed_out_undo_names_the_timeout(box: Box) -> None:
    box.venv_python()
    _install_setting(box, _OTHER)
    # A stand-in for coreutils timeout: the undo itself "runs out of time" (124).
    _exec(box.bin / "timeout", 'case "$*" in *--undo*) exit 124 ;; esac\nshift\nexec "$@"')
    proc = box.undo_apparmor()
    assert "soft=1" in proc.stdout
    assert "60 seconds" in proc.stderr and "see above" not in proc.stderr
    assert box.record.exists()


@pytest.mark.parametrize(
    "conf_text",
    [
        f"[ containers ]\n{_LINE}\n",
        f"[containers]\r\n{_LINE}\r\n",
        f"[ containers ] # mine\r\n  {_LINE}  \r\n",
    ],
)
def test_the_shell_fallback_tolerates_header_spacing_and_crlf(box: Box, conf_text: str) -> None:
    box.containers_conf.write_bytes(conf_text.encode())
    proc = box.undo_apparmor()  # no Python left
    assert ca.unmanaged_unconfined_note(box.containers_conf) in proc.stdout
    assert box.containers_conf.read_bytes() == conf_text.encode()


def test_the_shell_fallback_says_hal0_recorded_it_when_a_record_exists(box: Box) -> None:
    before = f"[containers]\n{_LINE}\n"
    box.containers_conf.write_text(before)
    box.record.parent.mkdir(parents=True, exist_ok=True)
    box.record.write_text("{}\n")
    proc = box.undo_apparmor()  # no Python left
    assert "hal0 recorded setting at install" in proc.stdout and "may have set" not in proc.stdout
    assert str(box.record) in proc.stdout
    assert box.containers_conf.read_text() == before and box.record.exists()


def test_a_second_apparmor_undo_is_quiet(box: Box) -> None:
    box.venv_python()
    _install_setting(box, _OTHER)
    box.undo_apparmor()
    second = box.undo_apparmor()
    assert _out(second).strip() == "soft=0"
    assert box.containers_conf.read_bytes() == _OTHER.encode()


# ── where the steps sit in the script ────────────────────────────────────────


def test_the_steps_run_in_system_mode_before_the_code_and_the_config_go() -> None:
    """The record and the Python live under what the uninstaller removes later."""
    text = _UNINSTALL.read_text(encoding="utf-8")
    body = text.split("# ── Stop + disable units", 1)[1]
    avahi = re.search(r"\n[ \t]+undo_avahi_changes\n", body)
    apparmor = re.search(r"\n[ \t]+undo_containers_apparmor\n", body)
    assert avahi and apparmor, "the two steps are not called"
    call_avahi, call_apparmor = avahi.start(), apparmor.start()
    assert call_avahi < call_apparmor
    # directly inside a system-mode (not --dev) guard, with no else branch
    guard = body.rindex('if [[ "${DEV_MODE}" -eq 0 ]]; then', 0, call_avahi)
    closing = body.index("\nfi\n", guard)
    assert closing > call_apparmor
    assert "\nelse\n" not in body[guard:closing]
    for later in (
        'step "Removing systemd units"',
        'rm_path "${LIB_DIR}"',
        "uninstall_agents\n        for DATA_DIR",
        'rm_path "${DATA_DIR}"',
    ):
        assert body.index(later) > max(call_avahi, call_apparmor), later


def test_a_dev_run_never_touches_the_host_files(tmp_path: Path) -> None:
    """``--dev`` never wrote them, so it never undoes them, overrides or not."""
    box = Box(tmp_path)
    box.service("hal0.service")
    pinned = _CONF.replace("[server]\n", f"[server]\n{_marker()}\nhost-name=jarvis\n")
    box.avahi_conf.write_text(pinned, encoding="utf-8")
    box.containers_conf.write_text(f"[containers]\n{_LINE}\n", encoding="utf-8")
    box.record.parent.mkdir(parents=True)
    box.record.write_text('{"previous": "absent"}\n', encoding="utf-8")
    env = {**box.env(), "HAL0_PREFIX": str(tmp_path / "prefix")}
    proc = subprocess.run(
        ["bash", str(_UNINSTALL), "--dev"],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert proc.returncode == 0, _out(proc)
    assert (box.services / "hal0.service").exists()
    assert box.avahi_conf.read_text(encoding="utf-8") == pinned
    assert box.containers_conf.read_text(encoding="utf-8") == f"[containers]\n{_LINE}\n"
    assert box.record.exists()
    assert box.set_calls() == []
