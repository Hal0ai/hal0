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


def _stalling_body(first_chunk_in: asyncio.Event) -> AsyncIterator[bytes]:
    """One chunk, then a bounded stall, then a last byte."""

    async def body() -> AsyncIterator[bytes]:
        yield b"a" * _CHUNK_BYTES
        first_chunk_in.set()
        await asyncio.sleep(_BOUND_S * 4)  # the stall; bounded so a regression cannot hang
        yield b"a"

    return body()


def _stalling_client(first_chunk_in: asyncio.Event) -> httpx.AsyncClient:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Length": str(_CHUNK_BYTES + 1)},
            content=_stalling_body(first_chunk_in),
        )

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
@pytest.mark.parametrize("shutdown_first", [False, True], ids=["cancel-first", "shutdown-first"])
async def test_a_cancel_and_a_shutdown_together_keep_the_partial_for_resume(
    tmp_hal0_home: str, shutdown_first: bool
) -> None:
    """When hal0-api cancels the task too, in either order, the shutdown wins.

    The task cancel is not swallowed, and the ``.part`` and its sidecar stay
    for the next pull to resume, as on any shutdown (#1225).
    """
    first_chunk_in = asyncio.Event()
    job = make_job("quiet-both")
    async with _stalling_client(first_chunk_in) as client:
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
        if shutdown_first:
            task.cancel()
            job.cancel_requested = True
        else:
            job.cancel_requested = True
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, _BOUND_S)

    assert job.state == "cancelled"
    part, sidecar = pull_mod._staging_paths("quiet-both", "qb.gguf")
    assert part.stat().st_size == _CHUNK_BYTES
    assert json.loads(sidecar.read_text(encoding="utf-8"))["bytes"] == _CHUNK_BYTES


@pytest.mark.asyncio
async def test_a_cancel_is_still_a_cancel_on_a_task_that_swallowed_an_earlier_one(
    tmp_hal0_home: str,
) -> None:
    """A cancel the task swallowed before the pull leaves the count above zero.

    The user's cancel is still told apart from it, the way asyncio.timeout
    does: the pull ends ``cancelled`` and drops the partial.
    """
    first_chunk_in = asyncio.Event()
    job = make_job("quiet-swallowed")

    async def pull_after_a_swallowed_cancel(client: httpx.AsyncClient) -> int:
        me = asyncio.current_task()
        assert me is not None
        me.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.sleep(0)
        before = me.cancelling()
        await run_pull(
            job,
            hf_repo="Org/QuietSwallowed-GGUF",
            hf_file="qs.gguf",
            registry=ModelRegistry(),
            client=client,
        )
        assert me.cancelling() == before
        return before

    async with _stalling_client(first_chunk_in) as client:
        task = asyncio.create_task(pull_after_a_swallowed_cancel(client))
        await asyncio.wait_for(first_chunk_in.wait(), _BOUND_S)
        job.cancel_requested = True
        before = await asyncio.wait_for(task, _BOUND_S)

    assert before == 1
    assert job.state == "cancelled"
    part, sidecar = pull_mod._staging_paths("quiet-swallowed", "qs.gguf")
    assert not part.exists()
    assert not sidecar.exists()


class _BreaksWhenClosed(httpx.AsyncByteStream):
    """A body that stalls after one chunk and then fails while it is closed."""

    def __init__(self, first_chunk_in: asyncio.Event) -> None:
        self._first_chunk_in = first_chunk_in

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in _stalling_body(self._first_chunk_in):
            yield chunk

    async def aclose(self) -> None:
        raise httpx.ReadError("the connection broke while closing")


@pytest.mark.asyncio
async def test_a_cancel_that_surfaces_as_another_error_is_still_a_cancel(
    tmp_hal0_home: str,
) -> None:
    """A response that fails while the cancel closes it still ends ``cancelled``.

    The partial is dropped, and the task's cancel count is back where it was.
    """
    first_chunk_in = asyncio.Event()

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Length": str(_CHUNK_BYTES + 1)},
            stream=_BreaksWhenClosed(first_chunk_in),
        )

    job = make_job("quiet-breaks")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        task = asyncio.create_task(
            run_pull(
                job,
                hf_repo="Org/QuietBreaks-GGUF",
                hf_file="qbr.gguf",
                registry=ModelRegistry(),
                client=client,
            )
        )
        await asyncio.wait_for(first_chunk_in.wait(), _BOUND_S)
        job.cancel_requested = True
        await asyncio.wait_for(task, _BOUND_S)

    assert job.state == "cancelled", job.error
    assert task.cancelling() == 0
    part, sidecar = pull_mod._staging_paths("quiet-breaks", "qbr.gguf")
    assert not part.exists()
    assert not sidecar.exists()


@pytest.mark.asyncio
async def test_a_resume_that_gets_no_answer_keeps_its_if_range_tag(tmp_hal0_home: str) -> None:
    """A read timeout before the response headers keeps the resume's tag in the sidecar.

    Without it the next resume would send no ``If-Range``, and a file with no
    published checksum could be stitched from two versions. The message says
    the source did not answer.
    """
    url = pull_mod.hf_download_url("Org/NoAnswer-GGUF", "na.gguf")
    part, sidecar = pull_mod._staging_paths("quiet-resume", "na.gguf")
    part.parent.mkdir(parents=True, exist_ok=True)
    part.write_bytes(b"a" * _CHUNK_BYTES)
    pull_mod._write_resume_sidecar(part, sidecar, url=url, etag='"v1"', total=_CHUNK_BYTES * 2)
    seen: dict[str, str] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["if-range"] = req.headers.get("if-range", "")
        raise httpx.ReadTimeout("no answer", request=req)

    job = make_job("quiet-resume")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await asyncio.wait_for(
            run_pull(
                job,
                hf_repo="Org/NoAnswer-GGUF",
                hf_file="na.gguf",
                registry=ModelRegistry(),
                client=client,
            ),
            _BOUND_S,
        )

    assert seen["if-range"] == '"v1"'
    assert job.state == "failed"
    assert job.error is not None
    assert "did not answer" in job.error
    meta = json.loads(sidecar.read_text(encoding="utf-8"))
    assert meta["etag"] == '"v1"'
    assert meta["bytes"] == _CHUNK_BYTES
