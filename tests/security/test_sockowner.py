"""The kernel socket-owner lookup (#4184), from canned bytes and text only.

Nothing here opens a netlink socket or reads the real ``/proc``: every reply
is built in the test, so a wrong parser fails the assertion and cannot hang
or read an endless source. Every address is from a documentation range or
loopback.
"""

from __future__ import annotations

import errno
import ipaddress
import socket
import struct
from pathlib import Path

import pytest

from hal0.security import sockowner as so

V4_PEER = so.Endpoint(ipaddress.ip_address("127.0.0.1"), 40000)
V4_LOCAL = so.Endpoint(ipaddress.ip_address("127.0.0.1"), 8080)
V6_PEER = so.Endpoint(ipaddress.ip_address("2001:db8::5"), 40001)
V6_LOCAL = so.Endpoint(ipaddress.ip_address("2001:db8::1"), 8080)

OVERFLOW = 65534


def _addr16(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bytes:
    return ip.packed.ljust(16, b"\0")


def _diag_msg(
    *,
    family: int,
    src: so.Endpoint,
    dst: so.Endpoint,
    state: int,
    uid: int,
    inode: int,
    seq: int = 7,
    msg_type: int = so.SOCK_DIAG_BY_FAMILY,
) -> bytes:
    body = struct.pack("=BBBB", family, state, 0, 0)
    body += struct.pack(">HH", src.port, dst.port)
    body += _addr16(src.ip) + _addr16(dst.ip)
    body += struct.pack("=I", 0) + struct.pack("=II", 1, 2)  # if, cookie
    body += struct.pack("=IIIII", 0, 0, 0, uid, inode)
    header = struct.pack("=IHHII", 16 + len(body), msg_type, 0, seq, 0)
    return header + body


def _error_msg(err: int, seq: int = 7) -> bytes:
    body = struct.pack("=i", -err) + b"\0" * 16
    return struct.pack("=IHHII", 16 + len(body), so.NLMSG_ERROR, 0, seq, 0) + body


# ── normalisation ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("127.0.0.1", "127.0.0.1"),
        ("::ffff:127.0.0.1", "127.0.0.1"),
        ("::FFFF:192.0.2.7", "192.0.2.7"),
        ("::1", "::1"),
        ("fe80::1%eth0", "fe80::1"),
        ("2001:db8::5", "2001:db8::5"),
    ],
)
def test_normalise_maps_ipv4_mapped_peers_explicitly(text: str, expected: str) -> None:
    assert so.normalise_ip(text) == ipaddress.ip_address(expected)


def test_normalise_rejects_a_host_name() -> None:
    assert so.normalise_ip("testclient") is None


def test_is_loopback_does_not_rely_on_mapped_semantics() -> None:
    assert so.is_loopback(so.normalise_ip("::ffff:127.0.0.9"))
    assert so.is_loopback(so.normalise_ip("::1"))
    assert not so.is_loopback(so.normalise_ip("192.0.2.1"))


# ── sock_diag: request bytes ─────────────────────────────────────────────────


def test_v4_request_bytes_are_the_exact_client_side_tuple() -> None:
    req = so.build_diag_request(socket.AF_INET, V4_PEER, V4_LOCAL, seq=7)
    assert len(req) == 72
    length, msg_type, flags, seq, pid = struct.unpack_from("=IHHII", req, 0)
    assert (length, msg_type, flags, seq, pid) == (72, 20, so.NLM_F_REQUEST, 7, 0)
    family, proto, ext, _pad, states = struct.unpack_from("=BBBBI", req, 16)
    assert (family, proto, ext, states) == (socket.AF_INET, socket.IPPROTO_TCP, 0, 0xFFFFFFFF)
    sport, dport = struct.unpack_from(">HH", req, 24)
    # src is the peer (the client's own end); dst is our listening address.
    assert (sport, dport) == (40000, 8080)
    assert req[28:32] == bytes([127, 0, 0, 1]) and req[32:44] == b"\0" * 12
    assert req[44:48] == bytes([127, 0, 0, 1])
    assert struct.unpack_from("=III", req, 60) == (0, 0xFFFFFFFF, 0xFFFFFFFF)


