from __future__ import annotations

import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hal0.activity import AuditStore
from hal0.api import auth as auth_mod
from hal0.api.middleware import error_codes
from hal0.api.routes.projects2 import router
from hal0.identity import Grants, IdentityStore
from hal0.projects import ProjectStore
from hal0.projects.worktrees import add_child_worktree, open_run_branch
from tests.projects.conftest import commit_file, run_git

ADMIN = "admin-key-for-projects-api-tests"
OP = {"Authorization": f"Bearer {ADMIN}"}


def _principal(scope, *, verify_bridge=True):
    headers = {k.decode(): v.decode() for k, v in scope["headers"]}
    tier = "admin" if headers.get("authorization") == f"Bearer {ADMIN}" else "anon"
    return auth_mod.AuthPrincipal(tier=tier, source="test")


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FastAPI]:
    monkeypatch.setenv("HAL0_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HAL0_REQUIRE_AUTH", "1")
    for k in ("NAME", "EMAIL"):
        monkeypatch.setenv(f"GIT_AUTHOR_{k}", "t")
        monkeypatch.setenv(f"GIT_COMMITTER_{k}", "t@example.invalid")
    monkeypatch.setattr(auth_mod, "resolve_principal", _principal)
    app = FastAPI()
    error_codes.install(app)
    app.include_router(router)
    app.state.identity = IdentityStore(tmp_path / "hal0.db")
    app.state.projects = ProjectStore(tmp_path / "hal0.db")
    audit = AuditStore(tmp_path / "activity.db")
    audit.init_schema()
    app.state.audit = audit
    app.state.identity.create_agent("claude-code", "claude-code", Grants())
    yield app


@pytest.fixture
def client(app: FastAPI) -> TestClient:
    return TestClient(app)


@pytest.fixture
def agent_headers(client: TestClient) -> dict[str, str]:
    _, raw = client.app.state.identity.add_install("claude-code", "box")  # type: ignore[attr-defined]
    return {"Authorization": f"Bearer {raw}"}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "site"
    path.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    commit_file(path, "a.txt", "one\n", "init")
    return path


def _with_run(client: TestClient, repo: Path) -> None:
    assert client.post("/api/projects", json={"path": str(repo)}, headers=OP).status_code == 201
    project = client.app.state.projects.get("site")  # type: ignore[attr-defined]
    open_run_branch(project, "r1", "main")
    wt = add_child_worktree(project, "r1", "c1")
    commit_file(wt, "f.txt", "x\n")
    run_git(repo, "branch", "-f", "hal0/run-r1", "hal0/child-r1-c1")


def test_unauthenticated_is_401(client: TestClient) -> None:
    assert client.get("/api/projects").status_code == 401
    assert client.post("/api/projects", json={"path": "/x"}).status_code == 401


def test_operator_registers_and_changes_policy(client: TestClient, repo: Path) -> None:
    r = client.post("/api/projects", json={"path": str(repo)}, headers=OP)
    assert r.status_code == 201 and r.json()["slug"] == "site"
    assert r.json()["merge_mode"] == "smart"
    r = client.patch(
        "/api/projects/site",
        json={"merge_mode": "manual", "protected_paths": ["secrets/**"]},
        headers=OP,
    )
    assert r.status_code == 200 and r.json()["protected_paths"] == ["secrets/**"]
    assert client.patch("/api/projects/site", json={"path": "/x"}, headers=OP).status_code == 422
    assert (
        client.post("/api/projects", json={"path": "/nonexistent"}, headers=OP).status_code == 400
    )


def test_agent_cannot_change_policy_or_register(
    client: TestClient, repo: Path, agent_headers: dict[str, str]
) -> None:
    client.post("/api/projects", json={"path": str(repo)}, headers=OP)
    patch = client.patch("/api/projects/site", json={"merge_mode": "auto"}, headers=agent_headers)
    assert patch.status_code == 403
    assert client.app.state.projects.get("site").merge_mode == "smart"  # type: ignore[attr-defined]
    assert (
        client.post("/api/projects", json={"path": str(repo)}, headers=agent_headers).status_code
        == 403
    )
    assert client.get("/api/projects", headers=agent_headers).status_code == 403


def test_agent_caller_cannot_operator_merge(
    client: TestClient, repo: Path, agent_headers: dict[str, str]
) -> None:
    _with_run(client, repo)
    before = run_git(repo, "rev-parse", "main")
    r = client.post(
        "/api/projects/site/runs/r1/merge", json={"target": "main"}, headers=agent_headers
    )
    assert r.status_code == 403
    assert (
        client.post(
            "/api/projects/site/undo", json={"undo_tag": "x"}, headers=agent_headers
        ).status_code
        == 403
    )
    assert run_git(repo, "rev-parse", "main") == before


def test_agent_request_goes_through_the_gate(
    client: TestClient, repo: Path, agent_headers: dict[str, str]
) -> None:
    _with_run(client, repo)
    client.patch("/api/projects/site", json={"merge_mode": "manual"}, headers=OP)
    before = run_git(repo, "rev-parse", "main")
    r = client.post(
        "/api/projects/site/runs/r1/merge-request", json={"target": "main"}, headers=agent_headers
    )
    assert r.status_code == 200
    assert r.json()["decision"] == "needs_operator" and r.json()["reason"] == "manual mode"
    assert run_git(repo, "rev-parse", "main") == before


def test_operator_merges_then_undoes(client: TestClient, repo: Path) -> None:
    _with_run(client, repo)
    before = run_git(repo, "rev-parse", "main")
    r = client.post("/api/projects/site/runs/r1/merge", json={"target": "main"}, headers=OP)
    assert r.status_code == 200, r.text
    assert run_git(repo, "rev-parse", "main") == r.json()["sha"] != before
    u = client.post("/api/projects/site/undo", json={"undo_tag": r.json()["undo_tag"]}, headers=OP)
    assert u.status_code == 200
    assert run_git(repo, "rev-parse", "main") == before


def test_agent_cannot_aim_merge_at_another_branch(
    client: TestClient, repo: Path, agent_headers: dict[str, str]
) -> None:
    _with_run(client, repo)
    run_git(repo, "branch", "release", "main")
    client.patch("/api/projects/site", json={"merge_mode": "auto"}, headers=OP)
    before = run_git(repo, "rev-parse", "release")
    r = client.post(
        "/api/projects/site/runs/r1/merge-request",
        json={"target": "release"},
        headers=agent_headers,
    )
    assert r.status_code == 400
    assert "project.target_refused" in r.text
    assert run_git(repo, "rev-parse", "release") == before
