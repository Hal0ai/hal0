"""Warn-only rule 1: keyless ADMIN requests from the box itself (ADR-0065 section 5, #4184).

Once a box has an admin key, rule 1 will require a credential on every
ADMIN-class and BOOTSTRAP-class request, from loopback and from the box's own
addresses too. Until it is enforced (#4281) hal0-api only reports the requests
it would refuse: :mod:`hal0.api.auth` calls :func:`note` for each one it
admits, and this module counts them and writes a journal line. It changes
nothing about the request.

The journal line, ``hal0.auth.loopback_keyless``, is written at most once a
minute for each pair of route and account uid, and carries the count since that
pair's last line. It names the method, the exposure rule's label (a fixed
label, never the raw path) and the account the kernel attributed the
connection to. It never carries a header, a query string or a credential.
Across all pairs, at most :data:`MAX_LINES_PER_MINUTE` lines are written a
minute; the rest are still counted.

The pair is keyed by uid; the account name is only what the line shows.

The counter is bounded: at most :data:`MAX_PAIRS` pairs are kept. When a new
pair would exceed it, the pair updated longest ago is dropped and its count
added to ``evicted``, so the total stays exact.
"""

# The warn-only mode ends when rule 1 is enforced (#4281, not yet planned for a release).

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

import structlog

log = structlog.get_logger(__name__)

#: The most (route, account) pairs the counter keeps.
MAX_PAIRS = 64
#: One journal line per pair per this many seconds.
LINE_INTERVAL_S = 60.0
#: The most journal lines a minute, across every pair.
MAX_LINES_PER_MINUTE = 30


@dataclass
class _Pair:
    count: int = 0
    since_line: int = 0
    last_line_at: float | None = None
    credential: str = "none"
    uid: int | None = None
    account: str = ""


_lock = threading.Lock()
_pairs: OrderedDict[tuple[str, str], _Pair] = OrderedDict()
_total = 0
_evicted = 0
_window_start = 0.0
_window_lines = 0
_started_at = time.time()


def _clock() -> float:
    return time.monotonic()


def note(
    *,
    method: str,
    route: str,
    account: str,
    uid: int | None,
    credential: str,
) -> None:
    """Count one keyless ADMIN request from the box, and log it if the pair is due."""
    global _total, _evicted, _window_start, _window_lines
    # The pair is the route and the uid; the account name is display only, so a
    # name that arrives after the first request does not split the count. A
    # caller with no uid is keyed by its label (the unattributed reason).
    key = (f"{method} {route}", f"uid:{uid}" if uid is not None else account)
    now = _clock()
    emit: tuple[int, _Pair] | None = None
    with _lock:
        _total += 1
        pair = _pairs.get(key)
        if pair is None:
            pair = _Pair(credential=credential, uid=uid, account=account)
            _pairs[key] = pair
            while len(_pairs) > MAX_PAIRS:
                _old_key, old = _pairs.popitem(last=False)
                _evicted += old.count
        else:
            _pairs.move_to_end(key)
        pair.count += 1
        pair.since_line += 1
        pair.credential = credential
        pair.account = account
        due = pair.last_line_at is None or now - pair.last_line_at >= LINE_INTERVAL_S
        if now - _window_start >= 60.0:
            _window_start, _window_lines = now, 0
        if due and _window_lines < MAX_LINES_PER_MINUTE:
            _window_lines += 1
            emit = (pair.since_line, pair)
            pair.since_line = 0
            pair.last_line_at = now
    if emit is not None:
        since, pair = emit
        log.warning(
            "hal0.auth.loopback_keyless",
            route=key[0],
            local_account=account,
            local_uid=uid,
            credential=credential,
            count_since_last_line=since,
            note="admitted today; refused once rule 1 is enforced (ADR-0065)",
        )


def snapshot() -> dict[str, Any]:
    """Counts per route and per account since hal0-api started. No secrets."""
    with _lock:
        pairs = [(k[0], p.account, p.count, p.credential, p.uid) for k, p in _pairs.items()]
        total, evicted = _total, _evicted
    by_route: dict[str, int] = {}
    by_account: dict[str, int] = {}
    for route, account, count, _cred, _uid in pairs:
        by_route[route] = by_route.get(route, 0) + count
        by_account[account] = by_account.get(account, 0) + count
    return {
        "since": _started_at,
        "total": total,
        "evicted": evicted,
        "by_route": by_route,
        "by_account": by_account,
        "pairs": [
            {"route": route, "account": account, "uid": uid, "credential": cred, "count": count}
            for route, account, count, cred, uid in pairs
        ],
    }


def _reset() -> None:
    """Empty the counter (tests)."""
    global _total, _evicted, _window_start, _window_lines
    with _lock:
        _pairs.clear()
        _total = _evicted = _window_lines = 0
        _window_start = 0.0


__all__ = ["LINE_INTERVAL_S", "MAX_LINES_PER_MINUTE", "MAX_PAIRS", "note", "snapshot"]