def test_v6_request_carries_both_full_addresses() -> None:
    req = so.build_diag_request(socket.AF_INET6, V6_PEER, V6_LOCAL, seq=9)
    assert req[16] == socket.AF_INET6
    assert req[28:44] == V6_PEER.ip.packed
    assert req[44:60] == V6_LOCAL.ip.packed


def test_mapped_request_uses_the_mapped_form_on_inet6() -> None:
    req = so.build_diag_request(socket.AF_INET6, V4_PEER, V4_LOCAL, seq=1)
    assert req[28:44] == ipaddress.ip_address("::ffff:127.0.0.1").packed


# ── sock_diag: replies ───────────────────────────────────────────────────────


def _parse(data: bytes, family: int = socket.AF_INET) -> so.SocketOwner:
    return so.parse_diag_reply(
        data, seq=7, family=family, peer=V4_PEER, local=V4_LOCAL, overflow_uid=OVERFLOW
    )


def test_an_established_socket_is_attributed_to_its_owner() -> None:
    got = _parse(
        _diag_msg(family=socket.AF_INET, src=V4_PEER, dst=V4_LOCAL, state=1, uid=1000, inode=4242)
    )
    assert got == so.SocketOwner("attributed", 1000, "", "sock_diag")


@pytest.mark.parametrize(
    ("state", "uid", "inode", "reason"),
    [
        (6, 0, 0, "not-established"),  # TIME_WAIT reads as uid 0
        (5, 0, 0, "not-established"),  # FIN_WAIT2
        (8, 1000, 99, "not-established"),  # CLOSE_WAIT
        (9, 1000, 99, "not-established"),  # LAST_ACK
        (1, 0, 0, "orphaned"),  # established with no file behind it
        (1, OVERFLOW, 99, "overflow-uid"),  # an owner outside our namespace
    ],
)
def test_closing_orphaned_and_unmapped_sockets_are_never_root(
    state: int, uid: int, inode: int, reason: str
) -> None:
    got = _parse(
        _diag_msg(
            family=socket.AF_INET, src=V4_PEER, dst=V4_LOCAL, state=state, uid=uid, inode=inode
        )
    )
    assert got.outcome == "unattributed"
    assert got.uid is None
    assert got.reason == reason


def test_a_reply_for_another_tuple_is_refused() -> None:
    other = so.Endpoint(V4_PEER.ip, 40002)
    got = _parse(_diag_msg(family=socket.AF_INET, src=other, dst=V4_LOCAL, state=1, uid=0, inode=1))
    assert (got.outcome, got.reason) == ("unattributed", "mismatch")


def test_a_reply_with_another_sequence_number_is_ignored() -> None:
    got = _parse(
        _diag_msg(family=socket.AF_INET, src=V4_PEER, dst=V4_LOCAL, state=1, uid=0, inode=1, seq=8)
    )
    assert (got.outcome, got.reason) == ("unattributed", "malformed")


def test_enoent_means_the_peer_is_gone() -> None:
    got = _parse(_error_msg(errno.ENOENT))
    assert (got.outcome, got.reason) == ("unattributed", "not-found")


def test_another_netlink_error_is_an_error() -> None:
    got = _parse(_error_msg(errno.EPERM))
    assert (got.outcome, got.reason) == ("unattributed", "error")


@pytest.mark.parametrize("cut", [0, 3, 15, 16, 40, 87])
def test_a_short_reply_is_malformed_not_root(cut: int) -> None:
    full = _diag_msg(family=socket.AF_INET, src=V4_PEER, dst=V4_LOCAL, state=1, uid=0, inode=1)
    got = _parse(full[:cut])
    assert got.outcome == "unattributed"
    assert got.uid is None


