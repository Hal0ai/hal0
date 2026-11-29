"""Tests for converge() declarative unload sweep.

Targeted file run:
    uv run pytest tests/stacks/test_converge_unload.py -q
"""

from __future__ import annotations

from hal0.config.schema import StackCapabilityRow, StackConfig, StackSlotEntry
from hal0.slots.state import SlotState
from hal0.stacks.apply import StackApplyEngine
from tests.stacks.conftest import FakeSnap, RecordingOrchestrator, RecordingSlotManager


def _engine(sm: RecordingSlotManager) -> StackApplyEngine:
    return StackApplyEngine(slot_manager=sm, orchestrator=RecordingOrchestrator())


class TestUnloadSweep:
    async def test_running_slot_not_in_stack_is_unloaded(self) -> None:
        sm = RecordingSlotManager(
            [
                FakeSnap("agent", SlotState.READY, "ace-saber"),
                FakeSnap("img", SlotState.READY, "flux"),
            ]
        )
        stack = StackConfig(name="S", slots=[StackSlotEntry(slot="agent", model="ace-saber")])
        report = await _engine(sm).converge(stack)
        assert ("unload", "img", None) in sm.calls
        assert report.unloaded == ["img"]

    async def test_stack_primary_slot_is_not_unloaded(self) -> None:
        sm = RecordingSlotManager([FakeSnap("agent", SlotState.READY, "ace-saber")])
        stack = StackConfig(name="S", slots=[StackSlotEntry(slot="agent", model="ace-saber")])
        report = await _engine(sm).converge(stack)
        assert report.unloaded == []
        assert not [c for c in sm.calls if c[0] == "unload"]

    async def test_enabled_capability_slot_is_not_unloaded(self) -> None:
        # embed system slot is running; stack enables embed → must NOT be swept.
        sm = RecordingSlotManager([FakeSnap("embed", SlotState.READY, "bge-m3")])
        stack = StackConfig(
            name="S",
            slots=[
                StackSlotEntry(
                    slot="embed",
                    capabilities=[
                        StackCapabilityRow(
                            child="embed", device="npu", provider="flm", model="bge-m3"
                        )
                    ],
                )
            ],
        )
        report = await _engine(sm).converge(stack)
        assert report.unloaded == []

    async def test_offline_slot_not_in_stack_is_left_alone(self) -> None:
        sm = RecordingSlotManager([FakeSnap("img", SlotState.OFFLINE, None)])
        stack = StackConfig(name="S", slots=[StackSlotEntry(slot="agent", model="ace-saber")])
        report = await _engine(sm).converge(stack)
        assert not [c for c in sm.calls if c[0] == "unload"]
        assert report.unloaded == []

    async def test_unload_failure_is_recorded(self) -> None:
        class Boom(RecordingSlotManager):
            async def unload(self, slot_name):
                raise RuntimeError("stop failed")

        sm = Boom([FakeSnap("img", SlotState.READY, "flux")])
        stack = StackConfig(name="S", slots=[StackSlotEntry(slot="agent", model="ace-saber")])
        report = await _engine(sm).converge(stack)
        assert report.errors == [("img", "stop failed")]
        assert report.unloaded == []


class TestPlannedUnloads:
    """#1511: the dry-run preview names exactly the slots converge will sweep."""

    async def test_lists_running_slots_the_stack_does_not_name(self) -> None:
        sm = RecordingSlotManager(
            [
                FakeSnap("agent", SlotState.READY, "ace-saber"),
                FakeSnap("img", SlotState.READY, "flux"),
                FakeSnap("coder", SlotState.READY, "qwen"),
                FakeSnap("utility", SlotState.OFFLINE, None),
            ]
        )
        stack = StackConfig(name="S", slots=[StackSlotEntry(slot="agent", model="ace-saber")])
        assert await _engine(sm).planned_unloads(stack) == ["img", "coder"]

    async def test_preview_matches_what_converge_unloads(self) -> None:
        snaps = [
            FakeSnap("agent", SlotState.READY, "ace-saber"),
            FakeSnap("embed", SlotState.READY, "bge-m3"),
            FakeSnap("img", SlotState.READY, "flux"),
            FakeSnap("stt", SlotState.READY, "whisper"),
            FakeSnap("tts", SlotState.STARTING, "kokoro"),
            FakeSnap("utility", SlotState.OFFLINE, None),
        ]
        stack = StackConfig(
            name="S",
            slots=[
                StackSlotEntry(slot="agent", model="ace-saber"),
                StackSlotEntry(
                    slot="embed",
                    capabilities=[
                        StackCapabilityRow(
                            child="embed", device="npu", provider="flm", model="bge-m3"
                        ),
                        # Disabled rows are not kept running — the sweep takes them.
                        StackCapabilityRow(
                            child="stt",
                            device="npu",
                            provider="flm",
                            model="whisper",
                            enabled=False,
                        ),
                    ],
                ),
            ],
        )
        preview = await _engine(RecordingSlotManager(snaps)).planned_unloads(stack)
        report = await _engine(RecordingSlotManager(snaps)).converge(stack)
        assert preview == report.unloaded == ["img", "stt"]

    async def test_no_slot_manager_previews_nothing(self) -> None:
        stack = StackConfig(name="S", slots=[StackSlotEntry(slot="agent", model="ace-saber")])
        assert await StackApplyEngine().planned_unloads(stack) == []

    async def test_preview_never_unloads_anything(self) -> None:
        sm = RecordingSlotManager([FakeSnap("img", SlotState.READY, "flux")])
        stack = StackConfig(name="S", slots=[StackSlotEntry(slot="agent", model="ace-saber")])
        await _engine(sm).planned_unloads(stack)
        assert [c[0] for c in sm.calls] == ["list"]


