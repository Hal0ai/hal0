# ADR-0070: MCP sign-in is a small server on the MCP SDK's own types

## Status

**PROPOSED (2026-12-08).** The operator accepts or changes it.

## Context

hal0 2.0 pairs an outside agent through one remote MCP server. The MCP
authorization spec (2026-07-28) asks that server for OAuth 2.1 with
authorization code and PKCE, refresh tokens, RFC 9728 protected resource
metadata, RFC 8414 server metadata, and client ID metadata documents
(`client_id_metadata_document_supported`), with dynamic registration only as
a fallback.

## Options

- **Add an OAuth server library.** Candidates implement code, PKCE and
  refresh, but each brings its own client and token tables. hal0 already has
  one credential per install, kept as a hash in the identity tables, so a
  library's token store would be a second source of truth for who is paired.
- **Use the MCP SDK's server handlers** (`mcp.server.auth`). They are written
  around a client registry and a provider that stores tokens; the provider
  would again be a second store, and they do not accept a client ID that is a
  URL.
- **Write the three endpoints on the existing stack** (chosen). The
  `mcp` package, already pinned in `pyproject.toml`, supplies the typed
  metadata documents (`OAuthMetadata`, `ProtectedResourceMetadata`). The
  authorization code, PKCE S256 check are about a hundred lines on
  the standard library, and the access token is the install key itself.

## Decision

No new dependency. Metadata documents use the SDK's models. `/oauth/authorize`,
`/oauth/consent` and `/oauth/token` live in `hal0.mcp.authorize`. Codes are
single-use, expire in 600 seconds and are held in memory only; a restart drops
them and the agent starts again. The client is identified by an `https` client
ID metadata document URL whose document lists its redirect URIs;
registration is not offered. Keys do not expire, so no refresh token is issued.

## Consequences

- Nothing to pin or audit beyond the SDK already in use.
- One credential per install; revoking an install ends its access.
- The code store is per process. Running more than one API worker would need
  the codes moved into the database first.
