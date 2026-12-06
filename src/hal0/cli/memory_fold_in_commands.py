"""``hal0 memory migrate fold-in`` — fold the old banks into the two banks (ADR-0058 7a).

Like ``hal0 memory embedder switch``, not a thin client of hal0-api: it runs
in this process, on the box, as root for ``--apply`` and ``--resume``, and
talks to the engine directly. The work is :mod:`hal0.memory.fold_in`; this
module parses the flags and prints.

A dry run by default: it reads every bank and says what folding it would do,
and writes nothing. ``--status`` reads only the files on disk. Nothing here
asks a question, so every path can be driven from a script.
"""

from __future__ import annotations

import asyncio
import contextlib
import json as jsonlib
import os
import signal
from collections.abc import Awaitable, Callable
from typing import Any

import typer
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from hal0.memory.engine_maintenance import COUNT_KEYS
from hal0.memory.fold_in import (
    FoldIn,
    FoldInError,
    FoldInRefused,
    interrupted_fold_in,
)
from hal0.memory.write_gate import read_gate

console = Console()
# Progress goes to stderr so --json's stdout stays one JSON document.
_progress = Console(stderr=True)

_COMMAND = "hal0 memory migrate fold-in"

#: The exit code of a run that folded what it could and did not cut over.
INCOMPLETE_EXIT = 3

#: Live-verification aid, not an operator feature: the process kills itself
#: when the run reaches the named point (``hal0.memory.fold_in.HOOK_POINTS``),
#: and only while ``HAL0_TEST_HOOKS=1`` is set as well.
KILL_AT_ENV = "HAL0_FOLD_IN_KILL_AT"
TEST_HOOKS_ENV = "HAL0_TEST_HOOKS"


def _client() -> Any:
    from hal0.memory.hindsight_client import HindsightRestClient

    return HindsightRestClient.from_env()


def _kill_hook() -> Callable[[str], None] | None:
    point = os.environ.get(KILL_AT_ENV)
    if not point or os.environ.get(TEST_HOOKS_ENV) != "1":
        return None

    def hook(reached: str) -> None:
        if reached == point:
            _progress.print(f"[red]{KILL_AT_ENV}={_clean(point)}: killing this process[/red]")
            os.kill(os.getpid(), signal.SIGKILL)

    return hook


def _pairs(values: list[str], flag: str) -> dict[str, str]:
    """``KEY=VALUE`` options as a dict; a malformed one is a usage error."""
    out: dict[str, str] = {}
    for raw in values:
        key, sep, value = raw.partition("=")
        if not sep or not key.strip() or not value.strip():
            _progress.print(f"[red]error:[/red] {flag} takes KEY=VALUE, not {_clean(raw)!r}")
            raise typer.Exit(2)
        out[key.strip()] = value.strip()
    return out


def _drive(work: Callable[[FoldIn], Awaitable[Any] | Any], **kwargs: Any) -> Any:
    """Run ``work`` on a fresh event loop; SIGTERM stops it like Ctrl-C."""

    async def main() -> Any:
        client = _client()
        task = asyncio.current_task()
        loop = asyncio.get_running_loop()
        if task is not None:
            with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
                loop.add_signal_handler(signal.SIGTERM, task.cancel)
        try:
            result = work(FoldIn(client, hook=_kill_hook(), **kwargs))
            return await result if asyncio.iscoroutine(result) else result
        finally:
            with contextlib.suppress(Exception):
                await client.aclose()

    return asyncio.run(main())


def _bank_table(title: str, rows: list[dict[str, Any]]) -> Table:
    t = Table(title=title)
    # Names and numbers never wrap mid-word: a bank id cut to "codi…" is not one.
    t.add_column("bank", no_wrap=True)
    t.add_column("class", no_wrap=True)
    for key in COUNT_KEYS:
        t.add_column(key.replace("_", " "), justify="right", no_wrap=True)
    t.add_column("private facts", justify="right", no_wrap=True)
    t.add_column("owner-less", justify="right", no_wrap=True)
    t.add_column("action", no_wrap=True)
    for row in rows:
        counts = row.get("counts") or {}
        fold = row.get("fold") or {}
        t.add_row(
            _clean(str(row.get("bank"))),
            _clean(str(row.get("class"))),
            *(_clean(counts.get(k, "")) for k in COUNT_KEYS),
            _clean(fold.get("private_facts", "")),
            _clean(fold.get("ownerless_facts", "")),
            _clean(str(row.get("action"))),
        )
    return t


