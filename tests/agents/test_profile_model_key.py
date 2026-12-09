"""The profile inference key: mint, rotate, revoke, config file mode (#4551)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from hal0.agents import hermes_provision as hp
from hal0.agents import profile_model_key as pmk
from hal0.identity import Grants, IdentityStore


@pytest.fixture
def store(tmp_path: Path) -> IdentityStore:
    s = IdentityStore(tmp_path / "id.db")
    s.create_agent("p", "hermes-profile", Grants(slots=("agent",), default_slot="agent"))
    return s


def test_mint_rotates_and_reuses_one_install(store: IdentityStore) -> None:
    first = pmk.mint(store, "p")
    second = pmk.mint(store, "p")
    assert first != second and first.startswith("h0m_")
    assert store.find_install_by_model_key(first) is None
    found = store.find_install_by_model_key(second)
    assert found is not None and found.agent == "p"
    assert len(store.list_installs("p")) == 1


def test_revoke_ends_the_key_and_mint_after_revoke_works(store: IdentityStore) -> None:
    key = pmk.mint(store, "p")
    pmk.revoke(store, "p")
    found = store.find_install_by_model_key(key)
    assert found is not None and found.revoked_at is not None
    again = pmk.mint(store, "p")
    live = store.find_install_by_model_key(again)
    assert live is not None and live.revoked_at is None


def test_deleting_the_agent_removes_the_key(store: IdentityStore) -> None:
    key = pmk.mint(store, "p")
    store.delete_agent("p")
    assert store.find_install_by_model_key(key) is None


def test_mint_for_a_missing_agent_raises(store: IdentityStore) -> None:
    with pytest.raises(KeyError):
        pmk.mint(store, "nobody")


def test_only_a_hash_is_stored(store: IdentityStore, tmp_path: Path) -> None:
    key = pmk.mint(store, "p")
    assert key.encode() not in (tmp_path / "id.db").read_bytes()


def test_default_agent_is_created_then_only_the_slot_grant_moves(store: IdentityStore) -> None:
    pmk.ensure_default_agent(store, "hermes-x", ["agent", "fast", ""])
    agent = store.get_agent("hermes-x")
    assert agent is not None and agent.grants.slots == ("agent", "fast")
    store.update_grants(
        "hermes-x", Grants(slots=("agent", "fast"), default_slot="fast", shared="read")
    )
    pmk.ensure_default_agent(store, "hermes-x", ["agent", "fast", "big"])
    again = store.get_agent("hermes-x")
    assert again is not None
    assert again.grants.slots == ("agent", "fast", "big")
    assert again.grants.shared == "read" and again.grants.default_slot == "fast"


def test_secure_config_sets_0600_and_refuses_a_link(tmp_path: Path) -> None:
    f = tmp_path / "config.yaml"
    f.write_text("x: 1\n")
    f.chmod(0o644)
    assert pmk.secure_config(f) is True
    assert f.stat().st_mode & 0o777 == 0o600
    target = tmp_path / "elsewhere"
    target.write_text("y")
    target.chmod(0o644)
    link = tmp_path / "linked.yaml"
    link.symlink_to(target)
    assert pmk.secure_config(link) is False
    assert target.stat().st_mode & 0o777 == 0o644
    assert pmk.secure_config(tmp_path / "missing.yaml") is False
    assert os.path.exists(f)


def test_the_layer_carries_the_key_or_the_placeholder() -> None:
    assert hp._discovery_key_layer(True, "h0m_abc")["providers"]["custom"]["api_key"] == "h0m_abc"
    assert hp._discovery_key_layer(True)["providers"]["custom"]["api_key"] == hp.DISCOVERY_API_KEY
    assert hp._discovery_key_layer(False) == {}


def test_default_profile_mint_failure_keeps_the_placeholder_and_reports(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HAL0_HOME", str(tmp_path))

    def boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("h0m_secret-must-not-leak")

    monkeypatch.setattr(pmk, "ensure_default_agent", boom)
    errors: list[str] = []
    assert hp._mint_default_profile_key("hermes", [{"name": "agent"}], True, errors) is None
    assert errors == ["inference key not minted: RuntimeError"]
    assert hp._mint_default_profile_key("hermes", [], False, errors) is None


def test_the_default_profile_keeps_a_live_key_and_replaces_a_dead_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HAL0_HOME", str(tmp_path))
    cfg = tmp_path / "config.yaml"
    errors: list[str] = []
    slots = [{"name": "agent", "type": "llm"}, {"name": "img", "type": "image"}]
    one = hp._mint_default_profile_key("hermes", slots, True, errors, cfg)
    assert one and not errors
    cfg.write_text(f"providers:\n  custom:\n    api_key: {one}\n")
    assert hp._mint_default_profile_key("hermes", slots, True, errors, cfg) == one
    store = IdentityStore()
    agent = store.get_agent("hermes")
    assert agent is not None and agent.grants.slots == ("agent",)
    pmk.revoke(store, "hermes")
    two = hp._mint_default_profile_key("hermes", slots, True, errors, cfg)
    assert two and two != one
    assert store.find_install_by_model_key(two) is not None
    # The placeholder, a missing file and another agent's key all mint.
    cfg.write_text("providers:\n  custom:\n    api_key: hal0-local\n")
    assert hp._mint_default_profile_key("hermes", slots, True, errors, cfg) not in (None, two)


def test_an_unreadable_slot_list_keeps_the_existing_slot_grant(store: IdentityStore) -> None:
    pmk.ensure_default_agent(store, "hermes-x", ["agent"])
    pmk.ensure_default_agent(store, "hermes-x", [])
    kept = store.get_agent("hermes-x")
    assert kept is not None and kept.grants.slots == ("agent",)
    assert kept.grants.default_slot == "agent"
