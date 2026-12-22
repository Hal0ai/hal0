"""Integration tests for the REST shims under ``/api/memory/{add,search,list,delete}``.

Issue #317: ``/api/memory/add`` used to hardcode ``dataset`` to ``"shared"``
and to ignore the ``X-hal0-Agent`` + ``X-hal0-Private`` identity headers
that the dashboard, Hermes bootstrap, and ``hal0 agent`` CLI all send.
This test module pins the post-fix contract:

  - ``X-hal0-Agent`` is the post-ADR-0012 identity header (no Bearer).
  - ``X-hal0-Private: 1`` promotes writes to ``private:<agent>`` and
    expands reads to ``[shared, private:<agent>]`` per ADR-0005 §3.
  - An explicit ``dataset`` in the body wins over the default but the
    ``--private`` toggle still wins over both (writes are forced into
    the caller's private namespace — clients can't smuggle data into
    ``shared`` while in private mode).
  - ``source`` on ``add`` is server-injected from the agent header so
    callers cannot lie about their identity (ADR-0005 §5).

Uses a duck-typed ``StubWrapper`` mirroring :class:`CogneeWrapper`'s
public surface — same pattern as ``tests/api/test_memory_graph_route``
and ``tests/mcp/test_memory``. The point here is the *route* behavior,
not the wrapper; the wrapper has its own coverage under ``tests/memory/``.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hal0.agent_identity import identity_headers
from hal0.api.middleware import error_codes
from hal0.api.routes import memory as memory_routes
from hal0.memory.hindsight_provider import HindsightProvider


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadError])
async def test_add_engine_unavailable(failure: type[httpx.RequestError]) -> None:
    engine = AsyncMock()
    engine.retain.side_effect = failure("engine unavailable")
    provider = HindsightProvider(client=engine)
    app = FastAPI()
    error_codes.install(app)
    app.include_router(memory_routes.router, prefix="/api/memory")
    app.state.memory_provider = provider
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as client:
        response = await client.post("http://test/api/memory/add", json={"text": "note"})
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "5"
    assert response.json()["error"] == {
        "code": "memory.engine_unavailable",
        "message": "Memory engine unavailable; retry shortly.",
        "details": {"retry_after_s": 5},
    }
    assert provider.write_degraded is True


class StubWrapper:
    """Duck-typed stand-in for :class:`CogneeWrapper`.

    Captures every ``add`` / ``search`` / ``list_items`` / ``delete``
    call so tests can assert the route forwarded the resolved dataset
    + server-injected source without spinning up Cognee.
    """

    def __init__(self) -> None:
        self.add_calls: list[dict[str, Any]] = []
        self.search_calls: list[dict[str, Any]] = []
        self.list_calls: list[dict[str, Any]] = []
        self.delete_calls: list[dict[str, Any]] = []
        self._counter = 0

    async def add(
        self,
        *,
        text: str,
        dataset: str,
        tags: list[str],
        source: str | None,
        metadata: dict[str, Any],
        client_id: str | None = None,
        document_id: str | None = None,
    ) -> dict[str, Any]:
        self.add_calls.append(
            {
                "text": text,
                "dataset": dataset,
                "tags": tags,
                "source": source,
                "metadata": metadata,
                "client_id": client_id,
                "document_id": document_id,
            }
        )
        self._counter += 1
        return {"id": document_id or f"id-{self._counter}", "timestamp": "2026-05-28T00:00:00Z"}

    async def search(self, **kwargs: Any) -> list[dict[str, Any]]:
        self.search_calls.append(kwargs)
        return [{"id": "id-1", "text": "stub", "score": 0.9}]

    async def list_items(self, **kwargs: Any) -> dict[str, Any]:
        self.list_calls.append(kwargs)
        return {"items": [{"id": "id-1"}], "next_cursor": None}

    async def delete(
        self,
        *,
        ids: list[str],
        client_id: str | None = None,
        dataset: str | list[str] | None = None,
    ) -> dict[str, Any]:
        self.delete_calls.append({"ids": list(ids), "client_id": client_id, "dataset": dataset})
        return {"deleted": len(ids)}


@pytest.fixture
def stub_wrapper() -> StubWrapper:
    return StubWrapper()


def _build_app(stub: StubWrapper) -> FastAPI:
    app = FastAPI()
    error_codes.install(app)
    app.include_router(memory_routes.router, prefix="/api/memory", tags=["memory"])
    app.state.memory_provider = stub
    return app


@pytest.fixture
def client(stub_wrapper: StubWrapper) -> Iterator[TestClient]:
    app = _build_app(stub_wrapper)
    with TestClient(app) as c:
        yield c


# ── /api/memory/add ────────────────────────────────────────────────────────


def test_add_default_writes_to_shared_no_headers(
    client: TestClient, stub_wrapper: StubWrapper
) -> None:
    """No identity headers → behaves like the old default: shared dataset,
    anonymous source. Backwards-compatibility guard."""
    r = client.post("/api/memory/add", json={"text": "hello"})
    assert r.status_code == 200, r.text
    call = stub_wrapper.add_calls[0]
    assert call["dataset"] == "shared"
    assert call["source"] == "anonymous"
    assert call["tags"] == []
    assert call["metadata"] == {}


def test_add_accepts_the_private_document_id_a_private_add_returned(
    client: TestClient, stub_wrapper: StubWrapper
) -> None:
    headers = {**identity_headers("hermes__alice"), "X-hal0-Private": "1"}
    r = client.post(
        "/api/memory/add",
        json={"text": "again", "document_id": "private:hermes__alice:notes"},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    assert stub_wrapper.add_calls[0]["document_id"] == "private:hermes__alice:notes"


def test_add_refuses_a_private_document_id_on_a_shared_write(
    client: TestClient, stub_wrapper: StubWrapper
) -> None:
    r = client.post(
        "/api/memory/add",
        json={"text": "x", "document_id": "private:hermes__alice:notes"},
        headers={**identity_headers("hermes__alice")},
    )
    assert r.status_code == 400, r.text
    assert stub_wrapper.add_calls == []


@pytest.mark.parametrize("document_id", ["notes\n", "notes\r\n", "no\ttes"])
def test_add_refuses_a_document_id_with_a_newline_or_control_character(
    client: TestClient, stub_wrapper: StubWrapper, document_id: str
) -> None:
    """#4158: ``notes\\n`` used to pass the grammar and be stored under that id."""
    r = client.post(
        "/api/memory/add",
        json={"text": "x", "document_id": document_id},
        headers={**identity_headers("hermes__alice")},
    )
    assert r.status_code == 400, r.text
    assert stub_wrapper.add_calls == []


