"""Open WebUI's own sign-in is on for a fresh install, never forced on an old one (#4056).

"Fresh" means there is no ``openwebui.env`` yet. Any file already on disk keeps
its ``WEBUI_AUTH`` line on repair and on ``hal0 update``, whatever it says.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hal0.openwebui.env_writer import (
    NO_SIGN_IN_ENV,
    default_openwebui_env,
    write_openwebui_env,
)


def _auth(path: Path) -> str | None:
    for line in path.read_text().splitlines():
        if line.startswith("WEBUI_AUTH="):
            return line.partition("=")[2]
    return None


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(NO_SIGN_IN_ENV, raising=False)
    monkeypatch.delenv("HAL0_OWUI_TRUSTED_EMAIL_HEADER", raising=False)


@pytest.mark.parametrize("preserve", [False, True])
def test_no_file_yields_sign_in_on(tmp_path: Path, preserve: bool) -> None:
    target = tmp_path / "openwebui.env"
    write_openwebui_env(target, preserve_existing=preserve)
    assert _auth(target) == "True"


def test_existing_file_with_auth_false_stays_false(tmp_path: Path) -> None:
    target = tmp_path / "openwebui.env"
    target.write_text("WEBUI_AUTH=False\nWEBUI_NAME=hal0\n")
    write_openwebui_env(target, preserve_existing=True)
    assert _auth(target) == "False"


def test_file_written_by_the_old_default_stays_false(tmp_path: Path) -> None:
    """A file hal0 wrote before this change, never edited, is left as it is."""
    target = tmp_path / "openwebui.env"
    write_openwebui_env(target)  # fresh -> True
    old = target.read_text().replace("WEBUI_AUTH=True", "WEBUI_AUTH=False")
    target.write_text(old)
    for _ in range(2):  # repair, then update
        write_openwebui_env(target, preserve_existing=True)
    assert _auth(target) == "False"


def test_existing_file_without_the_key_is_not_switched_on(tmp_path: Path) -> None:
    target = tmp_path / "openwebui.env"
    target.write_text("WEBUI_NAME=hal0\n")
    write_openwebui_env(target, preserve_existing=True)
    assert _auth(target) == "False"


def test_existing_file_with_auth_true_stays_true(tmp_path: Path) -> None:
    target = tmp_path / "openwebui.env"
    target.write_text("WEBUI_AUTH=True\n")
    write_openwebui_env(target, preserve_existing=True)
    assert _auth(target) == "True"


def test_explicit_opt_out_on_a_fresh_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(NO_SIGN_IN_ENV, "1")
    target = tmp_path / "openwebui.env"
    write_openwebui_env(target, preserve_existing=True)
    assert _auth(target) == "False"


@pytest.mark.parametrize("value", ["", "0", "no"])
def test_only_one_opts_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv(NO_SIGN_IN_ENV, value)
    assert default_openwebui_env()["WEBUI_AUTH"] == "True"


def test_trusted_header_still_turns_auth_on_over_the_opt_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(NO_SIGN_IN_ENV, "1")
    monkeypatch.setenv("HAL0_OWUI_TRUSTED_EMAIL_HEADER", "X-Forwarded-Email")
    env = default_openwebui_env()
    assert env["WEBUI_AUTH"] == "True"
    assert env["WEBUI_AUTH_TRUSTED_EMAIL_HEADER"] == "X-Forwarded-Email"


def test_default_for_an_existing_install_is_off() -> None:
    assert default_openwebui_env(fresh=False)["WEBUI_AUTH"] == "False"