class _PinningSlotManager(RecordingSlotManager):
    """A slot manager that says which slots are pinned, as SlotManager.is_pinned does."""

    def __init__(self, snapshots: list[FakeSnap], pinned: set[str], broken: set[str] = frozenset()):
        super().__init__(snapshots)
        self._pinned = pinned
        self._broken = broken

    async def is_pinned(self, slot_name: str) -> bool:
        if slot_name in self._broken:
            raise RuntimeError("config unreadable")
        return slot_name in self._pinned


class TestPinnedSlotsAreKept:
    """#3984: the sweep honours the pin a single unload respects."""

    def _snaps(self) -> list[FakeSnap]:
        return [
            FakeSnap("agent", SlotState.READY, "ace-saber"),
            FakeSnap("memory", SlotState.READY, "qwen3-4b"),
            FakeSnap("img", SlotState.READY, "flux"),
        ]

    async def test_a_pinned_slot_the_stack_does_not_name_is_kept(self) -> None:
        sm = _PinningSlotManager(self._snaps(), pinned={"memory"})
        stack = StackConfig(name="S", slots=[StackSlotEntry(slot="agent", model="ace-saber")])
        report = await _engine(sm).converge(stack)
        assert ("unload", "memory", None) not in sm.calls
        assert report.unloaded == ["img"]
        assert report.kept_pinned == ["memory"]

    async def test_the_dry_run_lists_pinned_slots_as_kept_not_unloaded(self) -> None:
        sm = _PinningSlotManager(self._snaps(), pinned={"memory"})
        stack = StackConfig(name="S", slots=[StackSlotEntry(slot="agent", model="ace-saber")])
        engine = _engine(sm)
        assert await engine.planned_unloads(stack) == ["img"]
        assert await engine.planned_sweep(stack) == (["img"], ["memory"])
        assert await engine.planned_unloads(stack, unload_pinned=True) == ["img", "memory"]

    async def test_unload_pinned_sweeps_the_whole_line_up(self) -> None:
        """The explicit way to replace everything, as force is on a single unload."""
        sm = _PinningSlotManager(self._snaps(), pinned={"memory"})
        stack = StackConfig(name="S", slots=[StackSlotEntry(slot="agent", model="ace-saber")])
        report = await _engine(sm).converge(stack, unload_pinned=True)
        assert ("unload", "memory", None) in sm.calls
        assert sorted(report.unloaded) == ["img", "memory"]
        assert report.kept_pinned == []

    async def test_a_slot_whose_pin_cannot_be_read_is_kept(self) -> None:
        """Unloading on a guess could take a pinned slot offline: keep it, say why."""
        sm = _PinningSlotManager(self._snaps(), pinned=set(), broken={"memory"})
        stack = StackConfig(name="S", slots=[StackSlotEntry(slot="agent", model="ace-saber")])
        report = await _engine(sm).converge(stack)
        assert ("unload", "memory", None) not in sm.calls
        assert report.kept_pinned == ["memory"]
        assert report.unloaded == ["img"]

    async def test_a_slot_manager_without_a_pin_check_sweeps_as_before(self) -> None:
        sm = RecordingSlotManager(self._snaps())
        stack = StackConfig(name="S", slots=[StackSlotEntry(slot="agent", model="ace-saber")])
        report = await _engine(sm).converge(stack)
        assert sorted(report.unloaded) == ["img", "memory"]
        assert report.kept_pinned == []
