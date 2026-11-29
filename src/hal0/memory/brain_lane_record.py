"""What hal0-api's boot brain lane last wrote to memory (#4225).

The lane (:func:`hal0.api._boot_brain_lane`) publishes two identity cards to
the shared bank and a bootstrap self-report to the agent's private bank. It
skips a publish whose key matches this record: a card's content fingerprint,
or the hal0 and Hermes versions for the self-report.

The record is hal0's own state: ``state/memory-brain-lane.json`` under hal0's
state directory, beside the other memory state files, written by the service
account. Only the lane reads and writes it. Anything in hal0 that deletes or
empties a bank, or seeds one that was missing, calls :func:`forget`, so the
next start publishes everything again rather than trusting a record of
writes that bank no longer holds.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import structlog

log = structlog.get_logger(__name__)

RECORD_NAME = "memory-brain-lane.json"


def record_path() -> Path:
    from hal0.config import paths

    return paths.var_lib() / "state" / RECORD_NAME


def read_record() -> dict[str, str]:
    """The record; empty (everything gets written) when absent or unreadable."""
    try:
        raw = json.loads(record_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): v for k, v in raw.items() if isinstance(v, str)}


def write_record(record: dict[str, str]) -> None:
    """Replace the record atomically; a failure is logged and never raises.

    One fixed temporary name is enough: the lane is the only writer, it runs
    once per start in one process, and the file lives in hal0's own state
    directory.
    """
    path = record_path()
    tmp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        log.warning("brain_lane.record_write_failed", path=str(path), error=str(exc))


def forget(reason: str) -> None:
    """Drop the record, so the next start publishes every record again.

    Called by whatever in hal0 deletes or empties a bank, or seeds one that
    was missing. Never raises: a record that could not be removed is logged.
    """
    path = record_path()
    try:
        path.unlink()
    except FileNotFoundError:
        return  # nothing recorded, nothing to say
    except OSError as exc:
        log.warning("brain_lane.record_forget_failed", path=str(path), error=str(exc))
        return
    log.info("brain_lane.record_forgotten", reason=reason)
