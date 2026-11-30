"""An NPU slot and a model store change that carries its FLM store (#4174).

An NPU slot bind-mounts the FLM store. While a change moves it, the slot does
not start; a load that has passed its check holds the store until ``starting``;
and after a change cut off past the FLM folder, a start would re-create an empty
folder where ``[models].flm_store`` still points, so it refuses with the way out.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

import hal0.slots.manager as manager_mod
from hal0.errors import Conflict
from hal0.registry import model_store
from hal0.slots._cfg_helpers import is_flm_slot_cfg
from hal0.slots.manager import SlotManager, _StoreUse
from hal0.slots.state import SlotState
from tests.slots.conftest import FakeContainerProvider


def _write_npu_slot(slot_root: Path) -> None:
    (slot_root / "npu.toml").write_text(
        "\n".join(
            [
                'name = "npu"',
                'type = "llm"',
                'device = "npu"',
                'provider = "flm"',
                "port = 8090",
                "[model]",
                'default = "qwen3:0.6b"',
                "",
            ]
        ),
        encoding="utf-8",
    )


def _manager() -> SlotManager:
    async def no_pull(_model_id: str) -> None:
        return None

    return SlotManager(pull_runner=no_pull, model_cache_check=lambda _mid: True)


@pytest.mark.parametrize(
    ("cfg", "expected"),
    [
        ({"provider": "flm"}, True),
        ({"slot": {"provider": "flm"}}, True),
        ({"device": "npu", "type": "llm"}, True),
        ({"device": "npu", "type": "embedding"}, True),
        ({"device": "npu", "type": "llm", "binary": "xdna"}, False),
        ({"device": "gpu-rocm", "type": "llm"}, False),
        ({}, False),
    ],
)
def test_an_flm_slot_is_recognised_in_either_config_shape(
    cfg: dict[str, object], expected: bool
) -> None:
    assert is_flm_slot_cfg(cfg) is expected


def test_a_start_holds_the_store_while_its_flm_store_lies_below_it() -> None:
    hold = model_store.StoreHold()
    try:
        SlotManager._hold_store_for_slot(_StoreUse("flm", in_store=True), "npu", hold)
        assert dict(model_store._STORE_WRITERS) == {"NPU slot load npu": 1}
    finally:
        hold.release()
    assert dict(model_store._STORE_WRITERS) == {}


def test_a_start_over_an_flm_store_elsewhere_holds_nothing() -> None:
    hold = model_store.StoreHold()
    SlotManager._hold_store_for_slot(_StoreUse("flm", in_store=False), "npu", hold)
    assert dict(model_store._STORE_WRITERS) == {}


def test_a_start_refuses_while_a_change_moves_its_flm_store() -> None:
    model_store.begin_store_change(source="/s", target="/t", flm_store="/s/flm/models")
    try:
        with pytest.raises(Conflict) as refused:
            SlotManager._hold_store_for_slot(
                _StoreUse("flm", in_store=True), "npu", model_store.StoreHold()
            )
    finally:
        model_store.end_store_change()
    assert refused.value.code == "models.store_migration_running"
    assert refused.value.details["flm_store"] == "/s/flm/models"


def test_a_start_goes_ahead_during_a_change_that_leaves_its_flm_store() -> None:
    model_store.begin_store_change(source="/s", target="/t")
    try:
        SlotManager._hold_store_for_slot(
            _StoreUse("flm", in_store=False), "npu", model_store.StoreHold()
        )
    finally:
        model_store.end_store_change()


def test_a_start_refuses_when_only_its_own_flm_store_is_moving() -> None:
    model_store.begin_store_change(source="/s", target="/t", move_files=True)
    try:
        with pytest.raises(Conflict) as refused:
            SlotManager._hold_store_for_slot(
                _StoreUse("flm", mounted="/s/own-flm"), "npu", model_store.StoreHold()
            )
    finally:
        model_store.end_store_change()
    assert refused.value.code == "models.store_migration_running"
    assert refused.value.details["flm_store"] == "/s/own-flm"


async def test_an_npu_slot_does_not_start_while_the_setting_names_a_moved_away_flm_store(
    slot_root: Path,
    container_stub: FakeContainerProvider,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Started now, it would re-create an empty folder at the old place and mount it."""
    _write_npu_slot(slot_root)
    old_flm = tmp_path / "old" / "flm" / "models"
    new_flm = tmp_path / "new" / "flm" / "models"
    facts = {
        "source": str(tmp_path / "old"),
        "target": str(tmp_path / "new"),
        "from": str(old_flm),
        "to": str(new_flm),
    }
    monkeypatch.setattr(manager_mod, "_flm_store_facts", lambda cfg: (True, facts, str(old_flm)))
    sm = _manager()

    with pytest.raises(Conflict) as refused:
        await asyncio.wait_for(sm.load("npu"), 5.0)

    assert refused.value.code == "models.flm_store_moved_away"
    message = refused.value.message
    assert f"hal0.toml names the FLM store {old_flm}" in message
    assert f"moved to {new_flm}" in message
    assert f"hal0 model store {tmp_path / 'new'} --migrate" in message
    assert refused.value.details == {"slot": "npu", **facts}
    assert (await sm.status("npu")).state == SlotState.OFFLINE
    assert not old_flm.exists()
    assert container_stub.load_calls == []
    assert dict(model_store._STORE_WRITERS) == {}


