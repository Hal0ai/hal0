"""Shared fixtures for the hermes-provision test suite.

After the D hardened-perms env seam (hal0-agentenv), the provisioner's env
writers (``_write_secrets_env`` / ``_write_driver_env``) branch on
``os.geteuid()``: root writes the root:root files directly, an unprivileged
process delegates to ``sudo -n hal0-agentenv``. CI runs pytest as a NON-root
user, so without this fixture every pre-existing test that reaches those writers
would fall into the seam branch and shell out to sudo.

Default the whole suite to euid == 0 — the unchanged, historical direct-write
path these tests were written against. The dedicated seam tests in
``test_hermes_env_seam.py`` (and the gateway/ownership tests that already set
euid explicitly) override per-test, which takes precedence over this autouse
default for the duration of that test.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hal0.agents import hermes_provision as hp


@pytest.fixture(autouse=True)
def _soul_record_in_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the default profile's SOUL.md render record out of the real state directory."""
    monkeypatch.setattr(hp, "SOUL_RENDER_RECORD", tmp_path / "state" / "soul-render.sha256")


@pytest.fixture(autouse=True)
def _euid_root_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run hermes-provision tests as if euid == 0 (the direct-write path).

    Takes the test's OWN ``monkeypatch`` rather than an independent
    ``patch.object`` context: ``hp.os`` IS the global :mod:`os` module, and a
    per-test override set through ``monkeypatch`` would otherwise be undone
    AFTER this fixture had already restored the real ``geteuid`` — re-installing
    the euid-0 stub process-wide for every test that followed in the same xdist
    worker. One monkeypatch instance makes the undo order LIFO and correct.
    """
    monkeypatch.setattr(hp.os, "geteuid", lambda: 0)
    # The fake root above would make install_hermes/bootstrap_cli refuse to run
    # the phases (they run as the service account only); these tests drive the
    # phases, so the refusal is off here. test_root_provisioning_refused turns
    # it back on.
    monkeypatch.setattr(hp, "_phases_as_root", lambda: False)
    # The fake root above would send every ``hermes config`` call into the
    # runner's root refusal (ADR-0065: root never runs Hermes code). These
    # tests were written against the call hal0 makes as the agent's own
    # account, so default the runner to that direct path; the runner's own
    # tests (``test_hermes_cli_runner.py``) restore the real choice.
    from hal0.agents import hermes_cli_runner

    monkeypatch.setattr(hermes_cli_runner, "run_mode", lambda: "direct")
