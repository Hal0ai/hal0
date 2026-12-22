from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from hal0.errors import BadRequest, Forbidden, NotFound
from hal0.identity import Grants, IdentityStore
from hal0.identity.caller import Caller
from hal0.projects import Project, ProjectStore
from hal0.projects.foldback import Clean, Conflict
from hal0.projects.worktrees import child_branch, run_branch
from hal0.runs import RunStore
from hal0.runs.approvals import Approvals
from hal0.runs.scheduler import Scheduler
from hal0.runs.service import RunService
from tests.projects.conftest import commit_file, run_git
from tests.runs.test_scheduler import FakeResidency


class FakeLauncher:
    def __init__(self) -> None:
        self.started: list[tuple[str, Path | None]] = []
        self.answered: list[tuple[str, str, int, str]] = []
        self.stopped: list[str] = []
        self.steered: list[tuple[str, str]] = []

    async def start(self, run, cwd):  # type: ignore[no-untyped-def]
        self.started.append((run.id, cwd))
        return f"h-{run.id}"

    async def steer(self, run, text):  # type: ignore[no-untyped-def]
        self.steered.append((run.id, text))

    async def clarify(self, run, request_id, generation, answer):  # type: ignore[no-untyped-def]
        self.answered.append((run.id, request_id, generation, answer))

    def session_id(self, run):  # type: ignore[no-untyped-def]
        return run.session_id or f"s-{run.id}"

    async def stop(self, run):  # type: ignore[no-untyped-def]
        self.stopped.append(run.id)


@pytest.fixture
def world(tmp_path: Path, project: Project):  # type: ignore[no-untyped-def]
    db = tmp_path / "hal0.db"
    ids = IdentityStore(db)
    ids.create_agent("lead", "hermes-profile", Grants(may_run=("worker", "coder", "boss")))
    ids.create_agent("boss", "hermes-profile", Grants(may_run=("worker", "coder")))
    ids.create_agent("nolead", "hermes-profile", Grants())
    ids.create_agent("worker", "hermes-profile", Grants(default_slot="w", may_run=("worker",)))
    ids.create_agent("coder", "hermes-profile", Grants(default_slot="w"))
    launcher = FakeLauncher()
    sched = Scheduler(FakeResidency({"w": 1.0}, fits=set()))
    svc = RunService(RunStore(db), ids, ProjectStore(db), sched, launcher)
    return svc, ids, launcher, project


def _agent(ids: IdentityStore, name: str) -> Caller:
    install, _key = ids.add_install(name, uuid.uuid4().hex[:8])
    return Caller(kind="agent", agent=ids.get_agent(name), install=install)


def _run_caller(svc: RunService, ids: IdentityStore, run_id: str) -> Caller:
    run = svc.runs.get(run_id)
    return Caller(
        kind="run", agent=ids.get_agent(run.agent), run_id=run.id, parent_run_id=run.parent_id
    )


async def test_may_run_enforced(world) -> None:  # type: ignore[no-untyped-def]
    svc, ids, launcher, _ = world
    with pytest.raises(Forbidden) as exc:
        await svc.start(_agent(ids, "nolead"), "worker", "t")
    assert exc.value.code == "grant.may_run"
    with pytest.raises(Forbidden):
        await svc.start(_agent(ids, "lead"), "nolead", "t")
    assert launcher.started == []


async def test_operator_starts_any_agent(world) -> None:  # type: ignore[no-untyped-def]
    svc, _ids, _launcher, _slots = world
    run = await svc.start(Caller(kind="operator"), "worker", "hello")
    assert (run.agent, run.parent_id, run.install_id) == ("worker", None, None)
    with pytest.raises(NotFound):
        await svc.start(Caller(kind="operator"), "nobody", "hello")


async def test_outside_caller_obeys_may_run(world) -> None:  # type: ignore[no-untyped-def]
    svc, ids, launcher, _ = world
    run = await svc.start(_agent(ids, "lead"), "worker", "t")
    assert run.state == "running" and launcher.started == [(run.id, None)]
    assert run.install_id is not None


async def test_depth_cap_blocks_grandchild(world) -> None:  # type: ignore[no-untyped-def]
    svc, ids, _, _ = world
    root = await svc.start(_agent(ids, "lead"), "worker", "t")
    child = await svc.start(_run_caller(svc, ids, root.id), "worker", "c")
    assert child.parent_id == root.id
    with pytest.raises(Forbidden) as exc:
        await svc.start(_run_caller(svc, ids, child.id), "worker", "g")
    assert exc.value.code == "run.depth"


