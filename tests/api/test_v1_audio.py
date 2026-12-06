"""Wiring tests for ``/v1/audio/*`` envelope semantics.

Covers two harness findings:

  * **#14** — STT pipeline must not leak the moonshine container's ffmpeg
    argv / ``CalledProcessError`` repr through ``POST /v1/audio/transcriptions``
    when the upload isn't a decodable audio format. The proxy scrubs any
    upstream body carrying those markers and re-emits a clean 415 with the
    hal0 envelope ``code="audio.unsupported_format"``.
  * **#18** — ``POST /v1/audio/speech`` with the OpenAI body missing the
    ``model`` field must return 400 with ``code="request.missing_model"``,
    not the dispatcher's misleading 404 from the default-model fallback
    path.

Happy-path STT + TTS round-trips use ``httpx.MockTransport`` injected into
the dispatcher's client so we exercise the full route → dispatcher →
forward path without a live upstream container.
"""

from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from hal0.upstreams.registry import Upstream

# ── Helpers ───────────────────────────────────────────────────────────────────


def _pin_slot_ready(client: TestClient, slot_name: str = "chat") -> None:
    """Force ``slot_name`` to READY in the SlotManager state map.

    The dispatcher's swap-window gate (PR-379) refuses to forward when the
    slot is in any non-ready state.  Audio tests stub the HTTP transport
    rather than starting a real slot, so the slot is OFFLINE on disk and
    the gate would 503 every request.  Pinning the in-memory state to
    READY bypasses the gate for the duration of the test.
    """
    import time as _time

    from hal0.slots.state import SlotState, SlotStateRecord

    sm = client.app.state.dispatcher._slot_manager
    sm._states[sm._key(slot_name)] = SlotStateRecord(
        name=slot_name,
        state=SlotState.READY,
        model_id="test-model",
        port=0,
        updated_at=_time.time(),
        message="pinned by test fixture",
        extra={},
    )


def _seed_stt_upstream(client: TestClient, port: int = 8089) -> None:
    """Register a fake STT slot the dispatcher's legacy fallback will land on.

    The legacy heuristics in ``hal0.dispatcher.router`` don't have a rule for
    ``/v1/audio/transcriptions`` model ids that aren't FLM tag-style, so an
    arbitrary STT model name falls through to the ``agent`` anchor slot
    (ADR-0023 — the rule-9 fallback anchor, formerly ``chat``/``primary``). We
    register under that name so the dispatch resolves cleanly in tests without
    having to install a registry binding.
    """
    client.app.state.upstreams.upsert(
        Upstream(
            name="agent",
            kind="slot",
            url=f"http://127.0.0.1:{port}/v1",
            slot_name="agent",
            auth_style="none",
        )
    )
    _pin_slot_ready(client, slot_name="agent")


def _seed_tts_upstream(client: TestClient, port: int = 8084) -> None:
    """Register the TTS upstream EXACTLY as production does: a container remote.

    POST /v1/audio/speech is path-routed to the ``tts`` slot (B4).  The kokoro
    container registers via ``SlotManager._register_container_upstream`` as
    ``kind="remote"`` with ``slot_name="tts"`` — the path-pin rules in
    ``hal0.dispatcher.router`` accept that container-backed remote (C1 fix), so
    tests must exercise the same shape rather than a kind="slot" stand-in.

    The container readiness gate in ``Dispatcher.forward`` probes systemctl +
    /health for container remotes; no real unit exists under test, so we stub
    ``container_readiness_check`` to report ready.
    """
    client.app.state.upstreams.upsert(
        Upstream(
            name="tts",
            kind="remote",
            url=f"http://127.0.0.1:{port}/v1",
            slot_name="tts",  # container-backed marker (#656)
            auth_style="none",
            warmup_strategy="none",
            advertise_models=True,
        )
    )

    async def _ready(_slot_name: str) -> tuple[bool, str]:
        return True, "ready"

    client.app.state.dispatcher._slot_manager.container_readiness_check = _ready


