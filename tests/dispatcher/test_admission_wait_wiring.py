"""#3632: [dispatcher].admission_wait_timeout_s reaches the chat path's admission wait."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from hal0.api import _boot_dispatcher
from hal0.config.schema import DispatcherConfig


@pytest.mark.asyncio
async def test_boot_passes_configured_admission_wait_to_router() -> None:
    cfg = SimpleNamespace(dispatcher=DispatcherConfig(admission_wait_timeout_s=42.0))
    ctx: Any = SimpleNamespace(
        hal0_config=cfg,
        upstreams=None,
        model_registry=None,
        model_cache={},
        fetch_and_cache=None,
        slot_manager=None,
    )
    await _boot_dispatcher(None, ctx)  # type: ignore[arg-type]
    assert ctx.dispatcher._admission_wait_timeout_s == 42.0
