"""Run-scoped tokens: one run, its delegation depth, dead when the run ends."""

from __future__ import annotations

from pathlib import Path

from hal0.identity.caller import Caller
from hal0.identity.records import IdentityStore
from hal0.runs.tree import TOKEN_PREFIX, RunStore


class RunTokens:
    """The :class:`~hal0.identity.caller.RunTokenResolver` set at app start."""

    def __init__(self, runs: RunStore | None = None, identity: IdentityStore | None = None) -> None:
        self._runs, self._identity = runs, identity

    @classmethod
    def at(cls, path: Path | str) -> RunTokens:
        return cls(RunStore(path), IdentityStore(path))

    def resolve(self, token: str) -> Caller | None:
        if not token.startswith(TOKEN_PREFIX):
            return None
        # Opened on first use, so building the app touches no database.
        self._runs = self._runs or RunStore()
        self._identity = self._identity or IdentityStore()
        run = self._runs.by_token(token)
        if run is None or run.over:
            return None
        agent = self._identity.get_agent(run.agent)
        if agent is None:
            return None
        return Caller(kind="run", agent=agent, run_id=run.id, parent_run_id=run.parent_id)
