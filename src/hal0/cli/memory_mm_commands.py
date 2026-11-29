"""``hal0 memory mm`` — mental-model admin (list / refresh / history / repair)."""

from __future__ import annotations

import json as jsonlib
from typing import Any

import typer
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from hal0.cli._shared import (
    CliApiError,
    _api_base,
    _api_unreachable,
    api_get,
    api_patch,
    api_post,
    die,
)

app = typer.Typer(help="Manage Hindsight mental models.")
console = Console()


def _require_api() -> str:
    url = _api_base()
    if _api_unreachable(url):
        raise typer.Exit(1)
    return url


@app.command("list")
def mm_list_cmd(
    bank: str = typer.Argument(..., help="Bank id."),
    json_out: bool = typer.Option(False, "--json", help="Emit raw JSON instead of a table."),
) -> None:
    """List a bank's mental models."""
    _require_api()
    try:
        # hindsight-api >= 0.10.0 lists metadata only by default; ask for
        # content so ``--json`` keeps carrying each model's content and
        # source_query, as it did on older engines.
        result = api_get(f"/api/memory/banks/{bank}/mental-models", params={"detail": "content"})
    except CliApiError as exc:
        die(str(exc))
        return
    items = result.get("items") if isinstance(result, dict) and "items" in result else result
    items = items if isinstance(items, list) else []

    if json_out:
        typer.echo(jsonlib.dumps(result, indent=2, sort_keys=True))
        return
    if not items:
        console.print("[dim]No mental models.[/dim]")
        return
    t = Table(title=f"memory · bank {bank} · mental models")
    t.add_column("id")
    t.add_column("name")
    t.add_column("updated_at")
    for m in items:
        t.add_row(str(m.get("id", "—")), str(m.get("name", "—")), str(m.get("updated_at", "—")))
    console.print(t)


@app.command("refresh")
def mm_refresh_cmd(
    bank: str = typer.Argument(..., help="Bank id."),
    model_id: str = typer.Argument(..., help="Mental model id."),
    json_out: bool = typer.Option(False, "--json", help="Emit raw JSON instead of a panel."),
) -> None:
    """Trigger a refresh of a mental model (async)."""
    _require_api()
    try:
        result = api_post(f"/api/memory/banks/{bank}/mental-models/{model_id}/refresh")
    except CliApiError as exc:
        die(str(exc))
        return
    if json_out:
        typer.echo(jsonlib.dumps(result, indent=2, sort_keys=True))
        return
    console.print(Panel(f"[bold green]Refresh queued[/bold green]\n{result}", border_style="green"))


@app.command("history")
def mm_history_cmd(
    bank: str = typer.Argument(..., help="Bank id."),
    model_id: str = typer.Argument(..., help="Mental model id."),
    json_out: bool = typer.Option(False, "--json", help="Emit raw JSON instead of a table."),
) -> None:
    """Show a mental model's revision history."""
    _require_api()
    try:
        result = api_get(f"/api/memory/banks/{bank}/mental-models/{model_id}/history")
    except CliApiError as exc:
        die(str(exc))
        return
    if json_out:
        typer.echo(jsonlib.dumps(result, indent=2, sort_keys=True))
        return
    entries: Any = result.get("items") if isinstance(result, dict) and "items" in result else result
    entries = entries if isinstance(entries, list) else []
    if not entries:
        console.print("[dim]No history.[/dim]")
        return
    t = Table(title=f"memory · mental model {model_id} · history")
    t.add_column("at")
    t.add_column("summary")
    for e in entries:
        if isinstance(e, dict):
            t.add_row(
                str(e.get("updated_at") or e.get("created_at") or "—"), str(e.get("content") or e)
            )
        else:
            t.add_row("—", str(e))
    console.print(t)


def _admin_request(method: str, path: str, *, params: Any = None, json: Any = None) -> Any:
    """The ``request`` :mod:`hal0.memory.model_owner_repair` runs on: hal0-api."""
    if method == "GET":
        return api_get(path, params=params, timeout=30.0)
    if method == "PATCH":
        return api_patch(path, json=json, timeout=30.0)
    if method == "POST":
        return api_post(path, json=json, timeout=30.0)
    raise ValueError(f"unsupported method {method}")


