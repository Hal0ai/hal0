"""hal0 plugin bundle for Hermes: ``register(ctx)`` loads each piece alone."""

from __future__ import annotations

import importlib
from functools import partial

from .health import PIECES, load_piece, report_health

__all__ = ["PIECES", "register"]


def _load(name: str, ctx: object) -> None:
    importlib.import_module(f".{name}", __name__).register(ctx)


def register(ctx: object) -> None:
    for name in PIECES:
        load_piece(name, partial(_load, name, ctx))
    report_health()