def _bank_lines(rows: list[dict[str, Any]]) -> list[str]:
    """The bank table as one line per bank, for a console too narrow for the table."""
    lines: list[str] = []
    for row in rows:
        counts = row.get("counts") or {}
        fold = row.get("fold") or {}
        numbers = [
            _clean(f"{counts[k]} {k.replace('_', ' ')}")
            for k in COUNT_KEYS
            if counts.get(k) is not None
        ]
        for key, label in (
            ("private_facts", "private facts"),
            ("ownerless_facts", "owner-less"),
        ):
            if fold.get(key) is not None:
                numbers.append(_clean(f"{fold[key]} {label}"))
        lines.append(
            f"[bold]{_clean(str(row.get('bank')))}[/bold] ({_clean(str(row.get('class')))}) "
            f"{_clean(str(row.get('action')))}"
            + (f": {_clean(', '.join(numbers))}" if numbers else "")
        )
    return lines


def _table_fits(table: Table, width: int) -> bool:
    """True when every cell fits whole and every header wraps only between words.

    Rich would squeeze a table this wide into any console, cutting names to
    an ellipsis, so the width is worked out here: each column's widest cell
    or longest header word, plus its padding and rule.
    """
    from rich.text import Text

    needed = 1
    for column in table.columns:
        words = str(column.header).split() or [""]
        cells = [Text.from_markup(str(c)).cell_len for c in column.cells]
        needed += max([len(w) for w in words] + cells) + 3
    return needed <= width


def _print_banks(title: str, rows: list[dict[str, Any]]) -> None:
    """The bank table when it fits the console, else one line per bank; then each reason."""
    table = _bank_table(title, rows)
    if _table_fits(table, console.width):
        console.print(table)
    else:
        console.print(f"[bold]{_clean(title)}[/bold]")
        for line in _bank_lines(rows):
            console.print(line)
    for line in _action_lines(rows):
        console.print(line)


def _action_lines(rows: list[dict[str, Any]]) -> list[str]:
    """Why each bank gets its action, one line per bank, printed under the bank table.

    Kept out of the table: at 80 columns (a pipe, ``ssh`` without a tty) ten
    columns leave the last one a few characters wide, and a reason squashed
    into it cannot be read. Rich wraps each line to the console instead.
    """
    return [
        f"{_clean(str(row.get('bank')))}: {_clean(str(row.get('action')))}: "
        f"{_clean(str(row['reason']))}"
        for row in rows
        if row.get("reason")
    ]


def _owner_table(rows: list[dict[str, Any]]) -> Table | None:
    t = Table(title="who the folded facts are filed under")
    for col in ("bank", "wrote it", "owner", "how", "side", "facts"):
        t.add_column(col, justify="right" if col == "facts" else "left")
    any_row = False
    for row in rows:
        for candidate, info in sorted(((row.get("fold") or {}).get("owners") or {}).items()):
            any_row = True
            t.add_row(
                _clean(str(row.get("bank"))),
                _clean(candidate),
                _clean(str(info.get("owner"))),
                _clean(str(info.get("source"))),
                _clean(str(info.get("part"))),
                _clean(info.get("facts")),
            )
    return t if any_row else None


def _project_table(rows: list[dict[str, Any]]) -> Table | None:
    t = Table(title="projects the folded facts are tagged with")
    t.add_column("bank")
    t.add_column("project")
    t.add_column("facts", justify="right")
    any_row = False
    for row in rows:
        for slug, n in sorted(((row.get("fold") or {}).get("projects") or {}).items()):
            any_row = True
            t.add_row(_clean(str(row.get("bank"))), _clean(slug), _clean(n))
    return t if any_row else None


