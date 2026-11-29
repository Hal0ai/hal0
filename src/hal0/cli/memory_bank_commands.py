"""``hal0 memory bank`` — Hindsight bank admin CLI.

Thin HTTP client over the allowlisted passthrough in
:mod:`hal0.api.routes.memory_admin` (``/api/memory/banks/...``), which
forwards verbatim to the Hindsight REST API (``/v1/default/banks/...``).
The exception is ``bank seed``, which the installer runs before hal0-api has
the engine: it goes to the engine directly through
:func:`hal0.memory.bank_seed.seed_box`.

Profile note (source-checked against the hindsight-api v0.9.2 and v1.0.0
tags): the engine retired its own ``GET/PUT .../profile`` in 0.10.0 — both
answer ``410 Gone`` from then on. hal0-api composes
``/api/memory/banks/{bank}/profile`` from the calls that replaced them
(see :func:`hal0.api.routes.memory_admin.bank_profile_get`), and this CLI's
``bank profile`` command uses that:

  - ``profile get`` reads hal0's profile route: name, mission and the
    effective disposition (bank config overlaid on the legacy columns).
  - ``profile set`` writes every flag through ``PATCH .../config`` with
    ``{"updates": {...}}`` — the three missions as ``retain_mission`` /
    ``observations_mission`` / ``reflect_mission`` and the traits as
    ``disposition_skepticism`` / ``_literalism`` / ``_empathy``. Config
    updates are partial, so only the fields the caller passed are sent.
"""

from __future__ import annotations

import json as jsonlib
import pathlib
from typing import Any

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from hal0.cli._shared import (
    CliApiError,
    _api_base,
    _api_unreachable,
    api_delete,
    api_get,
    api_patch,
    api_post,
    die,
)

app = typer.Typer(
    help="Manage Hindsight banks (list, stats, profile, export/import, seed, consolidate)."
)
console = Console()

_DISPOSITION_FIELDS = ("skepticism", "literalism", "empathy")


def _require_api() -> str:
    url = _api_base()
    if _api_unreachable(url):
        raise typer.Exit(1)
    return url


def _emit(payload: Any, json_out: bool, *, title: str, render: Any) -> None:
    if json_out:
        typer.echo(jsonlib.dumps(payload, indent=2, sort_keys=True))
        return
    render(payload)


# ── ``hal0 memory bank list`` ───────────────────────────────────────────────


@app.command("list")
def bank_list_cmd(
    json_out: bool = typer.Option(False, "--json", help="Emit raw JSON instead of a table."),
) -> None:
    """List banks with fact counts and last-activity timestamps."""
    _require_api()
    try:
        result = api_get("/api/memory/banks")
    except CliApiError as exc:
        die(str(exc))
        return
    banks = (result or {}).get("banks", []) if isinstance(result, dict) else []

    def render(_payload: Any) -> None:
        if not banks:
            console.print("[dim]No banks.[/dim]")
            return
        t = Table(title="memory · banks")
        t.add_column("bank_id", style="bold")
        t.add_column("name")
        t.add_column("facts", justify="right")
        t.add_column("last activity")
        t.add_column("created")
        for b in banks:
            t.add_row(
                str(b.get("bank_id", "—")),
                str(b.get("name", "—")),
                str(b.get("fact_count", 0)),
                str(b.get("last_document_at") or "[dim]never[/dim]"),
                str(b.get("created_at", "—")),
            )
        console.print(t)

    _emit(result, json_out, title="memory · banks", render=render)


# ── ``hal0 memory bank stats`` ──────────────────────────────────────────────


