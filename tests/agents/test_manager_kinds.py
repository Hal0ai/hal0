"""Kind-aware single-pick (spec D1): the single-pick guard protects the
daemon/persona/gateway surface, so it applies between daemon-kind agents
only. cli-kind agents install alongside anything."""

from pathlib import Path

import pytest

from hal0.agents import manager as manager_mod
from hal0.agents.manager import AgentManager, agent_kind


class _FakeDriver:
    def __init__(self, name: str) -> None:
        self.name = name

    def install(self, *, bearer_token: str | None = None) -> None:
        pass

    def uninstall(self) -> None:
        pass

    def status(self) -> str:
        return "installed"


@pytest.fixture
def mgr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AgentManager:
    monkeypatch.setattr(manager_mod, "_driver_for", lambda name: _FakeDriver(name))
    return AgentManager(
        etc_root=tmp_path / "etc",
        var_root=tmp_path / "var",
        state_root=tmp_path / "state",
    )


def test_kinds_registry() -> None:
    assert agent_kind("hermes") == "daemon"
    # Unknown names default daemon — fail closed toward the stricter rule.
    assert agent_kind("something-future") == "daemon"


def test_cli_kind_installs_alongside_hermes(mgr: AgentManager, monkeypatch) -> None:
    monkeypatch.setattr(manager_mod, "BUNDLED_AGENTS", ("hermes", "widget"))
    monkeypatch.setattr(manager_mod, "AGENT_KINDS", {"hermes": "daemon", "widget": "cli"})
    mgr.install("hermes")
    rec = mgr.install("widget")  # must NOT raise AgentAlreadyInstalledError
    assert rec.name == "widget"
    assert sorted(r.name for r in mgr.list()) == ["hermes", "widget"]


def test_hermes_installs_alongside_a_cli_agent(mgr: AgentManager, monkeypatch) -> None:
    monkeypatch.setattr(manager_mod, "BUNDLED_AGENTS", ("hermes", "widget"))
    monkeypatch.setattr(manager_mod, "AGENT_KINDS", {"hermes": "daemon", "widget": "cli"})
    mgr.install("widget")
    rec = mgr.install("hermes")  # cli incumbent must not block a daemon
    assert rec.name == "hermes"


def test_daemon_single_pick_still_enforced(
    mgr: AgentManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Simulate a second daemon-kind agent to prove the guard survives.
    monkeypatch.setattr(manager_mod, "BUNDLED_AGENTS", ("hermes", "widget", "otherd"))
    monkeypatch.setattr(
        manager_mod, "AGENT_KINDS", {"hermes": "daemon", "widget": "cli", "otherd": "daemon"}
    )
    mgr.install("hermes")
    with pytest.raises(manager_mod.AgentAlreadyInstalledError):
        mgr.install("otherd")
