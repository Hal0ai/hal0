"""``hal0 memory export-shared`` — write the shared memory bank to one archive (#4489).

Runs on the box against the engine, like ``hal0 memory migrate fold-in``. The
work is :mod:`hal0.memory.shared_export`; this module is flags, output and exit
codes. It changes nothing in the store.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import signal
from typing import Any

import typer
from rich.console import Console

from hal0.memory.hindsight_client import HindsightRestClient
from hal0.memory.shared_export import SharedExport, SharedExportError, SharedExportRefused

console = Console()
# Progress goes to stderr so --json's stdout stays one JSON document.
_progress = Console(stderr=True)


def _run() -> dict[str, Any]:
    """Run one export on a fresh event loop; SIGTERM stops it like Ctrl-C."""

    async def main() -> dict[str, Any]:
        client = HindsightRestClient.from_env()
        task = asyncio.current_task()
        loop = asyncio.get_running_loop()
        if task is not None:
            with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
                loop.add_signal_handler(signal.SIGTERM, task.cancel)
        try:
            return await SharedExport(client, progress=_progress.print).run()
        finally:
            with contextlib.suppress(Exception):
                await client.aclose()

    return asyncio.run(main())


def export_shared_cmd(
    json_out: bool = typer.Option(False, "--json", help="Emit JSON instead of text."),
) -> None:
    """Export the shared memory bank to one archive, for the move to hal0 2.0.

    Writes <state>/carry-over/shared-memory.zip (mode 0600) and a small record
    beside it. The engine keeps running and memory stays writable. Refuses on
    the old bank layout, with the engine down, with private items in the
    archive, or while another memory maintenance run holds the box.
    """
    try:
        result = _run()
    except SharedExportError as exc:
        if json_out:
            console.print_json(
                json.dumps(
                    {
                        "status": "refused" if isinstance(exc, SharedExportRefused) else "failed",
                        "error": exc.message,
                        "details": exc.details,
                    }
                )
            )
        else:
            _progress.print(f"error: {exc.message}", markup=False, highlight=False)
        raise typer.Exit(1) from exc
    if json_out:
        console.print_json(json.dumps(result))
        return
    counts = result["counts"]
    console.print(
        f"Exported bank {result['bank']} to {result['path']}\n"
        f"  {counts['documents']} documents, {counts['facts']} facts, "
        f"{counts['observations']} observations, {counts['mental_models']} mental models, "
        f"{counts['directives']} directives\n"
        f"  record: {result['record']}",
        markup=False,
        highlight=False,
    )


__all__ = ["export_shared_cmd"]
