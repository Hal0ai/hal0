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
    monkeypatch.setattr(manager_mod, "_flm_store_facts", lambda: (True, facts))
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

    def facts() -> tuple[bool, None]:
        calls.append(True)
        # The cut-off check found nothing; stop the load right after the hold so
        # the test does not need an FLM runtime.
        return True, None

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
