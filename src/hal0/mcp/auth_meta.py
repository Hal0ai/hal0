"""Discovery documents for MCP sign-in (RFC 9728 and RFC 8414).

An agent that gets a 401 from ``/mcp`` reads ``WWW-Authenticate``, fetches the
protected resource document, then the authorization server document, and
starts the code flow at ``/oauth/authorize``. The documents use the MCP SDK's
own models so their field names follow the spec.
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from mcp.shared.auth import OAuthMetadata, ProtectedResourceMetadata

router = APIRouter()

RESOURCE_PATH = "/mcp"
RESOURCE_METADATA_PATH = "/.well-known/oauth-protected-resource"


def _origin(request: Request) -> str:
    return str(request.base_url).rstrip("/")


def resource_metadata_url(request: Request) -> str:
    return _origin(request) + RESOURCE_METADATA_PATH


def www_authenticate(request: Request) -> str:
    """The header value a 401 from ``/mcp`` carries."""
    return f'Bearer resource_metadata="{resource_metadata_url(request)}"'


@router.get(RESOURCE_METADATA_PATH)
@router.get(RESOURCE_METADATA_PATH + RESOURCE_PATH)
def protected_resource(request: Request) -> dict[str, object]:
    origin = _origin(request)
    doc = ProtectedResourceMetadata(
        resource=origin + RESOURCE_PATH,  # type: ignore[arg-type]
        authorization_servers=[origin],  # type: ignore[list-item]
        resource_name="hal0",
    )
    return doc.model_dump(mode="json", exclude_none=True)


@router.get("/.well-known/oauth-authorization-server")
def authorization_server(request: Request) -> dict[str, object]:
    origin = _origin(request)
    doc = OAuthMetadata(
        issuer=origin,  # type: ignore[arg-type]
        authorization_endpoint=origin + "/oauth/authorize",  # type: ignore[arg-type]
        token_endpoint=origin + "/oauth/token",  # type: ignore[arg-type]
        response_types_supported=["code"],
        grant_types_supported=["authorization_code"],
        token_endpoint_auth_methods_supported=["none"],
        code_challenge_methods_supported=["S256"],
        client_id_metadata_document_supported=True,
    )
    return doc.model_dump(mode="json", exclude_none=True)