async def test_run_token_still_needs_may_run(world) -> None:  # type: ignore[no-untyped-def]
    svc, ids, _, _ = world
    root = await svc.start(_agent(ids, "lead"), "worker", "t")
    child = await svc.start(_run_caller(svc, ids, root.id), "worker", "c")
    with pytest.raises(Forbidden) as exc:
        await svc.start(_run_caller(svc, ids, child.id), "nolead", "x")
    assert exc.value.code == "grant.may_run"


async def test_writing_child_gets_worktree(world) -> None:  # type: ignore[no-untyped-def]
    svc, ids, _launcher, project = world
    root = await svc.start(_agent(ids, "lead"), "boss", "t", project=project.slug, writes=True)
    assert root.base == "main" and svc.runs.get(root.id).base == "main"  # type: ignore[union-attr]
    a = await svc.start(
        _run_caller(svc, ids, root.id), "worker", "a", project=project.slug, writes=True
    )
    b = await svc.start(
        _run_caller(svc, ids, root.id), "worker", "b", project=project.slug, writes=True
    )
    wa, wb = svc.runs.get(a.id).worktree, svc.runs.get(b.id).worktree  # type: ignore[union-attr]
    assert wa and wb and wa != wb and wa.is_dir() and wb.is_dir()
    commit_file(wa, "only-a.txt", "a\n")
    assert not (wb / "only-a.txt").exists()
    assert run_git(project.path, "rev-parse", "--verify", child_branch(root.id, a.id))


async def test_clean_child_folds_into_run_branch(world) -> None:  # type: ignore[no-untyped-def]
    svc, ids, _, project = world
    root = await svc.start(_agent(ids, "lead"), "boss", "t", project=project.slug, writes=True)
    a = await svc.start(
        _run_caller(svc, ids, root.id), "worker", "a", project=project.slug, writes=True
    )
    commit_file(svc.runs.get(a.id).worktree, "a.txt", "one\ntwo\nthree\nA\n")  # type: ignore[union-attr,arg-type]
    result = await svc.finish(a.id, "done")
    assert isinstance(result, Clean)
    assert run_git(project.path, "show", f"{run_branch(root.id)}:a.txt").endswith("A")


async def test_conflict_starts_coder_run(world) -> None:  # type: ignore[no-untyped-def]
    svc, ids, _launcher, project = world
    root = await svc.start(_agent(ids, "lead"), "boss", "t", project=project.slug, writes=True)
    caller = _run_caller(svc, ids, root.id)
    a = await svc.start(caller, "worker", "a", project=project.slug, writes=True)
    b = await svc.start(caller, "worker", "b", project=project.slug, writes=True)
    commit_file(svc.runs.get(a.id).worktree, "a.txt", "A\ntwo\nthree\n")  # type: ignore[union-attr,arg-type]
    commit_file(svc.runs.get(b.id).worktree, "a.txt", "B\ntwo\nthree\n")  # type: ignore[union-attr,arg-type]
    assert isinstance(await svc.finish(a.id, "done"), Clean)
    result = await svc.finish(b.id, "done")
    assert isinstance(result, Conflict) and result.files == ["a.txt"]
    coders = [r for r in svc.runs.children(root.id) if r.agent == "coder"]
    assert len(coders) == 1 and "a.txt" in coders[0].task and coders[0].state == "running"


async def test_conflict_without_coder_grant_starts_nothing(world) -> None:  # type: ignore[no-untyped-def]
    svc, ids, _, project = world
    ids.update_grants("boss", Grants(may_run=("worker",)))
    root = await svc.start(_agent(ids, "lead"), "boss", "t", project=project.slug, writes=True)
    caller = _run_caller(svc, ids, root.id)
    a = await svc.start(caller, "worker", "a", project=project.slug, writes=True)
    b = await svc.start(caller, "worker", "b", project=project.slug, writes=True)
    commit_file(svc.runs.get(a.id).worktree, "a.txt", "A\ntwo\nthree\n")  # type: ignore[union-attr,arg-type]
    commit_file(svc.runs.get(b.id).worktree, "a.txt", "B\ntwo\nthree\n")  # type: ignore[union-attr,arg-type]
    await svc.finish(a.id, "done")
    await svc.finish(b.id, "done")
    assert [r for r in svc.runs.children(root.id) if r.agent == "coder"] == []


