"""Image cache HTTP surface.

Serves PNGs that ``POST /v1/images/generations`` wrote into
``/var/lib/hal0/images/cache/`` when the OpenAI body asked for
``response_format: "url"``.

Mounted at ``/api/images/cache/{name}.png`` so the URL is stable across
hal0 versions and self-explanatory to operators reading server logs.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse, Response

from hal0.api import image_cache
from hal0.errors import Forbidden, Hal0Error, Unauthorized
from hal0.identity.caller import Caller, resolve_caller

router = APIRouter()


class _ImageCacheNotFound(Hal0Error):
    code = "image.cache_miss"
    status = 404


def _visible_to(caller: Caller) -> str | None:
    """The only asker whose images ``caller`` may see; ``None`` means all of them."""
    if caller.kind == "operator":
        return None
    # An agent, or a run acting for one, sees what it asked for and nothing else.
    # A caller that cannot be named sees nothing: no record carries that name.
    return caller.agent.name if caller.agent is not None else "\0"


@router.get("")
async def list_images(
    request: Request,
    model: str | None = None,
    agent: str | None = None,
    limit: Annotated[int, Query(ge=1, le=image_cache.MAX_PAGE)] = image_cache.DEFAULT_PAGE,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> JSONResponse:
    """Recorded images, newest first. The operator sees all; an agent sees its own.

    Open at the exposure layer; the caller is resolved here, the way
    ``/api/runs`` does. ``agent`` narrows the operator's view and is ignored
    for an agent, whose scope is fixed by its key.
    """
    caller = resolve_caller(request)
    if caller is None:
        raise Unauthorized("credentials required", code="auth.required")
    own = _visible_to(caller)
    items, total = image_cache.list_records(
        agent=own if own is not None else agent, model=model, limit=limit, offset=offset
    )
    body: dict[str, Any] = {
        "items": [{**r, "url": f"/api/images/cache/{r['name']}.png"} for r in items],
        "total": total,
        "limit": limit,
        "offset": offset,
    }
    return JSONResponse(body)


@router.delete("/{name}", status_code=204)
async def delete_image(name: str, request: Request) -> Response:
    """Remove one recorded image and its record. Operator only."""
    caller = resolve_caller(request)
    if caller is None:
        raise Unauthorized("credentials required", code="auth.required")
    if caller.kind != "operator":
        raise Forbidden("this credential cannot do that", code="auth.forbidden")
    if not image_cache.delete_image(name):
        raise _ImageCacheNotFound(f"no recorded image named {name!r}", details={"name": name})
    return Response(status_code=204)


@router.get("/cache/{name}")
async def get_cached_image(name: str) -> Response:
    """Return one cached PNG by name.

    The name is the bare uuid hex (with or without ``.png`` suffix). The
    cache layer rejects names that don't match its safe-name regex, so
    a path-traversal attempt bounces with the same 404 envelope as a
    plain miss.
    """
    png_bytes = image_cache.read_png(name)
    if png_bytes is None:
        raise _ImageCacheNotFound(
            f"no cached image named {name!r}",
            details={"name": name},
        )
    # Cache headers: the file content is uniquely identified by the uuid
    # in the URL, so we can flag it as immutable for a long time. The LRU
    # eviction may delete it eventually but a downstream cache returning
    # a stale 404 is harmless (clients re-generate).
    return Response(
        content=png_bytes,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


__all__ = ["router"]
