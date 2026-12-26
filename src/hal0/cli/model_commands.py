"""hal0 model subcommands — thin HTTP client to the hal0 API."""

from __future__ import annotations

import json as jsonlib
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.table import Table

from hal0.cli._shared import (
    CliApiError,
    CliApiTimeout,
    _api_base,
    _api_unreachable,
    api_delete,
    api_get,
    api_post,
    api_put,
    die,
    plain_text,
)
from hal0.slot_lifecycle_budget import slot_lifecycle_timeout_s

app = typer.Typer(help="Manage the local model registry.")
console = Console()


def _fmt_size(b: int | None) -> str:
    if not b:
        return "—"
    units = ["B", "KB", "MB", "GB", "TB"]
    n = float(b)
    i = 0
    while n >= 1024 and i < len(units) - 1:
        n /= 1024
        i += 1
    return f"{n:.1f}{units[i]}"


@app.command("list")
def model_list(
    json_out: bool = typer.Option(
        False,
        "--json",
        help="Emit the raw /api/models JSON for CI/pipe use (no Rich table).",
    ),
) -> None:
    """List all models in the local registry and from upstreams."""
    url = _api_base()
    if _api_unreachable(url):
        raise typer.Exit(1)
    try:
        data = api_get("/api/models")
    except CliApiError as exc:
        die(str(exc))
        return
    if json_out:
        typer.echo(jsonlib.dumps(data, indent=2))
        return
    models = data.get("models", []) if isinstance(data, dict) else data
    table = Table(title=f"Models ({len(models)})")
    table.add_column("")  # default-model marker (#1796); unlabeled like `git branch`'s `*`
    table.add_column("ID", style="bold")
    table.add_column("Name")
    table.add_column("Upstream")
    table.add_column("Size", justify="right")
    if not models:
        console.print("[dim]No models available.[/dim]")
        return
    for m in models:
        table.add_row(
            "[green]*[/green]" if m.get("default") else "",
            m.get("id", "—"),
            m.get("name") or m.get("id", "—"),
            m.get("upstream") or m.get("owned_by") or "—",
            _fmt_size(m.get("size_bytes")),
        )
    console.print(table)