async def test_stop_steer_and_ownership(world) -> None:  # type: ignore[no-untyped-def]
    svc, ids, launcher, _ = world
    lead = _agent(ids, "lead")
    run = await svc.start(lead, "worker", "t")
    await svc.steer(lead, run.id, "go left")
    assert launcher.steered == [(run.id, "go left")]
    with pytest.raises(Exception) as exc:
        await svc.stop(_agent(ids, "coder"), run.id)
    assert getattr(exc.value, "code", "") == "run.not_found"
    assert (await svc.stop(lead, run.id)).state == "cancelled"
    assert launcher.stopped == [run.id]


async def test_busy_slot_queues_then_drains(world) -> None:  # type: ignore[no-untyped-def]
    svc, ids, launcher, _ = world
    res = FakeResidency({"x": 1.0}, fits=set(), busy={"x"})
    svc._sched = Scheduler(res)
    run = await svc.start(_agent(ids, "lead"), "worker", "t")
    assert run.state == "queued" and launcher.started == []
    assert run.queue_reason == "the x slot is busy"
    assert svc.queue_reason(run) == "the x slot is busy"
    res._busy.clear()
    await svc.drain("x")
    started = svc.runs.get(run.id)
    assert started is not None and started.state == "running"
    assert started.queue_reason is None
    assert svc.queue_reason(started) is None


async def test_queued_run_names_active_holder_and_tracks_live_changes(world) -> None:  # type: ignore[no-untyped-def]
    svc, ids, launcher, _ = world
    ids.create_agent("holder", "hermes-profile", Grants(default_slot="x"))
    ids.create_agent("next-holder", "hermes-profile", Grants(default_slot="x"))
    res = FakeResidency({"x": 1.0}, fits=set())
    svc._sched = Scheduler(res)

    first = await svc.start(Caller(kind="operator"), "holder", "build")
    assert first.state == "running" and first.queue_reason is None
    res._busy.add("x")

    waiting = await svc.start(Caller(kind="operator"), "worker", "chat")
    assert waiting.state == "queued" and len(launcher.started) == 1
    assert waiting.queue_reason == f"the x slot is busy with holder ({first.id})"
    assert svc.queue_reason(waiting) == f"the x slot is busy with holder ({first.id})"

    # If the holder finishes and another run takes the busy slot while waiting stays queued,
    # live queue_reason reflects the current holder rather than the finished run.
    await svc.finish(first.id, "done")
    res._busy.remove("x")
    second = await svc.start(Caller(kind="operator"), "next-holder", "compile")
    assert second.state == "running"
    res._busy.add("x")
    assert svc.queue_reason(waiting) == f"the x slot is busy with next-holder ({second.id})"

    # Stopping a queued run clears queue_reason and removes it from the scheduler queue.
    stopped = await svc.stop(Caller(kind="operator"), waiting.id)
    assert stopped.state == "cancelled" and stopped.queue_reason is None
    assert svc.queue_reason(stopped) is None


async def test_queued_run_names_waiter_ahead_when_busy_slot_has_no_tracked_run(world) -> None:  # type: ignore[no-untyped-def]
    svc, ids, _launcher, _ = world
    res = FakeResidency({"x": 1.0}, fits=set(), busy={"x"})
    svc._sched = Scheduler(res)

    lead = _agent(ids, "lead")
    first = await svc.start(lead, "worker", "first")
    second = await svc.start(lead, "worker", "second")
    assert first.queue_reason == "the x slot is busy"
    assert second.queue_reason == f"the x slot is busy; queued behind worker ({first.id})"

    # A different install does not learn about a foreign waiter ahead of it in the queue.
    other_install = _agent(ids, "lead")
    third = await svc.start(other_install, "worker", "third")
    assert third.queue_reason == "the x slot is busy"
    assert (
        svc.queue_reason(third, Caller(kind="operator"))
        == f"the x slot is busy; queued behind worker ({second.id})"
    )

    await svc.stop(Caller(kind="operator"), first.id)
    assert svc.queue_reason(second, lead) == "the x slot is busy"


async def test_queued_for_swap_records_eviction_reason_until_running(world) -> None:  # type: ignore[no-untyped-def]
    svc, _ids, _launcher, _ = world
    seen_during_launch: list[tuple[str, str | None]] = []

    class ObservingLauncher(FakeLauncher):
        async def start(self, run, cwd):  # type: ignore[no-untyped-def]
            current = svc.runs.get(run.id)
            assert current is not None
            seen_during_launch.append((current.state, current.queue_reason))
            return await super().start(run, cwd)

    svc._launcher = ObservingLauncher()
    svc._sched = Scheduler(FakeResidency({"old": 1.0}, fits=set()))

    run = await svc.start(Caller(kind="operator"), "worker", "swap me")
    assert seen_during_launch == [("queued-for-swap", "the w slot is swapping in (evicting old)")]
    assert run.state == "running" and run.queue_reason is None


