"""Which account owns the other end of a local TCP connection (ADR-0065 section 5, #4184).

Pure stdlib, no privilege needed. Two ways to ask the kernel, both by the
exact address-and-port pair of the client's socket:

- ``sock_diag`` (``NETLINK_SOCK_DIAG``, ``inet_diag``): one exact lookup,
  not a dump. The kernel answers with the socket's state, its owner's uid
  and its inode.
- ``/proc/net/tcp`` and ``/proc/net/tcp6``: the fallback, for a kernel or a
  container without the TCP diagnostics module. Same three facts, read from
  text.

Both report the owner mapped into the reader's user namespace. An owner from
outside it reads as the overflow uid (``/proc/sys/kernel/overflowuid``).

Every answer that is not "an established socket, with a file behind it, owned
by a uid we can see" is :data:`UNATTRIBUTED`, never root. That covers:

- a socket in ``TIME_WAIT`` (which the kernel reports as uid 0 and inode 0)
  or any other closing state;
- an established socket whose inode is 0 (orphaned: no process holds it);
- the overflow uid;
- no such socket (the peer has gone);
- a reply for a different address pair, a short or garbled reply, a netlink
  error, more than one ``/proc`` match.

Callers run these lookups off the event loop, with a time limit
(:mod:`hal0.api.local_attribution`).
"""

from __future__ import annotations

import errno as errno_mod
import ipaddress
import os
import socket
import struct
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

# ── netlink constants (linux/netlink.h, linux/sock_diag.h, linux/rtnetlink.h) ──
NETLINK_ROUTE = 0
NETLINK_SOCK_DIAG = 4
NLMSG_ERROR = 2
NLMSG_DONE = 3
NLM_F_REQUEST = 0x1
NLM_F_DUMP = 0x300
SOCK_DIAG_BY_FAMILY = 20
RTM_NEWADDR = 20
RTM_GETADDR = 22
IFA_ADDRESS = 1
IFA_LOCAL = 2
INET_DIAG_NOCOOKIE = 0xFFFFFFFF
TCP_ESTABLISHED = 1

_NLMSGHDR = struct.Struct("=IHHII")  # len, type, flags, seq, pid
_DIAG_MSG_LEN = 72  # struct inet_diag_msg
_DEFAULT_OVERFLOW_UID = 65534

#: The most a ``/proc/net/tcp*`` read may take. A box with this many bytes of
#: sockets gets an unattributed answer rather than an unbounded read.
PROC_READ_LIMIT = 8 * 1024 * 1024

#: The most one netlink receive may take.
_NETLINK_RECV = 65536

Path_ = Literal["sock_diag", "proc"]


@dataclass(frozen=True)
class Endpoint:
    """One end of a TCP connection, with its address normalised."""

    ip: IPAddress
    port: int


@dataclass(frozen=True)
class SocketOwner:
    """What the kernel said about the client's socket.

    ``outcome`` is ``attributed`` only for an established socket with a
    non-zero inode and an owner we can see; ``uid`` is then set. Otherwise
    ``uid`` is ``None`` and ``reason`` says why.
    """

    outcome: Literal["attributed", "unattributed"]
    uid: int | None
    reason: str
    path: str


def unattributed(reason: str, path: str = "") -> SocketOwner:
    return SocketOwner("unattributed", None, reason, path)


# ── addresses ────────────────────────────────────────────────────────────────


def normalise_ip(text: str) -> IPAddress | None:
    """Parse ``text`` as an IP, mapping ``::ffff:a.b.c.d`` to the IPv4 it is.

    The mapping is done explicitly rather than trusting ``is_loopback`` on a
    mapped address, whose answer has changed between Python releases. A
    scope id (``fe80::1%eth0``) is dropped. A host name answers ``None``.
    """
    try:
        ip = ipaddress.ip_address(text.split("%", 1)[0])
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def is_loopback(ip: IPAddress | None) -> bool:
    """True for 127/8 and ``::1``, after :func:`normalise_ip`."""
    return ip is not None and ip.is_loopback


