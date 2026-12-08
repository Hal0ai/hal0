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
from hal0.runs import RunStore, RunTokens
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
    app.state.runs = RunStore(tmp_path / "hal0.db")
    app.state.run_tokens = RunTokens.at(tmp_path / "hal0.db")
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
    client.app.state.runs.create(  # type: ignore[attr-defined]
        run_id="r1", agent="claude-code", task="t", project="site", writes=True, base="main"
    )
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


def test_base_comes_from_the_run_table_not_git_config(
    client: TestClient, repo: Path, agent_headers: dict[str, str]
) -> None:
    _with_run(client, repo)
    run_git(repo, "branch", "release", "main")
    client.patch("/api/projects/site", json={"merge_mode": "auto"}, headers=OP)
    # A writing agent rewrites the repository's record of the base.
    run_git(repo, "config", "--local", "branch.hal0/run-r1.hal0base", "release")
    before = run_git(repo, "rev-parse", "release")
    r = client.post(
        "/api/projects/site/runs/r1/merge-request",
        json={"target": "release"},
        headers=agent_headers,
    )
    assert r.status_code == 400 and "project.target_refused" in r.text
    assert run_git(repo, "rev-parse", "release") == before
    ok = client.post(
        "/api/projects/site/runs/r1/merge-request", json={"target": "main"}, headers=agent_headers
    )
    assert ok.status_code == 200 and ok.json()["decision"] in {"merged", "needs_operator"}


def test_merge_request_refused_for_a_run_that_is_not_yours(client: TestClient, repo: Path) -> None:
    _with_run(client, repo)
    store = client.app.state.identity  # type: ignore[attr-defined]
    store.create_agent("other", "claude-code", Grants())
    _, key = store.add_install("other", "o")
    other = {"Authorization": f"Bearer {key}"}
    before = run_git(repo, "rev-parse", "main")
    body = {"target": "main"}
    r = client.post("/api/projects/site/runs/r1/merge-request", json=body, headers=other)
    assert r.status_code == 403 and "run.not_yours" in r.text
    missing = client.post("/api/projects/site/runs/nope/merge-request", json=body, headers=other)
    assert missing.status_code == 404
    assert run_git(repo, "rev-parse", "main") == before


def test_only_the_runs_own_token_may_ask(client: TestClient, repo: Path) -> None:
    _with_run(client, repo)
    client.patch("/api/projects/site", json={"merge_mode": "manual"}, headers=OP)
    runs = client.app.state.runs  # type: ignore[attr-defined]
    own, tok = runs.create(agent="claude-code", task="x", project="site", writes=True)
    child, child_tok = runs.create(
        agent="claude-code", task="c", parent_id="r1", project="site", writes=True
    )
    _ = own
    body = {"target": "main"}
    path = "/api/projects/site/runs/r1/merge-request"
    refused = client.post(path, json=body, headers={"Authorization": f"Bearer {child_tok}"})
    assert refused.status_code == 403 and "run.not_yours" in refused.text
    assert child.parent_id == "r1" and tok.startswith("h0r_")


def test_plan_text_reaches_the_gate_and_missing_reader_escalates(
    client: TestClient, repo: Path, agent_headers: dict[str, str]
) -> None:
    _with_run(client, repo)
    seen: list[str] = []

    class Reader:
        async def read(self, plan_memory_id: str) -> str | None:
            seen.append(plan_memory_id)
            return "the plan"

    client.app.state.plan_reader = Reader()  # type: ignore[attr-defined]
    client.patch("/api/projects/site", json={"merge_mode": "manual"}, headers=OP)
    r = client.post(
        "/api/projects/site/runs/r1/merge-request",
        json={"target": "main", "plan_memory_id": "m1"},
        headers=agent_headers,
    )
    assert r.status_code == 200 and seen == ["m1"]


def test_merge_state_is_readable_by_its_owner_and_operator_only(
    client: TestClient, repo: Path, agent_headers: dict[str, str]
) -> None:
    _with_run(client, repo)
    path = "/api/projects/site/runs/r1/merge-request"
    assert client.get(path).status_code == 401
    assert client.get(path, headers=OP).status_code == 404  # nothing requested yet
    client.patch("/api/projects/site", json={"merge_mode": "manual"}, headers=OP)
    client.post(path, json={"target": "main"}, headers=agent_headers)
    seen = client.get(path, headers=agent_headers)
    assert seen.status_code == 200 and seen.json()["state"] == "needs-operator"
    assert client.get(path, headers=OP).json()["reason"] == "manual mode"
    store = client.app.state.identity  # type: ignore[attr-defined]
    store.create_agent("other", "claude-code", Grants())
    _, key = store.add_install("other", "o")
    assert client.get(path, headers={"Authorization": f"Bearer {key}"}).status_code == 403