async def test_queued_run_skips_waiting_approval_and_ambiguous_multi_holders(world) -> None:  # type: ignore[no-untyped-def]
    svc, ids, _launcher, _ = world
    ids.create_agent("paused", "hermes-profile", Grants(default_slot="x"))
    ids.create_agent("active-a", "hermes-profile", Grants(default_slot="x"))
    ids.create_agent("active-b", "hermes-profile", Grants(default_slot="x"))
    res = FakeResidency({"x": 1.0}, fits=set())
    svc._sched = Scheduler(res)

    paused = await svc.start(Caller(kind="operator"), "paused", "needs approval")
    svc.runs.set_state(paused.id, "waiting-approval")
    active_a = await svc.start(Caller(kind="operator"), "active-a", "inference")
    res._busy.add("x")

    waiting = await svc.start(Caller(kind="operator"), "worker", "chat")
    assert waiting.queue_reason == f"the x slot is busy with active-a ({active_a.id})"

    # When multiple running runs share the busy slot, do not guess which one holds the request.
    res._busy.remove("x")
    await svc.start(Caller(kind="operator"), "active-b", "also running")
    res._busy.add("x")
    assert svc.queue_reason(waiting, Caller(kind="operator")) == "the x slot is busy"


async def test_queue_reason_hides_foreign_runs_from_non_operator_callers(world) -> None:  # type: ignore[no-untyped-def]
    svc, ids, _launcher, _ = world
    ids.create_agent("secret-holder", "hermes-profile", Grants(default_slot="x"))
    ids.create_agent("other-lead", "hermes-profile", Grants(default_slot="x", may_run=("worker",)))
    res = FakeResidency({"x": 1.0}, fits=set())
    svc._sched = Scheduler(res)

    holder = await svc.start(Caller(kind="operator"), "secret-holder", "private work")
    res._busy.add("x")

    foreign_caller = _agent(ids, "other-lead")
    waiting = await svc.start(foreign_caller, "worker", "queued work")
    assert waiting.queue_reason == "the x slot is busy"
    assert svc.queue_reason(waiting, foreign_caller) == "the x slot is busy"
    assert (
        svc.queue_reason(waiting, Caller(kind="operator"))
        == f"the x slot is busy with secret-holder ({holder.id})"
    )

    # Even if an operator-started run stored foreign details and the slot later stops reporting busy,
    # a non-operator caller reading that run never sees the foreign agent or run id.
    op_waiting = await svc.start(Caller(kind="operator"), "worker", "operator queued")
    assert op_waiting.queue_reason == f"the x slot is busy with secret-holder ({holder.id})"
    await svc.stop(Caller(kind="operator"), waiting.id)
    res._busy.clear()
    await svc.finish(holder.id, "done")
    worker_caller = _agent(ids, "worker")
    non_op_reason = svc.queue_reason(op_waiting, worker_caller)
    assert non_op_reason == "the w slot is busy"
    assert "secret-holder" not in non_op_reason and holder.id not in non_op_reason


async def test_approvals_bubble_to_root_and_only_operator_decides(world) -> None:  # type: ignore[no-untyped-def]
    svc, ids, _, _ = world
    forwarded: list[tuple[str, str, int, str]] = []

    async def forward(run, request_id, gen, choice):  # type: ignore[no-untyped-def]
        forwarded.append((run.id, request_id, gen, choice))

    approvals = Approvals(svc.runs, forward)
    root = await svc.start(_agent(ids, "lead"), "worker", "t")
    child = await svc.start(_run_caller(svc, ids, root.id), "worker", "c")
    item = approvals.record(child.id, {"request_id": "q1", "execution_generation": 3})
    assert [a.id for a in approvals.pending(root.id)] == [item.id]
    for caller in (_run_caller(svc, ids, child.id), _agent(ids, "lead")):
        with pytest.raises(Forbidden):
            await approvals.decide(caller, item.id, "approve")
    assert forwarded == []
    await approvals.decide(Caller(kind="operator"), item.id, "approve")
    assert forwarded == [(child.id, "q1", 3, "approve")]
    assert approvals.pending(root.id) == []


