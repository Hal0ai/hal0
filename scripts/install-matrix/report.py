#!/usr/bin/env python3
"""Summarise install-matrix results as a Markdown table.

    python3 -I report.py <results-dir> [--latest-per-shape]

Reads every ``<results-dir>/*/result.json`` (schema ``hal0.install-matrix.v1``)
and prints one row per result in shape row order (``shapes.json``). A shape
that is not in ``shapes.json`` is kept, after the known ones. A file that
cannot be read or has another schema is skipped with one line on stderr. A
missing value prints as ``-``. A second section lists, per failed run, the last
step reached and the first failed unit. A run whose collection was cut short
(``collection_cut``) gets one line of its own; it is not a failed run. When any result has an ``uninstall``
block, a third section lists each failing item on one line (what was expected
and what was found). ``--latest-per-shape`` keeps only the
run with the newest ``started_at`` for each shape.

Standard library only.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import sys
import unicodedata
from pathlib import Path

SCHEMA = "hal0.install-matrix.v1"
SHAPES_FILE = Path(__file__).resolve().with_name("shapes.json")
HEADERS = (
    "Shape", "Source / version", "Exit", "Total", "Slowest step", "Disk GB", "Downloaded GB",
    "Questions", "Slots", "Doctor ok/warn/critical", "Dashboard s", "First chat token / model",
    "Memory write/read", "Hermes reply s",
)  # fmt: skip


def _capped_reader():
    """result.py's read_capped: one rule for how much of a file is ever read."""
    spec = importlib.util.spec_from_file_location(
        "_matrix_result", Path(__file__).resolve().with_name("result.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.read_capped


def shape_rows() -> dict[str, int]:
    try:
        data = json.loads(SHAPES_FILE.read_text(encoding="utf-8"))
        return {s["id"]: int(s["row"]) for s in data["shapes"]}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def load_results(root: Path) -> list[dict]:
    out: list[dict] = []
    reader = _capped_reader()
    for path in sorted(root.glob("*/result.json")):
        raw = reader(str(path), quiet=True)
        try:
            if raw is None:
                raise ValueError("missing, too large or not a regular file")
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:  # ValueError, RecursionError, MemoryError: all unreadable
            print(
                f"report: skipping {path}: unreadable ({exc.__class__.__name__})", file=sys.stderr
            )
            continue
        if (
            not isinstance(data, dict)
            or data.get("schema") != SCHEMA
            or not isinstance(data.get("shape"), str)
        ):
            print(f"report: skipping {path}: not a {SCHEMA} result", file=sys.stderr)
            continue
        out.append(data)
    return out


def started(res: dict) -> str:
    value = res.get("started_at")
    return value if isinstance(value, str) else ""


def is_num(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


MAX_VALUE_CHARS = 80
_ESCAPED = set("\\`*_[]<>|")


def d(value: object) -> str:
    """The one way a value from a result file is printed.

    A guest wrote the result, so before anything reaches a terminal or a pasted
    Markdown report: control characters (below 0x20, 0x7f-0x9f), format and
    line-separator characters (bidi overrides, zero-width) are removed, each
    character that means something to Markdown or HTML (backslash ` * _ [ ] < >
    |; an underscore inside a word excepted) is backslash-escaped,
    and the value is cut so that at most MAX_VALUE_CHARS characters remain.
    """
    if value is None or value == "":
        return "-"
    out: list[str] = []
    size = 0
    kept = [ch for ch in str(value) if unicodedata.category(ch) not in ("Cc", "Cf", "Zl", "Zp")]
    for i, ch in enumerate(kept):
        # An underscore between two letters or digits cannot start emphasis,
        # so identifiers like host_memory_low stay readable.
        inside_word = (
            ch == "_" and 0 < i < len(kept) - 1 and kept[i - 1].isalnum() and kept[i + 1].isalnum()
        )
        piece = "\\" + ch if ch in _ESCAPED and not inside_word else ch
        if size + len(piece) > MAX_VALUE_CHARS:
            break
        out.append(piece)
        size += len(piece)
    return "".join(out) or "-"


def secs(value: object) -> str:
    if not is_num(value):
        return "-"
    return f"{value:g}"


def gb(value: object) -> str:
    return f"{value / 1e9:.1f}" if is_num(value) else "-"


def mss(value: object) -> str:
    if not is_num(value):
        return "-"
    total = round(value)
    return f"{total // 60}:{total % 60:02d}"


def slowest(durations: object) -> str:
    if not isinstance(durations, dict):
        return "-"
    timed = [(k, v) for k, v in durations.items() if is_num(v)]
    if not timed:
        return "-"
    name, value = max(timed, key=lambda kv: kv[1])
    return f"{d(name)} {secs(value)}s"


def sub(res: dict, key: str) -> dict:
    value = res.get(key)
    return value if isinstance(value, dict) else {}


def okfail(value: object) -> str:
    return "-" if not isinstance(value, bool) else ("ok" if value else "fail")


def exit_cell(res: dict) -> str:
    """The install's exit status; for a run that ended before the install, the
    reason in words (``no_network`` shows as ``no network``) instead of an empty cell."""
    code = res.get("install_exit_code")
    reason = res.get("aborted")
    if is_num(code) or not isinstance(reason, str) or not reason:
        return d(code)
    return d(reason.replace("_", " "))


def proof_lines(res: dict) -> list[str]:
    """What a run's proof step said: its exit (and the reboot outcome, when one was
    asked) and one line per PROOF line. Listed, never part of the verdict."""
    pr = sub(res, "proof")
    who = f"{d(res.get('shape'))} ({d(started(res))})"
    head = f"- {who}: proof exit {d(pr.get('exit'))}"
    if pr.get("reboot"):
        head += f", reboot {d(pr.get('reboot'))}"
    if pr.get("part_b"):
        head += f", part B {d(pr.get('part_b'))}"
    out = [head]
    items = pr.get("lines")
    for it in items if isinstance(items, list) else []:
        if isinstance(it, dict):
            out.append(f"- {who}: {d(it.get('id'))} {d(it.get('result'))} {d(it.get('reason'))}")
    return out


def queue_not_drained(res: dict) -> bool:
    """The memory probe ran out of time with retains still queued: the token was
    not recalled, but the engine had not finished its queue either."""
    return sub(res, "memory").get("read_state") == "queue_not_drained"


def new_failed_units(res: dict):
    """The units that failed during the install: ``failed_units_new`` when the run
    has it (the list the template already had is taken out), else the raw list."""
    units = res.get("failed_units_new")
    return units if isinstance(units, list) else res.get("failed_units")


def memory_queue_line(res: dict) -> str:
    mem = sub(res, "memory")
    depth, oldest = mem.get("queue_depth"), mem.get("queue_oldest_s")
    pending = (
        f"{d(depth)} retain operation{'' if depth == 1 else 's'} still pending"
        if is_num(depth)
        else "retain operations still pending (count unknown)"
    )
    age = f"oldest {d(oldest)} s" if is_num(oldest) else "oldest age unknown"
    return (
        f"- {d(res.get('shape'))} ({d(started(res))}): the write was accepted and its token was "
        f"not recalled within the bound; at the last reading {pending}, {age}"
    )


def row(res: dict) -> list[str]:
    doctor, chat = sub(res, "doctor"), sub(res, "chat")
    memory, hermes = sub(res, "memory"), sub(res, "hermes")
    if doctor and any(is_num(doctor.get(k)) for k in ("ok", "warn", "critical")):
        doc = "/".join(d(doctor.get(k)) for k in ("ok", "warn", "critical"))
    else:
        doc = "-"
    token, model = chat.get("first_token_seconds"), chat.get("model")
    chat_cell = (
        "-"
        if token is None and not model
        else f"{secs(token) + 's' if is_num(token) else '-'} {d(model)}"
    )
    read = "queued" if queue_not_drained(res) else okfail(memory.get("read_ok"))
    mem = "-" if not memory else f"{okfail(memory.get('write_ok'))}/{read}"
    slots = res.get("slot_count")
    return [
        d(res.get("shape")),
        f"{d(res.get('source'))} {d(res.get('hal0_version'))}",
        exit_cell(res),
        mss(res.get("elapsed_seconds")),
        slowest(res.get("step_durations_seconds")),
        gb(res.get("disk_used_bytes")),
        gb(res.get("bytes_downloaded")),
        d(res.get("questions_asked")),
        d(slots),
        doc,
        secs(res.get("api_health_seconds")),
        chat_cell,
        mem,
        secs(hermes.get("reply_seconds")),
    ]  # fmt: skip


def why_failed(res: dict) -> str | None:
    """Why a run counts as failed, or None when it does not."""
    code = res.get("install_exit_code")
    if res.get("aborted") is not None:
        detail = res.get("abort_detail")
        return f"aborted: {d(res.get('aborted'))}" + (f" ({d(detail)})" if detail else "")
    if res.get("idle_timed_out"):
        return "idle timeout"
    if res.get("timed_out"):
        return "timeout"
    if not is_num(code):
        return "no driver result"
    if code != 0:
        return f"exit {code}"
    if new_failed_units(res):
        return "failed units"
    return None


def uninstall_lines(res: dict) -> list[str] | None:
    """One line per failing uninstall item (and one for an uninstall that did not
    exit 0); None when the run had no uninstall block at all."""
    un = res.get("uninstall")
    if not isinstance(un, dict):
        return None
    who = f"{d(res.get('shape'))} ({d(started(res))})"
    lines: list[str] = []
    code = un.get("exit")
    if code != 0:
        lines.append(f"- {who}: uninstall {d(un.get('mode'))} exit {d(code)}")
    items = un.get("items")
    for it in items if isinstance(items, list) else []:
        if isinstance(it, dict) and it.get("pass") is not True:
            lines.append(
                f"- {who}: {d(it.get('name'))}: expected {d(it.get('expect'))}, "
                f"found {d(it.get('found'))}"
            )
    return lines


def render(results: list[dict]) -> str:
    lines = ["| " + " | ".join(HEADERS) + " |", "|" + "|".join(["---"] * len(HEADERS)) + "|"]
    lines += ["| " + " | ".join(row(r)) + " |" for r in results]
    bad = [r for r in results if why_failed(r)]
    lines += ["", "## Failed runs", ""]
    if not bad:
        lines.append("None.")
    for res in bad:
        units = new_failed_units(res)
        first = units[0] if isinstance(units, list) and units else None
        why = why_failed(res)
        lines.append(
            f"- {d(res.get('shape'))} ({d(started(res))}): {why}; last step: {d(res.get('last_step'))}; "
            f"first failed unit: {d(first)}"
        )
    queued = [r for r in results if queue_not_drained(r)]
    if queued:
        lines += ["", "## Memory read not confirmed", ""]
        lines += [memory_queue_line(r) for r in queued]
    cut = [r for r in results if r.get("collection_cut") is True]
    if cut:
        lines += ["", "## Collection cut short", ""]
        for res in cut:
            detail = res.get("collection_cut_detail")
            lines.append(
                f"- {d(res.get('shape'))} ({d(started(res))}): collection cut short"
                + (f" ({d(detail)})" if detail else "")
                + "; some measurements may be missing"
            )
    ran = [r for r in results if isinstance(r.get("diag"), dict)]
    if ran:
        lines += ["", "## Diagnostics", ""]
        for res in ran:
            dg = res["diag"]
            lines.append(
                f"- {d(res.get('shape'))} ({d(started(res))}): diagnostics taken, "
                f"exit {d(dg.get('exit'))}, see {d(dg.get('file'))}"
            )
    proofs = [r for r in results if isinstance(r.get("proof"), dict)]
    if proofs:
        lines += ["", "## Proof", ""]
        for res in proofs:
            lines += proof_lines(res)
    per_run = [ul for ul in (uninstall_lines(r) for r in results) if ul is not None]
    if per_run:
        lines += ["", "## Uninstall leftovers", ""]
        flat = [ln for ul in per_run for ln in ul]
        lines += flat or ["None."]
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("results_dir")
    ap.add_argument("--latest-per-shape", action="store_true")
    args = ap.parse_args(argv)
    root = Path(args.results_dir)
    if not root.is_dir():
        print(f"report: {root} is not a directory", file=sys.stderr)
        return 2
    results = load_results(root)
    if args.latest_per_shape:
        newest: dict[str, dict] = {}
        for res in results:
            cur = newest.get(res["shape"])
            if cur is None or started(res) > started(cur):
                newest[res["shape"]] = res
        results = list(newest.values())
    rows = shape_rows()
    results.sort(
        key=lambda r: (
            rows.get(r["shape"], len(rows) + 1),
            r["shape"] if r["shape"] not in rows else "",
            started(r),
        )
    )
    print(render(results))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
