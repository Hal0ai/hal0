"""Bridge client store (ADR-0043): bridge.db holds client key hashes.

The store is machine state, so it lives in SQLite rather than TOML. These
tests pin the behaviour the auth layer and the admin CLI/API depend on:
only a hash of each key is stored, a revoked or rotated key stops working,
and the file is created owner-only because it carries credential hashes.
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from hal0.bridge.store import BridgeStore, BridgeStoreError


@pytest.fixture
def store(tmp_path: Path) -> Iterator[BridgeStore]:
    opened = BridgeStore(tmp_path / "bridge.db")
    opened.open()
    yield opened


def test_open_creates_0600_and_is_idempotent(store: BridgeStore, tmp_path: Path) -> None:
    assert oct(os.stat(tmp_path / "bridge.db").st_mode & 0o777) == "0o600"
    store.add_client("keep", created_by="cli")
    store.open()  # second open applies nothing new and keeps the rows
    assert [c.name for c in store.list_clients()] == ["keep"]
    assert oct(os.stat(tmp_path / "bridge.db").st_mode & 0o777) == "0o600"


def test_add_verify_revoke(store: BridgeStore) -> None:
    row, key = store.add_client("claude-code", created_by="cli")
    assert row.revoked_at is None
    assert row.last_seen_at is None
    verified = store.verify_key(key)
    assert verified is not None
    assert verified.name == "claude-code"
    assert verified.last_seen_at is not None
    store.revoke_client("claude-code")
    assert store.verify_key(key) is None


def test_add_existing_or_revoked_is_409(store: BridgeStore) -> None:
    store.add_client("x", created_by="cli")
    with pytest.raises(BridgeStoreError) as live:
        store.add_client("x", created_by="cli")
    assert live.value.code == "bridge.client_exists"
    store.revoke_client("x")
    with pytest.raises(BridgeStoreError) as revoked:
        store.add_client("x", created_by="cli")
    assert revoked.value.code == "bridge.client_exists"


def test_rotate_invalidates_old_key_and_refuses_revoked(store: BridgeStore) -> None:
    _, old = store.add_client("r", created_by="cli")
    _, new = store.rotate_client("r")
    assert store.verify_key(old) is None
    assert store.verify_key(new) is not None
    store.revoke_client("r")
    with pytest.raises(BridgeStoreError) as revoked:
        store.rotate_client("r")
    assert revoked.value.code == "bridge.client_revoked"
    with pytest.raises(BridgeStoreError) as unknown:
        store.rotate_client("nope")
    assert unknown.value.code == "bridge.client_not_found"


def test_invalid_name_and_unknown(store: BridgeStore) -> None:
    with pytest.raises(BridgeStoreError) as bad:
        store.add_client("Bad.Name", created_by="cli")
    assert bad.value.code == "bridge.invalid_name"
    with pytest.raises(BridgeStoreError) as unknown:
        store.revoke_client("nope")
    assert unknown.value.code == "bridge.client_not_found"
    with pytest.raises(BridgeStoreError) as unknown_scopes:
        store.set_scopes("nope", ["memory"])
    assert unknown_scopes.value.code == "bridge.client_not_found"
    assert store.get_client("nope") is None


def test_plaintext_never_stored(store: BridgeStore, tmp_path: Path) -> None:
    _, key = store.add_client("p", created_by="cli")
    db = tmp_path / "bridge.db"
    on_disk = db.read_bytes()
    # WAL mode keeps recent writes in the sidecar until a checkpoint.
    wal = Path(f"{db}-wal")
    if wal.exists():
        on_disk += wal.read_bytes()
    assert key.encode() not in on_disk


def test_scopes_default_normalize_and_set(store: BridgeStore) -> None:
    row, _ = store.add_client("s", created_by="cli")
    assert row.scopes == frozenset({"agents", "memory"})
    row, _ = store.add_client("t", created_by="cli", scopes=["admin"])
    assert row.scopes == frozenset({"agents", "admin"})  # agents is implied
    assert store.set_scopes("t", ["memory"]).scopes == frozenset({"agents", "memory"})
    with pytest.raises(BridgeStoreError) as bad:
        store.add_client("u", created_by="cli", scopes=["root"])
    assert bad.value.code == "bridge.invalid_scope"
    assert store.get_client("u") is None
    with pytest.raises(BridgeStoreError) as bad_set:
        store.set_scopes("t", ["root"])
    assert bad_set.value.code == "bridge.invalid_scope"
    unchanged = store.get_client("t")
    assert unchanged is not None
    assert unchanged.scopes == frozenset({"agents", "memory"})
    _, new = store.rotate_client("t")
    verified = store.verify_key(new)
    assert verified is not None
    assert verified.scopes == frozenset({"agents", "memory"})


def test_rotate_keeps_note_and_created_fields(store: BridgeStore) -> None:
    before, _ = store.add_client("n", created_by="cli", note="laptop")
    after, _ = store.rotate_client("n")
    assert after.note == "laptop"
    assert after.created_at == before.created_at
    assert after.created_by == "cli"


def test_verify_rejects_malformed_forged_and_mismatched_keys(store: BridgeStore) -> None:
    _, key = store.add_client("a", created_by="cli")
    _, other = store.add_client("b", created_by="cli")
    assert store.verify_key("sk-not-a-bridge-key") is None
    assert store.verify_key("hal0bk_a.forged-token") is None
    # b's token under a's embedded name: the hash matches no row for "a"
    assert store.verify_key("hal0bk_a." + other.split(".", 1)[1]) is None
    assert store.verify_key(key) is not None


def test_list_and_as_dict(store: BridgeStore) -> None:
    store.add_client("b", created_by="cli", scopes=["memory"])
    store.add_client("a", created_by="api")
    store.revoke_client("a")
    rows = store.list_clients()
    assert [r.name for r in rows] == ["a", "b"]
    a = rows[0].as_dict()
    assert a["name"] == "a"
    assert a["created_by"] == "api"
    assert a["revoked_at"] is not None
    assert rows[1].as_dict()["scopes"] == ["agents", "memory"]
    assert "key_hash" not in a


@pytest.mark.parametrize(
    "name",
    [
        "hermes",
        "pi",
        "admin",
        "anonymous",
        "hal0",
        "hal0-cli",
        "hal0-doctor",
        "shared",
        "unknown",
        "unresolved",
        "hermes__scout",
    ],
)
def test_reserved_names_are_refused(store: BridgeStore, name: str) -> None:
    """The bridge identity is the bare client name; a reserved one aliases a built-in's memory."""
    with pytest.raises(BridgeStoreError) as refused:
        store.add_client(name, created_by="cli")
    assert refused.value.code == "bridge.invalid_name"
    assert "reserved name" in refused.value.message
    assert store.list_clients() == []


