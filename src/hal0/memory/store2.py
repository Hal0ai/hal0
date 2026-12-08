"""The 2.0 memory ledgers: the session turns already saved, the observations
already promoted.

Two small facts the engine cannot hold for us, both in the hal0 SQLite
database (migration ``019_memory2.sql``):

* the turns of a session that were already saved, so an automatic (hook)
  save that re-sends its history sends only the turns it has not sent yet;
* the observations already copied into the shared bank, so a promotion
  copies each one once.

Every call reads the database: nothing is cached.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path

from hal0.db.connection import connect, tx
from hal0.db.migrate import migrate


class Memory2Store:
    """The 2.0 memory ledgers over the hal0 SQLite database."""

    def __init__(self, path: Path | str | None = None) -> None:
        self._path = path
        with connect(self._path) as conn:
            migrate(conn)

    # -- session turns --------------------------------------------------

    def seen_turns(self, agent: str, session_id: str) -> set[str]:
        """The turn keys of ``agent``'s ``session_id`` that were already saved."""
        with connect(self._path) as conn:
            rows = conn.execute(
                "SELECT turn_key FROM memory2_session_turn WHERE agent = ? AND session_id = ?",
                (agent, session_id),
            ).fetchall()
        return {row["turn_key"] for row in rows}

    def record_turns(self, agent: str, session_id: str, turns: Iterable[tuple[str, str]]) -> None:
        """Record the turns of ``agent``'s ``session_id`` that were saved.

        ``turns`` is ``(turn_key, document_id)`` per turn. A turn recorded
        twice keeps its first document id: the engine upserts on the
        document id, so a resend rewrites the same document.
        """
        rows = [
            (agent, session_id, key, document_id, datetime.now(UTC).isoformat())
            for key, document_id in turns
        ]
        if not rows:
            return
        with connect(self._path) as conn, tx(conn):
            conn.executemany(
                "INSERT INTO memory2_session_turn (agent, session_id, turn_key, document_id, created_at) "
                "VALUES (?,?,?,?,?) ON CONFLICT(agent, session_id, turn_key) DO NOTHING",
                rows,
            )

    # -- promotions -----------------------------------------------------

    def promoted_ids(self) -> set[str]:
        """The observation ids already copied into the shared bank."""
        with connect(self._path) as conn:
            rows = conn.execute("SELECT source_id FROM memory2_promoted").fetchall()
        return {row["source_id"] for row in rows}

    def record_promotion(self, source_id: str, bank: str) -> None:
        """Record that ``source_id`` was copied into ``bank``."""
        with connect(self._path) as conn, tx(conn):
            conn.execute(
                "INSERT INTO memory2_promoted (source_id, bank, promoted_at) VALUES (?,?,?) "
                "ON CONFLICT(source_id) DO NOTHING",
                (source_id, bank, datetime.now(UTC).isoformat()),
            )


__all__ = ["Memory2Store"]