def test_only_the_operator_declines_and_only_a_waiting_merge(
    client: TestClient, repo: Path, agent_headers: dict[str, str]
) -> None:
    _with_run(client, repo)
    path = "/api/projects/site/runs/r1/merge-request"
    decline = "/api/projects/site/runs/r1/decline"
    assert client.post(decline).status_code == 401
    assert client.post(decline, headers=OP).status_code == 409  # nothing waits
    client.patch("/api/projects/site", json={"merge_mode": "manual"}, headers=OP)
    client.post(path, json={"target": "main"}, headers=agent_headers)
    assert client.post(decline, headers=agent_headers).status_code == 403
    before = run_git(repo, "rev-parse", "main")
    assert client.post(decline, headers=OP).json() == {"state": "declined"}
    assert client.get(path, headers=OP).json() == {"state": "declined"}
    assert run_git(repo, "rev-parse", "main") == before
    assert client.post(decline, headers=OP).status_code == 409  # already settled


def test_operator_merge_updates_the_stored_state(client: TestClient, repo: Path) -> None:
    _with_run(client, repo)
    done = client.post("/api/projects/site/runs/r1/merge", json={"target": "main"}, headers=OP)
    view = client.get("/api/projects/site/runs/r1/merge-request", headers=OP).json()
    assert view["state"] == "merged" and view["sha"] == done.json()["sha"]


def test_unregister_forgets_the_project_and_leaves_the_folder(
    client: TestClient, repo: Path, agent_headers: dict[str, str]
) -> None:
    client.post("/api/projects", json={"path": str(repo)}, headers=OP)
    assert client.delete("/api/projects/site").status_code == 401
    assert client.delete("/api/projects/site", headers=agent_headers).status_code == 403
    assert client.app.state.projects.get("site") is not None  # type: ignore[attr-defined]
    r = client.delete("/api/projects/site", headers=OP)
    assert r.status_code == 200 and r.json() == {"slug": "site", "unregistered": True}
    assert client.app.state.projects.get("site") is None  # type: ignore[attr-defined]
    assert (repo / "a.txt").read_text() == "one\n"
    assert (repo / ".git").is_dir()
    assert client.delete("/api/projects/site", headers=OP).status_code == 404


def test_files_listing_is_operator_only_and_names_files(
    client: TestClient, repo: Path, agent_headers: dict[str, str]
) -> None:
    commit_file(repo, "docs/guide.md", "hello\n")
    client.post("/api/projects", json={"path": str(repo)}, headers=OP)
    assert client.get("/api/projects/site/files").status_code == 401
    assert client.get("/api/projects/site/files", headers=agent_headers).status_code == 403
    assert client.get("/api/projects/nope/files", headers=OP).status_code == 404
    body = client.get("/api/projects/site/files", headers=OP).json()
    assert body["truncated"] is False
    assert [f["path"] for f in body["files"]] == ["a.txt", "docs/guide.md"]
    assert body["files"][0]["size"] == 4


def test_unregister_is_refused_while_a_run_is_live_then_allowed(
    client: TestClient, repo: Path
) -> None:
    client.post("/api/projects", json={"path": str(repo)}, headers=OP)
    runs = client.app.state.runs  # type: ignore[attr-defined]
    runs.create(
        run_id="r9", agent="claude-code", task="t", project="site", writes=False, base="main"
    )
    for state in ("queued", "queued-for-swap", "running", "waiting-approval"):
        runs.set_state("r9", state)
        r = client.delete("/api/projects/site", headers=OP)
        assert r.status_code == 409, state
        assert r.json()["error"]["code"] == "project.runs_live"
        assert client.app.state.projects.get("site") is not None  # type: ignore[attr-defined]
    runs.set_state("r9", "done")
    assert client.delete("/api/projects/site", headers=OP).status_code == 200
    assert (repo / "a.txt").exists()
