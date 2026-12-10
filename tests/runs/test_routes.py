from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hal0.api import auth as auth_mod
from hal0.api.middleware import error_codes
from hal0.api.routes.runs import router
from hal0.identity import Grants, IdentityStore
from hal0.projects import ProjectStore
from hal0.runs import RunStore, RunTokens
from hal0.runs.approvals import Approvals
from hal0.runs.scheduler import AlwaysFits, Scheduler
from hal0.runs.service import RunService
from tests.runs.test_service import FakeLauncher

ADMIN = "admin-key-for-runs-api-tests"
OP = {"Authorization": f"Bearer {ADMIN}"}


def _principal(scope, *, verify_bridge=True):  # type: ignore[no-untyped-def]
    headers = {k.decode(): v.decode() for k, v in scope["headers"]}
    tier = "admin" if headers.get("authorization") == f"Bearer {ADMIN}" else "anon"
    return auth_mod.AuthPrincipal(tier=tier, source="test")


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("HAL0_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HAL0_REQUIRE_AUTH", "1")
    monkeypatch.setattr(auth_mod, "resolve_principal", _principal)
    db = tmp_path / "hal0.db"
    app = FastAPI()
    error_codes.install(app)
    app.include_router(router)
    ids = IdentityStore(db)
    ids.create_agent("lead", "claude-code", Grants(may_run=("worker",)))
    ids.create_agent("worker", "hermes-profile", Grants(may_run=("worker",)))
    runs = RunStore(db)
    app.state.identity = ids
    app.state.run_tokens = RunTokens.at(db)
    app.state.run_service = RunService(
        runs, ids, ProjectStore(db), Scheduler(AlwaysFits()), FakeLauncher()
    )

    async def forward(run, request_id, gen, choice):  # type: ignore[no-untyped-def]
        return None

    app.state.run_approvals = Approvals(runs, forward)
    yield TestClient(app)


def _key(client: TestClient) -> dict[str, str]:
    ids = client.app.state.identity  # type: ignore[attr-defined]
    _, key = ids.add_install("lead", "laptop")
    return {"Authorization": f"Bearer {key}"}


def test_start_needs_credentials(client: TestClient) -> None:
    body = {"agent": "worker", "task": "t"}
    assert client.post("/api/runs", json=body).status_code == 401


def test_the_operator_starts_steers_and_stops_a_run(client: TestClient) -> None:
    """The dashboard's chat is the operator's own run (ADR-0069, decision 6)."""
    started = client.post("/api/runs", json={"agent": "worker", "task": "t"}, headers=OP)
    assert started.status_code == 201
    run = started.json()
    assert (run["agent"], run["parent_id"]) == ("worker", None)
    steer = client.post(f"/api/runs/{run['id']}/steer", json={"text": "go on"}, headers=OP)
    assert steer.status_code == 200
    stopped = client.post(f"/api/runs/{run['id']}/stop", headers=OP)
    assert (stopped.status_code, stopped.json()["state"]) == (200, "cancelled")
    missing = client.post("/api/runs", json={"agent": "nobody", "task": "t"}, headers=OP)
    assert missing.status_code == 404
    # Waiting stays an agent's call.
    assert client.get(f"/api/runs/{run['id']}/wait", headers=OP).status_code == 403


def test_run_token_is_scoped_to_its_run_and_dies_with_it(client: TestClient) -> None:
    lead = _key(client)
    root = client.post("/api/runs", json={"agent": "worker", "task": "t"}, headers=lead).json()
    svc = client.app.state.run_service  # type: ignore[attr-defined]
    token = svc.runs.create(agent="worker", task="x")[1]  # an unrelated run's token
    tok = {"Authorization": f"Bearer {token}"}
    assert client.get(f"/api/runs/{root['id']}", headers=tok).status_code == 404  # not its run
    # A token for a child works for the child, and for no other run.
    child, child_token = svc.runs.create(agent="worker", task="c", parent_id=root["id"])
    ctok = {"Authorization": f"Bearer {child_token}"}
    assert client.get(f"/api/runs/{child.id}", headers=ctok).status_code == 200
    svc.runs.set_state(child.id, "done")
    assert client.get(f"/api/runs/{child.id}", headers=ctok).status_code in {401, 403}


