"""hal0 plugin bundle for Hermes: ``register(ctx)`` loads each piece alone."""

from __future__ import annotations

import importlib
import logging
from functools import partial

from .health import PIECES, current_profile, load_piece, report_health

__all__ = ["PIECES", "register"]

log = logging.getLogger("hal0.bundle")


def _load(name: str, ctx: object) -> None:
    importlib.import_module(f".{name}", __name__).register(ctx)


def register(ctx: object) -> None:
    profile = current_profile()  # read once, here, where the profile scope is bound
    if not profile:
        log.warning("hal0 plugin loaded with no profile in scope; its health will not be reported")
    for name in PIECES:
        load_piece(name, partial(_load, name, ctx), profile)
    report_health()