def test_add_private_header_promotes_dataset_to_caller_namespace(
    client: TestClient, stub_wrapper: StubWrapper
) -> None:
    """``X-hal0-Agent: hermes__agent`` + ``X-hal0-Private: 1`` → writes
    land under ``private:hermes__agent`` (issue #317 main repro)."""
    r = client.post(
        "/api/memory/add",
        json={"text": "probe", "tags": ["probe"]},
        headers={**identity_headers("hermes__agent"), "X-hal0-Private": "1"},
    )
    assert r.status_code == 200, r.text
    call = stub_wrapper.add_calls[0]
    assert call["dataset"] == "private:hermes__agent"
    # ADR-0005 §5 — source is server-injected from the agent header.
    assert call["source"] == "hermes__agent"


def test_add_explicit_private_dataset_passthrough(
    client: TestClient, stub_wrapper: StubWrapper
) -> None:
    """Explicit ``dataset=private:hermes__agent`` body field is honored
    when the agent header matches — mirrors the MCP ``dataset`` arg."""
    r = client.post(
        "/api/memory/add",
        json={"text": "probe", "dataset": "private:hermes__agent"},
        headers={**identity_headers("hermes__agent"), "X-hal0-Private": "1"},
    )
    assert r.status_code == 200, r.text
    call = stub_wrapper.add_calls[0]
    assert call["dataset"] == "private:hermes__agent"


def test_add_private_mode_wins_over_body_dataset(
    client: TestClient, stub_wrapper: StubWrapper
) -> None:
    """A caller in ``--private`` mode cannot escape into ``shared`` by
    passing ``dataset="shared"`` in the body — the toggle is a posture,
    not a per-call switch (ADR-0005 §3, mirrors MCP behavior)."""
    r = client.post(
        "/api/memory/add",
        json={"text": "secret", "dataset": "shared"},
        headers={**identity_headers("hermes__agent"), "X-hal0-Private": "1"},
    )
    assert r.status_code == 200, r.text
    call = stub_wrapper.add_calls[0]
    assert call["dataset"] == "private:hermes__agent"


def test_add_explicit_shared_dataset_passthrough_no_private(
    client: TestClient, stub_wrapper: StubWrapper
) -> None:
    """Non-private callers can name ``shared`` explicitly (ADR 0005: the
    only non-private namespace; the Hermes identity cards write here)."""
    r = client.post(
        "/api/memory/add",
        json={"text": "ident card", "dataset": "shared"},
        headers={**identity_headers("hermes__agent")},
    )
    assert r.status_code == 200, r.text
    call = stub_wrapper.add_calls[0]
    assert call["dataset"] == "shared"
    assert call["source"] == "hermes__agent"


def test_add_retired_dataset_rejected(client: TestClient, stub_wrapper: StubWrapper) -> None:
    """ADR 0005: writes naming the retired ``agents``/``project:<id>``
    namespaces are a 400 with a pointed remedy, never a passthrough."""
    r = client.post(
        "/api/memory/add",
        json={"text": "ident card", "dataset": "agents"},
        headers={**identity_headers("hermes__agent")},
    )
    assert r.status_code == 400, r.text
    assert "retired" in r.text
    assert not stub_wrapper.add_calls


def test_add_private_without_agent_header_rejected(
    client: TestClient, stub_wrapper: StubWrapper
) -> None:
    """``X-hal0-Private: 1`` without ``X-hal0-Agent`` cannot promote —
    refuse rather than silently writing to ``private:anonymous``."""
    r = client.post(
        "/api/memory/add",
        json={"text": "probe"},
        headers={"X-hal0-Private": "1"},
    )
    assert r.status_code >= 400
    assert stub_wrapper.add_calls == []


