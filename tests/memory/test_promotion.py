from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from hal0.memory.promotion import promote, set_cross_agent_learning
from hal0.memory.store2 import Memory2Store


class Engine:
    def __init__(self, on: bool = True) -> None:
        self.config: dict[str, Any] = (
            {} if on else {"overrides": {"enable_auto_consolidation": False}}
        )
        self.retained: list[dict[str, Any]] = []
        self.obs = [
            {"id": "o1", "text": "chose uv", "tags": ["decision", "agent:builder"]},
            {"id": "o2", "text": "scratch", "tags": ["fact", "agent:builder"]},
            {"id": "o3", "text": "shipped", "tags": ["outcome", "project:hal0"]},
        ]

    async def request_json(self, method: str, path: str, json_body: Any = None, **_: Any) -> Any:
        if method == "PATCH":
            v = json_body["updates"]["enable_auto_consolidation"]
            self.config = {"overrides": {} if v is None else {"enable_auto_consolidation": v}}
        return self.config

    async def list_memories(self, **kw: Any) -> Any:
        return {"items": self.obs if kw["offset"] == 0 else []}

    async def retain_batch(self, *, bank_id: str, items: list[dict[str, Any]], **_: Any) -> Any:
        assert bank_id == "hal0:shared"
        self.retained += items


@pytest.mark.anyio
async def test_promote_copies_once_and_stamps(tmp_path: Path) -> None:
    e, s = Engine(), Memory2Store(tmp_path / "h.db")
    assert await promote(e, s, "builder") == 2
    assert {i["tags"][-1] for i in e.retained} == {"promoted-from:o1", "promoted-from:o3"}
    assert await promote(e, s, "builder") == 0
    assert len(e.retained) == 2


@pytest.mark.anyio
async def test_switch_off_per_bank_promotes_nothing(tmp_path: Path) -> None:
    e, s = Engine(on=False), Memory2Store(tmp_path / "h.db")
    assert await promote(e, s, "builder") == 0
    await set_cross_agent_learning(e, "hal0:agent:builder", True)
    assert await promote(e, s, "builder") == 2
