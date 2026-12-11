"""The GPU, type, folder and review screens, and the folder path check.

The path check looks at the filesystem; everything else reads only the state.
"""

from __future__ import annotations

import math
import posixpath
from dataclasses import replace

from .catalog import Component
from .document import ADMIN_KEY, Document, Override, get, preset
from .facts import Disk, Facts
from .flow_model import (
    AGENT_SLOT,
    DEFAULT_HOST,
    DEFAULT_PORT,
    SAVE_COPY_KEY,
    Outcome,
    Pick,
    Row,
    State,
    assistant_change,
    auto_row,
    current_type,
    disk_of,
    download_items,
    download_total,
    effective_doc,
    failing_need,
    fixed_override,
    fmt_gb,
    go_on,
    gpu_consent,
    gpu_memory_phrase,
    jobs_on,
    jobs_wanted,
    key_of,
    make_row,
    maybe_value,
    model_requirement,
    pick_model,
    record_answer,
    set_by,
    short_on_space,
)
from .paths import check_copy, check_store_text, validate_folder

_DOWNLOAD_MBIT = 100
_NPU_JOB = "npu"
_ASSISTANT_JOB = "hermes"
_IMAGE_JOB = "images"
_ASSISTANT_CHANGE = {
    "stop": "will be stopped (it stays installed)",
    "stays": "stays stopped",
    "start": "will be started again",
}
_TERMINAL_ON = "ON: the assistant can run commands as a root-equivalent user"
_KEY_CREATED = "created; shown once when the install ends"
_KEY_LATER = "not created at install; to add one: sudo hal0 auth reset-key"
_KEY_CHOSEN_NONE = "not created, as you chose; to add one: sudo hal0 auth reset-key"
_NO_DOWNLOADS = "nothing yet; models are added after install"
_NO_CHAT_DOWNLOAD = "no chat model to download"
_GPU_REASONS = {
    "no_device": "No graphics card was found on this box.",
    "no_kfd": "A graphics card was found, but its compute driver is not available.",
    "broken_group": "A graphics card was found, but this user is not allowed to use it.",
}
GPU_REASON_OTHER = "The graphics card on this box cannot be used."
_VENDORS = {"amd": "AMD", "intel": "Intel", "nvidia": "NVIDIA"}
_OTHER_DISKS = 4  # rows for other disks on the folder screen, most free first


# ------------------------------------------------------------ GPU screen


def gpu_title(s: State) -> str:
    if gpu_consent(s):
        return s.catalog.questions["cpu_only"].title
    return "This box cannot run hal0 yet"


def gpu_intro(s: State) -> tuple[str, ...]:
    return (_GPU_REASONS.get(s.facts.gpu_reason or "", GPU_REASON_OTHER),)


def gpu_rows(s: State) -> tuple[Row, ...]:
    if not gpu_consent(s):
        return (
            make_row(
                "stop",
                "hal0 cannot continue on this box",
                "Fix this, then run the installer again.",
            ),
        )
    fixed = fixed_override(s, key_of(s, "cpu_only"))
    note = "" if fixed is None else set_by(fixed)
    state = "open" if fixed is None else "fixed"
    return tuple(
        make_row(str(o.value).lower(), o.label, o.help, "choice", o.value, state, note)
        for o in s.catalog.questions["cpu_only"].options
    )


def gpu_cursor(s: State) -> int:
    value = get(effective_doc(s), key_of(s, "cpu_only"))
    values = [r.value for r in gpu_rows(s)]
    return values.index(value) if value in values else max(0, len(values) - 1)


def gpu_enter(s: State) -> State:
    if not gpu_consent(s):
        return replace(s, status=Outcome.STOPPED)
    key = key_of(s, "cpu_only")
    fixed = fixed_override(s, key)
    value = fixed.value if fixed is not None else gpu_rows(s)[s.cursor].value
    if value is not True:
        return replace(s, status=Outcome.STOPPED)
    return go_on(record_answer(s, key, True))


# ----------------------------------------------------------- TYPE screen