def test_add_caller_supplied_source_rejected(client: TestClient, stub_wrapper: StubWrapper) -> None:
    """Mirror ADR-0005 §5: ``source`` is server-injected — clients
    cannot supply it (would otherwise let a compromised agent claim
    another agent's identity in the audit trail)."""
    r = client.post(
        "/api/memory/add",
        json={"text": "x", "source": "fake-agent"},
        headers={**identity_headers("hermes__agent")},
    )
    assert r.status_code >= 400
    assert stub_wrapper.add_calls == []


def test_add_missing_text_is_400_not_500(client: TestClient, stub_wrapper: StubWrapper) -> None:
    """#1796: a client typo'd/wrong field name (no ``text`` key) is the
    CLIENT's mistake — it must come back as a 400-class validation error,
    not ``code: "system.internal"`` (the bare Hal0Error default, which
    reads as "hal0 itself is broken")."""
    r = client.post(
        "/api/memory/add",
        json={"body": "wrong field name"},
        headers={**identity_headers("hermes__agent")},
    )
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] != "system.internal"
    assert stub_wrapper.add_calls == []


def test_add_caller_supplied_source_is_400_not_500(
    client: TestClient, stub_wrapper: StubWrapper
) -> None:
    r = client.post(
        "/api/memory/add",
        json={"text": "x", "source": "fake-agent"},
        headers={**identity_headers("hermes__agent")},
    )
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] != "system.internal"


# ── /api/memory/search ─────────────────────────────────────────────────────


def test_search_private_mode_expands_to_both_namespaces(
    client: TestClient, stub_wrapper: StubWrapper
) -> None:
    """Private-mode read sees ``[shared, private:<agent>]`` per
    ADR-0005 §3 — mirrors :func:`hal0.mcp.memory._memory_search`."""
    r = client.post(
        "/api/memory/search",
        json={"query": "probe"},
        headers={**identity_headers("hermes__agent"), "X-hal0-Private": "1"},
    )
    assert r.status_code == 200, r.text
    call = stub_wrapper.search_calls[0]
    assert call["dataset"] == ["shared", "private:hermes__agent"]


def test_search_explicit_private_dataset(client: TestClient, stub_wrapper: StubWrapper) -> None:
    """Explicit ``dataset=private:hermes__agent`` flows through; the
    REST handler does not collapse the namespace before passing to the
    wrapper (the wrapper enforces cross-client read isolation)."""
    r = client.post(
        "/api/memory/search",
        json={"query": "probe", "dataset": "private:hermes__agent"},
        headers={**identity_headers("hermes__agent"), "X-hal0-Private": "1"},
    )
    assert r.status_code == 200, r.text
    call = stub_wrapper.search_calls[0]
    assert call["dataset"] == "private:hermes__agent"


def test_search_default_no_headers_is_shared(client: TestClient, stub_wrapper: StubWrapper) -> None:
    """No identity headers → default to ``shared`` (back-compat)."""
    r = client.post("/api/memory/search", json={"query": "probe"})
    assert r.status_code == 200, r.text
    call = stub_wrapper.search_calls[0]
    assert call["dataset"] == "shared"


# ── /api/memory/list ───────────────────────────────────────────────────────


def test_list_private_mode_expands_to_both_namespaces(
    client: TestClient, stub_wrapper: StubWrapper
) -> None:
    """List with ``X-hal0-Private: 1`` and no ``?dataset=``/``?bank=``
    expands to ``[shared, private:<agent>]`` — the SAME read-side
    expansion ``/search`` uses (#1669: ``/list`` used to resolve through
    the WRITE resolver, which forced the private bucket alone and broke
    the "Identity rules mirror /search" contract this route documents)."""
    r = client.get(
        "/api/memory/list",
        headers={**identity_headers("hermes__agent"), "X-hal0-Private": "1"},
    )
    assert r.status_code == 200, r.text
    call = stub_wrapper.list_calls[0]
    assert call["dataset"] == ["shared", "private:hermes__agent"]


def test_list_explicit_dataset_query_param(client: TestClient, stub_wrapper: StubWrapper) -> None:
    """The ``?dataset=`` query param still wins for non-private listers."""
    r = client.get("/api/memory/list?dataset=shared")
    assert r.status_code == 200, r.text
    call = stub_wrapper.list_calls[0]
    assert call["dataset"] == "shared"


# ── /api/memory/list?bank= (#1669) ───────────────────────────────────────────


def test_list_bank_alias_resolves_own_private_bucket(
    client: TestClient, stub_wrapper: StubWrapper
) -> None:
    """``?bank=private__<own-agent>`` — the dashboard bank browser's own
    worked example — resolves once the caller's identity actually IS that
    agent (``X-hal0-Agent`` + ``X-hal0-Private: 1``)."""
    r = client.get(
        "/api/memory/list?bank=private__hermes__agent",
        headers={**identity_headers("hermes__agent"), "X-hal0-Private": "1"},
    )
    assert r.status_code == 200, r.text
    call = stub_wrapper.list_calls[0]
    assert call["dataset"] == "private:hermes__agent"


def test_list_bank_alias_private_prefix_rejected_without_private_header(
    client: TestClient, stub_wrapper: StubWrapper
) -> None:
    """Negative control (#1669, fail-closed): naming a ``private__`` bank
    without ``X-hal0-Private: 1`` still 400s — the alias is sugar for
    spelling a namespace, not a bypass of the private-mode toggle that is
    "the only path in" to the private namespace (namespace.py)."""
    r = client.get("/api/memory/list?bank=private__hermes__agent")
    assert r.status_code >= 400
    assert stub_wrapper.list_calls == []