def _bank_notes(rows: list[dict[str, Any]]) -> list[str]:
    """What the dry run found per bank that the tables do not show."""
    lines: list[str] = []
    for row in rows:
        fold = row.get("fold") or {}
        bank = _clean(str(row.get("bank")))
        models = fold.get("mental_models") or {}
        if models.get("private"):
            lines.append(
                f"{bank}: {_clean(models['private'])} mental model(s) go to the private bank, readable "
                f"by {_clean(str(row.get('agent') or 'their agent'))} alone"
            )
        if models.get("dropped_private"):
            lines.append(
                f"[yellow]{bank}: {_clean(models['dropped_private'])} mental model(s) are not carried "
                "(a model behind a private bank's knowledge page, or one tagged "
                "visibility:private outside a private bank)[/yellow]"
            )
        if fold.get("unreadable_shared_facts"):
            lines.append(
                f"[yellow]{bank}: {_clean(fold['unreadable_shared_facts'])} shared fact(s) will be "
                "readable by no agent: they have no project (project:unresolved) and their "
                "owner is a reserved pseudo-owner no client holds. Name the harness's client with "
                "--owner HARNESS=CLIENT to give them a reader[/yellow]"
            )
        pages = fold.get("knowledge_pages") or {}
        rebuilt = int(pages.get("content_cleared_tag_project") or 0) + int(
            pages.get("content_cleared_unscoped") or 0
        )
        if rebuilt:
            lines.append(
                f"{bank}: {rebuilt} knowledge page(s) are carried into their project folder "
                "empty and rebuilt under the project scope ("
                f"{int(pages.get('content_cleared_tag_project') or 0)} from a bank whose project "
                f"comes from tags, {int(pages.get('content_cleared_unscoped') or 0)} whose old "
                "trigger read no single project)"
            )
        rebuild = int(fold.get("observations_to_rebuild") or 0)
        if rebuild:
            lines.append(
                f"{bank}: about {rebuild} observation(s) rest on documents already in the target "
                "and are not there; a merge cannot carry them (observations_to_rebuild). "
                "They are rebuilt only when consolidation runs on the target (automatically "
                "only while auto-consolidation is on), and only for the facts the run "
                "requeues; the guide has the manual step"
            )
        pseudo = pages.get("pseudo_owned") or []
        if pseudo:
            shown = ", ".join(_clean(str(n)) for n in pseudo[:10])
            more = f" and {len(pseudo) - 10} more" if len(pseudo) > 10 else ""
            lines.append(
                f"[yellow]{bank}: {len(pseudo)} knowledge page(s) will be filed under a reserved "
                f"pseudo-owner ({shown}{more}). Compat shows them to the project's clients, but "
                "none of them can change them. Name the harness's client with --owner "
                "HARNESS=CLIENT if its plugin uses /api/memory/compat[/yellow]"
            )
        for mixed in fold.get("mixed_owner_documents") or []:
            lines.append(
                f"[red]{bank}: private document {_clean(str(mixed.get('document')))} holds "
                f"facts of {', '.join(_clean(str(o)) for o in mixed.get('owners') or [])}; "
                "the bank will be left[/red]"
            )
        earlier = row.get("earlier") or {}
        if earlier.get("state") == "left":
            lines.append(
                f"{bank}: left by run {_clean(str(earlier.get('run_id')))}: "
                f"{_clean(str(earlier.get('note')))}"
            )
    return lines


def _config_lines(config: dict[str, Any]) -> list[str]:
    """One line per target: the config the run sets on it, each key with the bank it comes from."""
    lines: list[str] = []
    for row in config.values():
        target = _clean(str(row.get("target")))
        updates = row.get("updates") or {}
        sources = row.get("sources") or {}
        if not updates:
            lines.append(f"config for {target}: nothing to set")
            continue
        parts = []
        for key in sorted(updates):
            source = sources.get(key)
            if isinstance(source, dict):
                by: dict[str, list[str]] = {}
                for name, bank in sorted(source.items()):
                    by.setdefault(str(bank), []).append(str(name))
                origin = "; ".join(f"{', '.join(n)} from {b}" for b, n in sorted(by.items()))
                parts.append(f"{_clean(key)} ({_clean(origin)})")
            else:
                parts.append(f"{_clean(key)} from {_clean(str(source))}")
        lines.append(f"config for {target}: " + ", ".join(parts))
    return lines