def _podman_word(f: Facts, unknown: str) -> str:
    if f.podman_present is False:
        return "will be installed"
    if f.podman_runs is None:
        return "installed" if f.podman_present else unknown
    return "installed" if f.podman_runs else "installed but not working"


def facts_lines(f: Facts) -> tuple[str, ...]:
    card = [
        x
        for x in (
            None if f.gpu_vendor is None else _VENDORS.get(f.gpu_vendor, f.gpu_vendor),
            None if f.gpu_pool_gb is None else f"{fmt_gb(f.gpu_pool_gb)} GB memory",
        )
        if x
    ]
    if f.gpu_outcome != "usable":
        card = [*card[:1], "not usable"] if card else []
    unknown = "not detected"
    podman = _podman_word(f, unknown)
    return (
        "This box:",
        f"  Graphics card: {', '.join(card) or unknown}",
        f"  Memory: {unknown if f.ram_gb is None else fmt_gb(f.ram_gb) + ' GB'}",
        f"  NPU: {'found' if f.npu_device else unknown}",
        f"  Podman: {podman}",
    )


def type_rows(s: State) -> tuple[Row, ...]:
    q = s.catalog.questions["setup_type"]
    fixed = fixed_override(s, q.answer_key)
    state = "open" if fixed is None else "fixed"
    current = current_type(s)
    return tuple(
        make_row(
            str(o.value),
            o.label,
            o.help,
            "choice",
            o.value,
            state,
            set_by(fixed) if fixed is not None and o.value == current else "",
        )
        for o in q.options
    )


def type_cursor(s: State) -> int:
    values = [r.value for r in type_rows(s)]
    current = current_type(s)
    return values.index(current) if current in values else 0


def type_enter(s: State) -> State:
    """Record the type; a different type drops what was chosen for the old one."""
    key = key_of(s, "setup_type")
    picked = type_rows(s)[s.cursor].value
    if picked != current_type(s):
        named = (s.catalog.questions.get(q) for q in ("model_store", "cpu_only"))
        kept = {SAVE_COPY_KEY, *(q.answer_key for q in named if q is not None)}
        s = replace(s, answers={k: v for k, v in s.answers.items() if k in kept}, token=None)
    return go_on(record_answer(s, key, picked))


# --------------------------------------------------------- FOLDER screen


def _disk_row(
    id: str, path: str, disk: Disk | None, total: float | None, fixed: Override | None
) -> Row:
    note = ""
    if fixed is not None:
        note = set_by(fixed)
    elif total is not None and short_on_space(disk, total):
        note = f"less than the {fmt_gb(total)} GB this setup downloads"
    detail = "" if disk is None else f"{fmt_gb(disk.free_gb)} GB free"
    return make_row(id, path, detail, "choice", path, "open" if fixed is None else "fixed", note)


def folder_rows(s: State) -> tuple[Row, ...]:
    key = key_of(s, "model_store")
    fixed = fixed_override(s, key)
    current = get(effective_doc(s), key)
    path = current if isinstance(current, str) else ""
    total = download_total(s)
    here = disk_of(path, s.facts.disks) if path else None
    rows = [_disk_row("current", path, here, total, fixed)] if path else []
    if fixed is not None:
        return tuple(rows)
    shown: list[Disk | None] = [here] if path else []
    default = get(preset(s.catalog, current_type(s)), key)
    if isinstance(default, str) and default != path:
        home = disk_of(default, s.facts.disks)
        rows.append(_disk_row("preset", default, home, total, None))
        shown.append(home)
    offered = [(d, posixpath.join(d.mount, "hal0/models")) for d in s.facts.disks if d not in shown]
    offered = [(d, p) for d, p in offered if check_store_text(p)[1] is None]
    offered.sort(key=lambda dp: dp[0].free_gb, reverse=True)
    for d, p in offered[:_OTHER_DISKS]:
        rows.append(_disk_row(d.mount, p, d, total, None))
    rows.append(make_row("other", "Type another folder...", "", "text", None))
    return tuple(rows)


def folder_intro(s: State) -> tuple[str, ...]:
    total = download_total(s)
    return () if total is None else (f"This setup will download about {fmt_gb(total)} GB.",)