def _install_mock_transport(client: TestClient, handler: httpx.MockTransport | object) -> None:
    """Swap the dispatcher's httpx client for one backed by ``handler``.

    The dispatcher lazily constructs its own client on first use, so we
    install ours BEFORE any /v1 request — once the lifespan has finished
    (which the ``client`` fixture guarantees) but before the test fires.
    """
    if not isinstance(handler, httpx.MockTransport):
        handler = httpx.MockTransport(handler)  # type: ignore[arg-type]
    dispatcher = client.app.state.dispatcher
    # Close any existing client first so we don't leak sockets.
    if getattr(dispatcher, "_http_client", None) is not None:
        # Best-effort sync close — the test client's event loop is paused
        # between requests so a fire-and-forget close is acceptable here.
        try:
            import asyncio

            asyncio.get_event_loop().run_until_complete(dispatcher.aclose())
        except Exception:
            pass
    dispatcher._http_client = httpx.AsyncClient(transport=handler)
    dispatcher._owns_http_client = True


# ── #14: STT envelope on non-audio uploads ────────────────────────────────────


def test_v1_audio_transcriptions_redacts_ffmpeg_argv(client: TestClient) -> None:
    """A non-audio multipart body must surface as 415 audio.unsupported_format.

    Simulates an older / out-of-tree moonshine container that hasn't been
    updated to redact its ``CalledProcessError`` — the upstream returns a
    leaky 500 body, and the proxy must scrub it so the client never sees
    the subprocess argv or the user-supplied tempfile path.
    """
    _seed_stt_upstream(client)

    leaky_body = (
        b"{\"detail\":\"Command '[\\'ffmpeg\\', \\'-y\\', \\'-i\\', "
        b"'/tmp/tmpABC.bin']' returned non-zero exit status 1.\"}"
    )

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            500,
            content=leaky_body,
            headers={"content-type": "application/json"},
        )

    _install_mock_transport(client, handler)

    files = {"file": ("not-audio.wav", b"this is not actually audio", "audio/wav")}
    data = {"model": "moonshine-small-streaming-en"}
    r = client.post("/v1/audio/transcriptions", files=files, data=data)

    assert r.status_code == 415, r.text
    body_text = r.text
    body_lower = body_text.lower()
    # Acceptance per harness #14: no subprocess argv leaks through the proxy.
    assert "ffmpeg" not in body_lower, body_text
    assert "calledprocesserror" not in body_lower, body_text
    # And no tempfile path either (defence in depth — covered by the marker
    # check, but we assert explicitly so a future regex regression breaks
    # here rather than silently passing).
    assert "/tmp/" not in body_text, body_text

    payload = r.json()
    assert payload["error"]["code"] == "audio.unsupported_format"
    assert "unsupported audio format" in payload["error"]["message"].lower()


def test_v1_audio_transcriptions_clean_upstream_error_passes_through(
    client: TestClient,
) -> None:
    """An upstream 5xx body that doesn't mention ffmpeg passes through verbatim.

    Regression guard for the scrubber's narrowness — we only replace the body
    when the leak markers are present. Unrelated upstream failures should
    still surface their original envelope so callers can debug them.
    """
    _seed_stt_upstream(client)

    clean_body = b'{"detail":"model not loaded"}'

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            503,
            content=clean_body,
            headers={"content-type": "application/json"},
        )

    _install_mock_transport(client, handler)

    files = {"file": ("audio.wav", b"RIFF" + b"\x00" * 1024, "audio/wav")}
    data = {"model": "moonshine-small-streaming-en"}
    r = client.post("/v1/audio/transcriptions", files=files, data=data)

    assert r.status_code == 503, r.text
    assert r.json()["detail"] == "model not loaded"


# ── #18: TTS missing-model envelope ───────────────────────────────────────────


def test_v1_audio_speech_missing_model_returns_400_envelope(client: TestClient) -> None:
    """POST /v1/audio/speech without ``model`` → 400 request.missing_model.

    The dispatcher's no-route branch used to return 404 ('dispatch.no_route')
    when no model was supplied — misleading because the route IS mounted, the
    request just lacked a required field. Harness finding #18.
    """
    r = client.post(
        "/v1/audio/speech",
        json={"input": "hello world", "voice": "af_bella"},
    )
    assert r.status_code == 400, r.text
    body = r.json()
    assert body["error"]["code"] == "request.missing_model"
    assert "model" in body["error"]["message"].lower()
    # Defence in depth: the dispatcher's 404 envelope must not slip through.
    assert body["error"]["code"] != "dispatch.no_route"