def _mapped(ip: IPAddress) -> ipaddress.IPv6Address:
    if isinstance(ip, ipaddress.IPv6Address):
        return ip
    return ipaddress.IPv6Address(b"\0" * 10 + b"\xff\xff" + ip.packed)


def _addr16(ip: IPAddress, family: int) -> bytes:
    raw = _mapped(ip).packed if family == socket.AF_INET6 else ip.packed
    return raw.ljust(16, b"\0")


# ── sock_diag ────────────────────────────────────────────────────────────────


def build_diag_request(family: int, peer: Endpoint, local: Endpoint, *, seq: int) -> bytes:
    """An exact ``SOCK_DIAG_BY_FAMILY`` request for the client's socket.

    The socket asked about is the client's: its own address and port are the
    peer's (``src``), and its remote end is our listening address (``dst``).
    For ``AF_INET6`` an IPv4 pair is sent in its mapped form, for a
    dual-stack client socket.
    """
    sockid = struct.pack(">HH", peer.port, local.port)
    sockid += _addr16(peer.ip, family) + _addr16(local.ip, family)
    sockid += struct.pack("=III", 0, INET_DIAG_NOCOOKIE, INET_DIAG_NOCOOKIE)
    body = struct.pack("=BBBBI", family, socket.IPPROTO_TCP, 0, 0, 0xFFFFFFFF) + sockid
    header = _NLMSGHDR.pack(_NLMSGHDR.size + len(body), SOCK_DIAG_BY_FAMILY, NLM_F_REQUEST, seq, 0)
    return header + body


def _judge(state: int, uid: int, inode: int, overflow_uid: int, path: str) -> SocketOwner:
    if state != TCP_ESTABLISHED:
        return unattributed("not-established", path)
    if inode == 0:
        return unattributed("orphaned", path)
    if uid == overflow_uid:
        return unattributed("overflow-uid", path)
    return SocketOwner("attributed", uid, "", path)


def parse_diag_reply(
    data: bytes,
    *,
    seq: int,
    family: int,
    peer: Endpoint,
    local: Endpoint,
    overflow_uid: int,
) -> SocketOwner:
    """Judge one netlink reply to :func:`build_diag_request`.

    Only a message with our sequence number counts. The sockid in the reply
    must be the one asked for, and the state, inode and owner must pass
    :func:`_judge`.
    """
    offset = 0
    want_src = _addr16(peer.ip, family)
    want_dst = _addr16(local.ip, family)
    while offset + _NLMSGHDR.size <= len(data):
        length, msg_type, _flags, msg_seq, _pid = _NLMSGHDR.unpack_from(data, offset)
        if length < _NLMSGHDR.size or offset + length > len(data):
            return unattributed("malformed", "sock_diag")
        payload = data[offset + _NLMSGHDR.size : offset + length]
        offset += (length + 3) & ~3
        if msg_seq != seq:
            continue
        if msg_type == NLMSG_ERROR:
            if len(payload) < 4:
                return unattributed("malformed", "sock_diag")
            (err,) = struct.unpack_from("=i", payload, 0)
            if err == 0:
                continue  # an ack
            if -err == errno_mod.ENOENT:
                return unattributed("not-found", "sock_diag")
            return unattributed("error", "sock_diag")
        if msg_type == NLMSG_DONE:
            return unattributed("not-found", "sock_diag")
        if msg_type != SOCK_DIAG_BY_FAMILY:
            continue
        if len(payload) < _DIAG_MSG_LEN:
            return unattributed("malformed", "sock_diag")
        r_family, state = payload[0], payload[1]
        sport, dport = struct.unpack_from(">HH", payload, 4)
        src, dst = payload[8:24], payload[24:40]
        if (r_family, sport, dport, src, dst) != (
            family,
            peer.port,
            local.port,
            want_src,
            want_dst,
        ):
            return unattributed("mismatch", "sock_diag")
        uid, inode = struct.unpack_from("=II", payload, 64)
        return _judge(state, uid, inode, overflow_uid, "sock_diag")
    return unattributed("malformed", "sock_diag")