def folder_enter(s: State) -> State:
    key = key_of(s, "model_store")
    rows = folder_rows(s)
    if fixed_override(s, key) is not None:
        return go_on(s)
    row = rows[s.cursor]
    if row.id == "other":
        return replace(s, editing="", field="folder", error=None)
    return go_on(record_answer(s, key, row.value))


def folder_space(s: State) -> State:
    """Space opens the field on the other-folder row, as Enter does; elsewhere it does nothing."""
    rows = folder_rows(s)
    if fixed_override(s, key_of(s, "model_store")) is None and rows[s.cursor].id == "other":
        return folder_enter(s)
    return s


def commit_folder(s: State, text: str) -> State:
    path, error = validate_folder(text)
    if error is not None:
        return replace(s, error=error)
    done = record_answer(
        replace(s, editing=None, field="", error=None), key_of(s, "model_store"), path
    )
    return go_on(done)


# --------------------------------------------------------- REVIEW screen


def review_rows(s: State) -> tuple[Row, ...]:
    doc = effective_doc(s)
    jobs = jobs_on(s, doc)
    # --dev and --no-start download no image models, even when a variable names one.
    items = download_items(s, doc, without=_IMAGE_JOB if s.mode else "")
    pick = pick_model(s, doc)
    sizes = [gb for _, gb in items if gb is not None]
    total = sum(sizes) if sizes else None
    rows = [
        make_row(
            "install",
            "Installing",
            _installing_text(s, jobs),
        ),
        *_assistant_stop_rows(s, doc),
        *_terminal_rows(s, doc),
        make_row("downloads", "Downloads", ", ".join(t for t, _ in items) or _no_downloads(pick)),
    ]
    if total is not None:
        minutes = math.ceil(total * 8000 / _DOWNLOAD_MBIT / 60)
        rows.append(
            make_row(
                "total",
                "Total",
                f"{fmt_gb(total)} GB, about {minutes} min on a {_DOWNLOAD_MBIT} Mbit/s line",
            )
        )
    rows.append(make_row("folder", "Model folder", _folder_text(s, doc)))
    rows.append(make_row("model", "Chat model", _model_text(s, doc, pick)))
    if pick is not None and pick.outcome == "unread":
        rows.append(make_row("model_later", "Add it later", _add_later(s)))
    rows.extend(_access_rows(s, doc))
    rows.extend(make_row("warning", "Warning", w) for w in _skipped(s, doc) + _warnings(s, doc))
    return tuple(rows)


def short_name(label: str) -> str:
    """The text inside the parentheses that end a label, else the whole label."""
    if label.endswith(")") and "(" in label:
        inner = label[label.rindex("(") + 1 : -1].strip()
        if inner:
            return inner
    return label


def _installing_text(s: State, jobs: list[Component]) -> str:
    """The jobs the setup installs; the NPU job joins the list when an NPU was found."""
    parts = [short_name(c.label) for c in jobs if c.id != _NPU_JOB] or ["only the model server"]
    if s.facts.npu_device is True and any(c.id == _NPU_JOB for c in jobs):
        parts.append("the NPU if it passes its check")
    return ", ".join(parts)


def _no_downloads(pick: Pick | None) -> str:
    """The downloads line when nothing has a size: say why no chat model is coming."""
    none = pick is not None and pick.outcome in ("too_small", "unread")
    return _NO_CHAT_DOWNLOAD if none else _NO_DOWNLOADS


def _model_text(s: State, doc: Document, pick: Pick | None) -> str:
    """What the review says about the chat model, for each way it can be set."""
    if pick is not None:
        if pick.auto:
            return _fits_text(s, pick)
        return pick.label
    if maybe_value(s, doc, "starter_model") == "auto":
        return "added after install"
    return "none"


def _fits_text(s: State, pick: Pick) -> str:
    """The automatic pick when it fits: its name and what it needs; the size and folder
    are on the Downloads and Model folder rows."""
    row = auto_row(s)
    need = None if row is None else row.min_gpu_pool_gb
    if need is None:
        return pick.label
    return f"{pick.label}, needs {fmt_gb(need)} GB of {gpu_memory_phrase(s.facts)}"


