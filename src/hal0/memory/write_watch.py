"""The background watch over memory writes: sample, then retry dead letters.

``HindsightProvider.write_health`` notices writes failing by comparing two
samples of the engine's operation counters, and
``maybe_auto_retry_dead_letters`` requeues failed retains once a chat model
can serve the extraction slot (#1792). Both used to run only inside
``GET /api/status``. On a box nobody watches (no dashboard tab open, agents
only) that route is never polled, so nothing was sampled and no failed write
was ever retried (#3945).

This task does both once a minute for as long as hal0-api runs. The status
route still samples (the provider caches the verdict) and no longer retries.
It never raises into hal0-api: a tick that fails is logged and the next one
runs.
"""

from __future__ import annotations

import asyncio
import types
from collections.abc import Awaitable, Callable
from typing import Any

import structlog

log = structlog.get_logger(__name__)

#: Seconds between two ticks. The retry's own cooldown is the same minute.
TICK_S = 60.0


async def tick(
    provider: Any, extraction_resolves: Callable[[Any], Awaitable[bool | None]]
) -> dict[str, Any] | None:
    """One pass: sample write health, then retry when the extraction slot
    resolves. Returns the retry's tally, or None when none ran."""
    probe = getattr(provider, "write_health", None)
    if probe is None:
        return None
    await probe()
    retry = getattr(provider, "maybe_auto_retry_dead_letters", None)
    if retry is None or await extraction_resolves(provider) is not True:
        return None
    retried = await retry()
    return retried if isinstance(retried, dict) else None


async def run(
    provider: Callable[[], Any],
    extraction_resolves: Callable[[Any], Awaitable[bool | None]],
    *,
    tick_s: float = TICK_S,
) -> None:
    """The loop. ``provider`` is read on every tick, so a provider wired or
    replaced after boot is picked up."""
    while True:
        await asyncio.sleep(tick_s)
        try:
            current = provider()
            if current is not None:
                await tick(current, extraction_resolves)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("hal0.memory.write_watch_tick_failed", error=str(exc))


def resolver_for_app(app: Any) -> Callable[[Any], Awaitable[bool | None]]:
    """Whether the extraction slot resolves, asked the way ``/api/status`` asks."""

    async def _resolves(provider: Any) -> bool | None:
        from hal0.api.routes.health import _extraction_target_resolves

        # The resolver reads ``request.app.state`` and nothing else.
        return await _extraction_target_resolves(types.SimpleNamespace(app=app), provider)

    return _resolves


def start_for_app(app: Any) -> asyncio.Task[None]:
    """Start the loop over ``app.state.memory_provider``."""
    return asyncio.create_task(
        run(lambda: getattr(app.state, "memory_provider", None), resolver_for_app(app)),
        name="memory-write-watch",
    )