class _Clock:
    """A settable ``time.time`` for the store module."""

    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def test_verify_stamps_last_seen_at_most_once_a_minute(
    store: BridgeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-0043: the per-request verify is a read; ``last_seen_at`` moves at most every 60 s."""
    from hal0.bridge import store as store_mod

    clock = _Clock(1_800_000_000.0)
    monkeypatch.setattr(store_mod, "time", SimpleNamespace(time=clock))
    _row, key = store.add_client("cc", created_by="t")

    first = store.verify_key(key)
    assert first is not None and first.last_seen_at == clock.now

    # Within the window: the row comes back as read and no UPDATE runs.
    updates: list[str] = []
    real_connect = store_mod.connect

    @contextlib.contextmanager
    def _tracing_connect(path: Path) -> Iterator[sqlite3.Connection]:
        with real_connect(path) as conn:
            conn.set_trace_callback(
                lambda sql: (
                    updates.append(sql) if sql.lstrip().upper().startswith("UPDATE") else None
                )
            )
            yield conn

    monkeypatch.setattr(store_mod, "connect", _tracing_connect)
    clock.now += store_mod.LAST_SEEN_RESOLUTION_S - 1
    fresh = store.verify_key(key)
    assert fresh is not None and fresh.last_seen_at == first.last_seen_at
    assert updates == []

    # Past the window: one UPDATE, and the row reflects it.
    clock.now += 2
    stale = store.verify_key(key)
    assert stale is not None and stale.last_seen_at == clock.now
    assert len(updates) == 1


def test_verify_fast_path_still_refuses_a_revoked_key(store: BridgeStore) -> None:
    _row, key = store.add_client("cc", created_by="t")
    assert store.verify_key(key) is not None
    store.revoke_client("cc")
    assert store.verify_key(key) is None


def test_verify_restamps_after_a_clock_step_backwards(
    store: BridgeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``last_seen_at`` in the future (the clock stepped back) is stale, not fresh forever."""
    from hal0.bridge import store as store_mod

    clock = _Clock(1_800_000_000.0)
    monkeypatch.setattr(store_mod, "time", SimpleNamespace(time=clock))
    _row, key = store.add_client("cc", created_by="t")
    store.verify_key(key)
    clock.now -= 3600
    again = store.verify_key(key)
    assert again is not None and again.last_seen_at == clock.now


# ── reviving a revoked hal0-managed client (#3622) ─────────────────────────


@pytest.fixture
def fake_managed(monkeypatch: pytest.MonkeyPatch) -> None:
    """hal0 ships no revivable managed client in 2.0 (the Pi and Open WebUI arms are gone), so
    the revive path is exercised with a clearly fake name added to the managed set."""
    import hal0.bridge.store as bridge_store

    monkeypatch.setattr(
        bridge_store,
        "MANAGED_CLIENTS",
        bridge_store.MANAGED_CLIENTS | {("fake-managed", "system:fake-managed")},
    )


def test_revive_lifts_the_revocation_of_a_managed_client_on_the_same_row(
    store: BridgeStore, fake_managed: None
) -> None:
    row, old = store.add_client("fake-managed", created_by="system:fake-managed", scopes=["memory"])
    store.revoke_client("fake-managed")
    assert store.verify_key(old) is None

    revived = store.revive_client("fake-managed")

    assert revived.revoked_at is None
    # Same row: name, owner, scopes, note and creation time are kept.
    assert revived.created_by == row.created_by
    assert revived.scopes == row.scopes
    assert revived.note == row.note
    assert revived.created_at == row.created_at
    # No key verifies until the owner's next step issues one: a rotate works now.
    assert store.verify_key(old) is None
    _rotated, new = store.rotate_client("fake-managed")
    assert new != old
    assert store.verify_key(new) is not None


def test_the_old_key_never_verifies_after_a_revive(
    store: BridgeStore, tmp_path: Path, fake_managed: None
) -> None:
    from hal0.bridge import keys

    _row, old = store.add_client("fake-managed", created_by="system:fake-managed")
    store.revoke_client("fake-managed")
    store.revive_client("fake-managed")
    assert store.verify_key(old) is None
    # The old hash is gone from the file: no row of any name holds it.
    with contextlib.closing(sqlite3.connect(tmp_path / "bridge.db")) as conn:
        hashes = [r[0] for r in conn.execute("SELECT key_hash FROM clients")]
    assert keys.hash_key(old) not in hashes
    assert len(hashes) == 1
    # A key issued after the revive dies on the next revoke, and stays dead
    # across a second revive.
    _rotated, new = store.rotate_client("fake-managed")
    store.revoke_client("fake-managed")
    store.revive_client("fake-managed")
    assert store.verify_key(new) is None
    assert store.verify_key(old) is None


def test_revive_refuses_a_live_client(store: BridgeStore, fake_managed: None) -> None:
    _row, key = store.add_client("fake-managed", created_by="system:fake-managed")
    with pytest.raises(BridgeStoreError) as exc:
        store.revive_client("fake-managed")
    assert exc.value.code == "bridge.client_not_revoked"
    assert store.verify_key(key) is not None  # nothing changed: not a second way to rotate


def test_revive_refuses_a_client_an_operator_made(store: BridgeStore) -> None:
    store.add_client("claude-code", created_by="api:admin")
    store.revoke_client("claude-code")
    with pytest.raises(BridgeStoreError) as exc:
        store.revive_client("claude-code")
    assert exc.value.code == "bridge.client_not_managed"
    assert "add a new client" in exc.value.message
    assert store.get_client("claude-code").revoked_at is not None  # type: ignore[union-attr]


def test_revive_refuses_an_unknown_name(store: BridgeStore) -> None:
    with pytest.raises(BridgeStoreError) as exc:
        store.revive_client("nobody")
    assert exc.value.code == "bridge.client_not_found"


def test_revive_refuses_a_system_owner_hal0_does_not_list(store: BridgeStore) -> None:
    """Any process of the service account can mint a ``system:`` owner through
    the mint helper; only hal0's own (name, owner) pairs are revived."""
    for name, owner in (("evil", "system:anything"), ("evil2", "system:fake-other")):
        store.add_client(name, created_by=owner)
        store.revoke_client(name)
        with pytest.raises(BridgeStoreError) as exc:
            store.revive_client(name)
        assert exc.value.code == "bridge.client_not_managed"
        assert store.get_client(name).revoked_at is not None  # type: ignore[union-attr]


def test_every_system_owner_in_the_source_is_a_listed_managed_client() -> None:
    """A new hal0-managed client must be added to MANAGED_CLIENTS, or revive
    refuses it; a listed one must still exist in the source."""
    import re

    from hal0.bridge.store import MANAGED_CLIENTS

    src = Path(__file__).resolve().parents[2] / "src" / "hal0"
    owners: set[str] = set()
    for path in src.rglob("*.py"):
        if path.name == "store.py" and path.parent.name == "bridge":
            continue
        owners.update(re.findall(r'"(system:[a-z0-9_-]+)"', path.read_text(encoding="utf-8")))
    listed = {owner for _name, owner in MANAGED_CLIENTS}
    assert owners == listed, f"system: owners in src {sorted(owners)} != listed {sorted(listed)}"
    for name, owner in MANAGED_CLIENTS:
        assert owner == f"system:{name}"