@app.command("stats")
def bank_stats_cmd(
    bank: str = typer.Argument(..., help="Bank id (e.g. 'shared', 'private__hermes')."),
    json_out: bool = typer.Option(False, "--json", help="Emit raw JSON instead of a panel."),
) -> None:
    """Show detailed stats for a single bank (nodes, links, operations, ...)."""
    _require_api()
    try:
        s = api_get(f"/api/memory/banks/{bank}/stats")
    except CliApiError as exc:
        die(str(exc))
        return

    def render(payload: dict[str, Any]) -> None:
        t = Table.grid(padding=(0, 2))
        t.add_column("k", style="dim")
        t.add_column("v")
        t.add_row("Total nodes", str(payload.get("total_nodes", 0)))
        t.add_row("Total links", str(payload.get("total_links", 0)))
        t.add_row("Total documents", str(payload.get("total_documents", 0)))
        t.add_row("Pending operations", str(payload.get("pending_operations", 0)))
        t.add_row("Failed operations", str(payload.get("failed_operations", 0)))
        last_c = payload.get("last_consolidated_at") or "[dim]never[/dim]"
        t.add_row("Last consolidated", str(last_c))
        by_status = payload.get("operations_by_status") or {}
        if by_status:
            t.add_row("Ops by status", ", ".join(f"{k}={v}" for k, v in sorted(by_status.items())))
        console.print(Panel(t, title=f"memory · bank {bank} · stats", border_style="dim"))

    _emit(s, json_out, title="stats", render=render)


# ── ``hal0 memory bank profile get/set`` ────────────────────────────────────

profile_app = typer.Typer(help="Bank profile (disposition + mission).")
app.add_typer(profile_app, name="profile")


def _render_profile(payload: dict[str, Any], bank: str) -> None:
    t = Table.grid(padding=(0, 2))
    t.add_column("k", style="dim")
    t.add_column("v")
    t.add_row("Name", str(payload.get("name") or "—"))
    t.add_row("Mission", str(payload.get("mission") or "[dim]none[/dim]"))
    disp = payload.get("disposition") or {}
    t.add_row(
        "Disposition",
        ", ".join(f"{k}={disp.get(k)}" for k in _DISPOSITION_FIELDS if k in disp) or "—",
    )
    console.print(Panel(t, title=f"memory · bank {bank} · profile", border_style="dim"))


def _fetch_profile(bank: str) -> dict[str, Any]:
    return api_get(f"/api/memory/banks/{bank}/profile")


@profile_app.command("get")
def profile_get_cmd(
    bank: str = typer.Argument(..., help="Bank id."),
    json_out: bool = typer.Option(False, "--json", help="Emit raw JSON instead of a panel."),
) -> None:
    """Show a bank's profile (name, mission, disposition traits)."""
    _require_api()
    try:
        p = _fetch_profile(bank)
    except CliApiError as exc:
        die(str(exc))
        return
    _emit(p, json_out, title="profile", render=lambda payload: _render_profile(payload, bank))


@profile_app.command("set")
def profile_set_cmd(
    bank: str = typer.Argument(..., help="Bank id."),
    retain_mission: str | None = typer.Option(
        None,
        "--retain-mission",
        help="Steers what gets extracted during retain (bank config override).",
    ),
    observations_mission: str | None = typer.Option(
        None,
        "--observations-mission",
        help="Controls what gets synthesised into observations (bank config override).",
    ),
    reflect_mission: str | None = typer.Option(
        None,
        "--reflect-mission",
        help="Mission/context for reflect operations (bank config override).",
    ),
    skepticism: int | None = typer.Option(
        None, "--skepticism", min=1, max=5, help="1=trusting .. 5=skeptical (disposition trait)."
    ),
    literalism: int | None = typer.Option(
        None, "--literalism", min=1, max=5, help="1=flexible .. 5=literal (disposition trait)."
    ),
    empathy: int | None = typer.Option(
        None, "--empathy", min=1, max=5, help="1=detached .. 5=empathetic (disposition trait)."
    ),
    min_refresh_interval: int | None = typer.Option(
        None,
        "--min-refresh-interval",
        min=0,
        help="Seconds a mental model must wait between automatic refreshes "
        "(mental_model_min_refresh_interval_seconds; 0 = after every consolidation).",
    ),
    json_out: bool = typer.Option(False, "--json", help="Emit raw JSON instead of a panel."),
) -> None:
    """Update a bank's profile.

    Every flag is a bank config override written with one
    ``PATCH .../config`` — see the module docstring. Only the fields you
    pass are changed; everything else is left alone.
    """
    _require_api()

    updates = {
        key: value
        for key, value in (
            ("retain_mission", retain_mission),
            ("observations_mission", observations_mission),
            ("reflect_mission", reflect_mission),
            ("disposition_skepticism", skepticism),
            ("disposition_literalism", literalism),
            ("disposition_empathy", empathy),
            ("mental_model_min_refresh_interval_seconds", min_refresh_interval),
        )
        if value is not None
    }

    if not updates:
        die(
            "pass at least one of --retain-mission/--observations-mission/--reflect-mission "
            "/--skepticism/--literalism/--empathy/--min-refresh-interval"
        )
        return

    try:
        # Read first: a config PATCH for an unknown bank would create it, so a
        # mistyped id must fail here (404) rather than mint a new bank.
        _fetch_profile(bank)
        api_patch(f"/api/memory/banks/{bank}/config", json={"updates": updates})
        final = _fetch_profile(bank)
    except CliApiError as exc:
        die(str(exc))
        return

    _emit(final, json_out, title="profile", render=lambda payload: _render_profile(payload, bank))