def test_list_bank_alias_cannot_address_another_agents_private_bank(
    client: TestClient, stub_wrapper: StubWrapper
) -> None:
    """Negative control (#1669, fail-closed): a private-mode caller naming
    a DIFFERENT agent's bank via ``?bank=`` still resolves to THEIR OWN
    bucket, never the named one — the closed-set namespace rule (module
    docstring, ``hal0.memory.namespace``) has no escape hatch for naming
    another agent's private bucket, by alias or otherwise. This is the
    repro from #1669: hermes__alice requesting ``bank=private__hermes__agent``
    must never see hermes's bucket."""
    r = client.get(
        "/api/memory/list?bank=private__hermes__agent",
        headers={**identity_headers("hermes__alice"), "X-hal0-Private": "1"},
    )
    assert r.status_code == 200, r.text
    call = stub_wrapper.list_calls[0]
    assert call["dataset"] == "private:hermes__alice"


# ── /api/memory/delete ─────────────────────────────────────────────────────


def test_delete_passes_ids_unchanged(client: TestClient, stub_wrapper: StubWrapper) -> None:
    """Delete is by id and doesn't touch the namespace surface, but
    we sanity-pin that the route forwards ids verbatim regardless of
    identity headers."""
    r = client.post(
        "/api/memory/delete",
        json={"ids": ["a", "b"]},
        headers={**identity_headers("hermes__agent"), "X-hal0-Private": "1"},
    )
    assert r.status_code == 200, r.text
    assert stub_wrapper.delete_calls == [
        {"ids": ["a", "b"], "client_id": "hermes__agent", "dataset": None}
    ]
    assert r.json() == {"deleted": 2}


def test_delete_is_audited(stub_wrapper: StubWrapper, tmp_path: Any) -> None:
    """#1024: id-scoped delete lands a durable audit row (actor + ids)."""
    from hal0.activity import AuditStore

    audit = AuditStore(tmp_path / "audit.db")
    audit.init_schema()
    app = _build_app(stub_wrapper)
    app.state.audit = audit
    with TestClient(app) as c:
        r = c.post(
            "/api/memory/delete",
            json={"ids": ["a", "b"]},
            headers={**identity_headers("hermes__agent")},
        )
        assert r.status_code == 200, r.text
    rows = audit.query(action="memory.items.delete")
    assert rows, "expected a memory.items.delete audit row"
    assert rows[0]["outcome"] == "ok"
    assert rows[0]["actor"] == "mcp:hermes__agent"
    assert rows[0]["target"] == "a,b"


# ── the dashboard operator's writes (#4654, #4655) ─────────────────────────


def test_operator_add_to_shared_is_stamped_dashboard_side(
    client: TestClient, stub_wrapper: StubWrapper
) -> None:
    """The dashboard sends no agent header: the write lands in ``shared`` and
    is stamped ``anonymous`` by the server, whatever the body says about
    ``source`` (a body ``source`` is refused)."""
    r = client.post("/api/memory/add", json={"text": "a fact", "dataset": "shared"})
    assert r.status_code == 200, r.text
    call = stub_wrapper.add_calls[0]
    assert (call["dataset"], call["source"], call["client_id"]) == ("shared", "anonymous", None)
    refused = client.post("/api/memory/add", json={"text": "a fact", "source": "me"})
    assert refused.status_code == 400
    bank_id = client.post("/api/memory/add", json={"text": "a fact", "dataset": "hal0:shared"})
    assert bank_id.status_code == 400, "a bank id is not a namespace"


def test_operator_delete_lands_an_audit_row_under_dashboard(
    stub_wrapper: StubWrapper, tmp_path: Any
) -> None:
    from hal0.activity import AuditStore

    audit = AuditStore(tmp_path / "audit.db")
    audit.init_schema()
    app = _build_app(stub_wrapper)
    app.state.audit = audit
    with TestClient(app) as c:
        r = c.post("/api/memory/delete", json={"ids": ["fact-1"], "dataset": "shared"})
        assert r.status_code == 200, r.text
        assert r.json() == {"deleted": 1}
    rows = audit.query(action="memory.items.delete")
    assert [(x["outcome"], x["actor"], x["target"]) for x in rows] == [
        ("ok", "dashboard", "fact-1")
    ]
    assert stub_wrapper.delete_calls == [
        {"ids": ["fact-1"], "client_id": None, "dataset": "shared"}
    ]


