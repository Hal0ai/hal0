"""The default Hermes profile is wired like a new one: the keyed plugin, no older MCP pair (#4597)."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any

import pytest
import yaml

from hal0.agents import hermes_default_wire as dw
from hal0.identity import Grants, IdentityStore

OLD = {
    "mcp_servers": {
        "hal0-admin": {
            "url": "u",
            "headers": {"X-hal0-Agent-Key": "SECRET-A", "X-hal0-Agent": "hermes"},
        },
        "hal0-memory": {"url": "u", "headers": {"X-hal0-Agent-Key": "SECRET-A"}},
        "mine": {"url": "x"},
    },
    "memory": {"provider": "hal0-memory", "memory_enabled": True},
    "hal0": {"agent_key": {"agent": "hermes", "key": "SECRET-A"}, "wire_mcp": True},
}


def test_retire_removes_only_the_older_wiring() -> None:
    base: dict[str, Any] = yaml.safe_load(yaml.safe_dump(OLD))
    assert dw.retire_old_wiring(base) is True
    assert base == {
        "mcp_servers": {"mine": {"url": "x"}},
        "memory": {"memory_enabled": True},
        "hal0": {"wire_mcp": True},
    }
    assert dw.retire_old_wiring(base) is False


def test_retire_drops_empty_containers() -> None:
    base: dict[str, Any] = {
        "mcp_servers": {"hal0-admin": {}},
        "hal0": {"agent_key": {"agent": "hermes"}},
    }
    assert dw.retire_old_wiring(base) is True
    assert base == {}


def test_a_memory_provider_the_operator_chose_stays() -> None:
    base: dict[str, Any] = {"memory": {"provider": "honcho"}}
    assert dw.retire_old_wiring(base) is False
    assert base == {"memory": {"provider": "honcho"}}


def test_layer_adds_the_plugin_and_keeps_the_operators_list() -> None:
    assert dw.config_layer({})["plugins"] == {"enabled": ["hal0"]}
    assert dw.config_layer({"plugins": {"enabled": ["x"]}})["plugins"] == {"enabled": ["x", "hal0"]}
    assert "plugins" not in dw.config_layer({"plugins": {"enabled": ["hal0", "x"]}})
    # a value that is not a list is the operator's to fix
    assert "plugins" not in dw.config_layer({"plugins": {"enabled": "hal0"}})


def test_layer_leaves_an_operator_tool_search_choice() -> None:
    assert dw.config_layer({})["tools"] == {"tool_search": {"enabled": "off"}}
    assert "tools" not in dw.config_layer({"tools": {"tool_search": {"enabled": "on"}}})


def test_converge_config_is_idempotent_and_keeps_mode(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump({**OLD, "plugins": {"enabled": ["mine"]}}))
    cfg.chmod(0o600)
    assert dw.converge_config(cfg) is True
    data = yaml.safe_load(cfg.read_text())
    assert data["plugins"]["enabled"] == ["mine", "hal0"]
    assert set(data["mcp_servers"]) == {"mine"}
    assert "SECRET-A" not in cfg.read_text()
    assert "X-hal0-Agent-Key" not in cfg.read_text()
    assert stat.S_IMODE(cfg.stat().st_mode) == 0o600
    before = cfg.read_bytes()
    assert dw.converge_config(cfg) is False
    assert cfg.read_bytes() == before


def test_converge_config_does_not_write_through_a_link(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere.yaml"
    target.write_text("plugins: {enabled: []}\n")
    cfg = tmp_path / "config.yaml"
    cfg.symlink_to(target)
    with pytest.raises(Exception):  # noqa: B017 - refused, not followed
        dw.converge_config(cfg)
    assert target.read_text() == "plugins: {enabled: []}\n"


@pytest.fixture
def store(tmp_path: Path) -> IdentityStore:
    s = IdentityStore(tmp_path / "id.db")
    s.create_agent("hermes", "hermes-profile", Grants())
    return s


def test_provision_files_writes_bundle_key_and_env(tmp_path: Path, store: IdentityStore) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / ".env").write_text("API_SERVER_KEY=abc\n")
    (home / ".env").chmod(0o600)
    out = dw.provision_files(store, "hermes", home)
    assert out == {"changed": True, "error": None}
    assert (home / "plugins" / "hal0" / "plugin.yaml").is_file()
    key = home / "hal0-agent.key"
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    raw = key.read_text().strip()
    install = store.find_install_by_key(raw)
    assert install is not None and install.agent == "hermes"
    env = (home / ".env").read_text()
    assert f"HAL0_AGENT_KEY_FILE={key}" in env
    assert "HAL0_AGENT_NAME=hermes" in env
    assert "API_SERVER_KEY=abc" in env
    assert raw not in env


def test_second_pass_changes_nothing_and_mints_nothing(
    tmp_path: Path, store: IdentityStore
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / ".env").write_text("")
    (home / ".env").chmod(0o600)
    dw.provision_files(store, "hermes", home)
    snapshot = {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}
    installs = len(store.list_installs("hermes"))
    assert dw.provision_files(store, "hermes", home) == {"changed": False, "error": None}
    assert {p: p.read_bytes() for p in home.rglob("*") if p.is_file()} == snapshot
    assert len(store.list_installs("hermes")) == installs


def test_a_revoked_key_is_replaced(tmp_path: Path, store: IdentityStore) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / ".env").write_text("")
    (home / ".env").chmod(0o600)
    dw.provision_files(store, "hermes", home)
    old = (home / "hal0-agent.key").read_text().strip()
    store.revoke_install(store.find_install_by_key(old).id)  # type: ignore[union-attr]
    dw.provision_files(store, "hermes", home)
    new = (home / "hal0-agent.key").read_text().strip()
    assert new != old
    assert store.find_install_by_key(new).revoked_at is None  # type: ignore[union-attr]


def test_a_failure_names_the_class_never_a_key(
    tmp_path: Path, store: IdentityStore, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "missing"
    out = dw.provision_files(store, "hermes", home)
    assert out["error"]
    assert "hal0-agent" not in repr(out)
    assert os.path.exists(home) is False


def test_retired_plaintext_keys_stop_working_and_the_new_one_works(
    tmp_path: Path, store: IdentityStore
) -> None:
    _i1, old_a = store.add_install("hermes", "old-a")
    _i2, old_b = store.add_install("hermes", "old-b")
    _i3, other = store.add_install("hermes", "operator-own")
    home = tmp_path / "home"
    home.mkdir()
    (home / ".env").write_text("")
    (home / ".env").chmod(0o600)
    cfg = home / "config.yaml"
    cfg.write_text(
        yaml.safe_dump(
            {
                "mcp_servers": {
                    "hal0-admin": {"headers": {"X-hal0-Agent-Key": old_a}},
                    "hal0-memory": {"headers": {"X-hal0-Agent-Key": old_a}},
                },
                "hal0": {"agent_key": {"agent": "hermes", "key": old_b}},
            }
        )
    )
    cfg.chmod(0o600)
    dw.provision_files(store, "hermes", home)
    new = dw.read_key_file(home)
    assert new and dw.converge_config(cfg, store, "hermes", new) is True
    live = lambda raw: store.find_install_by_key(raw).revoked_at is None  # noqa: E731
    assert not live(old_a) and not live(old_b)
    assert live(new) and live(other)  # the key file's key and an unnamed key stay
    assert old_a not in cfg.read_text() and old_b not in cfg.read_text()
    before = cfg.read_bytes()
    assert dw.converge_config(cfg, store, "hermes", new) is False
    assert cfg.read_bytes() == before and live(new)


def test_a_key_of_another_agent_is_not_revoked(tmp_path: Path, store: IdentityStore) -> None:
    store.create_agent("other", "hermes-profile", Grants())
    _i, foreign = store.add_install("other", "x")
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        yaml.safe_dump({"mcp_servers": {"hal0-admin": {"headers": {"X-hal0-Agent-Key": foreign}}}})
    )
    assert dw.converge_config(cfg, store, "hermes", None) is True
    assert store.find_install_by_key(foreign).revoked_at is None  # type: ignore[union-attr]


def _fake_proc(tmp_path: Path, pid: int, start: int, comm: str = "hermes (gw) x") -> str:
    """A procfs tree: boot at 1000 s, 100 ticks/s, the process started ``start`` s after boot."""
    root = tmp_path / "proc"
    (root / str(pid)).mkdir(parents=True)
    rest = ["S"] + ["0"] * 18 + [str(start * 100)] + ["0"] * 5  # fields 3.. ; 22nd is the start
    (root / str(pid) / "stat").write_text(f"{pid} ({comm}) " + " ".join(rest) + "\n")
    (root / "stat").write_text("cpu 1 2 3\nbtime 1000\n")
    return str(root)


def test_process_start_time_reads_stat_field_22(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "sysconf", lambda name: 100)
    proc = _fake_proc(tmp_path, 7, 50)  # comm holds spaces and a ")"
    assert dw.process_start_time(7, proc) == 1050.0
    assert dw.process_start_time(8, proc) is None


def _gateway_home(tmp_path: Path, pid: int, other: Path | None = None) -> Path:
    import json

    home = tmp_path / "home"
    (home / "plugins" / "hal0").mkdir(parents=True)
    (home / "plugins" / "hal0" / "plugin.yaml").write_text("name: hal0\n")
    (home / "config.yaml").write_text("plugins: {enabled: [hal0]}\n")
    (home / "gateway.pid").write_text(json.dumps({"pid": pid, "hermes_home": str(other or home)}))
    return home


def _stale(home: Path, proc: str, monkeypatch: pytest.MonkeyPatch) -> str | None:
    real = dw.process_start_time
    monkeypatch.setattr(dw, "process_start_time", lambda pid: real(pid, proc))
    monkeypatch.setattr(os, "sysconf", lambda name: 100)
    return dw.stale_gateway_message(home)


def test_a_gateway_older_than_the_wiring_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The model is offered no hal0 tool until that gateway restarts (#4632)."""
    home = _gateway_home(tmp_path, 7)
    proc = _fake_proc(tmp_path, 7, 50)  # started at 1050
    os.utime(home / "plugins" / "hal0" / "plugin.yaml", (1100, 1100))
    message = _stale(home, proc, monkeypatch)
    assert message is not None and "restart" in message and "pid 7" in message


