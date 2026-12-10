"""Per-agent standing instructions: the text of a Hermes profile's SOUL.md."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hal0.activity import AuditStore
from hal0.agents import instructions
from hal0.api import auth as auth_mod
from hal0.api.middleware import error_codes
from hal0.api.routes.agents2 import router
from hal0.identity import Grants, IdentityStore

ADMIN = "admin-key-for-instructions-tests"
OP = {"Authorization": f"Bearer {ADMIN}"}


def _principal(scope, *, verify_bridge=True):  # type: ignore[no-untyped-def]
    headers = {k.decode(): v.decode() for k, v in scope["headers"]}
    tier = "admin" if headers.get("authorization") == f"Bearer {ADMIN}" else "anon"
    return auth_mod.AuthPrincipal(tier=tier, source="test")


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hermes = tmp_path / "hermes-home"
    (hermes / "profiles" / "scout").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(hermes))
    return hermes


@pytest.fixture
def app(tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FastAPI]:
    monkeypatch.setenv("HAL0_HOME", str(tmp_path / "hal0"))
    monkeypatch.setenv("HAL0_REQUIRE_AUTH", "1")
    monkeypatch.setattr(auth_mod, "resolve_principal", _principal)
    app = FastAPI()
    error_codes.install(app)
    app.include_router(router)
    app.state.identity = IdentityStore(tmp_path / "hal0.db")
    audit = AuditStore(tmp_path / "activity.db")
    audit.init_schema()
    app.state.audit = audit
    store = app.state.identity
    store.create_agent("hermes", "hermes-profile", Grants())
    store.create_agent("scout", "hermes-profile", Grants())
    store.create_agent("ghost", "hermes-profile", Grants())  # no profile directory
    store.create_agent("claude-code", "claude-code", Grants())
    yield app


@pytest.fixture
def client(app: FastAPI) -> TestClient:
    return TestClient(app)


def _url(name: str) -> str:
    return f"/api/identity/agents/{name}/instructions"


def test_each_profile_keeps_its_own_text(client: TestClient, home: Path) -> None:
    assert client.get(_url("scout"), headers=OP).json()["text"] == ""
    assert client.put(_url("scout"), json={"text": "Be terse."}, headers=OP).status_code == 200
    assert client.put(_url("hermes"), json={"text": "Be kind."}, headers=OP).status_code == 200
    assert (home / "profiles" / "scout" / "SOUL.md").read_text() == "Be terse."
    assert (home / "SOUL.md").read_text() == "Be kind."
    assert client.get(_url("scout"), headers=OP).json()["text"] == "Be terse."
    assert client.get(_url("hermes"), headers=OP).json()["text"] == "Be kind."


def test_only_the_operator_reads_or_writes(client: TestClient) -> None:
    assert client.get(_url("scout")).status_code in (401, 403)
    assert client.put(_url("scout"), json={"text": "x"}).status_code in (401, 403)


def test_unknown_agents_and_other_kinds_are_refused(client: TestClient, home: Path) -> None:
    assert client.get(_url("nobody"), headers=OP).status_code == 404
    assert client.put(_url("claude-code"), json={"text": "x"}, headers=OP).status_code == 400
    assert client.get(_url("ghost"), headers=OP).status_code == 404  # agent without a profile
    assert not (home / "profiles" / "ghost").exists()


def test_the_text_is_validated(client: TestClient, home: Path) -> None:
    big = "x" * (instructions.INSTRUCTIONS_CAP + 1)
    assert client.put(_url("scout"), json={"text": big}, headers=OP).status_code == 400
    assert client.put(_url("scout"), json={"text": "a\x00b"}, headers=OP).status_code == 400
    with pytest.raises(instructions.InstructionsError):
        instructions.validate("lone surrogate \ud800")
    assert client.put(_url("scout"), json={"text": 3}, headers=OP).status_code == 422
    assert not (home / "profiles" / "scout" / "SOUL.md").exists()
    ok = "y" * instructions.INSTRUCTIONS_CAP
    assert client.put(_url("scout"), json={"text": ok}, headers=OP).status_code == 200


def test_the_audit_records_the_profile_and_size_never_the_text(
    client: TestClient, app: FastAPI
) -> None:
    secret = "the launch code is swordfish"
    assert client.put(_url("scout"), json={"text": secret}, headers=OP).status_code == 200
    rows = app.state.audit.query(action="agent.instructions")
    assert len(rows) == 1
    blob = " ".join(str(v) for v in dict(rows[0]).values())
    assert "scout" in blob and str(len(secret)) in blob
    assert "swordfish" not in blob


def test_a_link_is_never_followed(client: TestClient, home: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("untouched")
    soul = home / "profiles" / "scout" / "SOUL.md"
    soul.symlink_to(outside)
    r = client.put(_url("scout"), json={"text": "new"}, headers=OP)
    assert outside.read_text() == "untouched"  # replaced as a link, never written through
    assert r.status_code == 200 and not soul.is_symlink() and soul.read_text() == "new"
    # A linked profile directory is refused whole.
    real = tmp_path / "elsewhere"
    real.mkdir()
    (home / "profiles" / "linked").symlink_to(real)
    client.app.state.identity.create_agent("linked", "hermes-profile", Grants())
    assert client.put(_url("linked"), json={"text": "x"}, headers=OP).status_code in (400, 404)
    assert list(real.iterdir()) == []


def test_a_linked_home_directory_is_refused(
    client: TestClient, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = tmp_path / "real-home"
    (real / "profiles").mkdir(parents=True)
    link = tmp_path / "link-home"
    link.symlink_to(real)
    monkeypatch.setenv("HERMES_HOME", str(link))
    r = client.put(_url("hermes"), json={"text": "x"}, headers=OP)
    assert r.status_code == 400
    assert not (real / "SOUL.md").exists()


def test_an_agent_name_cannot_walk_the_path(home: Path) -> None:
    for bad in ("../x", "..", "a/b", "scout/../..", ".hidden", ""):
        with pytest.raises(instructions.InstructionsError):
            instructions.soul_path(bad, home)


def test_a_new_file_gets_the_directory_owner_and_the_seeded_mode(home: Path) -> None:
    instructions.write("scout", "hello", home)
    soul = home / "profiles" / "scout" / "SOUL.md"
    st = soul.stat()
    assert st.st_mode & 0o777 == 0o644
    assert (st.st_uid, st.st_gid) == (os.stat(soul.parent).st_uid, os.stat(soul.parent).st_gid)
    soul.chmod(0o600)  # a rewrite keeps the mode of the file it replaces
    instructions.write("scout", "again", home)
    assert soul.stat().st_mode & 0o777 == 0o600
    assert instructions.read("scout", home) == "again"
