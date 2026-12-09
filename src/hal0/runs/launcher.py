"""Hermes as the runtime a delegated run executes in."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from hal0.bridge.hermes_client import HermesGateway
from hal0.runs.tree import Run


class HermesLauncher:
    """Starts a run on the Hermes profile named after the agent."""

    def __init__(self, gateway: HermesGateway | None = None) -> None:
        self._gw = gateway or HermesGateway()

    @staticmethod
    def _profile(run: Run) -> str:
        return HermesGateway.profile_of(
            "hermes" if run.agent == "hermes" else f"hermes/{run.agent}"
        )

    @staticmethod
    def session_id(run: Run) -> str:
        """The Hermes conversation key a run is started under: its own, or the one it continues."""
        return run.session_id or f"hal0-run-{run.id}"

    async def start(self, run: Run, cwd: Path | None) -> str:
        where = f"\n\nWork only in {cwd}." if cwd is not None and run.writes else ""
        out = await self._gw.start_run(
            self._profile(run),
            input=run.task + where,
            instructions=None,
            reasoning_effort=None,
            session_key=self.session_id(run),
            idempotency_key=run.id,
        )
        return str(out["run_id"])

    def events(self, run: Run, last_seq: int) -> AsyncIterator[dict[str, Any]]:
        """Hermes's event stream for the run, after ``last_seq``."""
        return self._gw.events(self._profile(run), run.hermes_run_id or "", last_seq=last_seq)

    async def snapshot(self, run: Run) -> dict[str, Any]:
        return await self._gw.get_run(self._profile(run), run.hermes_run_id or "")

    async def steer(self, run: Run, text: str) -> None:
        await self._gw.steer(self._profile(run), run.hermes_run_id or "", text)

    async def stop(self, run: Run) -> None:
        if run.hermes_run_id:
            await self._gw.stop(self._profile(run), run.hermes_run_id)

    async def approval(self, run: Run, request_id: str, generation: int, choice: str) -> None:
        await self._gw.approval(
            self._profile(run),
            run.hermes_run_id or "",
            request_id=request_id,
            execution_generation=generation,
            choice=choice,
        )

    async def clarify(self, run: Run, request_id: str, generation: int, answer: str) -> None:
        await self._gw.clarify(
            self._profile(run),
            run.hermes_run_id or "",
            request_id=request_id,
            execution_generation=generation,
            answer=answer,
        )
