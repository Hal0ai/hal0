"""A run's question: the follower records it, the operator or the run's parent answers it once."""

from __future__ import annotations

import asyncio
import json
import logging

import pytest

from hal0.errors import Conflict, Forbidden, NotFound
from hal0.identity.caller import Caller
from hal0.runs.approvals import Approvals
from hal0.runs.follower import RunFollower
from tests.runs.test_follower import FakeSource, _drain, _stored, ev
from tests.runs.test_service import _agent, _run_caller


class Spy:
    def __init__(self, launcher) -> None:  # type: ignore[no-untyped-def]
        self.calls: list[tuple[str, str, int, str]] = []

        async def clarify(run, request_id, generation, answer):  # type: ignore[no-untyped-def]
            self.calls.append((run.id, request_id, generation, answer))

        launcher.clarify = clarify


async def _asking(world, *, caller=None):  # type: ignore[no-untyped-def]
    svc, ids, launcher, _p = world
    spy = Spy(launcher)
    run = await svc.start(caller or Caller(kind="operator"), "worker", "t")
    script = [ev(0, "clarify.request", request_id="q1", execution_generation=3, question="Which?")]
    approvals = Approvals(svc.runs, lambda *a: None)

    async def nap(s: float) -> None:
        await asyncio.sleep(0.01)  # a reconnect loop must let the test run

    fol = RunFollower(svc, FakeSource(script, snapshot={"status": "running"}), approvals, sleep=nap)
    fol.follow(svc.runs.get(run.id))
    for _ in range(50):
        if svc.runs.pending_question(run.id):
            break
        await asyncio.sleep(0.02)
    for t in list(fol._tasks.values()):
        t.cancel()
    return svc, ids, run, spy


async def test_follower_records_question(world) -> None:  # type: ignore[no-untyped-def]
    svc, _ids, run, _spy = await _asking(world)
    stored = dict(_stored(svc, run.id))
    assert stored["question.request"]["text"] == "Which?"
    assert stored["question.request"]["request_id"] == "q1"
    assert svc.runs.get(run.id).state == "running"
    assert svc.pending_question(svc.runs.get(run.id))["text"] == "Which?"


async def test_follower_closes_question_on_settle(world) -> None:  # type: ignore[no-untyped-def]
    svc, _ids, _l, _p = world
    run = await svc.start(Caller(kind="operator"), "worker", "t")
    script = [
        ev(0, "clarify.request", request_id="q1", question="Which?"),
        ev(1, "clarify.settled", request_id="q1"),
        ev(2, "run.completed", output=""),
    ]
    approvals = Approvals(svc.runs, lambda *a: None)
    fol = RunFollower(svc, FakeSource(script), approvals, sleep=lambda s: asyncio.sleep(0))
    await _drain(fol, svc.runs.get(run.id))
    types = [t for t, _ in _stored(svc, run.id)]
    assert types.count("question.request") == 1 and types.count("question.answered") == 1
    assert svc.runs.pending_question(run.id) is None


async def test_operator_answers_and_run_resumes(world, caplog) -> None:  # type: ignore[no-untyped-def]
    svc, _ids, run, spy = await _asking(world)
    with caplog.at_level(logging.DEBUG):
        await svc.answer(Caller(kind="operator"), run.id, "the blue one s3cret-xyz")
    assert spy.calls == [(run.id, "q1", 3, "the blue one s3cret-xyz")]
    assert svc.pending_question(svc.runs.get(run.id)) is None
    stored = dict(_stored(svc, run.id))
    assert stored["question.answered"]["answered_by"] == "operator"
    assert "s3cret-xyz" not in json.dumps(stored) + caplog.text


async def test_second_answer_is_409(world) -> None:  # type: ignore[no-untyped-def]
    svc, _ids, run, spy = await _asking(world)
    op = Caller(kind="operator")
    await svc.answer(op, run.id, "one")
    with pytest.raises(Conflict) as exc:
        await svc.answer(op, run.id, "two")
    assert exc.value.code == "run.no_pending_question" and len(spy.calls) == 1


async def test_parent_run_answers_child(world) -> None:  # type: ignore[no-untyped-def]
    svc, ids, _l, _p = world
    spy = Spy(world[2])
    root = await svc.start(_agent(ids, "lead"), "worker", "t")
    child = await svc.start(_run_caller(svc, ids, root.id), "worker", "c")
    svc.record_event(
        child.id, "question.request", {"text": "Q", "request_id": "q9", "generation": 1}
    )
    await svc.answer(_run_caller(svc, ids, root.id), child.id, "yes")
    assert spy.calls == [(child.id, "q9", 1, "yes")]
    assert dict(_stored(svc, child.id))["question.answered"]["answered_by"] == "parent"


async def test_starting_install_answers_top_level_run(world) -> None:  # type: ignore[no-untyped-def]
    svc, ids, _l, _p = world
    spy = Spy(world[2])
    lead = _agent(ids, "lead")
    run = await svc.start(lead, "worker", "t")
    svc.record_event(run.id, "question.request", {"text": "Q", "request_id": "q1"})
    await svc.answer(lead, run.id, "ok")
    assert len(spy.calls) == 1


async def test_unrelated_agent_and_own_run_refused(world) -> None:  # type: ignore[no-untyped-def]
    svc, ids, run, spy = await _asking(world)
    for caller in (_agent(ids, "lead"), _agent(ids, "worker"), _run_caller(svc, ids, run.id)):
        with pytest.raises(Forbidden):
            await svc.answer(caller, run.id, "x")
    assert spy.calls == [] and svc.runs.pending_question(run.id) is not None


async def test_not_waiting_and_unknown(world) -> None:  # type: ignore[no-untyped-def]
    svc, _ids, _l, _p = world
    spy = Spy(world[2])
    run = await svc.start(Caller(kind="operator"), "worker", "t")
    with pytest.raises(Conflict):
        await svc.answer(Caller(kind="operator"), run.id, "x")
    with pytest.raises(NotFound):
        await svc.answer(Caller(kind="operator"), "nope", "x")
    assert spy.calls == []


async def test_wrong_request_id_is_409(world) -> None:  # type: ignore[no-untyped-def]
    svc, _ids, run, spy = await _asking(world)
    with pytest.raises(Conflict):
        await svc.answer(Caller(kind="operator"), run.id, "x", request_id="other")
    assert spy.calls == []


async def test_wait_returns_on_question(world) -> None:  # type: ignore[no-untyped-def]
    svc, _ids, run, _spy = await _asking(world)
    got = await asyncio.wait_for(svc.wait(Caller(kind="operator"), run.id, 5.0), 2.0)
    assert got.state == "running"