def test_v1_audio_speech_empty_model_returns_400_envelope(client: TestClient) -> None:
    """Whitespace-only ``model`` is treated as missing."""
    r = client.post(
        "/v1/audio/speech",
        json={"model": "   ", "input": "hi", "voice": "af_bella"},
    )
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "request.missing_model"


# ── Happy paths (mocked upstream) ─────────────────────────────────────────────


def test_v1_audio_transcriptions_happy_path(client: TestClient) -> None:
    """A well-formed multipart STT request reaches the upstream and returns its body."""
    _seed_stt_upstream(client)

    expected = {"text": "hello world"}

    captured: dict[str, object] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["url"] = str(req.url)
        captured["method"] = req.method
        captured["content_type"] = req.headers.get("content-type", "")
        captured["body"] = req.content
        return httpx.Response(200, json=expected)

    _install_mock_transport(client, handler)

    files = {"file": ("clip.wav", b"RIFF" + b"\x00" * 64, "audio/wav")}
    data = {"model": "moonshine-small-streaming-en"}
    r = client.post("/v1/audio/transcriptions", files=files, data=data)

    assert r.status_code == 200, r.text
    assert r.json() == expected
    # The route forwards multipart bytes verbatim — content-type must
    # preserve the multipart boundary or the upstream's parser would fail.
    assert captured["content_type"].startswith("multipart/form-data")
    # And the multipart body must reach the upstream un-rewritten (the
    # request bytes carry the model field on the wire).
    assert b'name="model"' in captured["body"]  # type: ignore[operator]


def test_v1_audio_transcriptions_keeps_boundary_and_drops_client_credentials(
    client: TestClient,
) -> None:
    """#2538: the multipart path keeps its boundary but forwards no hal0 credential."""
    _seed_stt_upstream(client)

    captured: dict[str, httpx.Request] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["req"] = req
        return httpx.Response(200, json={"text": "ok"})

    _install_mock_transport(client, handler)

    files = {"file": ("clip.wav", b"RIFF" + b"\x00" * 64, "audio/wav")}
    data = {"model": "moonshine-small-streaming-en"}
    r = client.post(
        "/v1/audio/transcriptions",
        files=files,
        data=data,
        headers={
            "Cookie": "hal0_session=admin-session-do-not-leak",
            "X-API-Key": "hal0-api-key-do-not-leak",
            "X-hal0-Agent": "hermes",
            "X-hal0-Private": "1",
        },
    )

    assert r.status_code == 200, r.text
    sent = captured["req"]
    content_type = sent.headers.get("content-type", "")
    assert content_type.startswith("multipart/form-data; boundary=")
    boundary = content_type.split("boundary=", 1)[1].encode()
    assert b"--" + boundary in sent.content
    assert sent.headers.get_list("content-type") == [content_type]
    assert [v for v in sent.headers.values() if "do-not-leak" in v] == []
    assert not any(k.lower().startswith("x-hal0-") for k in sent.headers)
    assert "cookie" not in sent.headers
    assert "x-api-key" not in sent.headers


def test_v1_audio_speech_happy_path(client: TestClient) -> None:
    """A well-formed TTS request streams the upstream's audio bytes back."""
    _seed_tts_upstream(client)

    fake_wav = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 32

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=fake_wav,
            headers={"content-type": "audio/wav"},
        )

    _install_mock_transport(client, handler)

    r = client.post(
        "/v1/audio/speech",
        json={"model": "tts", "input": "hello", "voice": "af_bella"},
    )

    assert r.status_code == 200, r.text
    assert r.content == fake_wav
    assert r.headers["content-type"].startswith("audio/wav")


def test_v1_audio_speech_kokoro_v1_reaches_tts_upstream(client: TestClient) -> None:
    """model='kokoro-v1' on /audio/speech must reach the tts CONTAINER remote.

    Kokoro-v1 is the client-facing model id but the container advertises
    'kokoro', so every model-based path (Step 0 preempt, registry,
    passthrough) misses.  The legacy path-pin must resolve the
    kind="remote" container upstream (C1) — exercised through the REAL
    dispatch chain: route → dispatcher.dispatch → forward.
    """
    _seed_tts_upstream(client, port=8084)

    fake_wav = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 32

    captured: dict[str, object] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["url"] = str(req.url)
        return httpx.Response(
            200,
            content=fake_wav,
            headers={"content-type": "audio/wav"},
        )

    _install_mock_transport(client, handler)

    r = client.post(
        "/v1/audio/speech",
        json={"model": "kokoro-v1", "input": "hello world", "voice": "af_bella"},
    )

    assert r.status_code == 200, r.text
    assert r.content == fake_wav
    # The forward MUST target the tts container remote's port — not the
    # chat slot or any other upstream.
    assert captured.get("url") is not None, "handler never called — dispatch failed"
    assert "127.0.0.1:8084" in str(captured["url"]), captured["url"]
    assert str(captured["url"]).endswith("/audio/speech")