def _clean(value: Any) -> str:
    """Render an untrusted value as one line, replacing controls and escaping Rich markup."""
    from hal0.cli._shared import plain_text

    return escape(plain_text(str(value), keep_newlines=False))


def _print_plan(plan: dict[str, Any], *, applied: bool) -> None:
    rows = plan.get("banks") or []
    if rows:
        _print_banks("memory · fold-in" + ("" if applied else " (dry run)"), rows)
        for table in (_owner_table(rows), _project_table(rows)):
            if table is not None:
                console.print(table)
    lines: list[str] = _bank_notes(rows)
    layout = plan.get("layout") or {}
    targets = plan.get("targets") or {}
    if layout:
        lines.append(
            f"layout: {_clean(str(layout.get('layout')))}"
            + (
                f" (platform bank {_clean(str(layout.get('platform_bank')))})"
                if layout.get("platform_bank")
                else ""
            )
        )
    if targets:
        lines.append(
            f"into: {_clean(str(targets.get('shared')))} and {_clean(str(targets.get('private')))}"
        )
    lines.extend(_config_lines(plan.get("target_config") or {}))
    owners = plan.get("owners") or {}
    if owners:
        lines.append(
            "owners: " + ", ".join(f"{_clean(k)} → {_clean(v)}" for k, v in sorted(owners.items()))
        )
    if plan.get("estimate_s") is not None:
        lines.append(f"duration: about {max(1, round(plan['estimate_s'] / 60))} min")
    for blocker in plan.get("blocking") or []:
        lines.append(
            f"cutover: [yellow]held back by {_clean(blocker.get('bank'))}[/yellow]: "
            f"{_clean(blocker.get('reason'))}. {_clean(blocker.get('fix'))}"
        )
    if plan.get("pending"):
        lines.append(
            "cutover: [yellow]not in this run[/yellow]. "
            + ", ".join(_clean(str(b)) for b in plan["pending"])
            + " are not part of it, and the store moves to the two banks only once every old "
            "bank is folded"
        )
    elif plan.get("cuts_over") and not plan.get("blocking"):
        lines.append(
            "cutover: when every bank folds, the store moves to the two banks. If any bank is "
            "left, the run folds the rest, returns the box to the old layout with writes open, "
            "and says how to retry"
        )
    lines.append(
        "[bold]while it runs, memory is out of service:[/bold] the engine is moved to a "
        "private port, writes are refused with 503 memory.writes_paused and recall fails "
        "until the run ends. Nothing is deleted: the old banks stay, read-only once the run "
        "has cut over. Banks an earlier run folded are exported and checked again, and only "
        "what the targets are missing is sent. --apply is your consent to that"
    )
    for warning in plan.get("warnings") or []:
        lines.append(f"[yellow]note: {_clean(warning)}[/yellow]")
    refusals = plan.get("refusals") or []
    for refusal in refusals:
        lines.append(f"[red]refused: {_clean(refusal.get('message'))}[/red]")
    if not refusals and not applied:
        lines.append("[dim]Plan only, nothing was changed. Re-run as root with --apply.[/dim]")
    console.print(Panel("\n".join(lines), border_style="red" if refusals else "dim"))