# ── ``hal0 memory bank export`` / ``import`` ────────────────────────────────


@app.command("export")
def bank_export_cmd(
    bank: str = typer.Argument(..., help="Bank id."),
    out: str | None = typer.Option(
        None, "--out", help="Write the export manifest to this path (default: print to stdout)."
    ),
) -> None:
    """Export a bank as a portable template manifest (synchronous, no polling needed)."""
    _require_api()
    try:
        manifest = api_get(f"/api/memory/banks/{bank}/export")
    except CliApiError as exc:
        die(str(exc))
        return
    text = jsonlib.dumps(manifest, indent=2, sort_keys=True)
    if out:
        pathlib.Path(out).write_text(text + "\n")
        console.print(f"[green]Wrote {out}[/green]")
    else:
        typer.echo(text)


@app.command("import")
def bank_import_cmd(
    bank: str = typer.Argument(..., help="Bank id to import into."),
    file: str = typer.Option(
        ..., "--file", help="Path to a bank template manifest (from 'bank export')."
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Validate the manifest without writing (upstream ?dry_run=true)."
    ),
    json_out: bool = typer.Option(False, "--json", help="Emit raw JSON instead of a panel."),
) -> None:
    """Import a bank template manifest (synchronous, no polling needed)."""
    _require_api()
    path = pathlib.Path(file)
    if not path.is_file():
        die(f"no such file: {file}")
        return
    try:
        manifest = jsonlib.loads(path.read_text())
    except ValueError as exc:
        die(f"{file} is not valid JSON: {exc}")
        return
    try:
        result = api_post(
            f"/api/memory/banks/{bank}/import",
            json=manifest,
            params={"dry_run": "true"} if dry_run else None,
        )
    except CliApiError as exc:
        die(str(exc))
        return

    def render(payload: Any) -> None:
        label = "would import" if dry_run else "imported"
        console.print(
            Panel(
                f"[bold green]{label}[/bold green] into bank [bold]{bank}[/bold]\n{payload}",
                border_style="green",
            )
        )

    _emit(result, json_out, title="import", render=render)


# ── ``hal0 memory bank seed`` ───────────────────────────────────────────────

#: ``bank seed`` exit codes besides 0 (seeded) and 1 (failed or undecided).
SEED_EXIT_NOTHING = 3
SEED_EXIT_DEFERRED = 4