def _diag_families(peer: Endpoint) -> tuple[int, ...]:
    if isinstance(peer.ip, ipaddress.IPv4Address):
        # A v4 client socket, then a dual-stack v6 one speaking the mapped form.
        return (socket.AF_INET, socket.AF_INET6)
    return (socket.AF_INET6,)


def lookup_sock_diag(
    peer: Endpoint, local: Endpoint, *, overflow_uid: int, timeout: float
) -> SocketOwner:
    """Ask ``sock_diag`` about the client's socket. Never raises."""
    if type(peer.ip) is not type(local.ip):
        return unattributed("mismatch", "sock_diag")
    last = unattributed("not-found", "sock_diag")
    for seq, family in enumerate(_diag_families(peer), start=1):
        try:
            with socket.socket(socket.AF_NETLINK, socket.SOCK_DGRAM, NETLINK_SOCK_DIAG) as nl:
                nl.settimeout(timeout)
                nl.sendto(build_diag_request(family, peer, local, seq=seq), (0, 0))
                data = nl.recv(_NETLINK_RECV)
        except TimeoutError:
            return unattributed("timeout", "sock_diag")
        except OSError:
            return unattributed("error", "sock_diag")
        got = parse_diag_reply(
            data, seq=seq, family=family, peer=peer, local=local, overflow_uid=overflow_uid
        )
        if got.reason != "not-found":
            return got
        last = got
    return last


# ── /proc/net/tcp{,6} ────────────────────────────────────────────────────────


def _decode_proc_addr(field: str, byteorder: str) -> Endpoint | None:
    addr_hex, sep, port_hex = field.partition(":")
    if not sep or len(addr_hex) not in (8, 32):
        return None
    try:
        words = [int(addr_hex[i : i + 8], 16) for i in range(0, len(addr_hex), 8)]
        port = int(port_hex, 16)
    except ValueError:
        return None
    raw = b"".join(w.to_bytes(4, byteorder) for w in words)  # type: ignore[arg-type]
    ip = ipaddress.ip_address(raw)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return Endpoint(ip, port)


def parse_proc_net_tcp(
    text: str, *, peer: Endpoint, local: Endpoint, byteorder: str, overflow_uid: int
) -> SocketOwner | None:
    """Judge ``/proc/net/tcp`` text for the client's socket, or ``None`` if absent.

    The client's socket has the peer as its local address and our listening
    address as its remote one. Addresses are printed one 32-bit word at a
    time in the kernel's byte order, which ``byteorder`` names. A mapped
    ``tcp6`` row is decoded to the IPv4 it carries, so a dual-stack client
    matches an IPv4 peer.
    """
    matches: list[SocketOwner] = []
    for line in text.splitlines()[1:]:
        fields = line.split()
        if len(fields) < 10:
            continue
        mine = _decode_proc_addr(fields[1], byteorder)
        theirs = _decode_proc_addr(fields[2], byteorder)
        if mine != peer or theirs != local:
            continue
        try:
            state = int(fields[3], 16)
            uid = int(fields[7])
            inode = int(fields[9])
        except ValueError:
            continue
        matches.append(_judge(state, uid, inode, overflow_uid, "proc"))
    if not matches:
        return None
    if len(matches) > 1:
        return unattributed("ambiguous", "proc")
    return matches[0]


def _read_bounded(path: Path) -> str | None:
    try:
        with path.open("rb") as fh:
            data = fh.read(PROC_READ_LIMIT + 1)
    except OSError:
        return None
    if len(data) > PROC_READ_LIMIT:
        raise OverflowError(path)
    return data.decode("ascii", "replace")