def _poll_pull_progress(ref: str, *, done_verb: str = "Done") -> None:
    """Poll ``/api/models/<ref>/pull/status`` every 500ms until terminal.

    Shared by ``model pull`` and ``model update`` — both start a background
    pull job under the same ``model_id`` key and want the identical
    tqdm-style progress bar / terminal-state handling.
    """
    import time

    last_pct = -1
    while True:
        try:
            s = api_get(f"/api/models/{ref}/pull/status")
        except CliApiError as exc:
            die(str(exc))
            return
        state = s.get("state")
        downloaded = int(s.get("bytes_downloaded") or 0)
        total = int(s.get("bytes_total") or 0)
        pct = int(downloaded * 100 / total) if total > 0 else 0
        if pct != last_pct or state != "running":
            bar = "#" * (pct // 4) + "-" * (25 - pct // 4)
            console.print(
                f"  [{bar}] {pct:3d}%  "
                f"{_fmt_size(downloaded)} / {_fmt_size(total) if total else '?'}  "
                f"[dim]{state}[/dim]",
                end="\r",
            )
            last_pct = pct
        if state in ("completed", "failed", "cancelled"):
            console.print()
            if state == "completed":
                sha = (s.get("sha256") or "?")[:12]
                console.print(
                    f"[green]{done_verb}.[/green] {ref} → {s.get('path')}  "
                    f"({_fmt_size(downloaded)}, sha256 {sha}…)"
                )
                return
            err = s.get("error") or "(no error message)"
            die(f"{state}: {err}")
            return
        time.sleep(0.5)


def _pull_body(draft: str | None, draft_repo: str | None) -> dict[str, str] | None:
    """The pull request body for the drafter options; ``None`` for a plain pull."""
    if not draft:
        return None
    body = {"draft_filename": draft}
    if draft_repo:
        body["draft_repo"] = draft_repo
    return body


@app.command("pull")
def model_pull(
    ref: str = typer.Argument(..., help="Curated alias (e.g. qwen3-4b) or registered model id"),
    cancel: bool = typer.Option(
        False, "--cancel", help="Cancel an in-flight pull instead of starting one."
    ),
    draft: str | None = typer.Option(
        None,
        "--draft",
        help="Speculative-decoding drafter .gguf to download with the model (ADR-0031).",
    ),
    draft_repo: str | None = typer.Option(
        None,
        "--draft-repo",
        help="HF repo holding --draft (default: the model's own repo).",
    ),
) -> None:
    """Download a model from Hugging Face into the local registry.

    Starts the pull as a background job on the daemon, then polls
    ``/api/models/<id>/pull/status`` every 500ms and prints a tqdm-style
    progress bar until the job reaches a terminal state. ``--cancel``
    instead requests cancellation of whatever pull job is currently
    tracked under this ref (POST /api/models/<id>/pull/cancel) — a no-op
    if the job already finished.
    """
    url = _api_base()
    if _api_unreachable(url):
        raise typer.Exit(1)

    if draft_repo and not draft:
        die("--draft-repo needs --draft")
        return

    if cancel:
        try:
            job = api_post(f"/api/models/{ref}/pull/cancel")
        except CliApiError as exc:
            die(str(exc))
            return
        console.print(f"Cancel requested for [bold]{ref}[/bold] → state={job.get('state', '—')}")
        return

    try:
        start = api_post(f"/api/models/{ref}/pull", json=_pull_body(draft, draft_repo))
    except CliApiError as exc:
        die(str(exc))
        return
    console.print(
        f"Starting pull for [bold]{ref}[/bold] "
        f"({start.get('hf_repo', '?')}/{start.get('hf_file', '?')})…"
    )
    _poll_pull_progress(ref)


@app.command("default")
def model_default(
    ref: str = typer.Argument(
        ..., help="Model ref to promote/clear as its dispatcher-type default"
    ),
    clear: bool = typer.Option(
        False, "--clear", help="Clear the default marker instead of setting it."
    ),
) -> None:
    """Promote (or clear) a model as its dispatcher type's default model.

    POST /api/models/<id>/default. At most one model per dispatcher type
    (llm/embedding/reranking/…) holds the default marker — promoting one
    demotes whichever model currently holds it.
    """
    url = _api_base()
    if _api_unreachable(url):
        raise typer.Exit(1)
    try:
        result = api_post(f"/api/models/{ref}/default", json={"default": not clear})
    except CliApiError as exc:
        die(str(exc))
        return
    if clear:
        console.print(f"Cleared default marker on [bold]{ref}[/bold].")
        return
    demoted = [m for m in (result.get("demoted") or []) if m != ref]
    console.print(f"[bold]{ref}[/bold] is now the default.")
    if demoted:
        console.print(f"  [dim]demoted:[/dim] {', '.join(demoted)}")


@app.command("update")
def model_update(
    ref: str | None = typer.Argument(
        None, help="Model id to re-pull in place over its existing bytes (omit with --check)"
    ),
    check: bool = typer.Option(
        False, "--check", help="Probe HuggingFace for available updates instead of re-pulling."
    ),
    refresh: bool = typer.Option(
        False,
        "--refresh",
        help="Force a fresh HF probe, bypassing the 1h server-side cache (--check only).",
    ),
) -> None:
    """Check for, or apply, HuggingFace updates to already-pulled models.

    ``hal0 model update --check`` compares each HF-pulled model's recorded
    sha256 against the Hub's current bytes (GET /api/models/updates/check)
    without downloading anything. ``hal0 model update <ref>`` re-pulls that
    model's HF file in place over its existing path (POST
    /api/models/<id>/update), reusing the same progress-bar polling as
    ``model pull``.
    """
    url = _api_base()
    if _api_unreachable(url):
        raise typer.Exit(1)

    if check:
        try:
            data = api_get(
                "/api/models/updates/check", params={"refresh": "1"} if refresh else None
            )
        except CliApiError as exc:
            die(str(exc))
            return
        models = data.get("models") or {}
        if not models:
            console.print(
                "[dim]No HF-pulled models to check (or none have a recorded sha256).[/dim]"
            )
            return
        table = Table(title=f"Update check ({data.get('updates_available', 0)} available)")
        table.add_column("ID", style="bold")
        table.add_column("Update available")
        table.add_column("Reason", style="dim")
        for mid, verdict in models.items():
            table.add_row(mid, str(verdict.get("update_available")), verdict.get("reason") or "—")
        console.print(table)
        return

    if not ref:
        die("model update requires a model ref, or pass --check to scan for updates.")
        return

    try:
        start = api_post(f"/api/models/{ref}/update")
    except CliApiError as exc:
        die(str(exc))
        return
    console.print(
        f"Starting update for [bold]{ref}[/bold] "
        f"({start.get('hf_repo', '?')}/{start.get('hf_file', '?')})…"
    )
    _poll_pull_progress(ref, done_verb="Updated")


#: ``hal0 model rm`` request timeout: above the server's 30 s pull-cancel wait.
_RM_TIMEOUT_S = 60.0


def _add_would_accept(tombstoned: list[str]) -> bool:
    """Whether ``hal0 model add`` could re-register every tombstoned kept file.

    The add path refuses extensions outside ``[models].file_extensions``
    (``model.unsupported_format``), so the ``rm --keep-files`` hint may only
    promise ``add`` when each kept file carries an allowed extension (#2748:
    a pulled model's ``.onnx``/``.bin`` files are not addable by default).
    An unreadable config falls back to the schema defaults, which are the
    extensions the add path itself compares against when no config loads.
    """
    try:
        from hal0.config.loader import load_hal0_config

        allowed = {e.lower() for e in load_hal0_config().models.file_extensions}
    except Exception:
        from hal0.config.schema import ModelsConfig

        allowed = {e.lower() for e in ModelsConfig().file_extensions}
    return all(Path(p).suffix.lower() in allowed for p in tombstoned)


def _is_curated(model_id: str) -> bool:
    """Whether the pull resolver can find this id in the curated catalogue.

    A deleted non-curated model loses the registry row — and with it the
    Hugging Face coordinates a bare ``model pull <id>`` would need — so
    only a curated id stays resolvable after ``rm`` (#2748). When the
    lookup itself fails, ``False`` is the safe answer: it avoids promising
    a pull the resolver may not be able to satisfy.
    """
    try:
        from hal0.registry.curated import get_curated

        return get_curated(model_id) is not None
    except Exception:
        return False


@app.command("rm")
def model_rm(
    ref: str = typer.Argument(..., help="Model ref to remove"),
    force: bool = typer.Option(False, "--force", "-f", help="Skip the confirmation prompt."),
    keep_files: bool = typer.Option(
        False,
        "--keep-files",
        help=(
            "Remove only the registry entry; leave the files on disk and hide "
            "them from future scans."
        ),
    ),
) -> None:
    """Remove a model and, unless --keep-files is given, its files on disk.

    Calls ``DELETE /api/models/<ref>?delete_files=…`` — the same path the
    dashboard's Delete dialog uses (ADR-0026). Files outside the scan/store
    roots, files another model uses, and directories are never removed; the
    command lists what it kept and why.
    """
    url = _api_base()
    if _api_unreachable(url):
        raise typer.Exit(1)
    if not force:
        what = "from the registry (files stay on disk)" if keep_files else "and its files on disk"
        typer.confirm(f"Remove model {ref!r} {what}?", abort=True)
    try:
        result = api_delete(
            f"/api/models/{ref}",
            params={"delete_files": "false" if keep_files else "true"},
            # The server may wait up to PULL_CANCEL_WAIT_S (30 s,
            # hal0.services.models_service) for an active pull to stop
            # before it deletes; leave room for that plus the file cleanup.
            timeout=_RM_TIMEOUT_S,
        )
    except CliApiError as exc:
        die(str(exc))
        return
    result = result if isinstance(result, dict) else {}
    console.print(f"Removed model [bold]{ref}[/bold].")
    removed = result.get("files_removed") or []
    if removed:
        console.print(
            f"  deleted {len(removed)} file(s), freed {_fmt_size(result.get('bytes_freed'))}"
        )
    for kept in result.get("files_kept") or []:
        console.print(
            f"  [yellow]kept[/yellow] {kept.get('path')} [dim]({kept.get('reason')})[/dim]"
        )
    for warning in result.get("warnings") or []:
        console.print(f"  [yellow]warning:[/yellow] {warning}")
    tombstoned = result.get("tombstoned") or []
    if tombstoned:
        if _add_would_accept(tombstoned):
            console.print(
                "  [dim]Kept files are hidden from future scans; `hal0 model add <path>` brings one back.[/dim]"
            )
        elif _is_curated(ref):
            console.print(
                f"  [dim]Kept files are hidden from future scans; `hal0 model add` refuses their "
                f"extension(s), so `hal0 model pull {ref}` is the way back.[/dim]"
            )
        else:
            console.print(
                "  [dim]Kept files are hidden from future scans; `hal0 model add` refuses their "
                "extension(s).[/dim]"
            )


@app.command("show")
def model_show(
    ref: str = typer.Argument(..., help="Model ref to inspect"),
    json_out: bool = typer.Option(
        False,
        "--json",
        help="Emit the raw model metadata JSON for CI/pipe use (no Rich table).",
    ),
) -> None:
    """Show a model's metadata."""
    url = _api_base()
    if _api_unreachable(url):
        raise typer.Exit(1)
    try:
        m = api_get(f"/api/models/{ref}")
    except CliApiError as exc:
        die(str(exc))
        return
    if json_out:
        typer.echo(jsonlib.dumps(m, indent=2))
        return
    table = Table(show_header=False, title=m.get("id", ref))
    for k, v in m.items():
        table.add_row(k, str(v))
    console.print(table)


def _left_line(left: dict[str, Any]) -> str:
    """One row a store repair left, and what the operator can do about it (#4206)."""
    mid, cand, reason = left.get("id"), left.get("candidate"), left.get("reason")
    if reason in ("not_in_the_store", "not_a_file"):
        return (
            f"  [yellow]?[/yellow] {mid} [dim]its file is gone from the old store, and the "
            f"store has no file at {cand} ({reason}). Put the file there and scan again, "
            f"point the model at it with PUT /api/models/{mid}, or remove it with "
            f"hal0 model rm {mid}.[/dim]"
        )
    if left.get("held_by"):
        holder = left["held_by"]
        return (
            f"  [yellow]?[/yellow] {mid} [dim]its file is gone; it may be {cand} ({reason}, "
            f"held by {holder}). If so, point {mid} at it with PUT /api/models/{mid}, then "
            f"run hal0 model rm {holder} --keep-files.[/dim]"
        )
    return (
        f"  [yellow]?[/yellow] {mid} [dim]its file is gone; it may be {cand} ({reason}). "
        f"If so, re-point it: PUT /api/models/{mid} with that path, or hal0 model repoint "
        f"--from <the old store>.[/dim]"
    )


@app.command("scan")
def model_scan() -> None:
    """Walk the configured model roots + store and register new files.

    Use after hand-placing GGUF/safetensors files (or mounting a drive of
    them) so they show up in ``hal0 model list`` without an api restart.
    """
    url = _api_base()
    if _api_unreachable(url):
        raise typer.Exit(1)
    try:
        from hal0.cli._shared import api_post

        result = api_post("/api/models/scan")
    except CliApiError as exc:
        die(str(exc))
        return
    added = result.get("added", []) or []
    # scan_and_register() (and the /api/models/scan route wrapping it) returns
    # "skipped" as a *list* of skipped entries, matching "added" — not a
    # count. Printing it raw rendered "4 added, [] skipped" (#1796); take the
    # length like the boot-time auto-scan log line already does.
    skipped_raw = result.get("skipped", []) or []
    skipped = len(skipped_raw) if isinstance(skipped_raw, list) else skipped_raw
    roots = result.get("scanned_roots", []) or []
    console.print(f"Scanned: {', '.join(roots) or '—'}")
    for mid in added:
        console.print(f"  [green]+[/green] {mid}")
    # Rows whose file had moved with the store, re-pointed at it, and the ones
    # a scan found a likely file for but would not re-point by itself (#4206).
    relinked = result.get("relinked", []) or []
    for moved in relinked:
        console.print(
            f"  [green]~[/green] {moved.get('id')} [dim]re-pointed: {moved.get('from')} "
            f"→ {moved.get('to')}[/dim]"
        )
    for left in result.get("relink_refused", []) or []:
        console.print(_left_line(left))
    # Auto-scan rows whose path is now under a skipped dir (e.g. ComfyUI
    # custom_nodes/) are removed at scan time; say so, never silently.
    reconciled = result.get("reconciled", []) or []
    for mid in reconciled:
        console.print(f"  [red]-[/red] {mid} [dim](under a skipped directory)[/dim]")
    console.print(f"[bold]{len(added)}[/bold] added, {skipped} skipped.")
    if reconciled:
        console.print(f"[bold]{len(reconciled)}[/bold] removed (under a skipped directory).")
    if not added and not relinked:
        console.print(
            "[dim]Nothing new. If your files live elsewhere, check the scanned "
            "roots above against the actual directory — `hal0 model store` shows "
            "and moves the store path; `hal0 model add <path>` registers a single "
            "file from anywhere.[/dim]"
        )


@app.command("add")
def model_add(
    path: str = typer.Argument(..., help="Absolute path to a model file (.gguf/.safetensors/.hgn)"),
    model_id: str = typer.Option("", "--id", help="Explicit registry id (default: derived)"),
    name: str = typer.Option("", "--name", help="Display name."),
    license_id: str = typer.Option(
        "", "--license", help="SPDX license id (optional; default: 'unknown')."
    ),
    overwrite: bool = typer.Option(False, "--overwrite", help="Replace an existing entry."),
    draft: str = typer.Option(
        "",
        "--draft",
        help="Absolute path to a speculative-decoding drafter GGUF to pair with this model.",
    ),
) -> None:
    """Register an already-downloaded model file — capabilities auto-detected.

    Reads the file header to derive id, capabilities and backends; the
    file stays where it is (no copy). When the header doesn't carry enough
    signal (e.g. no ``pooling_type``), capabilities fall back to a filename
    guess — watch for the confidence/warning line this command prints, and
    fix a wrong guess with ``PUT /api/models/<id>``
    (``{"capabilities": [...]}``). Folds in the explicit-metadata flags
    (``--id``, ``--name``, ``--license``), so one command covers both
    cases.
    """
    url = _api_base()
    if _api_unreachable(url):
        raise typer.Exit(1)
    payload: dict[str, object] = {"path": path, "overwrite": overwrite}
    if model_id:
        payload["id"] = model_id
    if name:
        payload["name"] = name
    if draft:
        payload["draft"] = draft
    try:
        from hal0.cli._shared import api_post

        m = api_post("/api/models/add-from-path", json=payload)
    except CliApiError as exc:
        die(str(exc))
        return
    mid = m.get("id", model_id or "?")
    if license_id:
        try:
            m = api_put(f"/api/models/{mid}", json={"license": license_id})
        except CliApiError as exc:
            die(f"registered {mid}, but setting --license failed: {exc}")
            return
    console.print(f"Registered [bold]{mid}[/bold] → {m.get('path', path)}")
    caps = ", ".join(m.get("capabilities", []) or []) or "—"
    console.print(f"  capabilities: {caps}")
    if m.get("draft"):
        console.print(f"  drafter: {m['draft']} ({m.get('draft_kind') or '?'})")
    # #1838: detect() may have guessed capabilities/backends from the
    # filename alone (confidence != "high") or failed to read a valid GGUF
    # header at all — both cases used to print the same confident success
    # line as a header-derived "high" hit, which reads like a fact when
    # it's a guess.
    meta = m.get("metadata") or {}
    confidence = meta.get("detection_confidence")
    warning = meta.get("detection_warning")
    if warning:
        console.print(f"  [yellow]warning:[/yellow] {warning}")
    elif confidence and confidence != "high":
        # #1838 (codex review): a medium result can come from a filename
        # guess OR from a header signal (attention.causal=False) that
        # contradicts the "chat" default — don't claim it's always the
        # filename, just that it's not a confident header read.
        console.print(
            f"  [yellow]confidence: {confidence}[/yellow] "
            "(capabilities/backends could not be reliably read from the file header)"
        )
    console.print(
        f"[dim]Next: hal0 model run {mid}   (or: hal0 slot edit <slot> --model {mid})[/dim]"
    )


@app.command("set")
def model_set(
    ref: str = typer.Argument(..., help="Model id"),
    draft: str = typer.Option(
        "",
        "--draft",
        help="Absolute path to a drafter GGUF to pair, or 'none' to unpair (the file is kept).",
    ),
) -> None:
    """Change a registered model's facts. Today: pair or unpair a drafter.

    ``--draft <path>`` runs the same fit check as a pull or a scan and
    refuses a drafter that does not fit; ``--draft none`` clears the pairing
    and keeps the file.
    """
    if not draft:
        die("nothing to set — pass --draft <path|none>.")
        return
    url = _api_base()
    if _api_unreachable(url):
        raise typer.Exit(1)
    unpair = draft.lower() == "none"
    try:
        m = api_put(f"/api/models/{ref}", json={"draft": None if unpair else draft})
    except CliApiError as exc:
        die(str(exc))
        return
    if unpair:
        console.print(f"Unpaired the drafter from [bold]{ref}[/bold] (file kept).")
    else:
        console.print(
            f"Paired [bold]{ref}[/bold] with drafter {m.get('draft', draft)} "
            f"({m.get('draft_kind') or '?'})."
        )


#: How long ``hal0 model store <path>`` waits for the API to answer. The API
#: answers once the files have moved and the setting has switched, and a move
#: to another filesystem copies every model (#3987). Past this, the command
#: says the change is still running rather than that it failed.
_STORE_CHANGE_WAIT_S = 1800.0


def _print_store_change(state: dict[str, Any]) -> None:
    """Print the store change running now, or how the last one ended (#3987)."""
    running = state.get("running_change")
    if running:
        console.print(
            f"[yellow]change running:[/yellow] {running.get('source') or '?'} → "
            f"{running.get('target') or '?'}"
        )
        return
    last = state.get("last_change")
    if not last:
        return
    outcome = last.get("state", "?")
    colour = {"completed": "green", "partial": "yellow"}.get(outcome, "red")
    console.print(
        f"last change: [{colour}]{outcome}[/{colour}] {last.get('source') or '?'} → "
        f"{last.get('target') or '?'}"
    )
    if last.get("error"):
        console.print(f"  {last['error']}")
    for failed in (last.get("migration") or {}).get("failed", []) or []:
        console.print(
            f"  [yellow]not moved:[/yellow] {failed.get('name')} ({failed.get('reason')})"
        )
    _print_flm_store(last.get("flm_store"))


#: How a left-alone FLM store is explained (#4174).
_FLM_LEFT = {
    "outside_the_store": "it is outside the model store",
    "environment": "HAL0_FLM_MODELS_DIR names it",
    "not_moved": "its folder stayed in the old store",
}


def _print_flm_store(flm: dict[str, Any] | None) -> None:
    """What a store change did with the FLM (NPU) store (#4174); nothing when it was not in it."""
    if not isinstance(flm, dict) or flm.get("state") in ("not_in_store", "unchanged"):
        return
    if flm.get("state") in ("moving", "not_switched"):
        # A change that ended before its switch; the folder may already have moved.
        console.print(
            f"  [yellow]FLM store not switched:[/yellow] {flm.get('from')} → {flm.get('to')}; "
            "run the same move again to finish it"
        )
        return
    if flm.get("state") == "moved":
        console.print(f"  FLM store moved: {flm.get('from')} → {flm.get('to')}")
        link = flm.get("link") or {}
        if link.get("link") in ("left", "failed"):
            console.print(
                f"  [yellow]flm's cache link was not moved:[/yellow] "
                f"{link.get('reason') or link.get('error')}"
            )
        elif link.get("link") == "points_elsewhere":
            console.print(f"  [dim]flm's cache link points at {link.get('target')}; left.[/dim]")
    else:
        why = _FLM_LEFT.get(str(flm.get("reason")), str(flm.get("reason") or ""))
        console.print(f"  FLM store left at {flm.get('from')} ({why})")
    if flm.get("warning"):
        console.print(f"  [yellow]{flm['warning']}[/yellow]")


@app.command("store")
def model_store(
    path: str | None = typer.Argument(
        None, help="New store directory (omit to show the current state)"
    ),
    migrate: bool = typer.Option(
        False, "--migrate", help="Move existing model files into the new store."
    ),
) -> None:
    """Show or change the model store — the ONE directory hal0 pulls to,
    scans, and bind-mounts into slot containers.

    A mismatch here is the classic "the file exists but the slot says No
    such file or directory" failure: weights on one path, registry/slot
    pointing at another.
    """
    url = _api_base()
    if _api_unreachable(url):
        raise typer.Exit(1)
    from hal0.cli._shared import api_post

    if path is None:
        try:
            state = api_get("/api/settings/models/store")
        except CliApiError as exc:
            die(str(exc))
            return
        eff = state.get("effective", "?")
        if state.get("fallback_active"):
            console.print(
                f"store: [yellow]unset[/yellow] → effective [bold]{eff}[/bold] (fallback)"
            )
        else:
            console.print(f"store: [bold]{eff}[/bold]")
        for s in state.get("suggestions", []) or []:
            console.print(f"  [dim]candidate:[/dim] {s.get('path')}  {s.get('note', '')}")
        _print_store_change(state)
        return

    if migrate:
        console.print(
            "[dim]Moving the files can take a while when the new store is on another "
            "filesystem. Ctrl-C stops the wait, not the move.[/dim]"
        )
    still_running = (
        "The change carries on in hal0-api: [bold]hal0 model store[/bold] shows it while "
        "it runs, and how it ended."
    )
    try:
        result = api_post(
            "/api/settings/models/store",
            json={"path": path, "migrate": migrate},
            timeout=_STORE_CHANGE_WAIT_S,
        )
    except CliApiTimeout:
        console.print(
            f"[yellow]hal0-api did not answer within {_STORE_CHANGE_WAIT_S / 60:g} minutes.[/yellow] "
            + still_running
        )
        raise typer.Exit(1) from None
    except KeyboardInterrupt:
        console.print("[yellow]Stopped waiting.[/yellow] " + still_running)
        raise typer.Exit(130) from None
    except CliApiError as exc:
        die(str(exc))
        return
    if result.get("status") == "needs_migration":
        plan = result.get("plan", {})
        console.print(
            f"[yellow]Files exist at the current store.[/yellow] "
            f"Re-run with [bold]--migrate[/bold] to move them "
            f"({len(plan.get('files', []) or [])} file(s))."
        )
        raise typer.Exit(1)
    console.print(f"[green]Store set →[/green] [bold]{path}[/bold]")
    mig = result.get("migration")
    if mig:
        console.print(
            f"  moved {len(mig.get('moved', []))} file(s), {len(mig.get('failed', []))} failed"
        )
        if result.get("status") == "partial":
            console.print(f"  [yellow]These stay in the old store, {mig.get('source')}:[/yellow]")
            for failed in mig.get("failed", []) or []:
                console.print(f"    {failed.get('name')} ({failed.get('reason')})")
    _print_flm_store(result.get("flm_store"))
    scan = result.get("scan") or {}
    added = scan.get("added", []) or []
    if added:
        console.print(f"  registered {len(added)} model(s) found at the new path:")
        for mid in added:
            console.print(f"    [green]+[/green] {mid}")
    console.print("[dim]Running slots pick up the new mount on their next restart.[/dim]")


@app.command("repoint")
def model_repoint(
    from_store: str = typer.Option(
        ..., "--from", help="The model store the setting named before (absolute path)."
    ),
    apply: bool = typer.Option(
        False, "--apply", help="Re-point the models; without it, only show what would change."
    ),
) -> None:
    """Re-point the models that lived under a former model store (#4206).

    For a box whose store was moved before hal0 re-pointed models itself:
    each model under the old store whose file is gone is pointed at the same
    place in the current store, when that file is there with the size on
    record and nothing else points at it. Shows what it would do unless
    ``--apply`` is given.
    """
    url = _api_base()
    if _api_unreachable(url):
        raise typer.Exit(1)
    from hal0.cli._shared import api_post

    try:
        result = api_post(
            "/api/models/repoint",
            json={"from": from_store, "apply": apply},
            timeout=_RM_TIMEOUT_S,
        )
    except CliApiError as exc:
        die(str(exc))
        return
    moved = result.get("repointed" if apply else "would_repoint", []) or []
    verb = "re-pointed" if apply else "would re-point"
    for entry in moved:
        console.print(
            f"  [green]~[/green] {entry.get('id')} [dim]{verb}: {entry.get('from')} "
            f"→ {entry.get('to')}[/dim]"
        )
    for left in result.get("refused", []) or []:
        console.print(_left_line(left))
    if not moved:
        console.print(f"Nothing to re-point under {from_store}.")
    elif not apply:
        console.print(
            f"[bold]{len(moved)}[/bold] model(s) would be re-pointed. "
            "Run again with [bold]--apply[/bold] to do it."
        )
    else:
        console.print(f"[bold]{len(moved)}[/bold] model(s) re-pointed.")


def _is_flm_slot(row: Any) -> bool:
    """True for a slot row that runs FLM, the NPU engine.

    Read off ``declared_backend``, or an ``flm`` provider or profile. The xdna
    runner (``declared_backend = "npu"``) is not FLM: it serves plain GGUFs.
    """
    if row.get("declared_backend") == "flm":
        return True
    kinds = [str(row.get(key) or "").lower() for key in ("provider", "profile")]
    return any(kind == "flm" or kind.startswith("flm-") for kind in kinds)


def _is_general_llm_slot(row: Any) -> bool:
    """True for a local llama-server LLM slot that is a general chat target.

    Excluded even though they are ``type = "llm"``: NPU rows (the FLM slot and
    the xdna runner, see :func:`_is_flm_slot`), which do not serve a GGUF loaded
    by ``model run``; and the ``memory`` role slot (ADR-0053), whose bound model
    is Hindsight's extraction model.
    A row without a ``type`` predates the field and counts as LLM.
    """
    if not (isinstance(row, dict) and row.get("name")):
        return False
    if row.get("type", "llm") != "llm" or row.get("kind", "local") != "local":
        return False
    if row.get("declared_backend") == "npu" or _is_flm_slot(row):
        return False
    return not (row["name"] == "memory" or row.get("profile") == "memory")


def _is_flm_chat_slot(row: Any) -> bool:
    """True for a local FLM slot that serves chat (not its stt/embed shadows)."""
    if not (isinstance(row, dict) and row.get("name")):
        return False
    if row.get("type", "llm") != "llm" or row.get("kind", "local") != "local":
        return False
    return _is_flm_slot(row)


def _default_run_slot(rows: list[Any], *, flm: bool = False) -> str | None:
    """Pick the slot ``model run`` loads into when ``--slot`` is not given.

    Only general LLM slots qualify (see :func:`_is_general_llm_slot`), or only
    FLM chat slots for an FLM model (``flm=True``): neither engine can load the
    other's models. Prefer the first one with no model bound, so a run does not
    evict a working slot; otherwise ``agent``, else the first such slot.
    ``None`` when there is none.
    """
    fits = _is_flm_chat_slot if flm else _is_general_llm_slot
    llm = [r for r in rows if fits(r)]
    for r in llm:
        if not (r.get("model_default") or r.get("model_id")):
            return str(r["name"])
    for r in llm:
        if r["name"] == "agent":
            return "agent"
    return str(llm[0]["name"]) if llm else None


@app.command("run")
def model_run(
    ref: str = typer.Argument(..., help="Model ref (registered id or curated alias)"),
    slot: str = typer.Option(
        "",
        "--slot",
        "-s",
        help=(
            "Slot to run on (default: the first LLM slot with no model bound, else agent; "
            "for an FLM model, the FLM slot)"
        ),
    ),
    timeout_s: int = typer.Option(
        # The default clears the server's own worst case for a load; a smaller
        # explicit value is honoured end to end, including by the blocking POST
        # below (#1832).
        int(slot_lifecycle_timeout_s(loads=1, unloads=0)) + 1,
        "--timeout",
        help="Seconds to wait for the slot to become ready.",
    ),
) -> None:
    """Get a model serving: pull if needed, assign to a slot, load, wait ready.

    An unregistered ref is pulled first (curated alias or known HF coordinates).
    The one-command first-run path::

        hal0 model run qwen3-4b      # pulls if needed, then loads
        hal0 model add /path/to.gguf # or register a local file first
    """
    import time

    url = _api_base()
    if _api_unreachable(url):
        raise typer.Exit(1)
    from hal0.cli._shared import api_post
    from hal0.services.models_service import flm_dispatch_type

    # 1. Model must exist (registered local file or an installed FLM tag);
    # when it is not registered, try to pull it (curated alias / HF-known ref).
    try:
        api_get(f"/api/models/{ref}")
    except CliApiError as get_exc:
        if get_exc.status != 404:
            die(f"could not look up model {ref!r}: {get_exc}")
            return
        console.print(f"[dim]{ref!r} is not registered; pulling it first.[/dim]")
        try:
            start = api_post(f"/api/models/{ref}/pull")
        except CliApiError as exc:
            die(
                f"model {ref!r} is not registered and could not be pulled ({exc}). "
                f"Pull it explicitly (hal0 model pull {ref}), "
                f"register a local file (hal0 model add /path/to/file.gguf), "
                f"or rescan (hal0 model scan)."
            )
            return
        console.print(
            f"Starting pull for [bold]{ref}[/bold] "
            f"({start.get('hf_repo', '?')}/{start.get('hf_file', '?')})…"
        )
        _poll_pull_progress(ref)

    # 2. Resolve the target slot.
    target = slot
    if not target:
        try:
            # Read after the pull above, which may have just registered it.
            model = api_get(f"/api/models/{ref}")
            slots = api_get("/api/slots")
        except CliApiError as exc:
            die(str(exc))
            return
        rows = slots.get("slots", slots) if isinstance(slots, dict) else slots
        if not [r for r in rows if isinstance(r, dict) and r.get("name")]:
            die(
                "no slots configured — create one first: "
                "hal0 slot create chat  (then re-run this command)"
            )
            return
        is_flm = model.get("provider_effective") == "flm"
        if is_flm and flm_dispatch_type(model.get("capabilities")) != "llm":
            die(f"{ref!r} is an FLM (NPU) model that does not chat — pass --slot <name>")
            return
        picked = _default_run_slot(rows, flm=is_flm)
        if picked is None and is_flm:
            die(f"{ref!r} is an FLM (NPU) model and there is no FLM slot — pass --slot <name>")
            return
        if picked is None:
            die(
                "no general LLM slot to run on — pass --slot <name>, or create one: hal0 slot create chat"
            )
            return
        target = picked
        console.print(f"[dim]No --slot given; using slot [bold]{target}[/bold].[/dim]")

    # 3. Load with the model assigned.
    #
    # /api/slots/{name}/load blocks until the slot converges (#1832), so this
    # POST needs the derived lifecycle budget: at api_post's generic 10s
    # default the CLI died with a misleading "check compatibility" hint on a
    # load that had in fact succeeded, and control never reached the readiness
    # poll below that --timeout advertises. --timeout is the operator's whole
    # wait budget, so the deadline starts HERE, before the POST, and both
    # phases draw on it: `--timeout 30` must give up ~30s from now, not spend
    # 30s in the POST and then a fresh 30s in the poll.
    deadline = time.monotonic() + max(timeout_s, 1)
    load_budget = min(slot_lifecycle_timeout_s(loads=1, unloads=0), float(max(timeout_s, 1)))
    try:
        api_post(
            f"/api/slots/{target}/load",
            json={"model_id": ref},
            timeout=load_budget,
        )
    except CliApiError as exc:
        # The API's error is one line however it is worded; only hal0's own
        # hint goes on a line of its own (#4279).
        die(
            f"{plain_text(str(exc), keep_newlines=False)}\n"
            f"Check compatibility with: hal0 slot show {target}",
            multiline=True,
        )
        return

    # 4. Poll until ready (or failed/timeout) — on the deadline opened above,
    # whose remaining budget the load has already been drawing down.
    state = "unknown"
    while time.monotonic() < deadline:
        try:
            snap = api_get(f"/api/slots/{target}")
        except CliApiError as exc:
            die(str(exc))
            return
        state = str(snap.get("status") or snap.get("state") or "unknown")
        if state.lower() in ("ready", "running", "loaded"):
            port = snap.get("port")
            console.print(f"[green]Ready.[/green] {ref} serving on slot [bold]{target}[/bold]")
            if port:
                console.print(
                    f"  Try it: curl -s http://127.0.0.1:{port}/v1/chat/completions "
                    f'-H "Content-Type: application/json" '
                    f'-d \'{{"model":"{ref}","messages":[{{"role":"user","content":"hi"}}]}}\''
                )
            return
        if state.lower() in ("failed", "error", "dead"):
            die(f"slot {target} entered state {state!r} — inspect with: hal0 slot logs {target}")
            return
        console.print(f"  [dim]{state}…[/dim]", end="\r")
        time.sleep(2.0)
    die(f"timed out after {timeout_s}s waiting for slot {target} (last state: {state})")