def test_operator_admin_key_reaches_add_and_delete(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """The armed gate lets the admin key through both routes (ADMIN class), and refuses no key."""
    from hal0.api import create_app

    monkeypatch.setenv("HAL0_HOME", str(tmp_path))
    (tmp_path / "etc" / "hal0").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HAL0_REQUIRE_AUTH", "1")
    monkeypatch.setenv("HAL0_ADMIN_KEY", "operator-writes-admin-key")
    monkeypatch.setattr("hal0.api._mount_dashboard", lambda _app: None)
    c = TestClient(create_app())
    admin = {"Authorization": "Bearer operator-writes-admin-key"}
    for path, body in (
        ("/api/memory/add", {"text": "a fact", "dataset": "shared"}),
        ("/api/memory/delete", {"ids": ["fact-1"], "dataset": "shared"}),
    ):
        assert c.post(path, json=body).status_code == 401, path
        assert c.post(path, json=body, headers=admin).status_code not in (401, 403), path


# ── PR #366 review hardening (closes #317 + #367) ──────────────────────────
#
# Six new contract pins surfaced by the request-changes review. The
# first cluster (path traversal, ``private:`` prefix in the agent
# header) covers the ADR-0005 §5 identity-shape audit findings; the
# second (body ``dataset="private:other"`` with ``private=False``)
# covers the namespace-resolver hardening; the third (list endpoint
# without an agent header) mirrors the existing ``/add`` contract on
# the read surface.


def test_add_agent_header_path_traversal_rejected(
    client: TestClient, stub_wrapper: StubWrapper
) -> None:
    """``X-hal0-Agent: ../etc/passwd`` is rejected at 400 — the agent
    id feeds the Cognee dataset name + the audit log's ``source`` field,
    so path-traversal candidates must never reach the wrapper."""
    r = client.post(
        "/api/memory/add",
        json={"text": "x"},
        headers={**identity_headers("../etc/passwd")},
    )
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "memory.agent_id_invalid"
    assert stub_wrapper.add_calls == []


def test_add_agent_header_private_prefix_rejected(
    client: TestClient, stub_wrapper: StubWrapper
) -> None:
    """``X-hal0-Agent: private:bob`` is rejected — would otherwise
    manufacture a ``private:private:bob`` dataset when X-hal0-Private
    is set. The private namespace is reachable only via the toggle."""
    r = client.post(
        "/api/memory/add",
        json={"text": "x"},
        headers={**identity_headers("private:bob")},
    )
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "memory.agent_id_invalid"
    assert stub_wrapper.add_calls == []


def test_add_agent_header_with_colon_variant_rejected(
    client: TestClient, stub_wrapper: StubWrapper
) -> None:
    """Colon in agent id (e.g. ``hermes-agent:1``) is rejected by the
    ``[a-zA-Z0-9_-]{1,64}`` regex — even non-``private:`` colons cannot
    flow through because they'd corrupt the dataset string."""
    r = client.post(
        "/api/memory/add",
        json={"text": "x"},
        headers={**identity_headers("hermes-agent:1")},
    )
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "memory.agent_id_invalid"
    assert stub_wrapper.add_calls == []


def test_add_body_private_dataset_without_private_header_rejected(
    client: TestClient, stub_wrapper: StubWrapper
) -> None:
    """Body ``dataset=private:other`` with no ``X-hal0-Private`` is
    rejected — non-private callers cannot address the private namespace
    by name. The toggle is the only path to ``private:<x>``."""
    r = client.post(
        "/api/memory/add",
        json={"text": "x", "dataset": "private:other"},
        headers={**identity_headers("hermes__agent")},
    )
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "memory.namespace_invalid"
    assert stub_wrapper.add_calls == []


def test_list_private_without_agent_header_rejected(
    client: TestClient, stub_wrapper: StubWrapper
) -> None:
    """``X-hal0-Private: 1`` on ``/list`` without an agent header is
    rejected — mirrors :func:`test_add_private_without_agent_header_rejected`
    on the read surface so callers get a consistent 400 across CRUD."""
    r = client.get(
        "/api/memory/list",
        headers={"X-hal0-Private": "1"},
    )
    assert r.status_code >= 400, r.text
    assert stub_wrapper.list_calls == []


def test_cross_client_private_writes_not_visible_to_other_agents(
    client: TestClient, stub_wrapper: StubWrapper
) -> None:
    """Agent A writes private; Agent B reads without private headers and
    does NOT see A's private rows.

    Two layers of containment under test:
      1. The REST handler does not forward A's ``private:A`` dataset to
         B's default read (B's resolved dataset is ``"shared"``).
      2. The wrapper search call captured for B contains only ``shared``
         — no leakage of A's namespace through the route surface.

    The wrapper-level enforcement (own-private intersection) is covered
    in ``tests/memory/test_cognee_wrapper.py``. This test pins that the
    REST veneer doesn't undo it.
    """
    # Agent A writes private.
    r = client.post(
        "/api/memory/add",
        json={"text": "A's secret"},
        headers={**identity_headers("hermes__a"), "X-hal0-Private": "1"},
    )
    assert r.status_code == 200, r.text
    assert stub_wrapper.add_calls[0]["dataset"] == "private:hermes__a"

    # Agent B searches without the private header.
    r2 = client.post(
        "/api/memory/search",
        json={"query": "secret"},
        headers={**identity_headers("hermes__b")},
    )
    assert r2.status_code == 200, r2.text
    # Agent B's resolved read scope is just ``shared`` — the route does
    # not unilaterally union in any other agent's private namespace.
    search_call = stub_wrapper.search_calls[-1]
    assert search_call["dataset"] == "shared"
    assert "private:hermes__a" not in (
        search_call["dataset"]
        if isinstance(search_call["dataset"], list)
        else [search_call["dataset"]]
    )


# ── Read-side namespace plumbing (Phase D regression fix) ──────────────────


def test_search_route_passes_resolved_client_id_to_wrapper(
    client: TestClient, stub_wrapper: StubWrapper
) -> None:
    """REST search route must thread X-hal0-Agent through as client_id so
    the wrapper's _allowed_read_datasets honors per-call identity.
    Without this, hermes__agent writes to private:hermes__agent but
    memory_search returns 0 because the singleton wrapper drops
    private:hermes__agent as "another client's private".
    """
    r = client.post(
        "/api/memory/search",
        json={"query": "hi"},
        headers={**identity_headers("hermes__agent"), "X-hal0-Private": "1"},
    )
    assert r.status_code == 200, r.text
    sc = stub_wrapper.search_calls[-1]
    assert sc["client_id"] == "hermes__agent"


def test_list_route_passes_resolved_client_id_to_wrapper(
    client: TestClient, stub_wrapper: StubWrapper
) -> None:
    """REST list route mirrors search — must thread client_id."""
    r = client.get(
        "/api/memory/list",
        headers={**identity_headers("hermes__agent"), "X-hal0-Private": "1"},
    )
    assert r.status_code == 200, r.text
    lc = stub_wrapper.list_calls[-1]
    assert lc["client_id"] == "hermes__agent"


def test_add_route_passes_resolved_client_id_to_wrapper(
    client: TestClient, stub_wrapper: StubWrapper
) -> None:
    """REST add route threads client_id so audit log stamps the
    per-call identity instead of the singleton's "anonymous".
    """
    r = client.post(
        "/api/memory/add",
        json={"text": "secret"},
        headers={**identity_headers("hermes__a"), "X-hal0-Private": "1"},
    )
    assert r.status_code == 200, r.text
    ac = stub_wrapper.add_calls[-1]
    assert ac["client_id"] == "hermes__a"
    assert ac["source"] == "hermes__a"
    assert ac["dataset"] == "private:hermes__a"


def test_anonymous_call_passes_no_client_id(client: TestClient, stub_wrapper: StubWrapper) -> None:
    """No X-hal0-Agent header → client_id=None passed to wrapper so the
    wrapper falls back to its constructor value (legacy behavior).
    """
    r = client.post(
        "/api/memory/add",
        json={"text": "anon"},
    )
    assert r.status_code == 200, r.text
    ac = stub_wrapper.add_calls[-1]
    assert ac["client_id"] is None


# ── PR: document_id upsert, delete dataset sweep, closed namespaces ─────────


def test_add_document_id_passes_through(client: TestClient, stub_wrapper: StubWrapper) -> None:
    r = client.post(
        "/api/memory/add",
        json={"text": "turn 2", "document_id": "conv-42"},
        headers={**identity_headers("hermes__agent")},
    )
    assert r.status_code == 200, r.text
    assert stub_wrapper.add_calls[0]["document_id"] == "conv-42"
    assert r.json()["id"] == "conv-42"


def test_add_document_id_bad_grammar_rejected(
    client: TestClient, stub_wrapper: StubWrapper
) -> None:
    r = client.post(
        "/api/memory/add",
        json={"text": "x", "document_id": "../escape"},
        headers={**identity_headers("hermes__agent")},
    )
    assert r.status_code == 400, r.text
    assert not stub_wrapper.add_calls


def test_add_unknown_namespace_rejected(client: TestClient, stub_wrapper: StubWrapper) -> None:
    """Free-form dataset names no longer pass through to arbitrary engine banks."""
    r = client.post(
        "/api/memory/add",
        json={"text": "x", "dataset": "smoke-gemma4-e4b-v2"},
        headers={**identity_headers("hermes__agent")},
    )
    assert r.status_code == 400, r.text
    assert not stub_wrapper.add_calls


def test_delete_dataset_directs_sweep(client: TestClient, stub_wrapper: StubWrapper) -> None:
    r = client.post(
        "/api/memory/delete",
        json={"ids": ["d1"], "dataset": "shared"},
        headers={**identity_headers("hermes__agent")},
    )
    assert r.status_code == 200, r.text
    assert stub_wrapper.delete_calls[0]["dataset"] == "shared"


def test_delete_without_dataset_keeps_default_sweep(
    client: TestClient, stub_wrapper: StubWrapper
) -> None:
    r = client.post(
        "/api/memory/delete",
        json={"ids": ["d1"]},
        headers={**identity_headers("hermes__agent")},
    )
    assert r.status_code == 200, r.text
    assert stub_wrapper.delete_calls[0]["dataset"] is None


# ── ADR-0065: an agent key deletes one id per call ─────────────────────────

AGENT_ADMIN_KEY = "admin-key-for-agent-delete"


@pytest.fixture
def agent_box(
    stub_wrapper: StubWrapper, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[TestClient, str]]:
    """The memory routes behind the real auth gate, sign-in on, an agent key issued."""
    from hal0.api import auth as auth_mod
    from hal0.bridge.store import BridgeStore

    monkeypatch.setenv("HAL0_REQUIRE_AUTH", "1")
    monkeypatch.setenv("HAL0_ADMIN_KEY", AGENT_ADMIN_KEY)
    auth_mod._require_auth_cache = None
    store = BridgeStore(tmp_path / "bridge.db")
    store.open()
    monkeypatch.setattr(auth_mod, "bridge_store", lambda: store)
    _row, key = store.issue_agent_key("hermes", created_by="t")
    app = _build_app(stub_wrapper)
    app.add_middleware(auth_mod.AuthEnforcementMiddleware)
    with TestClient(app) as c:
        yield c, key
    auth_mod._require_auth_cache = None


def test_agent_key_deletes_one_id(
    agent_box: tuple[TestClient, str], stub_wrapper: StubWrapper
) -> None:
    client, key = agent_box
    r = client.post(
        "/api/memory/delete", json={"ids": ["a"]}, headers={"Authorization": f"Bearer {key}"}
    )
    assert r.status_code == 200, r.text
    assert [c["ids"] for c in stub_wrapper.delete_calls] == [["a"]]


@pytest.mark.parametrize(
    "body",
    [{"ids": ["a", "b"]}, {"ids": []}, {}, {"ids": "a"}],
    ids=["two-ids", "zero-ids", "no-ids", "not-a-list"],
)
def test_agent_key_bulk_or_empty_delete_is_refused(
    agent_box: tuple[TestClient, str], stub_wrapper: StubWrapper, body: dict[str, Any]
) -> None:
    client, key = agent_box
    r = client.post("/api/memory/delete", json=body, headers={"Authorization": f"Bearer {key}"})
    assert r.status_code == 403, r.text
    assert r.json()["error"]["code"] == memory_routes.AGENT_BULK_DELETE_CODE
    assert stub_wrapper.delete_calls == []


@pytest.mark.parametrize(
    "dataset",
    [["shared"], ["shared", "private:someone-else"], "private:someone-else", "elsewhere"],
    ids=["list-one", "list-two", "foreign-private", "unknown"],
)
def test_agent_key_one_id_delete_with_a_gated_dataset_is_refused(
    agent_box: tuple[TestClient, str], stub_wrapper: StubWrapper, dataset: Any
) -> None:
    """The ``dataset`` the MCP ``memory_delete`` waits for approval on is a 403 here (#4178)."""
    from hal0.mcp.admin import is_gated

    assert is_gated("memory_delete", {"ids": ["a"], "dataset": dataset}, tier="agent")
    client, key = agent_box
    r = client.post(
        "/api/memory/delete",
        json={"ids": ["a"], "dataset": dataset},
        headers={"Authorization": f"Bearer {key}"},
    )
    assert r.status_code == 403, r.text
    assert r.json()["error"]["code"] == memory_routes.AGENT_DATASET_DELETE_CODE
    assert stub_wrapper.delete_calls == []


def test_agent_key_one_id_delete_from_shared_runs(
    agent_box: tuple[TestClient, str], stub_wrapper: StubWrapper
) -> None:
    client, key = agent_box
    r = client.post(
        "/api/memory/delete",
        json={"ids": ["a"], "dataset": "shared"},
        headers={"Authorization": f"Bearer {key}"},
    )
    assert r.status_code == 200, r.text
    assert [c["ids"] for c in stub_wrapper.delete_calls] == [["a"]]


def test_admin_key_one_id_delete_with_a_dataset_list_is_unaffected(
    agent_box: tuple[TestClient, str], stub_wrapper: StubWrapper
) -> None:
    client, _key = agent_box
    r = client.post(
        "/api/memory/delete",
        json={"ids": ["a"], "dataset": ["shared"]},
        headers={"Authorization": f"Bearer {AGENT_ADMIN_KEY}"},
    )
    assert r.status_code == 200, r.text
    assert stub_wrapper.delete_calls[0]["ids"] == ["a"]


def test_admin_key_bulk_delete_is_unaffected(
    agent_box: tuple[TestClient, str], stub_wrapper: StubWrapper
) -> None:
    client, _key = agent_box
    headers = {"Authorization": f"Bearer {AGENT_ADMIN_KEY}"}
    r = client.post("/api/memory/delete", json={"ids": ["a", "b"]}, headers=headers)
    assert r.status_code == 200, r.text
    assert stub_wrapper.delete_calls[0]["ids"] == ["a", "b"]
    empty = client.post("/api/memory/delete", json={"ids": []}, headers=headers)
    assert empty.status_code == 400


# ── #4655: 2.0 UI deletes go through POST /api/memory/delete with audit ────


class _BankEngine:
    """Minimal multi-bank engine stub for end-to-end delete + audit checks."""

    def __init__(self, banks: dict[str, list[dict[str, Any]]]) -> None:
        self.banks = {bank: list(rows) for bank, rows in banks.items()}
        self.deleted: list[tuple[str, str]] = []

    async def list_memories(
        self,
        *,
        bank_id: str,
        limit: int = 50,
        offset: int = 0,
        types: Any = None,
        query: Any = None,
    ) -> dict[str, Any]:
        return {"items": list(self.banks.get(bank_id, []))[offset : offset + limit]}

    async def delete_document(self, *, bank_id: str, document_id: str) -> dict[str, int]:
        rows = self.banks.get(bank_id, [])
        kept = [r for r in rows if r["document_id"] != document_id]
        removed = len(rows) - len(kept)
        if removed:
            self.banks[bank_id] = kept
            self.deleted.append((bank_id, document_id))
        return {"memory_units_deleted": removed}


def test_delete_fact_route_and_audit_row_for_2_0_banks(tmp_path: Any) -> None:
    """DELETE /api/memory/banks/{bank}/memories/{id} is 405; POST /api/memory/delete
    deletes from 2.0 shared and per-agent banks and writes the durable audit row (#4655)."""
    from hal0.activity import AuditStore
    from hal0.api.routes import memory_admin as memory_admin_routes

    engine = _BankEngine(
        {
            "hal0:shared": [
                {
                    "id": "fact-shared-1",
                    "document_id": "doc-shared-1",
                    "fact_type": "world",
                    "text": "shared fact 1",
                    "tags": [],
                },
                {
                    "id": "fact-shared-2",
                    "document_id": "doc-shared-2",
                    "fact_type": "world",
                    "text": "shared fact 2",
                    "tags": [],
                },
            ],
            "hal0:agent:builder": [
                {
                    "id": "fact-builder-1",
                    "document_id": "doc-builder-1",
                    "fact_type": "world",
                    "text": "builder fact",
                    "tags": ["scope:global", "agent:builder"],
                }
            ],
        }
    )
    audit = AuditStore(tmp_path / "audit.db")
    audit.init_schema()
    app = FastAPI()
    error_codes.install(app)
    app.include_router(memory_routes.router, prefix="/api/memory")
    app.include_router(memory_admin_routes.router, prefix="/api/memory")
    app.state.memory_provider = HindsightProvider(client=engine, bank="hal0:shared", two_bank=True)
    app.state.audit = audit

    with TestClient(app) as c:
        # The nonexistent route 2.0 UI used to call answers 405.
        wrong = c.delete("/api/memory/banks/hal0%3Ashared/memories/fact-shared-1")
        assert wrong.status_code == 405

        # Shared bank delete via canonical dataset="shared".
        r_shared = c.post(
            "/api/memory/delete", json={"ids": ["fact-shared-1"], "dataset": "shared"}
        )
        assert r_shared.status_code == 200, r_shared.text
        assert r_shared.json() == {"deleted": 1}

        # Shared bank delete naming the platform bank directly ("hal0:shared").
        r_platform = c.post(
            "/api/memory/delete", json={"ids": ["fact-shared-2"], "dataset": "hal0:shared"}
        )
        assert r_platform.status_code == 200, r_platform.text
        assert r_platform.json() == {"deleted": 1}

        # Operator delete from a 2.0 per-agent bank ("hal0:agent:builder").
        r_agent = c.post(
            "/api/memory/delete",
            json={"ids": ["fact-builder-1"], "dataset": "hal0:agent:builder"},
        )
        assert r_agent.status_code == 200, r_agent.text
        assert r_agent.json() == {"deleted": 1}

    assert engine.deleted == [
        ("hal0:shared", "doc-shared-1"),
        ("hal0:shared", "doc-shared-2"),
        ("hal0:agent:builder", "doc-builder-1"),
    ]
    rows = audit.query(action="memory.items.delete")
    assert len(rows) == 3
    by_target = {row["target"]: row for row in rows}
    assert set(by_target) == {"fact-shared-1", "fact-shared-2", "fact-builder-1"}
    assert json.loads(by_target["fact-shared-1"]["before"]) == {"dataset": "shared"}
    assert json.loads(by_target["fact-shared-2"]["before"]) == {"dataset": "shared"}
    assert json.loads(by_target["fact-builder-1"]["before"]) == {"dataset": "hal0:agent:builder"}
    assert all(
        row["outcome"] == "ok" and row["category"] == "memory" and row["actor"] for row in rows
    )


@pytest.mark.parametrize(
    "bad_dataset",
    ["hal0:agent:../escape", "hal0:agent:builder\n", "hal0:agent:UPPER", "hal0:agent:"],
)
def test_delete_malformed_agent_bank_is_rejected(
    client: TestClient, stub_wrapper: StubWrapper, bad_dataset: str
) -> None:
    r = client.post("/api/memory/delete", json={"ids": ["d1"], "dataset": bad_dataset})
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "memory.namespace_invalid"
    assert stub_wrapper.delete_calls == []


@pytest.mark.parametrize("kind", ["keyed-agent", "unkeyed-agent-header"])
def test_delete_agent_bank_refuses_identified_agent_header(
    client: TestClient, stub_wrapper: StubWrapper, kind: str
) -> None:
    """A REST call carrying X-hal0-Agent cannot target a 2.0 per-agent bank."""
    headers = (
        identity_headers("hermes__agent") if kind == "keyed-agent" else {"X-hal0-Agent": "other"}
    )
    assert headers, "expected non-empty identity headers"
    r = client.post(
        "/api/memory/delete",
        json={"ids": ["d1"], "dataset": "hal0:agent:builder"},
        headers=headers,
    )
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "memory.namespace_invalid"
    assert stub_wrapper.delete_calls == []


@pytest.mark.parametrize("dataset", ["hal0:shared", "hal0:agent:builder"])
def test_agent_key_delete_cannot_target_2_0_bank_names(
    agent_box: tuple[TestClient, str], stub_wrapper: StubWrapper, dataset: str
) -> None:
    client, key = agent_box
    r = client.post(
        "/api/memory/delete",
        json={"ids": ["a"], "dataset": dataset},
        headers={"Authorization": f"Bearer {key}"},
    )
    assert r.status_code == 403, r.text
    assert r.json()["error"]["code"] == memory_routes.AGENT_DATASET_DELETE_CODE
    assert stub_wrapper.delete_calls == []
