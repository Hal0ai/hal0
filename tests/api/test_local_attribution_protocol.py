"""The accept-time attribution hook in a real uvicorn server (#4184).

Each test serves a tiny ASGI app on 127.0.0.1:0 under hal0's protocol, with
the kernel lookup replaced by a fake provider unless the test is about the
real kernel. Every socket and join has a timeout, and every fake provider
returns or gives up within a second, so a wrong hook fails rather than hangs.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import socket
import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest
import uvicorn
from uvicorn.protocols.http.h11_impl import H11Protocol
from uvicorn.protocols.http.httptools_impl import HttpToolsProtocol

from hal0.api import local_attribution as la
from hal0.security import sockowner
from hal0.security.sockowner import SocketOwner


class _H11Hal0(la._AttributionMixin, H11Protocol):
    pass


class _HttpToolsHal0(la._AttributionMixin, HttpToolsProtocol):
    pass


PROTOCOLS = [pytest.param(_H11Hal0, id="h11"), pytest.param(_HttpToolsHal0, id="httptools")]


def _record_json(scope: dict[str, Any]) -> bytes:
    record = (scope.get("state") or {}).get(la.KEY)
    return json.dumps(
        {
            "kind": getattr(record, "kind", None),
            "uid": getattr(record, "uid", None),
            "reason": getattr(record, "reason", None),
            "peer": list(record.peer) if getattr(record, "peer", None) else None,
            "client": list(scope["client"]) if scope.get("client") else None,
            "id": id(record),
        }
    ).encode()


async def _app(scope: dict[str, Any], receive: Any, send: Any) -> None:
    if scope["type"] == "lifespan":
        return
    if scope["type"] == "websocket":
        await receive()
        await send({"type": "websocket.accept"})
        await send({"type": "websocket.send", "bytes": _record_json(scope)})
        await send({"type": "websocket.close", "code": 1000})
        return
    body = _record_json(scope)
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"content-type", b"application/json")],
        }
    )
    await send({"type": "http.response.body", "body": body})


@pytest.fixture(params=["asyncio", "uvloop"])
def loop_impl(request: pytest.FixtureRequest) -> str:
    """The event loop the server runs on.

    uvloop starts reading right after ``connection_made`` whatever the
    protocol asked for, so the hook is exercised on both.
    """
    if request.param == "uvloop":
        pytest.importorskip("uvloop")
    return str(request.param)


@contextlib.contextmanager
def _serve(protocol: type, loop: str = "asyncio") -> Iterator[tuple[int, uvicorn.Server]]:
    config = uvicorn.Config(
        _app,
        host="127.0.0.1",
        port=0,
        http=protocol,
        lifespan="off",
        log_level="error",
        loop=loop,
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not server.started:
        if time.monotonic() > deadline or not thread.is_alive():
            raise AssertionError("uvicorn did not start")
        time.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield port, server
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def _get(conn: http.client.HTTPConnection, headers: dict[str, str] | None = None) -> dict:
    conn.request("GET", "/", headers=headers or {})
    resp = conn.getresponse()
    return json.loads(resp.read())


def _wait_for(predicate, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(la, "_server_config", None)


class _CountingProvider:
    def __init__(self, owner: SocketOwner, delay: float = 0.0) -> None:
        self.owner = owner
        self.delay = delay
        self.calls: list[tuple[Any, Any]] = []

    def __call__(self, peer: Any, local: Any) -> SocketOwner:
        self.calls.append((peer, local))
        if self.delay:
            time.sleep(self.delay)
        return self.owner


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_keep_alive_requests_share_one_lookup_and_one_record(
    protocol: type, loop_impl: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = _CountingProvider(SocketOwner("attributed", 4242, "", "fake"))
    monkeypatch.setattr(la, "_provider", provider)
    with _serve(protocol, loop_impl) as (port, server):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        first, second = _get(conn), _get(conn)
        conn.close()
        assert la.KEY not in server.lifespan.state  # the shared dict is never written
    assert len(provider.calls) == 1
    assert first["kind"] == second["kind"] == "attributed"
    assert first["uid"] == second["uid"] == 4242
    assert first["id"] == second["id"]
    peer, local = provider.calls[0]
    assert str(peer.ip) == "127.0.0.1" and local.port == port


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_a_websocket_upgrade_carries_the_record(
    protocol: type, loop_impl: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from websockets.sync.client import connect

    monkeypatch.setattr(la, "_provider", _CountingProvider(SocketOwner("attributed", 7, "", "f")))
    with (
        _serve(protocol, loop_impl) as (port, _server),
        connect(f"ws://127.0.0.1:{port}/", open_timeout=5, close_timeout=2) as ws,
    ):
        got = json.loads(ws.recv(timeout=5))
    assert (got["kind"], got["uid"]) == ("attributed", 7)


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_a_slow_lookup_ends_unattributed_by_the_time_limit(
    protocol: type, loop_impl: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = _CountingProvider(SocketOwner("attributed", 0, "", "fake"), delay=0.3)
    monkeypatch.setattr(la, "_provider", provider)
    with _serve(protocol, loop_impl) as (port, _server):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        got = _get(conn)
        conn.close()
        assert _wait_for(lambda: la.inflight() == 0)
    assert (got["kind"], got["reason"], got["uid"]) == ("unattributed", "timeout", None)


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_a_full_pool_is_unattributed_without_a_lookup(
    protocol: type, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = _CountingProvider(SocketOwner("attributed", 0, "", "fake"))
    monkeypatch.setattr(la, "_provider", provider)
    monkeypatch.setattr(la, "MAX_CONCURRENT_LOOKUPS", 0)
    with _serve(protocol) as (port, _server):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        got = _get(conn)
        conn.close()
    assert (got["kind"], got["reason"]) == ("unattributed", "pool-full")
    assert provider.calls == []


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_a_provider_error_is_unattributed_not_root(
    protocol: type, loop_impl: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(_peer: Any, _local: Any) -> SocketOwner:
        raise OSError("kernel said no")

    monkeypatch.setattr(la, "_provider", boom)
    with _serve(protocol, loop_impl) as (port, _server):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        got = _get(conn)
        conn.close()
    assert (got["kind"], got["reason"], got["uid"]) == ("unattributed", "error", None)


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_forwarded_headers_move_scope_client_but_never_the_record(
    protocol: type, loop_impl: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(la, "_provider", _CountingProvider(SocketOwner("attributed", 9, "", "f")))
    with _serve(protocol, loop_impl) as (port, _server):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        got = _get(conn, {"X-Forwarded-For": "192.0.2.9"})
        conn.close()
    assert got["client"][0] == "192.0.2.9"  # uvicorn trusts 127.0.0.1 by default
    assert got["peer"][0] == "127.0.0.1"
    assert (got["kind"], got["uid"]) == ("attributed", 9)


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_a_connection_lost_before_the_lookup_returns_is_harmless(
    protocol: type, loop_impl: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()

    def blocked(_peer: Any, _local: Any) -> SocketOwner:
        release.wait(timeout=1)
        return SocketOwner("attributed", 0, "", "fake")

    monkeypatch.setattr(la, "_provider", blocked)
    with _serve(protocol, loop_impl) as (port, _server):
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        sock.close()
        time.sleep(0.1)
        release.set()
        assert _wait_for(lambda: la.inflight() == 0)


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_a_half_close_while_the_lookup_runs_is_harmless(
    protocol: type, loop_impl: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """uvicorn closes on a client's EOF either way; the hook must not wedge or leak a slot."""
    release = threading.Event()

    def blocked(_peer: Any, _local: Any) -> SocketOwner:
        release.wait(timeout=1)
        return SocketOwner("attributed", 0, "", "fake")

    monkeypatch.setattr(la, "_provider", blocked)
    try:
        with _serve(protocol, loop_impl) as (port, _server):
            with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                sock.sendall(b"GET / HTTP/1.1\r\nHost: t\r\nConnection: close\r\n\r\n")
                sock.shutdown(socket.SHUT_WR)
                while sock.recv(65536):
                    pass
            release.set()
            assert _wait_for(lambda: la.inflight() == 0)
    finally:
        release.set()


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_the_server_records_its_proxy_settings(
    protocol: type, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(la, "_provider", _CountingProvider(SocketOwner("attributed", 1, "", "f")))
    with _serve(protocol) as (port, _server):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        _get(conn)
        conn.close()
    got = la.forwarded_settings()
    assert got["source"] == "server"
    assert got["proxy_headers"] is True


def test_hal0_protocol_is_the_auto_protocol_with_the_hook() -> None:
    from uvicorn.protocols.http.auto import AutoHTTPProtocol

    assert issubclass(la.Hal0HttpProtocol, AutoHTTPProtocol)
    assert issubclass(la.Hal0HttpProtocol, la._AttributionMixin)
    module, _, name = la.PROTOCOL_PATH.partition(":")
    assert module == la.__name__ and getattr(la, name) is la.Hal0HttpProtocol


# ── locality ─────────────────────────────────────────────────────────────────


def test_classify_peer_looks_up_box_peers_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(la._iface, "contains", lambda ip: str(ip) == "192.0.2.10")
    assert isinstance(la.classify_peer(("127.0.0.1", 1), ("127.0.0.1", 8080)), tuple)
    assert isinstance(la.classify_peer(("::ffff:127.0.0.1", 1), ("::ffff:127.0.0.1", 80)), tuple)
    same = la.classify_peer(("198.51.100.4", 1), ("198.51.100.4", 8080))
    assert isinstance(same, tuple)
    assert isinstance(la.classify_peer(("192.0.2.10", 1), ("192.0.2.1", 8080)), tuple)
    network = la.classify_peer(("192.0.2.40", 1), ("192.0.2.1", 8080))
    assert isinstance(network, la.Attribution) and network.kind == "network"
    none = la.classify_peer(None, ("127.0.0.1", 8080))
    assert isinstance(none, la.Attribution) and none.reason == "no-peer"


def test_a_mapped_peer_is_looked_up_as_ipv4() -> None:
    peer, local = la.classify_peer(("::ffff:127.0.0.1", 5), ("::ffff:127.0.0.1", 80))
    assert str(peer.ip) == "127.0.0.1" and str(local.ip) == "127.0.0.1"


def test_a_lookup_with_no_working_path_is_unattributed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(la, "_paths", ())
    got = la.lookup_owner(
        sockowner.Endpoint(sockowner.normalise_ip("127.0.0.1"), 1),
        sockowner.Endpoint(sockowner.normalise_ip("127.0.0.1"), 2),
    )
    assert (got.outcome, got.reason) == ("unattributed", "no-path")


def test_an_erroring_path_hands_over_to_the_next(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def fake(path: str, _peer: Any, _local: Any) -> SocketOwner:
        calls.append(path)
        if path == "sock_diag":
            return sockowner.unattributed("error", "sock_diag")
        return SocketOwner("attributed", 1000, "", "proc")

    monkeypatch.setattr(la, "_paths", ("sock_diag", "proc"))
    monkeypatch.setattr(la, "_lookup_path", fake)
    got = la.lookup_owner(None, None)  # type: ignore[arg-type]
    assert calls == ["sock_diag", "proc"] and got.uid == 1000


def test_account_label_never_calls_nss_on_the_request_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import pwd

    def no_nss(_uid: int) -> Any:
        raise AssertionError("NSS called on the request path")

    monkeypatch.setattr(pwd, "getpwuid", no_nss)
    monkeypatch.setattr(la, "_names", {})
    assert la.account_label(la.Attribution("attributed", uid=1234)) == "uid 1234"
    assert la.account_label(la.Attribution("unattributed", reason="timeout")) == (
        "unattributed (timeout)"
    )
    assert la.account_label(la.Attribution("network")) == "network"


def test_a_hung_name_service_never_takes_a_lookup_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    """Names resolve off the lookup pool: a stuck NSS call costs the name, not the slot."""
    import pwd

    gate = threading.Event()

    def stuck(_uid: int) -> Any:
        gate.wait(5)
        raise KeyError

    monkeypatch.setattr(pwd, "getpwuid", stuck)
    monkeypatch.setattr(la, "_names", {})
    monkeypatch.setattr(la, "_name_pending", set())
    monkeypatch.setattr(la, "_name_thread", None)
    monkeypatch.setattr(la, "_name_queue", la.queue.Queue(maxsize=la._NAME_QUEUE_MAX))
    monkeypatch.setattr(
        la, "_provider", _CountingProvider(SocketOwner("attributed", 1234, "", "f"))
    )
    try:
        with _serve(la.Hal0HttpProtocol) as (port, _server):
            for _ in range(la.MAX_CONCURRENT_LOOKUPS + 2):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                got = _get(conn)
                conn.close()
                assert (got["kind"], got["uid"]) == ("attributed", 1234)
            assert _wait_for(lambda: la.inflight() == 0)
        assert la.account_label(la.Attribution("attributed", uid=1234)) == "uid 1234"
    finally:
        gate.set()
        # The name thread outlives the test and writes its answer into whatever
        # ``la._names`` is when the stuck call returns. Wait for that write here,
        # or it lands in the next test's table. The thread clears the pending
        # mark and writes the answer under one hold of the lock, so the check
        # takes the lock too and cannot see the mark gone with the write to come.

        def answered() -> bool:
            with la._lock:
                return 1234 not in la._name_pending

        assert _wait_for(answered)


def test_the_name_replaces_the_uid_once_it_resolves(monkeypatch: pytest.MonkeyPatch) -> None:
    import pwd
    from types import SimpleNamespace

    monkeypatch.setattr(pwd, "getpwuid", lambda _uid: SimpleNamespace(pw_name="operator"))
    monkeypatch.setattr(la, "_names", {})
    monkeypatch.setattr(la, "_name_pending", set())
    monkeypatch.setattr(la, "_name_thread", None)
    monkeypatch.setattr(la, "_name_queue", la.queue.Queue(maxsize=la._NAME_QUEUE_MAX))
    record = la.Attribution("attributed", uid=1234)
    la._prime_name(1234)
    assert _wait_for(lambda: la.account_label(record) == "operator")


# ── the real kernel ──────────────────────────────────────────────────────────


@pytest.fixture
def real_self_test(monkeypatch: pytest.MonkeyPatch) -> la.SelfTest:
    monkeypatch.setattr(la, "_paths", la._paths)
    monkeypatch.setattr(la, "_self_test", la._self_test)
    result = la.run_self_test(timeout=1.0)
    if not result.ok:
        pytest.skip(f"no attribution path works on this host: {result.detail}")
    return result


def test_the_self_test_attributes_its_own_connection(real_self_test: la.SelfTest) -> None:
    assert real_self_test.ran and real_self_test.ok
    assert real_self_test.euid == os.geteuid()
    assert set(real_self_test.paths) <= {"sock_diag", "proc"}
    assert la._paths == real_self_test.paths


def test_a_real_server_attributes_this_process(
    real_self_test: la.SelfTest, loop_impl: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(la, "_provider", la.lookup_owner)
    with _serve(la.Hal0HttpProtocol, loop_impl) as (port, _server):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        got = _get(conn)
        conn.close()
    if got["reason"] == "timeout":
        pytest.skip("the kernel lookup took longer than the limit on this host")
    assert (got["kind"], got["uid"]) == ("attributed", os.geteuid())


@pytest.mark.parametrize("path", ["sock_diag", "proc"])
def test_a_closed_client_socket_is_never_attributed(real_self_test: la.SelfTest, path: str) -> None:
    if path not in real_self_test.paths:
        pytest.skip(f"{path} does not work on this host")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.settimeout(2)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        client = socket.create_connection(listener.getsockname(), timeout=2)
        conn, addr = listener.accept()
        with conn:
            conn.settimeout(2)
            here = conn.getsockname()
            client.close()
            time.sleep(0.05)
            got = la._lookup_path(
                path,
                sockowner.Endpoint(sockowner.normalise_ip(addr[0]), addr[1]),
                sockowner.Endpoint(sockowner.normalise_ip(here[0]), here[1]),
            )
    assert got.outcome == "unattributed"
    assert got.uid is None