def test_depth_cap_and_may_run_over_http(client: TestClient) -> None:
    lead = _key(client)
    root = client.post("/api/runs", json={"agent": "worker", "task": "t"}, headers=lead).json()
    svc = client.app.state.run_service  # type: ignore[attr-defined]
    rtok = {"Authorization": f"Bearer {svc.runs.create(agent='worker', task='r', run_id=None)[1]}"}
    # Make the run behind rtok the root's child, as the service would.
    child, ctoken = svc.runs.create(agent="worker", task="c", parent_id=root["id"])
    ctok = {"Authorization": f"Bearer {ctoken}"}
    refused = client.post("/api/runs", json={"agent": "worker", "task": "g"}, headers=ctok)
    assert refused.status_code == 403 and "run.depth" in refused.text
    nogrant = client.post("/api/runs", json={"agent": "lead", "task": "g"}, headers=lead)
    assert nogrant.status_code == 403 and "grant.may_run" in nogrant.text
    assert child.parent_id == root["id"] and rtok


def test_only_the_operator_decides_an_approval(client: TestClient) -> None:
    lead = _key(client)
    root = client.post("/api/runs", json={"agent": "worker", "task": "t"}, headers=lead).json()
    held: Approvals = client.app.state.run_approvals  # type: ignore[attr-defined]
    item = held.record(root["id"], {"request_id": "q", "execution_generation": 1})
    path = f"/api/runs/approvals/{item.id}"
    choice = {"choice": "approve"}
    assert client.post(path, json=choice).status_code == 401
    assert client.post(path, json=choice, headers=lead).status_code == 403
    svc = client.app.state.run_service  # type: ignore[attr-defined]
    _, tok = svc.runs.create(agent="worker", task="c", parent_id=root["id"])
    assert (
        client.post(path, json=choice, headers={"Authorization": f"Bearer {tok}"}).status_code
        == 403
    )
    listed = client.get(f"/api/runs/{root['id']}/approvals", headers=OP).json()
    assert [a["id"] for a in listed["approvals"]] == [item.id]
    # The UI reads the whole view (state drives auto-approve; tool, args and runs_as fill the card).
    assert listed["approvals"][0] == Approvals.view(item, "pending", None, None)
    assert {"state", "tool", "args", "runs_as", "created_at"} <= listed["approvals"][0].keys()
    assert client.post(path, json=choice, headers=OP).status_code == 200


def test_the_auto_flag_reaches_the_decided_event(client: TestClient) -> None:
    lead = _key(client)
    root = client.post("/api/runs", json={"agent": "worker", "task": "t"}, headers=lead).json()
    held: Approvals = client.app.state.run_approvals  # type: ignore[attr-defined]
    seen: list[tuple[str, bool]] = []
    held.on_decided = lambda item, state, auto: seen.append((state, auto))
    item = held.record(root["id"], {"request_id": "q", "execution_generation": 1})
    path = f"/api/runs/approvals/{item.id}"
    assert (
        client.post(path, json={"choice": "approve", "auto": True}, headers=OP).status_code == 200
    )
    assert seen == [("approved", True)]
    bad = client.post(path, json={"choice": "approve", "auto": "yes"}, headers=OP)
    assert bad.status_code == 422


