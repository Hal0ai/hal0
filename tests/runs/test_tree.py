from __future__ import annotations

from pathlib import Path

import pytest

from hal0.identity import Grants, IdentityStore
from hal0.runs import RunStore, RunTokens


@pytest.fixture
def stores(tmp_path: Path) -> tuple[RunStore, RunTokens]:
    db = tmp_path / "hal0.db"
    IdentityStore(db).create_agent("lead", "hermes-profile", Grants(may_run=("coder",)))
    return RunStore(db), RunTokens.at(db)


def test_token_dies_when_run_ends(stores: tuple[RunStore, RunTokens]) -> None:
    runs, tokens = stores
    run, token = runs.create(agent="lead", task="t")
    caller = tokens.resolve(token)
    assert caller is not None and caller.kind == "run" and caller.run_id == run.id
    runs.set_state(run.id, "done")
    assert tokens.resolve(token) is None


def test_token_is_scoped_and_carries_parent(stores: tuple[RunStore, RunTokens]) -> None:
    runs, tokens = stores
    root, root_tok = runs.create(agent="lead", task="t")
    child, child_tok = runs.create(agent="lead", task="c", parent_id=root.id)
    caller = tokens.resolve(child_tok)
    assert caller is not None and caller.run_id == child.id and caller.parent_run_id == root.id
    assert tokens.resolve(root_tok).parent_run_id is None  # type: ignore[union-attr]
    assert tokens.resolve("h0r_nope") is None and tokens.resolve("h0k_x") is None


def test_ended_run_cannot_be_revived(stores: tuple[RunStore, RunTokens]) -> None:
    runs, tokens = stores
    run, token = runs.create(agent="lead", task="t")
    runs.set_state(run.id, "cancelled")
    assert runs.set_state(run.id, "running").state == "cancelled"
    assert tokens.resolve(token) is None


def test_descendants_are_depth_ordered(stores: tuple[RunStore, RunTokens]) -> None:
    runs, _ = stores
    root, _t = runs.create(agent="lead", task="r")
    a, _t = runs.create(agent="lead", task="a", parent_id=root.id)
    b, _t = runs.create(agent="lead", task="b", parent_id=root.id)
    g, _t = runs.create(agent="lead", task="g", parent_id=a.id)
    assert [r.id for r in runs.descendants(root.id)] == [a.id, b.id, g.id]
    assert runs.depth(g.id) == 2 and runs.depth(root.id) == 0
    assert g.root_id == root.id
