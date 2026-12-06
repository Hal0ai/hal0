"""The 504 read-timeout message names the config key that set the deadline (#3471).

``[memory.graph].llm_timeout_s`` sets the deadline of a ``hal0/memory``
request (#3347), so the 504 body must name that key.  Naming
``[dispatcher].direct_read_timeout_s`` instead sends the operator to a knob
that did not set the deadline — and one that cannot even hold the reported
value (its range is 30-600 s, ``llm_timeout_s`` reaches 3600 s).
"""

from __future__ import annotations

import httpx
import pytest

from hal0.dispatcher.lane_pin import set_read_timeout
from hal0.dispatcher.router import Dispatcher, UpstreamTimeout
from hal0.upstreams.registry import Upstream
from tests.dispatcher.test_router import (
    FakeModelRegistry,
    FakeUpstreamRegistry,
    make_request,
    make_slot,
)

#: The key the memory engine's call budget comes from.
MEMORY_KEY = "[memory.graph].llm_timeout_s"
#: The key the dispatcher's own read deadline comes from.
DISPATCHER_KEY = "[dispatcher].direct_read_timeout_s"


def _read_timeout_handler(req: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("", request=req)


def _dispatcher(
    transport: httpx.MockTransport,
    *,
    direct_read_timeout_s: float = 300.0,
) -> Dispatcher:
    """A dispatcher whose upstream always blows the read deadline."""
    client = httpx.AsyncClient(transport=transport)

    async def online(_u: Upstream) -> bool:
        return True

    return Dispatcher(
        upstream_registry=FakeUpstreamRegistry([make_slot("chat", "http://127.0.0.1:8081/v1")]),
        model_registry=FakeModelRegistry(routes={"qwen3-4b": "chat"}),
        is_online=online,
        cached_models=lambda name: ["qwen3-4b"] if name == "chat" else [],
        http_client=client,
        direct_read_timeout_s=direct_read_timeout_s,
    )


@pytest.mark.asyncio
async def test_memory_read_timeout_names_the_key_that_set_the_deadline() -> None:
    """A ``hal0/memory`` timeout names ``[memory.graph].llm_timeout_s``."""
    dispatcher = _dispatcher(httpx.MockTransport(_read_timeout_handler))
    try:
        request = make_request()
        # What the route layer records for a hal0/memory request (#3347).
        set_read_timeout(request, 3600.0, config_key=MEMORY_KEY)
        call = await dispatcher.dispatch(request, body={"model": "qwen3-4b", "messages": []})
        assert call.read_timeout_s == 3600.0
        assert call.read_timeout_key == MEMORY_KEY

        with pytest.raises(UpstreamTimeout) as ei:
            await dispatcher.forward(call)
        err = ei.value
        assert err.status == 504
        assert err.code == "dispatch.upstream_timeout"
        assert MEMORY_KEY in err.message
        assert DISPATCHER_KEY not in err.message
        # The deadline that expired is the one the message names.
        assert "3600" in err.message
        assert err.details["timeout_s"] == 3600.0
    finally:
        await dispatcher.aclose()


@pytest.mark.asyncio
async def test_ordinary_read_timeout_names_the_dispatcher_key() -> None:
    """A request without an override still names ``[dispatcher].direct_read_timeout_s``."""
    dispatcher = _dispatcher(httpx.MockTransport(_read_timeout_handler))
    try:
        call = await dispatcher.dispatch(make_request(), body={"model": "qwen3-4b", "messages": []})
        assert call.read_timeout_s is None
        assert call.read_timeout_key == ""

        with pytest.raises(UpstreamTimeout) as ei:
            await dispatcher.forward(call)
        err = ei.value
        assert err.status == 504
        assert DISPATCHER_KEY in err.message
        assert MEMORY_KEY not in err.message
    finally:
        await dispatcher.aclose()


@pytest.mark.asyncio
async def test_an_override_shorter_than_the_dispatcher_bound_names_the_dispatcher_key() -> None:
    """A per-request budget the dispatcher does not adopt never sets the deadline.

    The override only lengthens the dispatcher's own bound (#3347), so a
    shorter one leaves ``[dispatcher].direct_read_timeout_s`` as the real
    source of the deadline — and the key the message names.
    """
    dispatcher = _dispatcher(
        httpx.MockTransport(_read_timeout_handler), direct_read_timeout_s=300.0
    )
    try:
        request = make_request()
        set_read_timeout(request, 120.0, config_key=MEMORY_KEY)
        call = await dispatcher.dispatch(request, body={"model": "qwen3-4b", "messages": []})
        assert call.read_timeout_s == 120.0

        with pytest.raises(UpstreamTimeout) as ei:
            await dispatcher.forward(call)
        err = ei.value
        assert DISPATCHER_KEY in err.message
        assert MEMORY_KEY not in err.message
    finally:
        await dispatcher.aclose()
