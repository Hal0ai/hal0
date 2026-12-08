"""Where a run's plan text comes from (the memory lane fills this seam)."""

from __future__ import annotations

from typing import Protocol


class PlanReader(Protocol):
    """Reads a plan memory by id; ``None`` when absent or unreadable."""

    async def read(self, plan_memory_id: str) -> str | None: ...
