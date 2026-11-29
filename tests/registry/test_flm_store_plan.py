"""Whether a change of the model store carries the FLM store, and where to (#4174)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from hal0.config import paths as cfg_paths
from hal0.registry import model_store
from hal0.registry.model_store import FlmStorePlan, plan_flm_store_move

_DEFAULT = "/var/lib/hal0/.config/flm/models"


@pytest.fixture(autouse=True)
def _no_environment_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HAL0_FLM_MODELS_DIR", raising=False)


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
    """A change that was moving the FLM store; the setting names its old place."""
    old_flm = tmp_path / "old" / "flm" / "models"
    new_flm = tmp_path / "new" / "flm" / "models"
    record = {
        "state": "running",
        "source": str(tmp_path / "old"),
        "target": str(tmp_path / "new"),
        "started_at": 0,
        "flm_store": {"state": "moving", "from": str(old_flm), "to": str(new_flm)},
    }
    record.update(extra)
    assert model_store.record_store_change(record)
    toml = cfg_paths.hal0_toml()
    toml.parent.mkdir(parents=True, exist_ok=True)
    toml.write_text(f'[models]\nflm_store = "{old_flm}"\n', encoding="utf-8")
    return old_flm, new_flm


def _model_folder(flm: Path, name: str = "qwen3-0.6b-npu") -> None:
    (flm / name).mkdir(parents=True)
    (flm / name / "model.q4nx").write_bytes(b"FLM")


@pytest.mark.parametrize("state", ["running", "failed"], ids=["killed", "stopped-or-failed"])
def test_a_change_that_took_the_flm_store_from_the_setting_is_found(
    tmp_hal0_home: str, tmp_path: Path, state: str
) -> None:
    _old, new_flm = _record(tmp_path, state=state)
    _model_folder(new_flm)

    found = model_store.flm_store_moved_away()

    assert found == {
        "source": str(tmp_path / "old"),
        "target": str(tmp_path / "new"),
        "from": str(tmp_path / "old" / "flm" / "models"),
        "to": str(new_flm),
    }


def test_a_change_that_never_reached_the_flm_store_is_not(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    old_flm, new_flm = _record(tmp_path)
    _model_folder(old_flm)
    new_flm.mkdir(parents=True)

    assert model_store.flm_store_moved_away() is None


def test_a_setting_that_names_another_place_now_is_not(tmp_hal0_home: str, tmp_path: Path) -> None:
    """A later switch, or the operator who set the key by hand."""
    _old, new_flm = _record(tmp_path)
    _model_folder(new_flm)
    cfg_paths.hal0_toml().write_text(f'[models]\nflm_store = "{new_flm}"\n', encoding="utf-8")

    assert model_store.flm_store_moved_away() is None


@pytest.mark.parametrize(
    "leftover",
    [None, ".qwen3.hal0-moving", "qwen3.partial", "lost+found"],
    ids=["empty", "hidden-temporary", "partial-download", "lost-and-found"],
)
def test_a_target_that_holds_no_model_folder_is_not(
    tmp_hal0_home: str, tmp_path: Path, leftover: str | None
) -> None:
    """A folder made beforehand (with the old disk not mounted), or one holding only leftovers."""
    _old, new_flm = _record(tmp_path)
    new_flm.mkdir(parents=True)
    if leftover:
        (new_flm / leftover).mkdir()

    assert model_store.flm_store_moved_away() is None


@pytest.mark.parametrize(
    "extra",
    [{"state": "completed"}, {"state": "partial"}, {"flm_store": None}],
    ids=["completed", "partial", "no-flm-store"],
)
def test_a_switched_change_or_one_without_an_flm_store_is_not(
    tmp_hal0_home: str, tmp_path: Path, extra: dict[str, object]
) -> None:
    _old, new_flm = _record(tmp_path, **extra)
    _model_folder(new_flm)

    assert model_store.flm_store_moved_away() is None


def test_a_change_running_in_this_process_is_not_one(tmp_hal0_home: str, tmp_path: Path) -> None:
    _old, new_flm = _record(tmp_path)
    _model_folder(new_flm)
    model_store.begin_store_change(source=str(tmp_path / "old"), target=str(tmp_path / "new"))
    try:
        assert model_store.flm_store_moved_away() is None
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


def test_a_setting_rewritten_to_the_same_place_through_a_link_still_counts(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    """Written another way, the same place must not read as "changed" and let a start re-create it."""
    real = tmp_path / "real"
    real.mkdir()
    via = tmp_path / "via"
    via.symlink_to(real)
    moving = via / "flm" / "models"  # the setting as the change read it, through the link
    new_flm = tmp_path / "new" / "flm" / "models"
    _model_folder(new_flm)
    assert model_store.record_store_change(
        {
            "state": "failed",
            "source": str(via),
            "target": str(tmp_path / "new"),
            "flm_store": {"state": "not_switched", "from": str(moving), "to": str(new_flm)},
        }
    )
    toml = cfg_paths.hal0_toml()
    toml.parent.mkdir(parents=True, exist_ok=True)
    toml.write_text(f'[models]\nflm_store = "{real / "flm" / "models"}"\n', encoding="utf-8")

    found = model_store.flm_store_moved_away()

    assert found is not None
    assert found["to"] == str(new_flm)
