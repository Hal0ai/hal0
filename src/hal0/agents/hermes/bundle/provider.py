"""Provider piece: hal0 as Hermes's model provider. Model ids are slot names."""

from __future__ import annotations

from typing import Any

from . import _http

try:  # pragma: no cover - resolves only inside the Hermes environment
    from providers.base import ProviderProfile  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - hal0's own environment

    class ProviderProfile:  # type: ignore[no-redef]
        def __init__(self, **fields: Any) -> None:
            self.__dict__.update(fields)


def slot_names(payload: Any) -> list[str]:
    """Slot names out of a ``/v1/models`` answer; the id of each entry is the slot."""
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        return []
    return [
        m["id"] for m in data if isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"]
    ]


class Hal0Provider(ProviderProfile):  # type: ignore[misc]
    def __init__(self) -> None:
        super().__init__(
            name="hal0",
            api_mode="chat_completions",
            display_name="hal0",
            description="Slots on this hal0, addressed by slot name.",
            base_url=f"{_http.base_url()}/v1",
            models_url=f"{_http.base_url()}/v1/models",
            auth_type="api_key",
        )

    def fetch_models(self, *, api_key: str | None = None, **_: Any) -> list[str] | None:
        try:
            names = slot_names(_http.call("GET", "/v1/models"))
        except Exception:
            return None
        return names or None


def register(ctx: Any) -> None:
    profile = Hal0Provider()
    seam = getattr(ctx, "register_provider_profile", None) or getattr(
        ctx, "register_provider", None
    )
    if callable(seam):
        seam(profile)
        return
    from providers import register_provider  # type: ignore[import-not-found]

    register_provider(profile)
