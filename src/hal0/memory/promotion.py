"""Promotion: an agent's private observations worth sharing, copied into the
shared bank, and the per-bank switch that turns cross-agent learning on.

The engine consolidates a bank's memories into observations. A decision,
outcome, plan or project fact in an agent's private bank is copied (never
moved) to ``hal0:shared`` stamped ``promoted-from:<id>``; the ledger in
:mod:`hal0.memory.store2` keeps one copy per source however often this runs.
The switch is the engine's own per-bank consolidation setting
(:data:`hal0.memory.refresh_policy.AUTO_CONSOLIDATION_KEY`), not an hal0 flag.
"""

from __future__ import annotations

from typing import Any

from hal0.memory.layout2 import SHARED_BANK, private_bank, promotable
from hal0.memory.refresh_policy import AUTO_CONSOLIDATION_KEY
from hal0.memory.store2 import Memory2Store

PROMOTED_FROM_PREFIX = "promoted-from:"
_PAGE = 100


def _bank_path(bank: str) -> str:
    from urllib.parse import quote

    return f"/v1/default/banks/{quote(bank, safe='')}/config"


async def cross_agent_learning_enabled(client: Any, bank: str) -> bool:
    """True while the engine consolidates ``bank`` (no override means on)."""
    config = await client.request_json("GET", _bank_path(bank))
    overrides = (config or {}).get("overrides") or (config or {}).get("config") or {}
    return overrides.get(AUTO_CONSOLIDATION_KEY) is not False


async def set_cross_agent_learning(client: Any, bank: str, enabled: bool) -> None:
    """Switch one bank's consolidation (and so its promotion) on or off."""
    value = None if enabled else False
    await client.request_json(
        "PATCH", _bank_path(bank), json_body={"updates": {AUTO_CONSOLIDATION_KEY: value}}
    )


async def promote(client: Any, store: Memory2Store, agent: str) -> int:
    """Copy ``agent``'s promotable observations to the shared bank; return the
    number copied. Does nothing while the agent's bank has the switch off."""
    bank = private_bank(agent)
    if not await cross_agent_learning_enabled(client, bank):
        return 0
    done = store.promoted_ids()
    copied = 0
    offset = 0
    while True:
        page = await client.list_memories(
            bank_id=bank, limit=_PAGE, offset=offset, types="observation"
        )
        items = (page or {}).get("items") or []
        for item in items:
            source = str(item.get("id") or "")
            tags = list(item.get("tags") or [])
            if not source or source in done or not promotable(tags):
                continue
            kept = [t for t in tags if not t.startswith(PROMOTED_FROM_PREFIX)]
            await client.retain_batch(
                bank_id=SHARED_BANK,
                items=[
                    {
                        "content": item.get("text") or "",
                        "document_id": f"promoted:{source}",
                        "tags": [*kept, f"{PROMOTED_FROM_PREFIX}{source}"],
                    }
                ],
                async_=True,
            )
            store.record_promotion(source, SHARED_BANK)
            done.add(source)
            copied += 1
        if len(items) < _PAGE:
            return copied
        offset += _PAGE


__all__ = ["cross_agent_learning_enabled", "promote", "set_cross_agent_learning"]