def test_a_header_whose_length_lies_is_malformed() -> None:
    full = bytearray(
        _diag_msg(family=socket.AF_INET, src=V4_PEER, dst=V4_LOCAL, state=1, uid=0, inode=1)
    )
    struct.pack_into("=I", full, 0, 4096)
    assert _parse(bytes(full)).reason == "malformed"


def test_a_reply_of_the_wrong_family_is_refused() -> None:
    got = _parse(
        _diag_msg(family=socket.AF_INET6, src=V4_PEER, dst=V4_LOCAL, state=1, uid=0, inode=1)
    )
    assert got.reason == "mismatch"


# ── /proc/net/tcp{,6} ────────────────────────────────────────────────────────

_TCP_HEADER = (
    "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt"
    "   uid  timeout inode\n"
)


def _tcp_line(local: str, rem: str, st: str, uid: int, inode: int) -> str:
    return (
        f"   0: {local} {rem} {st} 00000000:00000000 00:00000000 00000000 "
        f"{uid:5d}        0 {inode} 1 0000000000000000 20 4 30 10 -1\n"
    )


def _proc(text: str, peer: so.Endpoint = V4_PEER, local: so.Endpoint = V4_LOCAL):
    return so.parse_proc_net_tcp(
        text, peer=peer, local=local, byteorder="little", overflow_uid=OVERFLOW
    )


def test_proc_decodes_little_endian_words() -> None:
    # 127.0.0.1:40000 -> 127.0.0.1:8080, as an x86 kernel prints it.
    text = _TCP_HEADER + _tcp_line("0100007F:9C40", "0100007F:1F90", "01", 1000, 777)
    assert _proc(text) == so.SocketOwner("attributed", 1000, "", "proc")


def test_proc_ignores_the_server_side_of_the_same_connection() -> None:
    text = (
        _TCP_HEADER
        + _tcp_line("0100007F:1F90", "0100007F:9C40", "01", 999, 778)  # our own socket
        + _tcp_line("0100007F:9C40", "0100007F:1F90", "01", 1000, 777)
    )
    assert _proc(text).uid == 1000


def test_proc_time_wait_with_uid_zero_is_not_root() -> None:
    text = _TCP_HEADER + _tcp_line("0100007F:9C40", "0100007F:1F90", "06", 0, 0)
    got = _proc(text)
    assert (got.outcome, got.reason, got.uid) == ("unattributed", "not-established", None)


def test_proc_orphaned_and_overflow_are_unattributed() -> None:
    orphan = _TCP_HEADER + _tcp_line("0100007F:9C40", "0100007F:1F90", "01", 0, 0)
    assert _proc(orphan).reason == "orphaned"
    unmapped = _TCP_HEADER + _tcp_line("0100007F:9C40", "0100007F:1F90", "01", OVERFLOW, 5)
    assert _proc(unmapped).reason == "overflow-uid"


def test_proc_two_matches_are_ambiguous() -> None:
    text = (
        _TCP_HEADER
        + _tcp_line("0100007F:9C40", "0100007F:1F90", "01", 1000, 777)
        + _tcp_line("0100007F:9C40", "0100007F:1F90", "01", 0, 778)
    )
    assert _proc(text).reason == "ambiguous"


def test_proc_no_match_is_none() -> None:
    assert _proc(_TCP_HEADER) is None


def test_proc_mapped_v6_form_matches_a_v4_peer() -> None:
    mapped_peer = "0000000000000000FFFF00000100007F:9C40"
    mapped_local = "0000000000000000FFFF00000100007F:1F90"
    text = _TCP_HEADER + _tcp_line(mapped_peer, mapped_local, "01", 1000, 9)
    assert _proc(text).uid == 1000


def test_proc_v6_words_decode_per_word() -> None:
    # 2001:db8::5 as four little-endian 32-bit words.
    peer = "B80D0120000000000000000005000000:9C41"
    local = "B80D0120000000000000000001000000:1F90"
    text = _TCP_HEADER + _tcp_line(peer, local, "01", 1000, 9)
    assert _proc(text, V6_PEER, V6_LOCAL).uid == 1000