def lookup_proc(
    peer: Endpoint,
    local: Endpoint,
    *,
    overflow_uid: int,
    net_dir: Path = Path("/proc/net"),
    byteorder: str = sys.byteorder,
) -> SocketOwner:
    """Read ``tcp`` then ``tcp6`` for the client's socket. Never raises."""
    names = ("tcp", "tcp6") if isinstance(peer.ip, ipaddress.IPv4Address) else ("tcp6",)
    found_file = False
    for name in names:
        try:
            text = _read_bounded(net_dir / name)
        except OverflowError:
            return unattributed("error", "proc")
        if text is None:
            continue
        found_file = True
        got = parse_proc_net_tcp(
            text, peer=peer, local=local, byteorder=byteorder, overflow_uid=overflow_uid
        )
        if got is not None:
            return got
    return unattributed("not-found" if found_file else "no-proc", "proc")


# ── the overflow uid ─────────────────────────────────────────────────────────


def read_overflow_uid(path: Path = Path("/proc/sys/kernel/overflowuid")) -> int:
    """The uid an owner outside our user namespace reads as (default 65534)."""
    try:
        return int(path.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return _DEFAULT_OVERFLOW_UID


# ── interface addresses (RTM_GETADDR) ────────────────────────────────────────


def build_getaddr_request(*, seq: int) -> bytes:
    body = struct.pack("=BBBBI", socket.AF_UNSPEC, 0, 0, 0, 0)
    flags = NLM_F_REQUEST | NLM_F_DUMP
    return _NLMSGHDR.pack(_NLMSGHDR.size + len(body), RTM_GETADDR, flags, seq, 0) + body


def parse_getaddr_replies(data: bytes, *, seq: int) -> tuple[set[IPAddress], bool]:
    """The addresses in one batch of ``RTM_NEWADDR`` replies, and whether the dump ended."""
    addrs: set[IPAddress] = set()
    offset = 0
    while offset + _NLMSGHDR.size <= len(data):
        length, msg_type, _flags, msg_seq, _pid = _NLMSGHDR.unpack_from(data, offset)
        if length < _NLMSGHDR.size or offset + length > len(data):
            return addrs, False
        payload = data[offset + _NLMSGHDR.size : offset + length]
        offset += (length + 3) & ~3
        if msg_seq != seq:
            continue
        if msg_type in (NLMSG_DONE, NLMSG_ERROR):
            return addrs, True
        if msg_type != RTM_NEWADDR or len(payload) < 8:
            continue
        family = payload[0]
        size = {int(socket.AF_INET): 4, int(socket.AF_INET6): 16}.get(family)
        attr = 8
        while size is not None and attr + 4 <= len(payload):
            a_len, a_type = struct.unpack_from("=HH", payload, attr)
            if a_len < 4 or attr + a_len > len(payload):
                break
            value = payload[attr + 4 : attr + a_len]
            if a_type in (IFA_ADDRESS, IFA_LOCAL) and len(value) == size:
                addrs.add(ipaddress.ip_address(value))
            attr += (a_len + 3) & ~3
    return addrs, False


#: The most messages one interface dump may read before it gives up.
_GETADDR_MAX_BATCHES = 64


def interface_addresses(*, timeout: float = 0.2) -> frozenset[IPAddress]:
    """Every address on this network namespace's interfaces. Empty on any error."""
    seq = os.getpid() & 0xFFFF or 1
    found: set[IPAddress] = set()
    try:
        with socket.socket(socket.AF_NETLINK, socket.SOCK_DGRAM, NETLINK_ROUTE) as nl:
            nl.settimeout(timeout)
            nl.sendto(build_getaddr_request(seq=seq), (0, 0))
            for _ in range(_GETADDR_MAX_BATCHES):
                addrs, done = parse_getaddr_replies(nl.recv(_NETLINK_RECV), seq=seq)
                found |= addrs
                if done:
                    return frozenset(found)
    except OSError:
        return frozenset()
    return frozenset(found)


__all__ = [
    "PROC_READ_LIMIT",
    "Endpoint",
    "SocketOwner",
    "build_diag_request",
    "build_getaddr_request",
    "interface_addresses",
    "is_loopback",
    "lookup_proc",
    "lookup_sock_diag",
    "normalise_ip",
    "parse_diag_reply",
    "parse_getaddr_replies",
    "parse_proc_net_tcp",
    "read_overflow_uid",
    "unattributed",
]
