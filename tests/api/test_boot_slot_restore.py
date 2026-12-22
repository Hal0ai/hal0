"""The api start schedules the slot restore pass (#4605).

tests/conftest.py switches the pass off for the suite; this proves the hook is wired.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from hal0.api import create_app
from hal0.slots.manager import SlotManager


def test_lifespan_schedules_the_slot_restore_once(
    tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[SlotManager] = []
    monkeypatch.setattr(SlotManager, "schedule_boot_restore", lambda self: calls.append(self))
    app = create_app()
    with TestClient(app):
        assert calls == [app.state.slot_manager]