async def test_start_without_continues_gets_a_fresh_session_key(world) -> None:  # type: ignore[no-untyped-def]
    svc, _ids, _launcher, _ = world
    op = Caller(kind="operator")
    one = await svc.start(op, "worker", "a")
    two = await svc.start(op, "worker", "b")
    assert one.session_id == f"s-{one.id}" and two.session_id == f"s-{two.id}"


async def test_continues_reuses_the_session_key(world) -> None:  # type: ignore[no-untyped-def]
    svc, _ids, _launcher, _ = world
    op = Caller(kind="operator")
    first = await svc.start(op, "worker", "a")
    svc.runs.set_state(first.id, "done")
    second = await svc.start(op, "worker", "b", continues=first.id)
    assert second.id != first.id and second.session_id == first.session_id
    svc.runs.set_state(second.id, "done")
    third = await svc.start(op, "worker", "c", continues=second.id)
    assert third.session_id == first.session_id


async def test_continues_is_the_operators_alone(world) -> None:  # type: ignore[no-untyped-def]
    svc, ids, launcher, _ = world
    first = await svc.start(Caller(kind="operator"), "worker", "a")
    svc.runs.set_state(first.id, "done")
    with pytest.raises(Forbidden) as exc:
        await svc.start(_agent(ids, "lead"), "worker", "b", continues=first.id)
    assert exc.value.code == "run.continues_forbidden"
    assert launcher.started == [(first.id, None)]


async def test_continues_refusals_each_have_their_own_code(world) -> None:  # type: ignore[no-untyped-def]
    svc, _ids, _launcher, _ = world
    op = Caller(kind="operator")
    live = await svc.start(op, "worker", "a")
    done = await svc.start(op, "worker", "b")
    svc.runs.set_state(done.id, "done")
    child, _t = svc.runs.create(agent="worker", task="c", parent_id=done.id)
    svc.runs.set_state(child.id, "done")
    codes = {}
    for label, agent, target in (
        ("live", "worker", live.id),
        ("child", "worker", child.id),
        ("agent", "coder", done.id),
        ("unknown", "worker", "nope"),
    ):
        with pytest.raises((BadRequest, NotFound)) as exc:
            await svc.start(op, agent, "t", continues=target)
        codes[label] = exc.value.code
    assert codes == {
        "live": "run.continues_live",
        "child": "run.continues_child",
        "agent": "run.continues_agent",
        "unknown": "run.continues_not_found",
    }


def _slot_world(world):  # type: ignore[no-untyped-def]
    svc, ids, launcher, project = world
    ids.create_agent("multi", "hermes-profile", Grants(default_slot="w", slots=("w", "x")))
    return svc, ids, launcher, project


async def test_slot_not_granted_refused(world) -> None:  # type: ignore[no-untyped-def]
    svc, _ids, launcher, _ = _slot_world(world)
    with pytest.raises(BadRequest) as exc:
        await svc.start(Caller(kind="operator"), "multi", "t", slot="other")
    assert exc.value.code == "run.slot_not_granted"
    assert launcher.started == []


async def test_granted_slot_reaches_the_run(world) -> None:  # type: ignore[no-untyped-def]
    svc, _ids, _launcher, _ = _slot_world(world)
    run = await svc.start(Caller(kind="operator"), "multi", "t", slot="x")
    assert run.slot == "x"
    default = await svc.start(Caller(kind="operator"), "multi", "t")
    assert default.slot == "w"


async def test_files_are_listed_in_the_task(world) -> None:  # type: ignore[no-untyped-def]
    svc, _ids, _launcher, project = world
    (project.path / "a.txt").write_text("x")
    run = await svc.start(
        Caller(kind="operator"), "worker", "look", project=project.slug, files=["a.txt"]
    )
    assert run.task == "look\n\nFiles:\n- a.txt"


@pytest.mark.parametrize("name", ["../x", "/etc/passwd", "a/../../x", "", "nope.txt", "l"])
async def test_files_outside_the_folder_refused(world, name) -> None:  # type: ignore[no-untyped-def]
    svc, _ids, launcher, project = world
    outside = project.path.parent / "outside.txt"
    outside.write_text("secret")
    (project.path / "l").symlink_to(outside)
    with pytest.raises(BadRequest):
        await svc.start(Caller(kind="operator"), "worker", "t", project=project.slug, files=[name])
    assert launcher.started == []


async def test_files_need_a_project(world) -> None:  # type: ignore[no-untyped-def]
    svc, *_ = world
    with pytest.raises(BadRequest) as exc:
        await svc.start(Caller(kind="operator"), "worker", "t", files=["a"])
    assert exc.value.code == "run.files_project"