@app.command("seed")
def bank_seed_cmd(
    config: str | None = typer.Option(
        None, "--config", help="hal0.toml to read [memory] from (default: this box's)."
    ),
    state_dir: str | None = typer.Option(
        None,
        "--state-dir",
        help="State directory holding memory-layout.json (default: this box's).",
    ),
    strategies_only: bool = typer.Option(
        False,
        "--strategies-only",
        help="Instead of seeding, write only the seed's retain strategies onto the live "
        "platform bank, and only if it has none. A dry run unless --apply is given.",
    ),
    apply: bool = typer.Option(
        False, "--apply", help="With --strategies-only: write the change (default: dry run)."
    ),
    json_out: bool = typer.Option(False, "--json", help="Emit raw JSON instead of lines."),
) -> None:
    """Seed this box's default memory banks (ADR-0058 decision 7, #3557).

    Talks to the memory engine directly, not to hal0-api, so it works before
    hal0-api has picked the engine up. The banks come from the store's bank
    layout and ``[memory]``: ``hal0:shared`` and ``hal0:private`` (by default)
    on a two-bank store, the platform bank alone on the old layout. A bank
    that holds anything, or already has a retain mission, is left alone, so a
    re-run is safe. Nothing is written while an embedder switch is running.

    Exit codes, which ``install.sh`` reads so it never reports a seed that
    did not happen: 0 when at least one bank was seeded and none failed;
    :data:`SEED_EXIT_NOTHING` (3) when every bank was already set up, or the
    layout names none; :data:`SEED_EXIT_DEFERRED` (4) when an embedder switch
    held the seed back; 1 when the banks cannot be told or a bank could not
    be seeded. hal0-api seeds the same banks once it has the engine.
    """
    from hal0.memory.bank_seed import (
        FAILED,
        SEEDED,
        STRATEGIES_HELD,
        STRATEGIES_MISSING,
        SeedUndecided,
        seed_box,
        seed_strategies_box,
    )

    if apply and not strategies_only:
        typer.echo("--apply only goes with --strategies-only", err=True)
        raise typer.Exit(2)
    if strategies_only:
        try:
            bank, status, deferred = seed_strategies_box(
                apply=apply, toml_path=config, state_dir=state_dir
            )
        except SeedUndecided as exc:
            typer.echo(f"cannot tell which memory bank to repair: {exc}", err=True)
            raise typer.Exit(1) from exc
        except Exception as exc:
            typer.echo(f"could not repair the retain strategies: {exc}", err=True)
            raise typer.Exit(1) from exc
        if json_out:
            typer.echo(
                jsonlib.dumps(
                    {"bank": bank, "status": status, "deferred": deferred, "apply": apply},
                    indent=2,
                    sort_keys=True,
                )
            )
        elif deferred is not None:
            typer.echo(f"not writing now: {deferred}")
        else:
            typer.echo(f"{bank}: {status}" + ("" if apply else " (dry run; --apply writes)"))
        if deferred is not None:
            raise typer.Exit(SEED_EXIT_DEFERRED)
        if status in (STRATEGIES_HELD, STRATEGIES_MISSING):
            raise typer.Exit(SEED_EXIT_NOTHING)
        return

    try:
        results, deferred = seed_box(toml_path=config, state_dir=state_dir)
    except SeedUndecided as exc:
        if json_out:
            typer.echo(jsonlib.dumps({"error": str(exc)}, indent=2, sort_keys=True))
        else:
            typer.echo(f"cannot tell which memory banks to seed: {exc}", err=True)
        raise typer.Exit(1) from exc
    failed = FAILED in results.values()
    if json_out:
        typer.echo(
            jsonlib.dumps({"banks": results, "deferred": deferred}, indent=2, sort_keys=True)
        )
    elif deferred is not None:
        typer.echo(f"not seeding now: {deferred}")
    else:
        for bank, status in results.items():
            typer.echo(f"{bank}: {status}")
    if failed:
        raise typer.Exit(1)
    if deferred is not None:
        raise typer.Exit(SEED_EXIT_DEFERRED)
    if SEEDED not in results.values():
        raise typer.Exit(SEED_EXIT_NOTHING)


# ── ``hal0 memory bank delete`` ─────────────────────────────────────────────