def test_proc_garbage_lines_are_skipped() -> None:
    text = _TCP_HEADER + "nonsense\n   1: zz:zz yy:yy 01\n"
    assert _proc(text) is None


def test_lookup_proc_reads_both_files_and_tolerates_a_missing_one(tmp_path: Path) -> None:
    net = tmp_path / "net"
    net.mkdir()
    (net / "tcp6").write_text(
        _TCP_HEADER
        + _tcp_line(
            "0000000000000000FFFF00000100007F:9C40",
            "0000000000000000FFFF00000100007F:1F90",
            "01",
            1000,
            9,
        )
    )
    got = so.lookup_proc(V4_PEER, V4_LOCAL, overflow_uid=OVERFLOW, net_dir=net, byteorder="little")
    assert got == so.SocketOwner("attributed", 1000, "", "proc")


def test_lookup_proc_with_no_files_says_the_path_is_missing(tmp_path: Path) -> None:
    got = so.lookup_proc(
        V4_PEER, V4_LOCAL, overflow_uid=OVERFLOW, net_dir=tmp_path, byteorder="little"
    )
    assert (got.outcome, got.reason) == ("unattributed", "no-proc")


def test_lookup_proc_reads_a_bounded_amount(tmp_path: Path) -> None:
    net = tmp_path / "net"
    net.mkdir()
    (net / "tcp").write_text(_TCP_HEADER + "x" * (so.PROC_READ_LIMIT + 10))
    got = so.lookup_proc(V4_PEER, V4_LOCAL, overflow_uid=OVERFLOW, net_dir=net, byteorder="little")
    assert got.outcome == "unattributed"


# ── overflow uid ─────────────────────────────────────────────────────────────


def test_overflow_uid_reads_the_sysctl_and_defaults(tmp_path: Path) -> None:
    f = tmp_path / "overflowuid"
    f.write_text("65000\n")
    assert so.read_overflow_uid(f) == 65000
    assert so.read_overflow_uid(tmp_path / "missing") == 65534
    f.write_text("garbage")
    assert so.read_overflow_uid(f) == 65534


# ── interface addresses (RTM_GETADDR) ────────────────────────────────────────


def _rtattr(kind: int, payload: bytes) -> bytes:
    length = 4 + len(payload)
    pad = (4 - length % 4) % 4
    return struct.pack("=HH", length, kind) + payload + b"\0" * pad


def _newaddr(family: int, addr: bytes, seq: int = 3) -> bytes:
    body = struct.pack("=BBBBI", family, 24, 0, 0, 2) + _rtattr(so.IFA_ADDRESS, addr)
    body += _rtattr(so.IFA_LOCAL, addr)
    return struct.pack("=IHHII", 16 + len(body), so.RTM_NEWADDR, 2, seq, 0) + body


def _done(seq: int = 3) -> bytes:
    return struct.pack("=IHHII", 20, so.NLMSG_DONE, 2, seq, 0) + b"\0" * 4


def test_getaddr_replies_yield_each_address_and_stop_at_done() -> None:
    data = (
        _newaddr(socket.AF_INET, bytes([192, 0, 2, 10]))
        + _newaddr(socket.AF_INET6, ipaddress.ip_address("2001:db8::10").packed)
        + _done()
    )
    addrs, done = so.parse_getaddr_replies(data, seq=3)
    assert done is True
    assert addrs == {ipaddress.ip_address("192.0.2.10"), ipaddress.ip_address("2001:db8::10")}


def test_getaddr_partial_batch_is_not_done() -> None:
    addrs, done = so.parse_getaddr_replies(_newaddr(socket.AF_INET, bytes([192, 0, 2, 11])), seq=3)
    assert done is False
    assert addrs == {ipaddress.ip_address("192.0.2.11")}


def test_getaddr_garbage_is_empty() -> None:
    assert so.parse_getaddr_replies(b"\x01\x02\x03", seq=3) == (set(), False)
