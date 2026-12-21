"""The read side of delegated runs: list, tree, events, session id, merge read and decline."""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from hal0.identity import Grants
from tests.runs import test_routes
from tests.runs.test_routes import OP, _key

client = test_routes.client  # the fixture, shared


def _start(client: TestClient, headers: dict[str, str], **extra: object) -> dict:  # type: ignore[type-arg]
    r = client.post("/api/runs", json={"agent": "worker", "task": "t", **extra}, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()


def _other(client: TestClient) -> dict[str, str]:
    ids = client.app.state.identity  # type: ignore[attr-defined]
    ids.create_agent("rival", "hermes-profile", Grants(may_run=("worker",)))
    _, key = ids.add_install("rival", "box")
    return {"Authorization": f"Bearer {key}"}


def test_list_and_tree_need_credentials(client: TestClient) -> None:
    root = _start(client, _key(client))
    for path in ("/api/runs", f"/api/runs/{root['id']}/tree", f"/api/runs/{root['id']}/events"):
        assert client.get(path).status_code == 401


def test_list_shows_the_operator_all_and_an_agent_only_its_own(client: TestClient) -> None:
    lead = _key(client)
    mine = _start(client, lead)
    theirs = client.app.state.run_service.runs.create(agent="worker", task="x")[0]  # type: ignore[attr-defined]
    rival = _other(client)
    ids = {r["id"] for r in client.get("/api/runs", headers=OP).json()["runs"]}
    assert {mine["id"], theirs.id} <= ids
    seen = client.get("/api/runs", headers=lead).json()["runs"]
    assert mine["id"] in {r["id"] for r in seen}
    assert client.get("/api/runs", headers=rival).json()["runs"] == []


def test_list_filters_and_carries_the_fields_the_ui_reads(client: TestClient) -> None:
    mine = _start(client, _key(client))
    row = client.get("/api/runs?state=running", headers=OP).json()["runs"][0]
    assert {
        "id",
        "state",
        "agent",
        "slot",
        "parent_id",
        "project",
        "started_at",
        "ended_at",
    } <= set(row)
    assert row["session_id"] == f"s-{mine['id']}"
    assert client.get("/api/runs?state=done", headers=OP).json()["runs"] == []
    assert client.get("/api/runs?agent=nobody", headers=OP).json()["runs"] == []


def test_run_token_lists_only_its_own_subtree(client: TestClient) -> None:
    svc = client.app.state.run_service  # type: ignore[attr-defined]
    root = _start(client, _key(client))
    child, tok = svc.runs.create(agent="worker", task="c", parent_id=root["id"])
    unrelated, _ = svc.runs.create(agent="worker", task="u")
    ctok = {"Authorization": f"Bearer {tok}"}
    seen = {r["id"] for r in client.get("/api/runs", headers=ctok).json()["runs"]}
    assert child.id in seen and unrelated.id not in seen and root["id"] not in seen


def test_tree_holds_descendants_and_is_scoped(client: TestClient) -> None:
    svc = client.app.state.run_service  # type: ignore[attr-defined]
    root = _start(client, _key(client))
    child, _ = svc.runs.create(agent="worker", task="c", parent_id=root["id"])
    grand, _ = svc.runs.create(agent="worker", task="g", parent_id=child.id)
    body = client.get(f"/api/runs/{root['id']}/tree", headers=OP).json()
    assert body["id"] == root["id"]
    assert [c["id"] for c in body["children"]] == [child.id, grand.id]
    assert "token" not in json.dumps(body)
    assert client.get(f"/api/runs/{root['id']}/tree", headers=_other(client)).status_code == 404


def test_events_replay_from_seq_and_are_scoped(client: TestClient) -> None:
    svc = client.app.state.run_service  # type: ignore[attr-defined]
    root = _start(client, _key(client))
    rid = root["id"]
    assert svc.record_event(rid, "text.delta", {"text": "a"}) == 0
    assert svc.record_event(rid, "text.delta", {"text": "b"}) == 1
    svc.runs.set_state(rid, "done")  # a finished run's stream ends after the replay
    r = client.get(f"/api/runs/{rid}/events", headers=OP)
    assert r.headers["content-type"].startswith("text/event-stream")
    assert r.text.count("event: text.delta") == 2 and '"seq": 1' in r.text
    after = client.get(f"/api/runs/{rid}/events?since=0", headers=OP).text
    assert '"text": "b"' in after and '"text": "a"' not in after
    by_header = client.get(f"/api/runs/{rid}/events", headers={**OP, "Last-Event-ID": "1"}).text
    assert "event:" not in by_header
    assert client.get(f"/api/runs/{rid}/events", headers=_other(client)).status_code == 404


def test_events_are_bounded_and_typed(client: TestClient) -> None:
    from hal0.errors import BadRequest
    from hal0.runs.service import MAX_EVENT_BYTES

    svc = client.app.state.run_service  # type: ignore[attr-defined]
    rid = _start(client, _key(client))["id"]
    for bad in ("nonsense", "text.delta"):
        payload = {"text": "x" * (MAX_EVENT_BYTES + 1)} if bad == "text.delta" else {}
        try:
            svc.record_event(rid, bad, payload)
        except BadRequest:
            continue
        raise AssertionError(f"{bad} was accepted")


def test_history_keeps_only_the_newest(client: TestClient, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from hal0.runs import tree

    monkeypatch.setattr(tree, "EVENT_KEEP", 3)
    svc = client.app.state.run_service  # type: ignore[attr-defined]
    rid = _start(client, _key(client))["id"]
    for i in range(6):
        svc.record_event(rid, "text.delta", {"text": str(i)})
    assert [s for s, _, _ in svc.runs.events_after(rid, -1)] == [3, 4, 5]


def test_list_narrows_in_the_query_not_after_a_cap(client: TestClient) -> None:
    svc = client.app.state.run_service  # type: ignore[attr-defined]
    lead = _key(client)
    mine = _start(client, lead)
    for _ in range(12):  # newer runs of someone else, more than the limit
        svc.runs.create(agent="worker", task="noise", install_id="not-mine")
    got = client.get("/api/runs?limit=5", headers=lead).json()["runs"]
    assert [r["id"] for r in got] == [mine["id"]]
    assert len(client.get("/api/runs?limit=5", headers=OP).json()["runs"]) == 5


def test_operator_reads_one_run_and_a_foreign_agent_does_not(client: TestClient) -> None:
    root = _start(client, _key(client))
    assert client.get(f"/api/runs/{root['id']}", headers=OP).json()["id"] == root["id"]
    assert client.get(f"/api/runs/{root['id']}", headers=_other(client)).status_code == 404
    assert client.get(f"/api/runs/{root['id']}").status_code == 401


def test_queued_run_exposes_queue_reason_across_status_list_and_tree(client: TestClient) -> None:
    import asyncio

    from hal0.runs.scheduler import Scheduler
    from tests.runs.test_scheduler import FakeResidency

    ids = client.app.state.identity  # type: ignore[attr-defined]
    svc = client.app.state.run_service  # type: ignore[attr-defined]
    ids.create_agent("coder", "hermes-profile", Grants(default_slot="code"))
    ids.create_agent("chat", "hermes-profile", Grants(default_slot="agent", may_run=("coder",)))
    res = FakeResidency({"code": 1.0}, fits=set())
    svc._sched = Scheduler(res)

    holder = client.post(
        "/api/runs", json={"agent": "coder", "task": "refactor"}, headers=OP
    ).json()
    assert holder["state"] == "running"
    assert "queue_reason" not in holder
    res._busy.add("code")

    waiting = client.post("/api/runs", json={"agent": "chat", "task": "hello"}, headers=OP).json()
    expected = f"the code slot is busy with coder ({holder['id']})"
    assert waiting["state"] == "queued"
    assert waiting["queue_reason"] == expected

    detail = client.get(f"/api/runs/{waiting['id']}", headers=OP).json()
    assert detail["queue_reason"] == expected

    tree = client.get(f"/api/runs/{waiting['id']}/tree", headers=OP).json()
    assert tree["queue_reason"] == expected

    listed = client.get("/api/runs", headers=OP).json()["runs"]
    by_id = {r["id"]: r for r in listed}
    assert by_id[waiting["id"]]["queue_reason"] == expected
    assert "queue_reason" not in by_id[holder["id"]]

    # Once the slot frees and drains, queue_reason is cleared on every read route.
    res._busy.clear()
    asyncio.run(svc.drain("code"))
    after_detail = client.get(f"/api/runs/{waiting['id']}", headers=OP).json()
    after_tree = client.get(f"/api/runs/{waiting['id']}/tree", headers=OP).json()
    assert after_detail["state"] == "running"
    assert "queue_reason" not in after_detail
    assert after_tree["state"] == "running"
    assert "queue_reason" not in after_tree


def test_foreign_install_caller_does_not_learn_other_owners_holder_in_queue_reason(
    client: TestClient,
) -> None:
    from hal0.runs.scheduler import Scheduler
    from tests.runs.test_scheduler import FakeResidency

    ids = client.app.state.identity  # type: ignore[attr-defined]
    svc = client.app.state.run_service  # type: ignore[attr-defined]
    ids.create_agent("coder", "hermes-profile", Grants(default_slot="code"))
    ids.create_agent("guest", "hermes-profile", Grants(default_slot="agent", may_run=("guest",)))
    _, guest_key = ids.add_install("guest", "guest-box")
    guest_headers = {"Authorization": f"Bearer {guest_key}"}
    res = FakeResidency({"code": 1.0}, fits=set())
    svc._sched = Scheduler(res)

    holder = client.post(
        "/api/runs", json={"agent": "coder", "task": "private refactor"}, headers=OP
    ).json()
    res._busy.add("code")

    waiting = client.post(
        "/api/runs", json={"agent": "guest", "task": "hello"}, headers=guest_headers
    ).json()
    assert waiting["state"] == "queued"
    assert waiting["queue_reason"] == "the code slot is busy"
    assert "coder" not in waiting["queue_reason"] and holder["id"] not in waiting["queue_reason"]

    for path in (
        f"/api/runs/{waiting['id']}",
        f"/api/runs/{waiting['id']}/tree",
    ):
        body = client.get(path, headers=guest_headers).json()
        assert body["queue_reason"] == "the code slot is busy"

    listed = client.get("/api/runs", headers=guest_headers).json()["runs"]
    assert listed[0]["queue_reason"] == "the code slot is busy"

    # Operator still sees the specific holder on the same queued run.
    op_tree = client.get(f"/api/runs/{waiting['id']}/tree", headers=OP).json()
    assert op_tree["queue_reason"] == f"the code slot is busy with coder ({holder['id']})"
