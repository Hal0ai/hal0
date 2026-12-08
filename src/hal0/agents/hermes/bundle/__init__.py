"""hal0 plugin bundle for Hermes: ``register(ctx)`` loads each piece alone."""

from __future__ import annotations

import importlib

from .health import PIECES, load_piece, report_health

__all__ = ["PIECES", "register"]


def register(ctx: object) -> None:
    for name in PIECES:
        load_piece(name, lambda n=name: importlib.import_module(f".{n}", __name__).register(ctx))
    report_health()
