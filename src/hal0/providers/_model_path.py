"""Resolution helpers for model paths baked into runner profiles."""

from __future__ import annotations

from pathlib import Path

from hal0.errors import BadRequest


def resolve_model_path(model_path: str, store_root: str | Path) -> str:
    """Resolve a relative runner model path under the model store.

    Absolute paths keep their existing meaning. Relative paths are resolved
    against the mounted store and refused if path traversal or a symlink would
    place them outside it. Empty paths retain provider-specific fallback
    behavior.
    """
    if not model_path:
        return model_path

    path = Path(model_path)
    if path.is_absolute():
        return model_path

    root = Path(store_root).resolve()
    resolved = (root / path).resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise BadRequest(
            "relative model_path must stay within the configured model store",
            code="slot.model_path_outside_store",
            details={"model_path": model_path},
        ) from exc
    return str(resolved)
