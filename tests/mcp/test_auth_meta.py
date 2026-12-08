from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.requests import Request

from hal0.mcp.auth_meta import router, www_authenticate


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(router)
    return TestClient(app, base_url="https://box.example")


def test_protected_resource_document() -> None:
    for path in (
        "/.well-known/oauth-protected-resource",
        "/.well-known/oauth-protected-resource/mcp",
    ):
        doc = _client().get(path).json()
        assert doc["resource"] == "https://box.example/mcp"
        assert doc["authorization_servers"] == ["https://box.example/"]


def test_authorization_server_document() -> None:
    doc = _client().get("/.well-known/oauth-authorization-server").json()
    assert doc["authorization_endpoint"] == "https://box.example/oauth/authorize"
    assert doc["token_endpoint"] == "https://box.example/oauth/token"
    assert doc["code_challenge_methods_supported"] == ["S256"]
    assert doc["client_id_metadata_document_supported"] is True
    assert "registration_endpoint" not in doc


def test_www_authenticate_names_the_resource_document() -> None:
    scope = {
        "type": "http",
        "scheme": "https",
        "server": ("box.example", 443),
        "headers": [(b"host", b"box.example")],
        "path": "/mcp",
        "query_string": b"",
    }
    assert www_authenticate(Request(scope)) == (
        'Bearer resource_metadata="https://box.example/.well-known/oauth-protected-resource"'
    )