@app.command("repair")
def mm_repair_cmd(
    bank: list[str] = typer.Option(
        [], "--bank", help="Bank to repair (repeatable). Omit for every bank."
    ),
    apply: bool = typer.Option(
        False,
        "--apply/--dry-run",
        help="Write the flag. Default is --dry-run: list what would change, write nothing.",
    ),
    refresh: bool = typer.Option(
        True,
        "--refresh/--no-refresh",
        help="With --apply, queue a full refresh of each repaired model so its content is "
        "rebuilt under the confined scope (default). A hidden model is emptied first either way.",
    ),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON instead of lines."),
) -> None:
    """Give agents back their own mental models and knowledge pages (#3576).

    Sets ``trigger.exclude_mental_models`` on every model whose scope is
    otherwise confined to one agent's ``agent:<id>`` tag, so that agent can
    read it while its bank holds another agent's private memory. A model its
    owner cannot read now is emptied first, and every repaired model gets a
    full refresh. Shared, project-wide and whole-bank models are never
    touched. Safe to run again.

    A refresh is queued, not awaited, and can fail behind a busy engine. A
    repaired model that a failed refresh left empty is listed on every run,
    and ``--apply`` queues its refresh again (#3598).
    """
    from hal0.memory.model_owner_repair import (
        REFRESH_COMMAND,
        apply_repairs,
        refresh_empty,
        survey,
    )

    _require_api()
    try:
        report = survey(_admin_request, banks=bank or None)
    except CliApiError as exc:
        die(f"could not list the memory banks: {exc}")
        return
    results = apply_repairs(_admin_request, report.findings, refresh=refresh) if apply else []
    by_key = {(r.finding.bank, r.finding.model_id): r for r in results}
    requeued = refresh_empty(_admin_request, report.empty) if apply and refresh else []
    requeued_by_key = {(r.finding.bank, r.finding.model_id): r for r in requeued}
    failed = [r for r in [*results, *requeued] if r.error]

    if json_out:
        rows = []
        for f in report.findings:
            row: dict[str, Any] = {
                "bank": f.bank,
                "id": f.model_id,
                "name": f.name,
                "owner": f.owner,
                "hidden": f.hidden,
            }
            r = by_key.get((f.bank, f.model_id))
            if r is not None:
                row.update(
                    error=r.error,
                    operation_id=r.operation_id,
                    cleared=r.cleared,
                    flagged=r.flagged,
                )
            rows.append(row)
        payload = {
            "applied": apply,
            "models": rows,
            "skipped": [
                {"bank": f.bank, "id": f.model_id, "owner": f.owner, "reason": why}
                for f, why in report.skipped
            ],
            "errors": [{"bank": b, "error": e} for b, e in report.errors],
            "empty": [
                {
                    "bank": f.bank,
                    "id": f.model_id,
                    "name": f.name,
                    "owner": f.owner,
                    **(
                        {"error": r.error, "operation_id": r.operation_id}
                        if (r := requeued_by_key.get((f.bank, f.model_id))) is not None
                        else {}
                    ),
                }
                for f in report.empty
            ],
        }
        typer.echo(jsonlib.dumps(payload, indent=2, sort_keys=True))
    else:
        for b, err in report.errors:
            console.print(f"[red]could not read bank {escape(b)}:[/red] {escape(err)}")
        for f in report.findings:
            where = (
                f"{escape(f.bank)} {escape(f.model_id)} ({escape(f.name)}) owner {escape(f.owner)}"
            )
            hidden = " [yellow]hidden from its owner now[/yellow]" if f.hidden else ""
            r = by_key.get((f.bank, f.model_id))
            if r is None:
                verb = (
                    "would " + ("clear and " if f.hidden else "") + "set exclude_mental_models on"
                )
            elif r.error and r.flagged:
                done = "flagged and cleared" if r.cleared else "flagged"
                verb = f"[red]{done}, but the refresh failed[/red] ({escape(r.error)}):"
            elif r.error:
                done = "cleared, but setting the flag failed" if r.cleared else "failed"
                verb = f"[red]{done}[/red] ({escape(r.error)}):"
            else:
                verb = ("cleared and " if r.cleared else "") + "set exclude_mental_models on"
                hidden += f" full refresh queued {r.operation_id}" if r.operation_id else ""
            console.print(f"{verb} {where}{hidden}")
        for f, why in report.skipped:
            console.print(
                f"[yellow]skipped[/yellow] {escape(f.bank)} {escape(f.model_id)} "
                f"owner {escape(f.owner)}: {escape(why)}"
            )
        for f in report.empty:
            where = (
                f"{escape(f.bank)} {escape(f.model_id)} ({escape(f.name)}) owner {escape(f.owner)}"
            )
            r = requeued_by_key.get((f.bank, f.model_id))
            if r is None:
                console.print(
                    f"[yellow]empty, its last refresh failed:[/yellow] {where}. Run "
                    f"`{REFRESH_COMMAND} {escape(f.bank)} {escape(f.model_id)}`"
                    + ("." if apply else ", or this command with --apply.")
                )
            elif r.error:
                console.print(f"[red]still empty, {escape(r.error)}:[/red] {where}")
            else:
                console.print(f"was empty, full refresh queued {r.operation_id}: {where}")
        if not report.findings and not report.empty:
            console.print(f"Nothing to repair in {report.banks} bank(s).")
        elif report.findings and not apply:
            console.print(
                f"[dim]{len(report.findings)} model(s) to repair; run again with --apply.[/dim]"
            )
        if any(r.operation_id for r in [*results, *requeued]):
            console.print(
                "[dim]A queued refresh can fail behind a busy engine, and a cleared model "
                "stays empty until one lands. Run this command again later, or `hal0 doctor "
                "all`: both list a model a failed refresh left empty.[/dim]"
            )
    if failed or report.errors:
        raise typer.Exit(1)


__all__ = ["app"]