def _print_status(status: dict[str, Any]) -> None:
    lines: list[str] = []
    journal = status.get("journal")
    if journal:
        lines.append(
            f"journal: run {_clean(journal.get('run_id'))}, phase [bold]{_clean(journal.get('phase'))}[/bold], "
            f"started {_clean(journal.get('started_at'))}"
        )
        lines.append(f"read from: {_clean(str(status.get('journal_source')))}")
        lines.append(f"archives: {_clean(str(journal.get('archive_dir')))}")
        for bank in journal.get("banks") or []:
            note = f" — {_clean(str(bank['note']))}" if bank.get("note") else ""
            lines.append(f"  {_clean(str(bank.get('bank')))}: {_clean(bank.get('step'))}{note}")
        if journal.get("error"):
            lines.append(f"[red]stopped on: {_clean(str(journal['error']))}[/red]")
    else:
        lines.append("journal: none")
    if status.get("journal_error"):
        lines.append(f"[red]journal problem: {_clean(str(status['journal_error']))}[/red]")
    gate = status.get("gate")
    lines.append(
        f"[yellow]memory writes are paused[/yellow] since {_clean(gate.get('since'))} "
        f"(reason {_clean(gate.get('reason'))}, run {_clean(gate.get('run_id'))})"
        if gate
        else "memory writes: open"
    )
    lines.append(
        "a fold-in is running now" if status.get("lock_held") else "no fold-in process is running"
    )
    if status.get("private_port") is not None:
        lines.append(
            f"[yellow]the engine is isolated on 127.0.0.1:{_clean(status['private_port'])}[/yellow]"
        )
    for bank, row in sorted((status.get("ledger") or {}).items()):
        if row.get("state") == "left":
            lines.append(
                f"[yellow]left: {_clean(str(bank))}[/yellow] (run {_clean(row.get('run_id'))}) — "
                f"{_clean(str(row.get('note')))}"
            )
        else:
            lines.append(f"folded: {_clean(str(bank))} (run {_clean(row.get('run_id'))})")
    if status.get("ledger_error"):
        lines.append(f"[red]ledger problem: {_clean(str(status['ledger_error']))}[/red]")
    needed = status.get("archives_needed") or []
    if needed:
        lines.append(
            "[bold]keep until the cutover:[/bold] the archive directories of the runs that sent "
            "part of a bank; a later run reads what they sent from them, and refuses a bank "
            "whose record is gone:"
        )
        lines.extend(f"  {_clean(str(d))}" for d in needed)
    lines.append(f"[bold]{_clean(str(status.get('summary')))}[/bold]")
    console.print(Panel("\n".join(lines), title="memory · fold-in · status"))


def _fail(exc: FoldInError, json_out: bool, *, code: int = 1) -> None:
    left = interrupted_fold_in()
    gate = read_gate()
    payload = {
        "status": "failed",
        "error": exc.message,
        "bank": exc.bank,
        "details": exc.details,
        "resume_needed": left is not None,
        "writes_paused": gate is not None,
        "archive_dir": (left or {}).get("archive_dir") or (gate or {}).get("archive_dir"),
    }
    if json_out:
        typer.echo(jsonlib.dumps(payload, indent=2, sort_keys=True, default=str))
    else:
        if left is not None or gate is not None:
            after = (
                f"Memory writes stay paused. `{_COMMAND} --status` shows where the run stands; "
                f"once the cause is fixed, run `{_COMMAND} --resume`."
            )
        else:
            after = (
                "No bank was changed: the engine is back at its normal address and memory "
                "writes are open."
            )
        console.print(Panel(f"[red]{_clean(exc.message)}[/red]\n{after}", border_style="red"))
    raise typer.Exit(code)


