"""Keep a curated upstream's stored model rows current.

A curated provider's listing changes over time: it starts offering models
hal0 has never heard of. :func:`sync_new_models` stores each new id as a
switched-off row, so the operator turns it on; nothing already stored
changes, and nothing is written when nothing is new.
"""

from __future__ import annotations

from collections.abc import MutableMapping
from typing import Any

import structlog
from pydantic import ValidationError

from hal0.upstreams.catalog import participates, reseed_curated_cache
from hal0.upstreams.discovery import DiscoveredModel, DiscoveryCache, parse_models_payload
from hal0.upstreams.presets import get_preset
from hal0.upstreams.registry import UpstreamRegistry, _models_to_config

log = structlog.get_logger(__name__)

#: How many ids one log line names.
_LOG_ID_CAP = 20


def _row_data(m: DiscoveredModel, enabled: bool) -> dict[str, Any]:
    return {
        "id": m.id,
        "enabled": enabled,
        "type": m.type,
        "context": m.context,
        "price_in": m.price_in,
        "price_out": m.price_out,
        "price_unit": m.price_unit,
    }


def _valid_rows(
    candidates: list[tuple[DiscoveredModel, bool]], seen: set[str]
) -> tuple[list[dict[str, Any]], list[str]]:
    """Row dicts for ``(model, enabled)`` pairs, plus the reason class of each id left out.

    An id the row schema would reject (blank, duplicate, or already in
    ``seen``) is skipped rather than failing the whole write. ``seen`` grows.
    """
    from hal0.config.schema import UpstreamModelEntry

    out: list[dict[str, Any]] = []
    skipped: list[str] = []
    for m, enabled in candidates:
        data = _row_data(m, enabled)
        if m.id in seen:
            skipped.append("duplicate_id")
            continue
        try:
            UpstreamModelEntry.model_validate(data)
        except ValidationError as exc:
            skipped.append(exc.errors()[0]["type"])
            continue
        seen.add(m.id)
        out.append(data)
    return out, skipped


async def sync_new_models(
    registry: UpstreamRegistry,
    name: str,
    *,
    model_cache: MutableMapping[str, list[str]] | None = None,
    discovery: DiscoveryCache | None = None,
    discovered: list[DiscoveredModel] | None = None,
) -> int:
    """Store each model a curated provider newly offers as a switched-off row.

    Fetches the provider's model list once, unless the caller already holds a
    fresh listing and passes it as ``discovered``. Every offered id with no stored row
    is added with ``enabled = false`` (type, context and prices from the
    listing) in one persistent write; existing rows are never changed or
    removed, and nothing is written when nothing is new. Failures (unreachable,
    empty answer, a failed write) are logged and return ``0``. Only providers
    that take part in catalog routing are synced. ``discovery`` receives the
    parsed listing; ``model_cache`` is reseeded after a write.

    Returns the number of rows added.
    """
    row = registry.get(name)
    if row is None or not participates(row):
        return 0
    if discovered is None:
        try:
            payload = await registry.fetch_model_payload(name)
        except Exception as exc:
            log.info("upstreams.sync.fetch_failed", name=name, error=type(exc).__name__)
            return 0
        discovered = parse_models_payload(payload, get_preset(row.catalog_id or ""))
        if not discovered:
            log.info("upstreams.sync.no_models", name=name)
            return 0
        if discovery is not None:
            discovery.put(name, discovered)
    current = registry.get(name)
    if current is None or not participates(current):
        return 0  # changed while we were fetching: not ours to touch
    stored = {m.id for m in current.models}
    added, skipped = _valid_rows([(m, False) for m in discovered if m.id not in stored], stored)
    if skipped:
        log.warning(
            "upstreams.sync.skipped_models",
            name=name,
            count=len(skipped),
            reasons=sorted(set(skipped)),
        )
    if not added:
        return 0
    try:
        registry.apply_persistent_patch(name, {"models": _models_to_config(current.models) + added})
    except Exception as exc:
        log.warning("upstreams.sync.write_failed", name=name, error=type(exc).__name__)
        return 0
    if model_cache is not None:
        reseed_curated_cache(registry, model_cache, name)
    log.info(
        "upstreams.sync.added_models",
        name=name,
        added=len(added),
        ids=[r["id"] for r in added][:_LOG_ID_CAP],
    )
    return len(added)


__all__ = ["sync_new_models"]