# ── Sanity: the scrubber leaves non-audio routes alone ────────────────────────


@pytest.mark.parametrize(
    "path,body",
    [
        ("/v1/chat/completions", {"model": "chat", "messages": []}),
    ],
)
def test_scrubber_does_not_touch_non_audio_routes(
    client: TestClient, path: str, body: dict[str, object]
) -> None:
    """The audio leakage scrubber is scoped to ``/v1/audio/transcriptions``.

    A 500 body mentioning ffmpeg on a chat route (e.g. some upstream's stack
    trace) must pass through untouched — only the STT route applies the
    scrub. This protects callers that legitimately surface ffmpeg-adjacent
    text in non-audio responses.
    """
    client.app.state.upstreams.upsert(
        Upstream(
            name="chat",
            kind="slot",
            url="http://127.0.0.1:8081/v1",
            slot_name="chat",
            auth_style="none",
        )
    )
    _pin_slot_ready(client)

    leaky_body = b'{"detail":"trace mentions ffmpeg somewhere"}'

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(500, content=leaky_body)

    _install_mock_transport(client, handler)

    r = client.post(path, json=body)
    assert r.status_code == 500
    # Body unchanged — the chat route never touches the scrubber.
    assert "ffmpeg" in r.text


def test_v1_audio_transcriptions_names_the_slot_and_drops_an_upstream_copy(
    client: TestClient,
) -> None:
    """#4017: the transcription path carries hal0's slot header, and a header
    of the same name sent by the speech-to-text server does not get through."""
    _seed_stt_upstream(client)

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"text": "hello"},
            headers={"X-hal0-Slot": "from-upstream", "X-hal0-Resolved-Model": "from-upstream"},
        )

    _install_mock_transport(client, handler)
    files = {"file": ("clip.wav", b"RIFF" + b"\x00" * 64, "audio/wav")}
    r = client.post(
        "/v1/audio/transcriptions", files=files, data={"model": "moonshine-small-streaming-en"}
    )

    assert r.status_code == 200, r.text
    # Exact: the agent anchor slot answered, and it is a single-model engine,
    # so the header is that slot's recorded model, not the name in the form.
    assert r.headers["x-hal0-slot"] == "agent"
    assert r.headers["x-hal0-resolved-model"] == "test-model"


# ── request_metric rows for multipart routes (#3706) ──────────────────────────


class _RowWriter:
    def __init__(self) -> None:
        self.rows: list[dict[str, object]] = []

    def enqueue(self, table: str, row: dict[str, object]) -> None:
        assert table == "request_metric"
        self.rows.append(row)


def _capture_metric_rows(client: TestClient) -> _RowWriter:
    from hal0.metrics.seam import RequestSeam

    writer = _RowWriter()
    client.app.state.metrics_seam = RequestSeam(writer, enabled=True)  # type: ignore[arg-type]
    return writer


@pytest.mark.parametrize("status_code", [400, 500])
def test_v1_chat_refused_stream_writes_one_failed_metric_row(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, status_code: int
) -> None:
    from fastapi.responses import StreamingResponse

    client.app.state.upstreams.upsert(
        Upstream(
            name="chat",
            kind="slot",
            url="http://127.0.0.1:8081/v1",
            slot_name="chat",
            auth_style="none",
        )
    )
    _pin_slot_ready(client)
    writer = _capture_metric_rows(client)

    async def _body():
        yield b'{"detail":"refused"}'

    async def _forward(_call):
        return StreamingResponse(_body(), status_code=status_code, media_type="application/json")

    monkeypatch.setattr(client.app.state.dispatcher, "forward", _forward)

    response = client.post(
        "/v1/chat/completions",
        json={"model": "chat", "messages": [], "stream": True},
    )

    assert response.status_code == status_code
    assert response.content == b'{"detail":"refused"}'
    assert len(writer.rows) == 1
    assert writer.rows[0]["ok"] == 0
    assert writer.rows[0]["error_code"] == f"http_{status_code}"