def fold_in_cmd(
    apply: bool = typer.Option(
        False,
        "--apply/--dry-run",
        help="Do the fold-in. Default is --dry-run: read every bank and print the plan.",
    ),
    resume: bool = typer.Option(
        False, "--resume", help="Carry an interrupted fold-in on from its journal."
    ),
    status: bool = typer.Option(
        False, "--status", help="Show where a fold-in stands, from the files on disk."
    ),
    clear_gate: bool = typer.Option(
        False,
        "--clear-gate",
        help="Lift a memory-write pause a finished fold-in left behind (it stopped between "
        "retiring its journal and lifting the pause). Root only; refuses while any fold-in "
        "is unfinished.",
    ),
    bank: list[str] = typer.Option(
        [],
        "--bank",
        help="Fold only this bank (repeatable): retries a bank an earlier run left over. "
        "Banks an earlier run folded are re-checked too, and the store moves to the two banks "
        "only once every old bank is folded.",
    ),
    owner: list[str] = typer.Option(
        [],
        "--owner",
        help="HARNESS=CLIENT (repeatable): the bridge client an old coding bank's facts from "
        "HARNESS are filed under.",
    ),
    mapping: list[str] = typer.Option(
        [],
        "--map",
        help="BANK=HARNESS (repeatable): fold a bank the fold-in does not know as a coding "
        "bank written by HARNESS, its project taken from each fact's tags. Kept in the ledger "
        "and reused by later runs; for a bank already folded, a --map other than the one it "
        "was folded with (or any --map, if it was folded without one) is refused.",
    ),
    skip: list[str] = typer.Option(
        [],
        "--skip",
        help="BANK (repeatable): leave a bank the fold-in does not know, or the retired agents "
        "bank, out of the two banks. Without it such a bank holds the cutover back (an excluded "
        "bank only while it is not empty). It stays on the engine and nothing reads it after "
        "the cutover. Kept in the ledger and reused by later runs; refused for a bank an "
        "earlier run folded. A recorded skip for a bank the engine no longer holds is dropped.",
    ),
    forget_skip: list[str] = typer.Option(
        [],
        "--forget-skip",
        help="BANK (repeatable): drop a --skip an earlier run recorded, so the bank is "
        "classified from scratch again. The ledger forgets it when this run ends.",
    ),
    allow_exposed_engine: bool = typer.Option(
        False,
        "--allow-exposed-engine",
        help="Go ahead although the memory engine listens on more than loopback. Remote "
        "clients that write to the engine port directly keep writing the old banks after the "
        "cutover, and nothing reads them: repoint them with `hal0 memory agents install "
        "<harness> --bridge-key-file <file>` first.",
    ),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON instead of tables."),
) -> None:
    """Fold the old memory banks into hal0:shared and hal0:private.

    Moves coding-agent::<repo>, pi-coder, Hal0::Agents, the old platform bank
    and any private__<agent> bank into the two banks, one bank at a time,
    tagging by project and owner and splitting private facts out. A bank
    whose counts do not match afterwards is left as it was and the run goes
    on; the store moves to the two banks only once every bank is folded, and
    a run that leaves one exits 3 with the box still on the old layout.
    Nothing is deleted. Memory is out of service while it runs. Run it on
    the box, as root, for --apply and --resume.
    """
    chosen = [
        n
        for n, on in (("--resume", resume), ("--status", status), ("--clear-gate", clear_gate))
        if on
    ]
    if len(chosen) > 1 or (chosen and apply):
        _progress.print(
            "[red]error:[/red] --apply, --resume, --status and --clear-gate are one at a time"
        )
        raise typer.Exit(2)
    owners = {k.lower(): v for k, v in _pairs(owner, "--owner").items()}
    maps = _pairs(mapping, "--map")
    kwargs = {
        "owners": owners,
        "maps": maps,
        "only": bank,
        "skips": skip,
        "forget_skips": forget_skip,
        "allow_exposed_engine": allow_exposed_engine,
    }

    def say(message: str) -> None:
        _progress.print(f"[dim]{_clean(message)}[/dim]")

    try:
        if status:
            report = _drive(lambda f: f.status(), **kwargs)
            if json_out:
                typer.echo(jsonlib.dumps(report, indent=2, sort_keys=True, default=str))
            else:
                _print_status(report)
            return
        if clear_gate:
            result = _drive(lambda f: f.clear_gate(), progress=say, **kwargs)
        elif resume:
            result = _drive(lambda f: f.resume(), progress=say, **kwargs)
        elif apply:
            result = _drive(lambda f: f.run(), progress=say, **kwargs)
        else:
            plan = _drive(lambda f: f.preflight(), **kwargs)
            if json_out:
                typer.echo(
                    jsonlib.dumps({"applied": False, **plan}, indent=2, sort_keys=True, default=str)
                )
            else:
                _print_plan(plan, applied=False)
            if plan.get("refusals"):
                raise typer.Exit(1)
            return
    except FoldInRefused as exc:
        if json_out:
            typer.echo(
                jsonlib.dumps(
                    {"status": "refused", "error": exc.message, **exc.plan},
                    indent=2,
                    sort_keys=True,
                    default=str,
                )
            )
        elif exc.plan:
            _print_plan(exc.plan, applied=True)
        else:
            console.print(Panel(f"[red]{_clean(exc.message)}[/red]", border_style="red"))
        raise typer.Exit(1) from exc
    except FoldInError as exc:
        _fail(exc, json_out)
        return
    except (KeyboardInterrupt, asyncio.CancelledError):
        _fail(FoldInError("interrupted"), json_out, code=130)
        return
    except typer.Exit:
        raise
    except Exception as exc:
        _fail(FoldInError(f"{type(exc).__name__}: {exc}"), json_out)
        return

    if json_out:
        typer.echo(jsonlib.dumps(result, indent=2, sort_keys=True, default=str))
        if result.get("status") == "incomplete":
            raise typer.Exit(INCOMPLETE_EXIT)
        return
    if result.get("status") == "gate_cleared":
        state = (
            "the store is on the two banks"
            if result.get("cut_over")
            else "the store is on the old layout"
        )
        console.print(
            Panel(
                f"[green]Memory writes are open again.[/green] Run {_clean(str(result.get('run_id')))} "
                f"had finished ({_clean(str(result.get('phase')))}) but stopped before lifting the "
                f"pause; {state}. `{_COMMAND} --status` shows the ledger.",
                border_style="green",
            )
        )
        return
    folded = result.get("folded") or []
    pending = result.get("pending") or []
    targets = result.get("targets") or {}
    incomplete = result.get("status") == "incomplete"
    body = [
        f"[bold {'yellow' if incomplete else 'green'}]{len(folded)} bank(s) folded into "
        f"{_clean(str(targets.get('shared')))} and {_clean(str(targets.get('private')))}[/]",
    ]
    if incomplete:
        body.append(
            "[bold]No cutover:[/bold] not every old bank is folded, so the store stays on the "
            "old layout. Memory writes are open again and go to the old banks, as before the run."
        )
    else:
        body.append(
            "The store is on the two banks; memory writes are open again. The old banks stay on "
            "the engine, untouched, but hal0 no longer reads them."
        )
        skipped = result.get("skipped") or []
        if skipped:
            body.append(
                f"[yellow]{len(skipped)} bank(s) {_clean(str(result.get('skipped_note')))}:[/yellow]"
            )
            body.extend(
                f"  {_clean(str(row.get('bank')))}: {_clean(row.get('facts'))} fact(s), "
                f"{_clean(row.get('documents'))} document(s)"
                for row in skipped
            )
    for entry in result.get("banks") or []:
        report = entry.get("report") or {}
        rebuild = int(report.get("observations_to_rebuild") or 0)
        since = int((report.get("observations") or {}).get("not_carried_built_since") or 0)
        if rebuild or since:
            extra = (
                f" and {since} the old bank built since an earlier run (not_carried_built_since)"
                if since
                else ""
            )
            body.append(
                f"{_clean(str(entry.get('bank')))}: {rebuild} observation(s) were not carried "
                f"(observations_to_rebuild){extra}; they are rebuilt when consolidation runs on "
                "the target (automatically only while auto-consolidation is on), and only for "
                f"the {int(report.get('facts_requeued_for_rebuild') or 0)} facts requeued. "
                "The guide says how to rebuild the rest after the cutover."
            )
    for entry in result.get("banks") or []:
        if entry.get("step") == "left":
            body.append(
                f"[yellow]left: {_clean(str(entry.get('bank')))}[/yellow] — "
                f"{_clean(str(entry.get('note')))}"
            )
    if pending:
        body.append("not in this run: " + ", ".join(_clean(str(b)) for b in pending))
    for blocker in result.get("blocking") or []:
        body.append(
            f"[yellow]holds the cutover back: {_clean(str(blocker.get('bank')))}[/yellow] — "
            f"{_clean(str(blocker.get('reason')))}. {_clean(str(blocker.get('fix')))}"
        )
    if incomplete:
        body.append(
            f"Fix what is named above, then run `{_clean(str(result.get('retry')))}` (or "
            f"`sudo {_COMMAND} --apply` for every bank). Banks folded now are re-checked, not "
            "imported again; the cutover runs once every bank is folded."
        )
    body.append(f"Archives: {_clean(str(result.get('archive_dir')))}")
    console.print(Panel("\n".join(body), border_style="yellow" if incomplete else "green"))
    if incomplete:
        raise typer.Exit(INCOMPLETE_EXIT)


__all__ = ["fold_in_cmd"]
