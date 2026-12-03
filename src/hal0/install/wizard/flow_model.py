"""State, views and the values every setup screen shares. Reads nothing outside the state."""

from __future__ import annotations

import dataclasses
import math
from collections.abc import Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import NamedTuple

from .catalog import Catalog, Component, ModelRow
from .document import Document, Override, effective, get, put
from .facts import Disk, Facts, satisfied


class Screen(StrEnum):
    GPU = "gpu"
    TYPE = "type"
    FOLDER = "folder"
    JOBS = "jobs"
    MODELS = "models"
    STORAGE = "storage"
    NETWORK = "network"
    ASSISTANT = "assistant"
    REVIEW = "review"


class Outcome(StrEnum):
    RUNNING = "running"
    DONE = "done"
    QUIT = "quit"
    STOPPED = "stopped"


@dataclass(frozen=True)
class Row:
    id: str
    label: str
    detail: str
    kind: str
    value: object
    state: str
    note: str


@dataclass(frozen=True)
class View:
    screen: Screen
    title: str
    position: str
    intro: tuple[str, ...]
    rows: tuple[Row, ...]
    cursor: int
    editing: str | None
    error: str | None
    hint: str


@dataclass(frozen=True)
class State:
    catalog: Catalog
    facts: Facts
    saved: dict[str, object] | None
    given: dict[str, object] | None
    over: tuple[Override, ...]
    answers: dict[str, object]
    screen: Screen
    cursor: int = 0
    editing: str | None = dataclasses.field(default=None, repr=False)
    field: str = ""
    error: str | None = None
    show_help: bool = False
    status: Outcome = Outcome.RUNNING
    token: str | None = dataclasses.field(default=None, repr=False)
    proceed: bool = False
    step: int = 0
    mode: str = ""  # --dev or --no-start: no assistant or image models are set up


DEFAULT_HOST = "hal0.local"
DEFAULT_PORT = 8080
SAVE_COPY_KEY = "_save_copy_to"  # where a copy goes; never written to the document
SAVE_FIELD = "save"
TOKEN_FIELD = "token"
UNCHECKED = "could not be checked on this box"
# The slot the starter chat model is loaded into. The wizard runs standalone
# (python3 -I) and cannot import hal0's installer; this repeats AGENT_SLOT_NAME in
# src/hal0/install/agent_model.py, and a test keeps the two equal.
AGENT_SLOT = "agent"


def make_row(
    id: str,
    label: str,
    detail: str = "",
    kind: str = "info",
    value: object = None,
    state: str = "open",
    note: str = "",
) -> Row:
    return Row(id, label, detail, kind, value, state, note)


def fmt_gb(value: float) -> str:
    """A size in GB: a whole number from 10 up, else one decimal unless it is whole."""
    if value >= 10:
        return f"{value:.0f}"
    tenths = round(value, 1)
    if tenths >= 10 or tenths.is_integer():
        return f"{tenths:.0f}"
    return f"{tenths:.1f}"


def fmt_below(have: float) -> str:
    """A figure known to be below a need, rounded down to one decimal so it never reads
    as equal to the need (24.96 is `24.9`, never `25`)."""
    tenths = math.floor(have * 10 + 1e-9) / 10
    return f"{tenths:.0f}" if tenths.is_integer() else f"{tenths:.1f}"


def disk_of(path: str, disks: Sequence[Disk]) -> Disk | None:
    owners = [d for d in disks if path == d.mount or path.startswith(d.mount.rstrip("/") + "/")]
    return max(owners, key=lambda d: len(d.mount), default=None)


def set_by(fixed: Override) -> str:
    """The note on a row whose key a flag or variable sets."""
    return f"set by {fixed.source}"


def short_on_space(disk: Disk | None, total: float | None) -> bool:
    """Whether a disk is known to have less free space than the download."""
    return disk is not None and total is not None and disk.free_gb < total


# ---------------------------------------------------------------- values


def effective_doc(s: State) -> Document:
    return effective(
        s.catalog,
        chosen=s.answers,
        saved=s.saved,
        given=s.given,
        over=s.over,
        hal0_version="",
        now="",
        install_state=s.facts.install_state,
        mode=s.mode,
        assistant_stopped=s.facts.hermes_stopped_by_setup is True,
    )


def no_provision_reason(s: State) -> str:
    """Why the terminal tool and image models cannot be set up (the flag), else empty."""
    return s.catalog.reasons.get(s.mode, f"not set up with {s.mode}") if s.mode else ""


