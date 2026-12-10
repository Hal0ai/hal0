"""hal0 plugin bundle for Hermes: ``register(ctx)`` loads each piece alone."""

from __future__ import annotations

import importlib
from functools import partial

from .health import PIECES, current_profile, load_piece, report_health

__all__ = ["PIECES", "register"]


def _load(name: str, ctx: object) -> None:
    importlib.import_module(f".{name}", __name__).register(ctx)


def register(ctx: object) -> None:
    profile = current_profile()  # read once, here, where the profile scope is bound
    for name in PIECES:
        load_piece(name, partial(_load, name, ctx), profile)
    report_health()
