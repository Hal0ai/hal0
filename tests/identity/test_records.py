from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from hal0.identity import Grants, IdentityStore


@pytest.fixture
def store(tmp_path: Path) -> IdentityStore:
    s = IdentityStore(tmp_path / "hal0.db")
    s.create_agent("claude-code", "claude-code", Grants(tools=("hal0-agents.run",)))
    return s


def test_agent_name_rules(store: IdentityStore) -> None:
    with pytest.raises(ValueError):
        store.create_agent("Bad Name", "codex", Grants())
    with pytest.raises(ValueError):
        store.create_agent("claude-code", "codex", Grants())  # duplicate


def test_add_install_returns_raw_key_once(store: IdentityStore, tmp_path: Path) -> None:
    install, raw = store.add_install("claude-code", "macbook")
    assert raw.startswith("h0k_") and len(raw) >= 40
    assert install.key_hash != raw
    assert raw not in repr(store.list_installs("claude-code"))
    with sqlite3.connect(tmp_path / "hal0.db") as conn:
        dump = "\n".join(str(r) for r in conn.execute("SELECT * FROM identity_install"))
    assert raw not in dump


def test_labels_unique_per_agent(store: IdentityStore) -> None:
    store.create_agent("codex", "codex", Grants())
    store.add_install("claude-code", "macbook")
    with pytest.raises(ValueError):
        store.add_install("claude-code", "macbook")
    store.add_install("codex", "macbook")


def test_label_reusable_after_revoke(store: IdentityStore) -> None:
    install, _ = store.add_install("claude-code", "macbook")
    store.revoke_install(install.id)
    store.add_install("claude-code", "macbook")


def test_rotate_invalidates_old_key(store: IdentityStore) -> None:
    install, old = store.add_install("claude-code", "macbook")
    new = store.rotate_install(install.id)
    assert new != old and new.startswith("h0k_")
    assert store.find_install_by_key(old) is None
    found = store.find_install_by_key(new)
    assert found is not None and found.id == install.id


def test_rotate_revoked_refused(store: IdentityStore) -> None:
    install, _ = store.add_install("claude-code", "macbook")
    store.revoke_install(install.id)
    with pytest.raises(ValueError):
        store.rotate_install(install.id)


def test_installs_share_agent_grants(store: IdentityStore) -> None:
    a, _ = store.add_install("claude-code", "macbook")
    b, _ = store.add_install("claude-code", "devops")
    agent = store.get_agent("claude-code")
    assert agent is not None
    assert {a.agent, b.agent} == {"claude-code"}
    updated = store.update_grants("claude-code", Grants(shared="read"))
    assert store.get_agent("claude-code") == updated
    assert updated.grants.shared == "read"


def test_grants_reject_unknown_field() -> None:
    with pytest.raises(ValueError):
        Grants.from_dict({"admin": True})


def test_model_key_is_returned_once_and_only_its_hash_kept(store: IdentityStore) -> None:
    install, _ = store.add_install("claude-code", "laptop")
    raw = store.mint_model_key(install.id)
    assert raw.startswith("h0m_")
    kept = store.list_installs("claude-code")[0].model_key_hash
    assert kept is not None and raw not in kept
    store.revoke_install(install.id)
    with pytest.raises(KeyError):
        store.mint_model_key(install.id)


@pytest.mark.parametrize("name", ["operator", "unknown"])
def test_reserved_agent_names_are_refused(tmp_path: Path, name: str) -> None:
    store = IdentityStore(tmp_path / "hal0.db")
    with pytest.raises(ValueError, match="reserved"):
        store.create_agent(name, "claude-code", Grants())
    assert store.get_agent(name) is None


@pytest.mark.parametrize(
    "name",
    [
        "operator",
        "unknown",
        "admin",
        "anonymous",
        "shared",
        "unresolved",
        "hal0",
        "hal0-cli",
        "hal0x",
    ],
)
def test_every_reserved_name_and_prefix_is_refused(tmp_path: Path, name: str) -> None:
    store = IdentityStore(tmp_path / "hal0.db")
    with pytest.raises(ValueError, match="reserved"):
        store.create_agent(name, "claude-code", Grants())
    assert store.get_agent(name) is None


def test_hermes_prefix_is_reserved_and_hermes_itself_is_not() -> None:
    from hal0.identity import is_reserved_agent_name

    assert is_reserved_agent_name("hermes__work")
    assert not is_reserved_agent_name("hermes")
    assert not is_reserved_agent_name("pi")


def test_hermes_is_accepted(tmp_path: Path) -> None:
    store = IdentityStore(tmp_path / "hal0.db")
    assert store.create_agent("hermes", "hermes-profile", Grants()).name == "hermes"


def test_a_stored_agent_under_a_reserved_name_still_loads(tmp_path: Path) -> None:
    db = tmp_path / "hal0.db"
    store = IdentityStore(db)
    from hal0.db.connection import connect, tx

    with connect(db) as conn, tx(conn):
        conn.execute(
            "INSERT INTO identity_agent (name, kind, grants, created_at) VALUES (?,?,?,?)",
            ("admin", "claude-code", "{}", "2026-01-01T00:00:00+00:00"),
        )
    assert store.get_agent("admin") is not None
    assert [a.name for a in store.list_agents()] == ["admin"]
    install, _ = store.add_install("admin", "laptop")
    assert install.agent == "admin"