def _add_later(s: State) -> str:
    """The commands that add the starter model by hand, when its need could not be checked."""
    model = next(r.model for r in s.catalog.model_ladder if r.role == "starter")
    return f"hal0 model pull {model} && hal0 slot load {AGENT_SLOT} --model {model}"


def _folder_text(s: State, doc: Document) -> str:
    path = maybe_value(s, doc, "model_store")
    if not isinstance(path, str):
        return "unchanged"
    disk = disk_of(path, s.facts.disks)
    return path if disk is None else f"{path} ({fmt_gb(disk.free_gb)} GB free)"


def _access_rows(s: State, doc: Document) -> list[Row]:
    host = maybe_value(s, doc, "hostname") or DEFAULT_HOST
    port = maybe_value(s, doc, "port") or DEFAULT_PORT
    reach = f"http://{host}:{port} from this network"
    generate = _KEY_CREATED if s.facts.admin_key_at_install is True else _KEY_LATER
    admin = {"generate": generate, "none": _KEY_CHOSEN_NONE}
    return [
        make_row("reachable", "Reachable at", reach),
        make_row("admin_key", "Admin key", admin.get(str(get(doc, ADMIN_KEY)), "unchanged")),
    ]


def _assistant_stop_rows(s: State, doc: Document) -> list[Row]:
    """Say what confirming does to an assistant that is already installed.

    The installer leaves services alone with --dev or --no-start, so it says nothing then.
    """
    on = any(c.id == _ASSISTANT_JOB for c in jobs_wanted(s, doc))
    text = _ASSISTANT_CHANGE.get(assistant_change(s, on))
    return [] if text is None else [make_row("assistant_stop", "Assistant", text)]


def _terminal_rows(s: State, doc: Document) -> list[Row]:
    """The terminal-tool row, on every review: what the document says, ON or off.

    It reads the document, not what can run here, so what the review says is what
    the box gets. With --dev or --no-start the installer does nothing with the tool,
    so the row says off whatever the document holds.
    """
    if s.mode:
        return [make_row("terminal_tool", "Terminal tool", f"off (not set up with {s.mode})")]
    on = maybe_value(s, doc, "terminal_tool") is True
    return [make_row("terminal_tool", "Terminal tool", _TERMINAL_ON if on else "off")]


def _skipped(s: State, doc: Document) -> list[str]:
    """Jobs that are on but cannot run here (the NPU one means "when found")."""
    out = []
    for c in jobs_wanted(s, doc):
        need = failing_need(s, c)
        if need is not None and c.id != _NPU_JOB:
            out.append(f"{c.label}: {s.catalog.reasons[need]}")
    return out


def _warnings(s: State, doc: Document) -> list[str]:
    out = []
    if s.facts.gpu_outcome != "usable" and maybe_value(s, doc, "cpu_only") is True:
        out.append("No graphics card will be used. " + s.catalog.questions["cpu_only"].help)
    path = maybe_value(s, doc, "model_store")
    disk = disk_of(path, s.facts.disks) if isinstance(path, str) else None
    starter = maybe_value(s, doc, "starter_model")
    picked = next(
        (r for r in s.catalog.model_ladder if r.role == "starter" and r.model == starter), None
    )
    if picked is not None:
        note = model_requirement(picked, s.facts)[1]
        if note:
            out.append(f"{picked.model}: {note}")
    total = download_total(s)
    if total is not None and short_on_space(disk, total):
        out.append(f"The model folder has less than the {fmt_gb(total)} GB this setup downloads.")
    return out


def review_intro(s: State) -> tuple[str, ...]:
    path = s.answers.get(SAVE_COPY_KEY)
    return () if path is None else (f"Saving a copy of these answers to {path}.",)


def review_enter(s: State) -> State:
    return replace(s, status=Outcome.DONE)


def commit_save(s: State, text: str) -> State:
    path, error = check_copy(text, s.answers.get(SAVE_COPY_KEY))
    if error is not None:
        return replace(s, error=error)
    return replace(
        s, answers={**s.answers, SAVE_COPY_KEY: path}, editing=None, field="", error=None
    )
