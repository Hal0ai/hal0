from __future__ import annotations

from typing import Any

import pytest

from hal0.agents.hermes.bundle import _http, health


class FakeCtx:
    def __init__(self) -> None:
        self.tools: dict[str, Any] = {}
        self.hooks: dict[str, Any] = {}
        self.injected: list[tuple[str, str, str | None]] = []
        self.providers: list[Any] = []

    def register_tool(self, name: str, toolset: str, schema: dict, handler: Any, **_: Any) -> None:
        self.tools[name] = handler

    def register_hook(self, name: str, cb: Any, **_: Any) -> None:
        self.hooks[name] = cb

    def register_provider_profile(self, profile: Any) -> None:
        self.providers.append(profile)

    def inject_message(self, content: str, role: str = "user", *, session_key: str | None = None):
        self.injected.append((content, role, session_key))
        return True


class Calls:
    def __init__(self) -> None:
        self.log: list[tuple[str, str, dict | None]] = []
        self.answers: dict[tuple[str, str], Any] = {}
        self.error: Exception | None = None
        self.headers: list[dict[str, str] | None] = []

    def __call__(self, method: str, path: str, body: dict | None = None, **kw: Any) -> Any:
        self.log.append((method, path, body))
        self.headers.append(kw.get("headers"))
        if self.error is not None:
            raise self.error
        return self.answers.get((method, path), {"ok": True})


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> Calls:
    fake = Calls()
    monkeypatch.setattr(_http, "call", fake)
    monkeypatch.setenv("HAL0_AGENT_NAME", "worker")
    monkeypatch.delenv("HAL0_RUN_ID", raising=False)
    monkeypatch.delenv("HAL0_PROJECT", raising=False)
    health.reset()
    from hal0.agents.hermes.bundle import admin

    # No real thread in a test: the retry tests drive admin._retry themselves.
    monkeypatch.setattr(admin, "_start_retry", lambda ctx, pinned=None: None)
    return fake


@pytest.fixture
def ctx() -> FakeCtx:
    return FakeCtx()
