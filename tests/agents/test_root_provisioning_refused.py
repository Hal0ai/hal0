"""The Hermes provisioning phases do not run as root (#4179)."""

from __future__ import annotations

import os

import pytest

from hal0.agents import hermes_provision as hp


@pytest.fixture
def as_root(monkeypatch: pytest.MonkeyPatch) -> None:
    # conftest switches the refusal off for the phase tests; use the real check
    # under a faked euid 0.
    monkeypatch.setattr(hp, "_phases_as_root", lambda: os.geteuid() == 0)
    monkeypatch.setattr(hp.os, "geteuid", lambda: 0)


def test_install_hermes_refuses_euid_0_before_any_phase(
    as_root: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[str] = []
    monkeypatch.setattr(hp, "BootstrapState", lambda *a, **k: ran.append("state"))
    with pytest.raises(hp.RootProvisioningRefused, match="sudo hal0 agent reprovision hermes"):
        hp.install_hermes()
    assert ran == []


def test_bootstrap_cli_refuses_euid_0_and_says_what_to_run(
    as_root: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(hp, "install_hermes", lambda **_k: pytest.fail("phases ran as root"))
    assert hp.bootstrap_cli(repair=True) == 1
    assert "`sudo hal0 agent reprovision hermes`" in capsys.readouterr().err


def test_a_non_root_euid_is_not_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hp, "_phases_as_root", lambda: os.geteuid() == 0)
    monkeypatch.setattr(hp.os, "geteuid", lambda: 1000)
    assert hp._phases_as_root() is False