def assistant_change(s: State, on: bool) -> str:
    """What confirming does to an installed assistant: `stop`, `stays`, `start` or nothing.

    Nothing is said with --dev or --no-start (the installer leaves services alone), when
    the assistant is not known to be installed, or when it is on and not stopped by setup.
    """
    if s.facts.hermes_installed is not True or s.mode:
        return ""
    stopped = s.facts.hermes_stopped_by_setup is True
    if on:
        return "start" if stopped else ""
    return "stays" if stopped else "stop"


def key_of(s: State, question: str) -> str:
    return s.catalog.questions[question].answer_key


def maybe_value(s: State, doc: Document, question: str) -> object | None:
    q = s.catalog.questions.get(question)
    return None if q is None else get(doc, q.answer_key)


def fixed_override(s: State, key: str) -> Override | None:
    named = [o for o in s.over if o.key == key]
    return named[-1] if named else None


def record_answer(s: State, key: str, value: object) -> State:
    if fixed_override(s, key) is not None:
        return s
    return replace(s, answers={**s.answers, key: value})


def row_help(s: State, row: Row | None, question: str) -> str:
    """The help of a highlighted job or field, else the help of the screen's question."""
    if row is not None and row.kind in ("check", "text"):
        q = s.catalog.questions.get(row.id)
        if q is not None:
            return q.help
        c = next((c for c in s.catalog.components if c.id == row.id), None)
        if c is not None:
            return c.help
    q = s.catalog.questions.get(question)
    return "" if q is None else q.help


def current_type(s: State) -> str:
    value = get(effective_doc(s), key_of(s, "setup_type"))
    return value if isinstance(value, str) else "recommended"


# ------------------------------------------------------------- the plan


class Pick(NamedTuple):
    label: str
    gb: float | None
    auto: bool
    outcome: str = "fits"


def fits_box(row: ModelRow, facts: Facts) -> bool:
    if row.min_gpu_pool_gb is not None and (
        facts.gpu_pool_gb is None or facts.gpu_pool_gb < row.min_gpu_pool_gb
    ):
        return False
    return row.min_ram_gb is None or (facts.ram_gb is not None and facts.ram_gb >= row.min_ram_gb)


def auto_row(s: State) -> ModelRow | None:
    """The first starter row that fits this box: what `auto` resolves to."""
    return next(
        (r for r in s.catalog.model_ladder if r.role == "starter" and fits_box(r, s.facts)), None
    )


def auto_outcome(s: State) -> str | None:
    """How the automatic pick turns out: `fits`, `too_small`, `unread`, or None for no ladder.

    `too_small` means the box is known not to run any starter row; `unread` means none
    fit and the usable GPU's memory could not be read. Neither installs a chat model.
    """
    if not any(r.role == "starter" for r in s.catalog.model_ladder):
        return None
    if auto_row(s) is not None:
        return "fits"
    known = s.facts.gpu_outcome != "usable" or s.facts.gpu_pool_gb is not None
    return "too_small" if known else "unread"


def _starter_need(s: State) -> float | None:
    """The least GPU memory any starter row asks for, if one asks for any."""
    needs = [
        r.min_gpu_pool_gb
        for r in s.catalog.model_ladder
        if r.role == "starter" and r.min_gpu_pool_gb is not None
    ]
    return min(needs, default=None)


NO_GPU_TEXT = "none: this box has no GPU hal0 can use"


def no_chat_model_text(s: State, outcome: str) -> str:
    """Why the automatic pick installs no chat model: `too_small` or `unread`."""
    need = _starter_need(s)
    if outcome == "unread":
        # The kind of memory is not known either, so never the shared phrase.
        return "none: hal0 could not read how much GPU memory this box has"
    if s.facts.gpu_outcome != "usable":
        return NO_GPU_TEXT
    phrase = gpu_memory_phrase(s.facts)
    if need is None:
        return "none: no chat model fits this box"
    return f"none: this box has less than the {fmt_gb(need)} GB of {phrase} it needs"


def auto_detail(s: State) -> str | None:
    """The Customize detail of the automatic pick: the model and size, or why none."""
    outcome = auto_outcome(s)
    row = auto_row(s)
    if row is not None:
        size = "" if row.download_gb is None else f" ({fmt_gb(row.download_gb)} GB)"
        return row.label + size
    return None if outcome is None else no_chat_model_text(s, outcome)


