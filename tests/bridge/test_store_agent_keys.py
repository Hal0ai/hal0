"""Agent keys in bridge.db (ADR-0065 section 4, #4178).

The box's own agents get a key at the ``agent`` tier, kept like a bridge
client's: only the sha256 is stored, a re-issue or revoke ends the old key at
once. These tests also pin the schema step that adds the table: an upgrade from
schema 2 keeps every existing row, and a release that only knows schema 2 can
still open a database that has schema 3.
"""

from __future__ import annotations

import shutil
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from hal0.bridge import keys
from hal0.bridge.store import MIGRATIONS_DIR, BridgeStore, BridgeStoreError
from hal0.db.connection import connect
from hal0.db.migrate import applied_versions, migrate


@pytest.fixture
def store(tmp_path: Path) -> Iterator[BridgeStore]:
    opened = BridgeStore(tmp_path / "bridge.db")
    opened.open()
    yield opened


def _schema_dir(tmp_path: Path, versions: tuple[int, ...]) -> Path:
    target = tmp_path / f"migrations-{'-'.join(map(str, versions))}"
    target.mkdir()
    for path in MIGRATIONS_DIR.glob("*.sql"):
        if int(path.name.split("_", 1)[0]) in versions:
            shutil.copy(path, target / path.name)
    return target


def test_key_shape_and_name() -> None:
    plain, digest = keys.mint_agent("hermes")
    assert plain.startswith("hal0ag_hermes.")
    assert keys.agent_name_of(plain) == "hermes"
    assert keys.hash_key(plain) == digest
    # A bridge key is not an agent key, and an agent key is not a bridge key.
    bridge_plain, _ = keys.mint("ci")
    assert keys.agent_name_of(bridge_plain) is None
    assert keys.name_of(plain) is None


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "hal0ag_",
        "hal0ag_hermes",
        "hal0ag_hermes.",
        "hal0ag_Hermes.x",
        "hal0ag_.x",
        "hal0bk_hermes.x",
    ],
)
def test_malformed_agent_keys_have_no_name(bad: str) -> None:
    assert keys.agent_name_of(bad) is None


def test_mint_agent_refuses_invalid_name() -> None:
    with pytest.raises(ValueError):
        keys.mint_agent("Not Valid")


def test_issue_verify_and_only_hash_stored(store: BridgeStore, tmp_path: Path) -> None:
    row, plain = store.issue_agent_key("hermes", created_by="provision")
    assert row.name == "hermes"
    assert row.created_by == "provision"
    assert row.rotated_at is None
    assert row.revoked_at is None
    verified = store.verify_agent_key(plain)
    assert verified is not None
    assert verified.name == "hermes"
    assert verified.last_seen_at is not None
    with sqlite3.connect(tmp_path / "bridge.db") as conn:
        stored = conn.execute("SELECT key_hash FROM agent_keys").fetchall()
        dump = "\n".join(conn.iterdump())
    assert stored == [(keys.hash_key(plain),)]
    assert plain not in dump


def test_reissue_ends_old_key_and_keeps_first_issue(store: BridgeStore) -> None:
    first, old = store.issue_agent_key("hermes", created_by="provision")
    second, new = store.issue_agent_key("hermes", created_by="cli")
    assert old != new
    assert store.verify_agent_key(old) is None
    assert store.verify_agent_key(new) is not None
    assert second.created_at == first.created_at
    assert second.created_by == "provision"
    assert second.rotated_at is not None


def test_revoke_then_reissue(store: BridgeStore) -> None:
    _, plain = store.issue_agent_key("pi", created_by="cli")
    revoked = store.revoke_agent_key("pi")
    assert revoked.revoked_at is not None
    assert store.verify_agent_key(plain) is None
    # Revoking again changes nothing.
    assert store.revoke_agent_key("pi").revoked_at == revoked.revoked_at
    # A reinstalled agent gets a key under its own name again.
    row, again = store.issue_agent_key("pi", created_by="cli")
    assert row.revoked_at is None
    assert store.verify_agent_key(again) is not None


def test_revoke_unknown_agent(store: BridgeStore) -> None:
    with pytest.raises(BridgeStoreError) as err:
        store.revoke_agent_key("nobody")
    assert err.value.code == "bridge.agent_key_not_found"


def test_issue_refuses_invalid_name(store: BridgeStore) -> None:
    with pytest.raises(BridgeStoreError) as err:
        store.issue_agent_key("../hermes", created_by="cli")
    assert err.value.code == "bridge.invalid_name"


def test_agent_names_are_not_bound_by_client_reservations(store: BridgeStore) -> None:
    # `hermes` and `pi` are reserved for bridge clients precisely because they
    # are the agents' own names.
    assert keys.is_reserved_name("hermes")
    store.issue_agent_key("hermes", created_by="provision")


def test_a_key_with_another_agents_name_does_not_verify(store: BridgeStore) -> None:
    _, plain = store.issue_agent_key("hermes", created_by="provision")
    store.issue_agent_key("pi", created_by="cli")
    forged = "hal0ag_pi." + plain.split(".", 1)[1]
    assert store.verify_agent_key(forged) is None


def test_bridge_key_never_verifies_as_agent_key(store: BridgeStore) -> None:
    _, bridge_plain = store.add_client("ci", created_by="cli")
    assert store.verify_agent_key(bridge_plain) is None
    _, agent_plain = store.issue_agent_key("hermes", created_by="provision")
    assert store.verify_key(agent_plain) is None


def test_list_agent_keys(store: BridgeStore) -> None:
    store.issue_agent_key("pi", created_by="cli")
    store.issue_agent_key("hermes", created_by="provision")
    assert [r.name for r in store.list_agent_keys()] == ["hermes", "pi"]
    assert store.get_agent_key("absent") is None


def test_upgrade_from_schema_2_keeps_rows(tmp_path: Path) -> None:
    db = tmp_path / "bridge.db"
    with connect(db) as conn:
        migrate(conn, migrations_dir=_schema_dir(tmp_path, (1, 2)))
        assert applied_versions(conn) == {1, 2}
    old = BridgeStore(db)
    _, client_key = old.add_client("ci", created_by="cli")

    BridgeStore(db).open()  # this build's open applies schema 3

    with connect(db) as conn:
        assert applied_versions(conn) == {1, 2, 3}
    upgraded = BridgeStore(db)
    assert upgraded.verify_key(client_key) is not None
    _, plain = upgraded.issue_agent_key("hermes", created_by="provision")
    assert upgraded.verify_agent_key(plain) is not None


def test_a_schema_2_release_opens_a_schema_3_database(tmp_path: Path) -> None:
    """A rollback to a release that ships schemas 1 and 2 only must keep working."""
    db = tmp_path / "bridge.db"
    current = BridgeStore(db)
    current.open()
    _, client_key = current.add_client("ci", created_by="cli")
    current.issue_agent_key("hermes", created_by="provision")

    with connect(db) as conn:
        assert migrate(conn, migrations_dir=_schema_dir(tmp_path, (1, 2))) == []
        assert applied_versions(conn) == {1, 2, 3}
    assert BridgeStore(db).verify_key(client_key) is not None