def test_v1_chat_successful_stream_keeps_usage_and_ttft_metric_fields(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.responses import StreamingResponse

    client.app.state.upstreams.upsert(
        Upstream(
            name="chat",
            kind="slot",
            url="http://127.0.0.1:8081/v1",
            slot_name="chat",
            auth_style="none",
        )
    )
    _pin_slot_ready(client)
    writer = _capture_metric_rows(client)
    stream = (
        b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
        b'data: {"choices":[],"usage":{"prompt_tokens":2,"completion_tokens":1,"total_tokens":3}}\n\n'
        b"data: [DONE]\n\n"
    )

    async def _body():
        yield stream

    async def _forward(_call):
        return StreamingResponse(_body(), status_code=200, media_type="text/event-stream")

    monkeypatch.setattr(client.app.state.dispatcher, "forward", _forward)

    response = client.post(
        "/v1/chat/completions",
        json={"model": "chat", "messages": [], "stream": True},
    )

    assert response.status_code == 200
    assert response.content == stream
    assert len(writer.rows) == 1
    assert writer.rows[0]["ok"] == 1
    assert writer.rows[0]["prompt_tokens"] == 2
    assert writer.rows[0]["completion_tokens"] == 1
    assert writer.rows[0]["ttft_ms"] is not None


def test_v1_audio_transcriptions_writes_exactly_one_metric_row(client: TestClient) -> None:
    _seed_stt_upstream(client)
    _install_mock_transport(client, lambda req: httpx.Response(200, json={"text": "hi"}))
    writer = _capture_metric_rows(client)

    files = {"file": ("clip.wav", b"RIFF" + b"\x00" * 64, "audio/wav")}
    r = client.post(
        "/v1/audio/transcriptions", files=files, data={"model": "moonshine-small-streaming-en"}
    )

    assert r.status_code == 200, r.text
    assert len(writer.rows) == 1, writer.rows
    assert writer.rows[0]["slot_id"] == "agent"
    assert writer.rows[0]["ok"] == 1


def test_v1_audio_transcriptions_upstream_error_writes_one_failed_row(
    client: TestClient,
) -> None:
    _seed_stt_upstream(client)
    _install_mock_transport(client, lambda req: httpx.Response(503, json={"detail": "down"}))
    writer = _capture_metric_rows(client)

    files = {"file": ("clip.wav", b"RIFF" + b"\x00" * 64, "audio/wav")}
    r = client.post(
        "/v1/audio/transcriptions", files=files, data={"model": "moonshine-small-streaming-en"}
    )

    assert r.status_code == 503, r.text
    assert len(writer.rows) == 1, writer.rows
    assert writer.rows[0]["slot_id"] == "agent"
    assert writer.rows[0]["ok"] == 0
    assert writer.rows[0]["error_code"] == "http_503"


def test_v1_audio_transcriptions_forward_exception_writes_one_failed_row(
    client: TestClient,
) -> None:
    _seed_stt_upstream(client)

    def boom(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=req)

    _install_mock_transport(client, boom)
    writer = _capture_metric_rows(client)

    files = {"file": ("clip.wav", b"RIFF" + b"\x00" * 64, "audio/wav")}
    r = client.post(
        "/v1/audio/transcriptions", files=files, data={"model": "moonshine-small-streaming-en"}
    )

    assert r.status_code >= 500, r.text
    assert len(writer.rows) == 1, writer.rows
    assert writer.rows[0]["ok"] == 0


def test_v1_audio_speech_still_writes_exactly_one_metric_row(client: TestClient) -> None:
    """The JSON path already reached the seam; the shared helper must not double it."""
    _seed_tts_upstream(client)
    _install_mock_transport(
        client,
        lambda req: httpx.Response(200, content=b"RIFFwav", headers={"content-type": "audio/wav"}),
    )
    writer = _capture_metric_rows(client)

    r = client.post("/v1/audio/speech", json={"model": "kokoro", "input": "hi", "voice": "af"})

    assert r.status_code == 200, r.text
    assert len(writer.rows) == 1, writer.rows
    assert writer.rows[0]["ok"] == 1