def pick_model(s: State, doc: Document) -> Pick | None:
    starter = maybe_value(s, doc, "starter_model")
    ladder = [r for r in s.catalog.model_ladder if r.role == "starter"]
    if not ladder or starter in (None, "none"):
        return None
    if starter == "auto":
        row = auto_row(s)
        if row is not None:
            return Pick(row.label, row.download_gb, True)
        outcome = auto_outcome(s) or "too_small"
        return Pick(no_chat_model_text(s, outcome), None, False, outcome)
    named = next((r for r in ladder if r.model == starter), None)
    if named is None:
        return Pick(str(starter), None, False)
    return Pick(named.label, named.download_gb, False)


def resolve_starter(s: State, doc: Document) -> None:
    """Write what an `auto` chat model resolves to on this box into the document.

    The review shows the automatic pick; the installer must act on the same answer, not
    on a figure of its own. A pick that fits becomes its model id; one that does not fit,
    or whose figure could not be read, becomes `none`. Any other value stays as it is.
    """
    question = s.catalog.questions.get("starter_model")
    if question is None or get(doc, question.answer_key) != "auto":
        return
    row = auto_row(s)
    if row is not None:
        put(doc, question.answer_key, row.model)
    elif auto_outcome(s) is not None:
        put(doc, question.answer_key, "none")


def gpu_memory_phrase(facts: Facts) -> str:
    """What to call the memory models run in on this box."""
    if facts.gpu_memory == "shared":
        return "memory the GPU shares with the system"
    return "GPU memory"


def _gpu_words(facts: Facts) -> str:
    """The memory's name in a row's reason; an unread figure never says `shared`."""
    return "GPU memory" if facts.gpu_pool_gb is None else gpu_memory_phrase(facts)


def model_requirement(row: ModelRow, facts: Facts) -> tuple[str, str]:
    """Whether a model row can be picked here (`open` or `unavailable`) and why not."""
    checks = (
        (_gpu_words(facts), row.min_gpu_pool_gb, facts.gpu_pool_gb, True),
        ("memory", row.min_ram_gb, facts.ram_gb, False),
    )
    unchecked = ""
    for what, need, have, unread_fails in checks:
        if need is None:
            continue
        text = f"needs {fmt_gb(need)} GB of {what}"
        if have is None and unread_fails:
            return "unavailable", f"{text}; hal0 could not read how much this box has"
        if have is None:
            unchecked = unchecked or f"{text}; {UNCHECKED}"
        elif have < need:
            return "unavailable", f"{text}; this box has {fmt_below(have)}"
    return "open", unchecked


def jobs_wanted(s: State, doc: Document) -> list[Component]:
    """Jobs the answers turn on, whether or not this box can run them."""
    return [c for c in s.catalog.components if get(doc, c.answer_key) == c.on]


def failing_need(s: State, c: Component) -> str | None:
    """The first need of a job that is known to fail on this box."""
    return next((n for n in c.needs if satisfied(n, s.facts) is False), None)


def jobs_on(s: State, doc: Document) -> list[Component]:
    return [c for c in jobs_wanted(s, doc) if failing_need(s, c) is None]


def download_items(s: State, doc: Document, without: str = "") -> list[tuple[str, float | None]]:
    """What the setup downloads; `without` names a job to leave out."""
    items: list[tuple[str, float | None]] = [
        (f"{c.label} ({fmt_gb(c.download_gb)} GB)", c.download_gb)
        for c in jobs_on(s, doc)
        if c.download_gb is not None and c.id != without
    ]
    pick = pick_model(s, doc)
    if pick is not None and pick.outcome == "fits":
        text = pick.label if pick.gb is None else f"{pick.label} ({fmt_gb(pick.gb)} GB)"
        items.append((text, pick.gb))
    return items


def download_total(s: State) -> float | None:
    sizes = [gb for _, gb in download_items(s, effective_doc(s)) if gb is not None]
    return sum(sizes) if sizes else None


def gpu_consent(s: State) -> bool:
    return s.facts.gpu_outcome == "cpu_only_needs_consent"


def save_field_open(s: State) -> bool:
    """Whether the field for the copy's path is open."""
    return s.editing is not None and s.field == SAVE_FIELD


def secret_field_open(s: State) -> bool:
    """Whether the token field is open: what is typed there is never shown."""
    return s.editing is not None and s.field == TOKEN_FIELD


def go_on(s: State) -> State:
    """Ask the driver to move to the next screen once this key is handled."""
    return replace(s, proceed=True)
