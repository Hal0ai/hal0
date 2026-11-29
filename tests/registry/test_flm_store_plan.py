"""Whether a change of the model store carries the FLM store, and where to (#4174)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from hal0.registry import model_store
from hal0.registry.model_store import FlmStorePlan, plan_flm_store_move

_DEFAULT = "/var/lib/hal0/.config/flm/models"


@pytest.mark.parametrize(
    ("flm_store", "environment", "expected"),
    [
        pytest.param(
            "/s/flm/models",
            "",
            FlmStorePlan("moves", "/s/flm/models", target="/t/flm/models", entry="flm"),
            id="co-located",
        ),
        pytest.param(
            "/s/a/b/flm",
            "",
            FlmStorePlan("moves", "/s/a/b/flm", target="/t/a/b/flm", entry="a"),
            id="deeper-below-the-store",
        ),
        pytest.param(
            "/s",
            "",
            FlmStorePlan("moves", "/s", target="/t", entry=""),
            id="the-store-itself",
        ),
        pytest.param(
            "/o/flm",
            "",
            FlmStorePlan("left_alone", "/o/flm", reason="outside_the_store"),
            id="outside",
        ),
        pytest.param(
            "/s2/flm/models",
            "",
            FlmStorePlan("left_alone", "/s2/flm/models", reason="outside_the_store"),
            id="a-sibling-sharing-the-prefix",
        ),
        pytest.param("", "", FlmStorePlan("not_in_store", _DEFAULT), id="unset"),
        pytest.param(
            "/s/flm/models",
            "/o/env-flm",
            FlmStorePlan("left_alone", "/o/env-flm", reason="environment"),
            id="environment-outside",
        ),
        pytest.param(
            "",
            "/s/flm/models",
            FlmStorePlan("pinned", "/s/flm/models", reason="environment"),
            id="environment-inside",
        ),
    ],
)
def test_the_plan(flm_store: str, environment: str, expected: FlmStorePlan) -> None:
    got = plan_flm_store_move(
        flm_store, environment=environment, default=_DEFAULT, source="/s", target="/t"
    )
    assert got == expected


def test_a_store_reached_through_a_link_still_counts(tmp_path: Path) -> None:
    real = tmp_path / "real-store"
    (real / "flm" / "models").mkdir(parents=True)
    via = tmp_path / "via"
    via.symlink_to(real)

    got = plan_flm_store_move(
        str(via / "flm" / "models"),
        environment="",
        default=_DEFAULT,
        source=str(real),
        target="/t",
    )

    assert got.state == "moves"
    assert got.target == os.path.join("/t", "flm", "models")


def _record(tmp_path: Path, **extra: object) -> tuple[Path, Path]:
    old_flm = tmp_path / "old" / "flm" / "models"
    new_flm = tmp_path / "new" / "flm" / "models"
    record = {
        "state": "running",
        "source": str(tmp_path / "old"),
        "target": str(tmp_path / "new"),
        "started_at": 0,
        "flm_store": {"from": str(old_flm), "to": str(new_flm)},
    }
    record.update(extra)
    assert model_store.record_store_change(record)
    return old_flm, new_flm


def test_a_cut_off_move_that_took_the_flm_store_away_is_found(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    _old, new_flm = _record(tmp_path)
    new_flm.mkdir(parents=True)

    found = model_store.flm_store_left_by_a_cut_off_move()

    assert found is not None
    assert found["flm_store"]["to"] == str(new_flm)
    assert found["state"] == "interrupted"


def test_a_cut_off_move_that_never_reached_the_flm_store_is_not(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    old_flm, _new = _record(tmp_path)
    old_flm.mkdir(parents=True)

    assert model_store.flm_store_left_by_a_cut_off_move() is None


@pytest.mark.parametrize(
    "extra",
    [{"state": "completed"}, {"state": "partial"}, {"flm_store": None}],
    ids=["completed", "partial", "no-flm-store"],
)
def test_only_an_interrupted_change_with_an_flm_store_counts(
    tmp_hal0_home: str, tmp_path: Path, extra: dict[str, object]
) -> None:
    _old, new_flm = _record(tmp_path, **extra)
    new_flm.mkdir(parents=True)

    assert model_store.flm_store_left_by_a_cut_off_move() is None


def test_a_change_running_in_this_process_is_not_a_cut_off_one(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    _old, new_flm = _record(tmp_path)
    new_flm.mkdir(parents=True)
    model_store.begin_store_change(source=str(tmp_path / "old"), target=str(tmp_path / "new"))
    try:
        assert model_store.flm_store_left_by_a_cut_off_move() is None
    finally:
        model_store.end_store_change()


def test_the_claim_names_the_flm_store_it_moves() -> None:
    model_store.begin_store_change(source="/s", target="/t", flm_store="/s/flm/models")
    try:
        assert model_store.flm_store_moving() == "/s/flm/models"
        assert model_store.running_store_change()["flm_store"] == "/s/flm/models"
    finally:
        model_store.end_store_change()
    assert model_store.flm_store_moving() is None
