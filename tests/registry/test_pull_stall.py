"""A stalled model download ends, and a cancel stops it at once (#3986).

A stream that stops sending without closing used to leave the pull waiting
forever: body reads had no timeout, and a cancel was only noticed when the
next chunk arrived. ``httpx.MockTransport`` does not apply httpx timeouts, so
the read-timeout test serves the file from a loopback socket that goes quiet
mid-body. Every wait here is bounded: if the code regresses, a test fails in
seconds instead of hanging.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator

import httpx
import pytest

import hal0.registry.pull as pull_mod
from hal0.registry.pull import _CHUNK_BYTES, make_job, run_pull
from hal0.registry.store import ModelRegistry

# The longest any test waits on the code under test.
_BOUND_S = 5.0

_PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")


@contextlib.asynccontextmanager
async def _quiet_server(first: bytes, total: int) -> AsyncIterator[str]:
    """Serve ``first`` of a ``total``-byte body over loopback, then send nothing.

    The silence is bounded (it ends when the test leaves the block, or after
    twice ``_BOUND_S``), so a pull that never times out cannot hold the test.
    """
    release = asyncio.Event()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(Exception):
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % total + first)
            await writer.drain()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(release.wait(), _BOUND_S * 2)
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}/quiet.gguf"
    finally:
        release.set()
        server.close()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(server.wait_closed(), _BOUND_S)


def test_body_reads_have_a_finite_timeout() -> None:
    """No read of a download may wait without limit."""
    assert pull_mod._READ_TIMEOUT_S is not None
    assert 0 < pull_mod._READ_TIMEOUT_S <= 300


@pytest.mark.asyncio
async def test_a_stalled_download_fails_and_keeps_its_bytes_for_resume(
    tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A server that goes quiet mid-body ends the pull with a stall error.

    The bytes that arrived stay in the ``.part`` with a resume sidecar, so
    pulling again continues from there.
    """
    for var in _PROXY_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(pull_mod, "_READ_TIMEOUT_S", 0.5)
    first = b"a" * _CHUNK_BYTES
    async with _quiet_server(first, _CHUNK_BYTES * 3) as url:
        monkeypatch.setattr(
            pull_mod, "hf_download_url", lambda repo, filename, revision="main": url
        )
        job = make_job("quiet-model")
        await asyncio.wait_for(
            run_pull(job, hf_repo="Org/Quiet-GGUF", hf_file="quiet.gguf", registry=ModelRegistry()),
            timeout=_BOUND_S,
        )

    assert job.state == "failed"
    assert job.error_code == "model.pull_failed"
    assert job.error is not None
    assert "sent no data for 0.5 s" in job.error
    part, sidecar = pull_mod._staging_paths("quiet-model", "quiet.gguf")
    assert part.stat().st_size == len(first)
    assert json.loads(sidecar.read_text(encoding="utf-8"))["bytes"] == len(first)


@pytest.mark.asyncio
async def test_cancel_stops_a_stalled_stream_at_once(tmp_hal0_home: str) -> None:
    """A cancel ends a pull whose stream has stopped sending, and drops the partial."""
    total = _CHUNK_BYTES * 3
    first_chunk_in = asyncio.Event()

    async def handler(req: httpx.Request) -> httpx.Response:
        async def body() -> AsyncIterator[bytes]:
            yield b"a" * _CHUNK_BYTES
            first_chunk_in.set()
            await asyncio.sleep(_BOUND_S * 4)  # the stall; bounded so a regression cannot hang
            yield b"a" * (total - _CHUNK_BYTES)

        return httpx.Response(200, headers={"Content-Length": str(total)}, content=body())

    job = make_job("quiet-cancel")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        task = asyncio.create_task(
            run_pull(
                job,
                hf_repo="Org/QuietCancel-GGUF",
                hf_file="qc.gguf",
                registry=ModelRegistry(),
                client=client,
            )
        )
        await asyncio.wait_for(first_chunk_in.wait(), _BOUND_S)
        job.cancel_requested = True
        # An explicit cancel ends the pull normally; only a task cancel raises.
        await asyncio.wait_for(task, _BOUND_S)

    assert job.state == "cancelled"
    part, sidecar = pull_mod._staging_paths("quiet-cancel", "qc.gguf")
    assert not part.exists()
    assert not sidecar.exists()


@pytest.mark.asyncio
async def test_cancel_stops_a_pull_still_waiting_for_the_response(tmp_hal0_home: str) -> None:
    """A cancel also ends a pull that is still waiting for the response headers."""
    asked = asyncio.Event()

    async def handler(req: httpx.Request) -> httpx.Response:
        asked.set()
        await asyncio.sleep(_BOUND_S * 4)  # bounded, as above
        return httpx.Response(200, content=b"")

    job = make_job("quiet-headers")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        task = asyncio.create_task(
            run_pull(
                job,
                hf_repo="Org/QuietHeaders-GGUF",
                hf_file="qh.gguf",
                registry=ModelRegistry(),
                client=client,
            )
        )
        await asyncio.wait_for(asked.wait(), _BOUND_S)
        job.cancel_requested = True
        await asyncio.wait_for(task, _BOUND_S)

    assert job.state == "cancelled"


@pytest.mark.asyncio
async def test_a_cancel_and_a_shutdown_together_still_raise_for_the_shutdown(
    tmp_hal0_home: str,
) -> None:
    """When hal0-api cancels the task as well, the task cancel is not swallowed."""
    first_chunk_in = asyncio.Event()

    async def handler(req: httpx.Request) -> httpx.Response:
        async def body() -> AsyncIterator[bytes]:
            yield b"a" * _CHUNK_BYTES
            first_chunk_in.set()
            await asyncio.sleep(_BOUND_S * 4)
            yield b"a"

        return httpx.Response(
            200, headers={"Content-Length": str(_CHUNK_BYTES + 1)}, content=body()
        )

    job = make_job("quiet-both")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        task = asyncio.create_task(
            run_pull(
                job,
                hf_repo="Org/QuietBoth-GGUF",
                hf_file="qb.gguf",
                registry=ModelRegistry(),
                client=client,
            )
        )
        await asyncio.wait_for(first_chunk_in.wait(), _BOUND_S)
        job.cancel_requested = True
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, _BOUND_S)

    assert job.state == "cancelled"