async def test_an_npu_slot_load_reads_the_flm_facts_once_and_off_the_loop(
    slot_root: Path,
    container_stub: FakeContainerProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A move cut off before it reached the FLM folder leaves the slot free to start."""
    _write_npu_slot(slot_root)
    calls: list[bool] = []

    def facts(cfg: object) -> tuple[bool, None, str]:
        calls.append(True)
        # The cut-off check found nothing; stop the load right after the hold so
        # the test does not need an FLM runtime.
        return True, None, "/srv/flm"

    monkeypatch.setattr(manager_mod, "_flm_store_facts", facts)
    seen: dict[str, object] = {}

    async def stop_after_the_hold(*_args: object, **_kwargs: object) -> object:
        seen["writers"] = dict(model_store._STORE_WRITERS)
        raise RuntimeError("stop here")

    sm = _manager()
    monkeypatch.setattr(sm, "_resolve_model_info", stop_after_the_hold)

    with pytest.raises(RuntimeError, match="stop here"):
        await asyncio.wait_for(sm.load("npu"), 5.0)

    assert calls == [True]
    assert seen["writers"] == {"NPU slot load npu": 1}
    assert dict(model_store._STORE_WRITERS) == {}


async def test_a_change_that_ends_while_the_facts_are_read_makes_the_load_read_them_again(
    slot_root: Path,
    container_stub: FakeContainerProvider,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """#4296: facts read while a change runs cannot see how it ends. A change
    that fails at its config write after moving the FLM folder, and lets go of
    the store before the load reaches its hold, must not leave the load
    admitted on what it read meanwhile."""
    _write_npu_slot(slot_root)
    old_flm = tmp_path / "old" / "flm" / "models"
    moved = {
        "source": str(tmp_path / "old"),
        "target": str(tmp_path / "new"),
        "from": str(old_flm),
        "to": str(tmp_path / "new" / "flm" / "models"),
    }
    reads: list[bool] = []

    def facts(cfg: object) -> tuple[bool, dict[str, str] | None, str]:
        reads.append(model_store.store_change_running())
        if len(reads) == 1:
            # Read while the change ran: its record is hidden, nothing moved away.
            # Meanwhile it fails at its config write and lets go of the store.
            model_store.end_store_change()
            return True, None, str(old_flm)
        return True, moved, str(old_flm)

    monkeypatch.setattr(manager_mod, "_flm_store_facts", facts)

    async def stop_after_the_hold(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("the load was admitted")

    sm = _manager()
    monkeypatch.setattr(sm, "_resolve_model_info", stop_after_the_hold)
    model_store.begin_store_change(
        source=str(tmp_path / "old"), target=str(tmp_path / "new"), flm_store=str(old_flm)
    )
    try:
        with pytest.raises(Conflict) as refused:
            await asyncio.wait_for(sm.load("npu"), 5.0)
    finally:
        model_store.end_store_change()

    assert refused.value.code == "models.flm_store_moved_away"
    assert reads == [True, False], "read again once the change had ended"
    assert dict(model_store._STORE_WRITERS) == {}


def _write_npu_slot_with_its_own_store(slot_root: Path, own: Path) -> None:
    (slot_root / "npu.toml").write_text(
        "\n".join(
            [
                'name = "npu"',
                'type = "llm"',
                'device = "npu"',
                'provider = "flm"',
                "port = 8090",
                "[model]",
                'default = "qwen3:0.6b"',
                "[_paths]",
                f'flm_models = "{own}"',
                "",
            ]
        ),
        encoding="utf-8",
    )


async def test_a_slot_whose_own_flm_store_is_elsewhere_is_not_refused(
    slot_root: Path,
    container_stub: FakeContainerProvider,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The check reads the store the slot mounts: its own [_paths].flm_models first (#4174)."""
    from hal0.config import paths as cfg_paths

    monkeypatch.delenv("HAL0_FLM_MODELS_DIR", raising=False)
    old_flm = tmp_path / "old" / "flm" / "models"
    new_flm = tmp_path / "new" / "flm" / "models"
    (new_flm / "qwen3-0.6b-npu").mkdir(parents=True)
    (new_flm / "qwen3-0.6b-npu" / "model.q4nx").write_bytes(b"FLM")
    toml = cfg_paths.hal0_toml()
    toml.parent.mkdir(parents=True, exist_ok=True)
    toml.write_text(f'[models]\nflm_store = "{old_flm}"\n', encoding="utf-8")
    assert model_store.record_store_change(
        {
            "state": "failed",
            "source": str(tmp_path / "old"),
            "target": str(tmp_path / "new"),
            "flm_store": {"state": "not_switched", "from": str(old_flm), "to": str(new_flm)},
        }
    )
    own = tmp_path / "own-flm"
    own.mkdir()
    _write_npu_slot_with_its_own_store(slot_root, own)
    sm = _manager()

    async def stop_after_the_check(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("stop here")

    monkeypatch.setattr(sm, "_resolve_model_info", stop_after_the_check)

    with pytest.raises(RuntimeError, match="stop here"):
        await asyncio.wait_for(sm.load("npu"), 5.0)