@app.command("delete")
def bank_delete_cmd(
    bank: str = typer.Argument(..., help="Bank id to delete."),
    confirm: str = typer.Option(
        ..., "--confirm", help="Must exactly match the bank id — refuses otherwise."
    ),
    json_out: bool = typer.Option(False, "--json", help="Emit raw JSON instead of a panel."),
) -> None:
    """Irreversibly delete a bank (drops every memory/document/entity in it).

    Requires ``--confirm <bank>`` to exactly match the target bank id;
    the server enforces this too (``?confirm=``), but the CLI refuses
    before making the call so a typo doesn't even reach the wire.
    """
    if confirm != bank:
        die(f"--confirm must exactly match the bank id ({bank!r}, got {confirm!r}); refusing.")
        return
    _require_api()
    try:
        result = api_delete(f"/api/memory/banks/{bank}", params={"confirm": bank})
    except CliApiError as exc:
        die(str(exc))
        return

    def render(payload: Any) -> None:
        console.print(
            Panel(f"[bold red]Deleted bank {bank}[/bold red]\n{payload}", border_style="red")
        )

    _emit(result, json_out, title="delete", render=render)


# ── ``hal0 memory bank consolidate`` ────────────────────────────────────────


@app.command("consolidate")
def bank_consolidate_cmd(
    bank: str = typer.Argument(..., help="Bank id."),
    scope: list[str] = typer.Option(
        [],
        "--scope",
        help="Tag to scope consolidation to (repeatable). All given tags form a single "
        "scope; only memories with every tag in that scope are processed. "
        "Omit to consolidate every unconsolidated memory in the bank.",
    ),
    retry_failed: bool = typer.Option(
        False,
        "--retry-failed",
        help="First give the memories whose consolidation failed for good another pass: "
        "the engine counts them as failed and never tries them again by itself. Cannot "
        "be combined with --scope.",
    ),
    json_out: bool = typer.Option(False, "--json", help="Emit raw JSON instead of a panel."),
) -> None:
    """Trigger consolidation for a bank (async — returns an operation id).

    A consolidation batch whose answer overflows the output cap is split and
    retried; a memory that still fails is marked failed, shown as
    ``consolidation_failed`` on the Memory health page, and left out of every
    later run (#3762). ``--retry-failed`` clears that mark on all of them
    (the engine's ``consolidation/recover``) before it queues the run.
    """
    _require_api()
    if retry_failed and scope:
        die("--retry-failed applies to the whole bank and cannot be combined with --scope")
        return
    body: dict[str, Any] | None = {"observation_scopes": [list(scope)]} if scope else None
    recovered: Any = None
    # Whether the recover call went through, kept apart from the count: its
    # answer may carry none, and the operator must know the marks are gone.
    cleared = False
    try:
        if retry_failed:
            reset = api_post(f"/api/memory/banks/{bank}/consolidation/recover")
            cleared = True
            recovered = reset.get("retried_count") if isinstance(reset, dict) else None
        result = api_post(f"/api/memory/banks/{bank}/consolidate", json=body)
    except CliApiError as exc:
        if cleared:
            what = (
                f"{recovered} failed memories were"
                if isinstance(recovered, int) and not isinstance(recovered, bool)
                else "the failed memories were"
            )
            die(
                f"{what} marked for another pass, but the consolidation run could not "
                f"be queued: {exc}. Run `hal0 memory bank consolidate {bank}` to queue it."
            )
            return
        die(str(exc))
        return
    if retry_failed and isinstance(result, dict):
        result = {**result, "retried_count": recovered}

    def render(payload: dict[str, Any]) -> None:
        dedup = (
            " [dim](reused an existing pending operation)[/dim]"
            if payload.get("deduplicated")
            else ""
        )
        again = ""
        if retry_failed:
            count = payload.get("retried_count")
            again = (
                f"\n{count} failed memories marked for another pass"
                if isinstance(count, int)
                else "\nfailed memories marked for another pass"
            )
        console.print(
            Panel(
                f"[bold green]Consolidation queued[/bold green]\n"
                f"operation_id = [bold]{payload.get('operation_id')}[/bold]{dedup}{again}",
                border_style="green",
            )
        )

    _emit(result, json_out, title="consolidate", render=render)


__all__ = ["app"]