def test_a_gateway_newer_than_the_wiring_is_fine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _gateway_home(tmp_path, 7)
    proc = _fake_proc(tmp_path, 7, 50)
    for path in (home / "config.yaml", home / "plugins" / "hal0" / "plugin.yaml"):
        os.utime(path, (1000, 1000))
    assert _stale(home, proc, monkeypatch) is None


def test_a_config_rewrite_after_the_gateway_started_is_not_a_finding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every reprovision rewrites config.yaml; only the bundle files date the wiring."""
    home = _gateway_home(tmp_path, 7)
    proc = _fake_proc(tmp_path, 7, 50)  # started at 1050
    os.utime(home / "plugins" / "hal0" / "plugin.yaml", (1000, 1000))
    os.utime(home / "config.yaml", (1200, 1200))
    os.utime(home / "plugins" / "hal0", (1200, 1200))  # __pycache__ written at plugin load
    assert _stale(home, proc, monkeypatch) is None


def test_no_gateway_or_another_homes_gateway_is_not_a_finding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _gateway_home(tmp_path, 7, other=tmp_path / "other")
    proc = _fake_proc(tmp_path, 7, 50)
    os.utime(home / "plugins" / "hal0" / "plugin.yaml", (1100, 1100))
    assert _stale(home, proc, monkeypatch) is None
    (home / "gateway.pid").unlink()
    assert _stale(home, proc, monkeypatch) is None