def test_a_dead_install_key_never_counts_as_the_operator(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With sign-in enforcement off, an unknown or revoked key is still refused, not the operator."""
    monkeypatch.setenv("HAL0_REQUIRE_AUTH", "0")
    ids = client.app.state.identity  # type: ignore[attr-defined]
    install, key = ids.add_install("lead", "old-laptop")
    ids.revoke_install(install.id)
    body = {"agent": "worker", "task": "t"}
    for dead in (key, key[:-4] + "zzzz"):
        resp = client.post("/api/runs", json=body, headers={"Authorization": f"Bearer {dead}"})
        assert resp.status_code == 401
    assert client.get("/api/runs").json() == {"runs": []}  # asked as the operator: nothing started


def test_an_agent_key_is_held_to_may_run_and_to_its_own_runs(client: TestClient) -> None:
    ids = client.app.state.identity  # type: ignore[attr-defined]
    _, worker_key = ids.add_install("worker", "box")
    worker = {"Authorization": f"Bearer {worker_key}"}
    # worker may run worker only: starting lead is refused.
    refused = client.post("/api/runs", json={"agent": "lead", "task": "t"}, headers=worker)
    assert (refused.status_code, refused.json()["error"]["code"]) == (403, "grant.may_run")
    # A run of another agent, started by the operator, is not worker's to steer or stop.
    other = client.post("/api/runs", json={"agent": "lead", "task": "t"}, headers=OP).json()
    steer = client.post(f"/api/runs/{other['id']}/steer", json={"text": "x"}, headers=worker)
    assert steer.status_code == 404
    assert client.post(f"/api/runs/{other['id']}/stop", headers=worker).status_code == 404
    assert client.get(f"/api/runs/{other['id']}", headers=OP).json()["state"] == "running"


def test_start_takes_a_granted_slot_and_refuses_another(client: TestClient) -> None:
    client.app.state.identity.create_agent(  # type: ignore[attr-defined]
        "multi", "hermes-profile", Grants(default_slot="w", slots=("w", "x"))
    )
    ok = client.post("/api/runs", json={"agent": "multi", "task": "t", "slot": "x"}, headers=OP)
    assert (ok.status_code, ok.json()["slot"]) == (201, "x")
    bad = client.post("/api/runs", json={"agent": "multi", "task": "t", "slot": "z"}, headers=OP)
    assert bad.status_code == 400
    assert bad.json()["error"]["code"] == "run.slot_not_granted"


def test_start_files_outside_the_project_are_refused(client: TestClient) -> None:
    bad = client.post(
        "/api/runs", json={"agent": "worker", "task": "t", "files": ["../x"]}, headers=OP
    )
    assert bad.status_code == 400
    assert bad.json()["error"]["code"] == "run.files_project"


def _registered_project(client: TestClient, tmp_path: Path):  # type: ignore[no-untyped-def]
    import subprocess

    repo = tmp_path / "site"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "a.txt").write_text("one\n")
    return client.app.state.run_service._projects.register(repo)  # type: ignore[attr-defined]


def test_start_files_that_leave_a_real_project_start_nothing(
    client: TestClient, tmp_path: Path
) -> None:
    project = _registered_project(client, tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n")
    (project.path / "link.txt").symlink_to(outside)
    launcher = client.app.state.run_service._launcher  # type: ignore[attr-defined]
    for name in ("../x", "link.txt"):
        bad = client.post(
            "/api/runs",
            json={"agent": "worker", "task": "t", "project": project.slug, "files": [name]},
            headers=OP,
        )
        assert bad.status_code == 400, name
        assert bad.json()["error"]["code"] == "run.files_path", name
    assert launcher.started == []
    assert client.get("/api/runs", headers=OP).json()["runs"] == []


def test_a_question_shows_on_the_run_and_the_answer_route_closes_it(client: TestClient) -> None:
    run = client.post("/api/runs", json={"agent": "worker", "task": "t"}, headers=OP).json()
    rid = run["id"]
    assert client.get(f"/api/runs/{rid}", headers=OP).json()["pending_question"] is None
    assert client.post(f"/api/runs/{rid}/answer", json={"text": "x"}, headers=OP).status_code == 409
    svc = client.app.state.run_service  # type: ignore[attr-defined]
    svc.record_event(
        rid, "question.request", {"text": "Which?", "asked_at": "t0", "request_id": "q"}
    )
    assert client.get(f"/api/runs/{rid}", headers=OP).json()["pending_question"] == {
        "text": "Which?",
        "asked_at": "t0",
    }
    listed = client.get("/api/runs", headers=OP).json()["runs"]
    assert listed[0]["pending_question"]["text"] == "Which?" and listed[0]["state"] == "running"
    assert client.post(f"/api/runs/{rid}/answer", json={"text": "blue"}, headers=OP).json() == {
        "ok": True
    }
    assert client.get(f"/api/runs/{rid}", headers=OP).json()["pending_question"] is None
    second = client.post(f"/api/runs/{rid}/answer", json={"text": "again"}, headers=OP)
    assert second.status_code == 409
    assert client.post("/api/runs/nope/answer", json={"text": "x"}, headers=OP).status_code == 404
    assert client.post(f"/api/runs/{rid}/answer", json={"text": "x"}).status_code == 401
    assert (
        client.post(f"/api/runs/{rid}/answer", json={"text": "x"}, headers=_key(client)).status_code
        == 403
    )
