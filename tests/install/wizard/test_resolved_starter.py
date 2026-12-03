"""The screens write the resolved chat model, so the review and the installer agree."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

import hal0.install.agent_model as agent_model
from hal0.install.wizard import cli, flow
from hal0.install.wizard.catalog import Catalog, load_catalog
from hal0.install.wizard.document import Override
from hal0.install.wizard.facts import Disk, Facts
from hal0.install.wizard.flow import Row, Screen, State, View, press, start, view
from hal0.install.wizard.flow_basic import short_name
from hal0.install.wizard.flow_model import AGENT_SLOT, fits_box, fmt_below, fmt_gb
from hal0.install.wizard.render import render, render_parts, strip_ansi
from hal0.install.wizard.session import Inputs, Session
from hal0.install.wizard.window import row_top, show

STARTER = {
    "role": "starter",
    "model": "qwen3.8-27b",
    "label": "Qwen3.8 27B",
    "lane": "rocm",
    "download_gb": 18.49,
    "min_gpu_pool_gb": 25.0,
    "min_ram_gb": None,
    "needs_account": False,
}
NO_GPU = "none: this box has no GPU hal0 can use"
POOL: dict[str, float | None] = {"fits": 32.0, "too_small": 8.0, "unread": None}


@pytest.fixture
def qwen_catalog(catalog_path: Path, tmp_path: Path) -> Catalog:
    path = tmp_path / "setup-models.json"
    path.write_text(json.dumps({"version": 1, "model_ladder": [STARTER]}))
    return load_catalog(catalog_path, path)


def run(state: State, *keys: str) -> State:
    for k in keys:
        state = press(state, k)
    return state


ALLOW_CPU = [Override("hardware.allow_cpu_only", True, "HAL0_ALLOW_CPU_ONLY")]


def facts_with(base: Facts, pool: float | None) -> Facts:
    return replace(base, gpu_pool_gb=pool, gpu_memory=None, ram_gb=None)


def assert_reachable_in_24_lines(v: View, plain: bool, color: bool) -> None:
    """The review at 80x24: every window leaves the last line free, keeps the head and the
    hint, stays 80 columns wide, and together the windows reach every row line."""
    parts = render_parts(v, width=80, plain=plain, color=color)
    whole = parts.lines()
    assert len(whole) >= 24  # it is the tall case: the window has something to do
    if plain:
        # the plain form never windows: the whole screen is what it prints
        assert whole == render(v, width=80, plain=True, color=False)
        return
    reached: set[int] = set()  # indices of body lines, from each frame's top
    top = 0
    while True:
        frame = show(parts, height=24, width=80, top=top, color=color)
        assert frame.windowed and len(frame.lines) <= 23
        assert frame.lines[: len(parts.head)] == parts.head
        assert frame.lines[-len(parts.foot) :] == parts.foot
        assert all(len(strip_ansi(x)) <= 80 for x in frame.lines)
        markers = sum("more above" in x or "more below" in x for x in frame.lines)
        shown = len(frame.lines) - len(parts.head) - len(parts.foot) - markers
        assert (
            frame.lines[len(parts.head) + (frame.top > 0) :][:shown]
            == (parts.body[frame.top : frame.top + shown])
        )
        reached.update(range(frame.top, frame.top + shown))
        if frame.at_bottom:
            break
        top = row_top(parts.spans, frame.top, len(parts.body), frame.room, down=True)
        assert top > frame.top
    assert reached == set(range(len(parts.body)))  # exactly every row line, none missed


def rows_of(state: State) -> dict[str, Row]:
    return {r.id: r for r in view(state).rows}


def finish(
    catalog: Catalog,
    facts: Facts,
    tmp_path: Path,
    given: dict[str, object] | None = None,
    copy: bool = False,
    over: list[Override] | None = None,
) -> tuple[dict[str, dict[str, object]], Path]:
    """Walk to the end of the screens and let `_finish` write the document."""
    state = run(start(catalog, facts, given=given, over=over or []), "ENTER", "ENTER")
    copy_path = tmp_path / "copy.json"
    if copy:
        state = replace(state, answers={**state.answers, flow.SAVE_COPY_KEY: str(copy_path)})
    state = press(state, "ENTER")
    out = tmp_path / "answers.json"
    inp = Inputs(catalog, facts, None, given, tuple(over or ()), "v")
    assert cli._finish(inp, state, out, None) == 0
    return json.loads(out.read_text()), copy_path


# ------------------------------------------------------------- item 1


@pytest.mark.parametrize(
    ("case", "expected"), [("fits", "qwen3.8-27b"), ("too_small", "none"), ("unread", "none")]
)
def test_the_screens_write_what_auto_resolves_to(
    qwen_catalog: Catalog, usable_facts: Facts, tmp_path: Path, case: str, expected: str
) -> None:
    doc, _ = finish(qwen_catalog, facts_with(usable_facts, POOL[case]), tmp_path)
    assert doc["models"]["starter"] == expected


@pytest.mark.parametrize("case", ["fits", "too_small", "unread"])
def test_the_review_still_reads_auto_before_resolution(
    qwen_catalog: Catalog, usable_facts: Facts, case: str
) -> None:
    s = run(start(qwen_catalog, facts_with(usable_facts, POOL[case])), "ENTER", "ENTER")
    assert view(s).screen is Screen.REVIEW
    detail = rows_of(s)["model"].detail
    assert detail.startswith("Qwen3.8 27B") if case == "fits" else detail.startswith("none: ")


@pytest.mark.parametrize("named", ["qwen3.8-27b", "none"])
@pytest.mark.parametrize("case", ["fits", "too_small", "unread"])
def test_a_named_value_stays_as_it_is(
    qwen_catalog: Catalog, usable_facts: Facts, tmp_path: Path, case: str, named: str
) -> None:
    given: dict[str, object] = {"models": {"starter": named}}
    doc, _ = finish(qwen_catalog, facts_with(usable_facts, POOL[case]), tmp_path, given=given)
    assert doc["models"]["starter"] == named


@pytest.mark.parametrize("case", ["fits", "too_small", "unread"])
def test_the_saved_copy_equals_the_written_document(
    qwen_catalog: Catalog, usable_facts: Facts, tmp_path: Path, case: str
) -> None:
    doc, copy = finish(qwen_catalog, facts_with(usable_facts, POOL[case]), tmp_path, copy=True)
    assert json.loads(copy.read_text()) == doc
    assert doc["models"]["starter"] != "auto"


def test_a_box_with_no_gpu_resolves_to_none(
    qwen_catalog: Catalog, consent_facts: Facts, tmp_path: Path
) -> None:
    doc, _ = finish(
        qwen_catalog, replace(consent_facts, gpu_pool_gb=None), tmp_path, over=ALLOW_CPU
    )
    assert doc["models"]["starter"] == "none"


def test_the_path_without_screens_still_drops_the_key(
    qwen_catalog: Catalog, usable_facts: Facts, tmp_path: Path
) -> None:
    inp = Inputs(qwen_catalog, facts_with(usable_facts, 32.0), None, None, (), "v")
    out = tmp_path / "headless.json"
    assert cli._run_headless(inp, out) == 0
    assert "starter" not in json.loads(out.read_text())["models"]


# ------------------------------------------------------------- item 2


def test_the_slot_name_matches_the_installer() -> None:
    assert AGENT_SLOT == agent_model.AGENT_SLOT_NAME


def test_the_add_it_later_row_stays_on_one_line_at_80_columns(
    qwen_catalog: Catalog, usable_facts: Facts
) -> None:
    s = run(start(qwen_catalog, facts_with(usable_facts, None)), "ENTER", "ENTER")
    command = rows_of(s)["model_later"].detail
    assert (
        command == f"hal0 model pull qwen3.8-27b && hal0 slot load {AGENT_SLOT} --model qwen3.8-27b"
    )
    for plain in (False, True):
        lines = [strip_ansi(x) for x in render(view(s), width=80, plain=plain, color=False)]
        assert len([x for x in lines if command in x]) == 1, lines


# ------------------------------------------------------------- item 3


def test_no_usable_gpu_says_so_on_the_review_and_in_customize(
    qwen_catalog: Catalog, consent_facts: Facts
) -> None:
    facts = replace(consent_facts, gpu_pool_gb=None)
    review = run(start(qwen_catalog, facts, over=ALLOW_CPU), "ENTER", "ENTER")
    assert rows_of(review)["model"].detail == NO_GPU
    first = start(qwen_catalog, facts, over=ALLOW_CPU)
    customize = run(first, "DOWN", "DOWN", "ENTER", "ENTER")
    assert view(customize).screen is Screen.MODELS
    assert rows_of(customize)["auto"].detail == NO_GPU


def test_the_less_than_sentence_is_only_for_a_usable_gpu_that_is_too_small(
    qwen_catalog: Catalog, usable_facts: Facts
) -> None:
    review = run(start(qwen_catalog, facts_with(usable_facts, 8.0)), "ENTER", "ENTER")
    assert (
        rows_of(review)["model"].detail
        == "none: this box has less than the 25 GB of GPU memory it needs"
    )


# ------------------------------------------------------------- item 4


def test_a_pool_of_exactly_the_need_fits_and_a_little_less_does_not(
    qwen_catalog: Catalog, usable_facts: Facts
) -> None:
    (row,) = qwen_catalog.model_ladder
    assert fits_box(row, facts_with(usable_facts, 25.0))
    assert not fits_box(row, facts_with(usable_facts, 24.96))
    at = run(start(qwen_catalog, facts_with(usable_facts, 25.0)), "ENTER", "ENTER")
    assert rows_of(at)["model"].detail == "Qwen3.8 27B, needs 25 GB of GPU memory"
    below = run(start(qwen_catalog, facts_with(usable_facts, 24.96)), "ENTER", "ENTER")
    # The text names what the model needs, never the box's rounded figure.
    assert rows_of(below)["model"].detail == (
        "none: this box has less than the 25 GB of GPU memory it needs"
    )
    assert fmt_gb(24.96) == fmt_gb(25.0)  # the figure alone would hide the difference


@pytest.mark.parametrize("memory", [None, "shared"])
def test_the_busiest_review_is_shown_in_a_24_line_window_plain_and_coloured(
    qwen_catalog: Catalog, usable_facts: Facts, memory: str | None
) -> None:
    sized = tuple(
        replace(c, download_gb=3.0) if c.id == "openwebui" else c for c in qwen_catalog.components
    )
    catalog = replace(qwen_catalog, components=sized)
    facts = replace(
        facts_with(usable_facts, None),
        gpu_memory=memory,
        npu_device=True,
        npu_flm_build=True,
        hermes_installed=True,
        hermes_stopped_by_setup=True,
        disks=(Disk("/", 1.0, 500.0),),
    )
    over = [Override("apps.hermes.terminal_tool", True, "--terminal-tool")]
    v = view(run(start(catalog, facts, over=over), "ENTER", "ENTER"))
    rows = {r.id for r in v.rows}
    assert {"model_later", "assistant_stop", "terminal_tool", "warning"} <= rows
    for plain in (False, True):
        for color in (False, True):
            assert_reachable_in_24_lines(v, plain, color)


# ------------------------------------------------------------- item 5: a named model

SHARED = "memory the GPU shares with the system"
NAMED: dict[str, object] = {"models": {"starter": "qwen3.8-27b"}}


def named_review(catalog: Catalog, facts: Facts, over: list[Override] | None = None) -> State:
    s = start(catalog, facts, given=NAMED, over=over or [])
    return run(s, "ENTER", "ENTER")


def model_warnings(rows: dict[str, Row] | tuple[Row, ...]) -> list[str]:
    items = rows.values() if isinstance(rows, dict) else rows
    return [r.detail for r in items if r.id == "warning" and "qwen3.8-27b" in r.detail]


@pytest.mark.parametrize(
    ("pool", "memory", "text"),
    [
        (8.0, None, "needs 25 GB of GPU memory; this box has 8"),
        (8.0, "shared", f"needs 25 GB of {SHARED}; this box has 8"),
        (None, None, "needs 25 GB of GPU memory; hal0 could not read how much this box has"),
        (None, "shared", "needs 25 GB of GPU memory; hal0 could not read how much this box has"),
    ],
)
def test_a_named_model_is_kept_with_one_warning_naming_the_reason(
    qwen_catalog: Catalog,
    usable_facts: Facts,
    tmp_path: Path,
    pool: float | None,
    memory: str | None,
    text: str,
) -> None:
    facts = replace(facts_with(usable_facts, pool), gpu_memory=memory)
    rows = rows_of(named_review(qwen_catalog, facts))
    assert rows["downloads"].detail == "Qwen3.8 27B (18 GB)"
    assert rows["model"].detail == "Qwen3.8 27B"
    assert model_warnings(view(named_review(qwen_catalog, facts)).rows) == [f"qwen3.8-27b: {text}"]
    doc, _ = finish(qwen_catalog, facts, tmp_path, given=NAMED)
    assert doc["models"]["starter"] == "qwen3.8-27b"


def test_a_named_model_that_fits_has_no_warning(qwen_catalog: Catalog, usable_facts: Facts) -> None:
    review = named_review(qwen_catalog, facts_with(usable_facts, 32.0))
    assert [r for r in view(review).rows if r.id == "warning"] == []


@pytest.mark.parametrize("pool", [8.0, None])
def test_the_automatic_pick_below_or_unread_has_no_download_and_no_model_warning(
    qwen_catalog: Catalog, usable_facts: Facts, tmp_path: Path, pool: float | None
) -> None:
    facts = facts_with(usable_facts, pool)
    s = run(start(qwen_catalog, facts), "ENTER", "ENTER")
    rows = rows_of(s)
    assert rows["downloads"].detail == "no chat model to download"
    assert model_warnings(view(s).rows) == []
    doc, _ = finish(qwen_catalog, facts, tmp_path)
    assert doc["models"]["starter"] == "none"


@pytest.mark.parametrize("pool", [8.0, None])
def test_the_review_with_a_named_model_and_a_warning_is_shown_in_a_24_line_window_on_an_npu_box(
    qwen_catalog: Catalog, usable_facts: Facts, pool: float | None
) -> None:
    facts = replace(
        facts_with(usable_facts, pool),
        gpu_memory="shared",
        npu_device=True,
        npu_flm_build=True,
        admin_key_at_install=True,
    )
    v = view(named_review(qwen_catalog, facts))
    assert len(model_warnings(v.rows)) == 1
    for plain in (False, True):
        for color in (False, True):
            assert_reachable_in_24_lines(v, plain, color)


# ------------------------------------------------------ fix round 1


@pytest.mark.parametrize(
    ("label", "short"),
    [
        ("Chat in your browser (Open WebUI)", "Open WebUI"),
        ("Make images (ComfyUI)", "ComfyUI"),
        ("Use the NPU", "Use the NPU"),
        ("Odd ()", "Odd ()"),
        ("Plain", "Plain"),
    ],
)
def test_a_job_is_listed_by_the_name_in_the_parentheses(label: str, short: str) -> None:
    assert short_name(label) == short


def test_the_recommended_installing_row_lists_short_names(
    qwen_catalog: Catalog, usable_facts: Facts
) -> None:
    facts = replace(facts_with(usable_facts, 32.0), npu_device=True, npu_flm_build=True)
    row = rows_of(run(start(qwen_catalog, facts), "ENTER", "ENTER"))["install"]
    assert row.detail == "Open WebUI, Hermes, Hindsight, the NPU if it passes its check"


def test_customize_keeps_the_full_labels(qwen_catalog: Catalog, usable_facts: Facts) -> None:
    s = start(qwen_catalog, usable_facts)
    s = run(s, "DOWN", "DOWN", "ENTER")
    text = " ".join(r.label for r in view(s).rows)
    assert "Chat in your browser (Open WebUI)" in text


@pytest.mark.parametrize(
    ("have", "text"), [(24.96, "24.9"), (16.0, "16"), (8.0, "8"), (8.1, "8.1"), (16.4, "16.4")]
)
def test_a_figure_below_the_need_never_prints_as_the_need(have: float, text: str) -> None:
    assert fmt_below(have) == text


@pytest.mark.parametrize(("pool", "text"), [(24.96, "24.9"), (16.0, "16")])
def test_the_box_figure_is_rounded_down_next_to_the_need(
    qwen_catalog: Catalog, usable_facts: Facts, pool: float, text: str
) -> None:
    review = named_review(qwen_catalog, facts_with(usable_facts, pool))
    assert model_warnings(view(review).rows) == [
        f"qwen3.8-27b: needs 25 GB of GPU memory; this box has {text}"
    ]


# ------------------------------------------------- #4197: a review that scrolls


class WindowTerm:
    """A terminal of a given height; keys come from a list, and every draw is kept.

    `before[i]` is called with this terminal just before key i is read (a resize).
    """

    def __init__(self, keys: list[str], height: int = 24, width: int = 80) -> None:
        self.keys = list(keys)
        self.rows = height
        self.columns = width
        self.frames: list[list[str]] = []
        self.before: dict[int, int] = {}
        self.pressed = 0

    def width(self) -> int:
        return self.columns

    def height(self) -> int:
        return self.rows

    def draw(self, lines: list[str]) -> None:
        self.frames.append(list(lines))

    def read_key(self) -> str:
        assert self.keys, "the screens asked for a key the test did not script"
        if self.pressed in self.before:
            self.rows = self.before[self.pressed]
        self.pressed += 1
        return self.keys.pop(0)


class PlainTerm(WindowTerm):
    """A terminal that reads whole lines, the way the plain form does."""

    def read_line(self, prompt: str, *, echo: bool = True) -> str | None:
        assert self.keys, "the plain form asked for a line the test did not script"
        return self.keys.pop(0)


def tall_inputs(catalog: Catalog, usable_facts: Facts) -> Inputs:
    """The 28-line review of the busiest case."""
    sized = tuple(
        replace(c, download_gb=3.0) if c.id == "openwebui" else c for c in catalog.components
    )
    facts = replace(
        facts_with(usable_facts, None),
        gpu_memory="shared",
        npu_device=True,
        npu_flm_build=True,
        hermes_installed=True,
        hermes_stopped_by_setup=True,
        disks=(Disk("/", 1.0, 500.0),),
    )
    over = (Override("apps.hermes.terminal_tool", True, "--terminal-tool"),)
    return Inputs(replace(catalog, components=sized), facts, None, None, over, "v")


def run_session(inp: Inputs, term: WindowTerm) -> State:
    return Session(inp, term, lambda chosen: {}, plain=False).run()  # type: ignore[arg-type]


def last_row_shown(frame: list[str]) -> bool:
    return any("Warning" in strip_ansi(x) for x in frame[-6:-2]) and not any(
        "more below" in x for x in frame
    )


REVIEW_KEYS = ["ENTER", "ENTER"]  # the type screen, the folder screen: then the review


def test_enter_on_a_tall_review_waits_until_the_last_row_has_been_shown(
    qwen_catalog: Catalog, usable_facts: Facts
) -> None:
    inp = tall_inputs(qwen_catalog, usable_facts)
    term = WindowTerm([*REVIEW_KEYS, "ENTER", "ENTER", "ENTER", "ENTER", "ENTER"])
    state = run_session(inp, term)
    assert flow.outcome(state) is flow.Outcome.DONE
    review = term.frames[len(REVIEW_KEYS) :]  # the draws of the review
    assert len(review) == 2  # the first Enter scrolled and drew again; the second confirmed
    assert all(len(f) <= 23 for f in review)
    first = [strip_ansi(x) for x in review[0]]
    assert any("Installing" in x for x in first)  # the top is what opens
    assert any("more below" in x for x in first)
    assert "Down to see the rest, then Enter to install" in " ".join(first)
    assert not any("Enter start the install" in x for x in first)
    assert not last_row_shown(review[0]) and last_row_shown(review[1])
    assert term.keys == ["ENTER", "ENTER", "ENTER"]  # confirmed on the second Enter


def test_enter_confirms_only_after_the_draw_that_showed_the_last_row(
    qwen_catalog: Catalog, usable_facts: Facts
) -> None:
    inp = tall_inputs(qwen_catalog, usable_facts)
    term = WindowTerm([*REVIEW_KEYS, "END", "ENTER", "q"])
    state = run_session(inp, term)
    assert flow.outcome(state) is flow.Outcome.DONE  # END showed the bottom; Enter confirmed
    last = term.frames[-1]
    assert last_row_shown(last)
    assert "Enter start the install" in " ".join(strip_ansi(x) for x in last)
    assert term.keys == ["q"]


def test_enter_before_the_bottom_scrolls_a_window_and_does_not_confirm(
    qwen_catalog: Catalog, usable_facts: Facts
) -> None:
    inp = tall_inputs(qwen_catalog, usable_facts)
    term = WindowTerm([*REVIEW_KEYS, "ENTER", "q"])
    state = run_session(inp, term)
    # a 28-line review in 24 lines is one window and a bit: one Enter scrolls to the end
    assert flow.outcome(state) is flow.Outcome.QUIT
    assert last_row_shown(term.frames[-1])


def test_up_and_down_scroll_a_row_at_a_time_on_the_review(
    qwen_catalog: Catalog, usable_facts: Facts
) -> None:
    inp = tall_inputs(qwen_catalog, usable_facts)
    term = WindowTerm([*REVIEW_KEYS, "DOWN", "UP", "q"])
    run_session(inp, term)
    top, down, up = (term.frames[len(REVIEW_KEYS) + n] for n in range(3))
    assert down != top and up == top
    assert any("more above" in x for x in down)
    assert not any("more above" in x for x in top)


def test_page_keys_and_home_and_end_scroll_by_a_window(
    qwen_catalog: Catalog, usable_facts: Facts
) -> None:
    inp = tall_inputs(qwen_catalog, usable_facts)
    term = WindowTerm([*REVIEW_KEYS, "PAGE_DOWN", "HOME", "END", "PAGE_UP", "HOME", "q"])
    run_session(inp, term)
    n = len(REVIEW_KEYS)
    frames = term.frames
    assert last_row_shown(frames[n + 1])  # one Page Down reaches the end of a 28-line review
    assert frames[n + 2][:-1] == frames[n][:-1]  # Home (the hint line differs: it was seen)
    assert last_row_shown(frames[n + 3])  # End
    assert frames[n + 4] != frames[n + 3] and not last_row_shown(frames[n + 4])  # Page Up
    assert frames[n + 5] == frames[n + 2]


def test_a_review_that_fits_confirms_at_once(qwen_catalog: Catalog, usable_facts: Facts) -> None:
    inp = Inputs(qwen_catalog, usable_facts, None, None, (), "v")
    term = WindowTerm([*REVIEW_KEYS, "ENTER"])
    state = run_session(inp, term)
    assert flow.outcome(state) is flow.Outcome.DONE
    review = term.frames[len(REVIEW_KEYS)]
    joined = " ".join(strip_ansi(x) for x in review)
    assert "more below" not in joined and "Enter start the install" in joined


def test_going_back_and_returning_resets_the_review(
    qwen_catalog: Catalog, usable_facts: Facts
) -> None:
    inp = tall_inputs(qwen_catalog, usable_facts)
    # see the bottom, go back to the folder screen, come back: Enter must hold again
    term = WindowTerm([*REVIEW_KEYS, "END", "b", "ENTER", "ENTER", "q"])
    state = run_session(inp, term)
    assert flow.outcome(state) is flow.Outcome.QUIT
    n = len(REVIEW_KEYS)
    again = term.frames[n + 3]  # the review, drawn again
    joined = " ".join(strip_ansi(x) for x in again)
    assert "Down to see the rest" in joined and "more below" in joined
    assert term.keys == []  # the second Enter scrolled instead of confirming


def test_a_resize_between_draws_uses_the_new_height(
    qwen_catalog: Catalog, usable_facts: Facts
) -> None:
    inp = tall_inputs(qwen_catalog, usable_facts)
    term = WindowTerm([*REVIEW_KEYS, "DOWN", "DOWN", "q"])
    term.before[len(REVIEW_KEYS) + 1] = 40  # the window grows before the second key
    run_session(inp, term)
    n = len(REVIEW_KEYS)
    assert len(term.frames[n]) <= 23
    assert len(term.frames[n + 1]) <= 23  # the first DOWN, still 24 lines tall
    taller = term.frames[n + 2]  # drawn after the window grew to 40 lines
    assert 24 < len(taller) <= 39
    assert not any("more above" in x or "more below" in x for x in taller)
    assert "Warning" in " ".join(strip_ansi(x) for x in taller)


def test_a_resize_that_makes_a_seen_review_taller_than_the_window_keeps_it_seen(
    qwen_catalog: Catalog, usable_facts: Facts
) -> None:
    inp = tall_inputs(qwen_catalog, usable_facts)
    n = len(REVIEW_KEYS)
    term = WindowTerm([*REVIEW_KEYS, "DOWN", "DOWN", "UP", "ENTER"])
    term.before[n + 1] = 40  # the draw after the second key: the whole review, so it is seen
    term.before[n + 2] = 24  # the draw after the UP: windowed again, with the hint of a seen review
    state = run_session(inp, term)
    windowed = term.frames[-1]
    assert any("more below" in x for x in windowed) and len(windowed) <= 23
    assert "Enter start the install" in " ".join(strip_ansi(x) for x in windowed)
    assert flow.outcome(state) is flow.Outcome.DONE  # still seen: Enter confirmed


FALLBACK_HINT = "make the terminal taller to see the whole review, or q to quit"


@pytest.mark.parametrize("rows", [5, 6])
def test_a_review_on_a_terminal_too_short_for_a_window_holds_enter_and_says_why(
    qwen_catalog: Catalog, usable_facts: Facts, rows: int
) -> None:
    inp = tall_inputs(qwen_catalog, usable_facts)
    n = len(REVIEW_KEYS)
    term = WindowTerm([*REVIEW_KEYS, "ENTER", "ENTER", "ENTER", "END", "ENTER"], height=24)
    term.before[n - 1] = rows  # the review is first drawn at this height
    term.before[n + 2] = 24  # grown after the third held Enter: the next draw is windowed
    state = run_session(inp, term)
    assert flow.outcome(state) is flow.Outcome.DONE and term.keys == []
    short = [" ".join(strip_ansi(x) for x in f) for f in term.frames[n : n + 3]]
    assert all(FALLBACK_HINT in f and "Down to see the rest" not in f for f in short)
    grown = [" ".join(strip_ansi(x) for x in f) for f in term.frames[n + 3 :]]
    assert "Down to see the rest" in grown[0] and FALLBACK_HINT not in grown[0]
    assert "Enter start the install" in grown[-1]


def test_a_one_draw_shrink_to_the_fallback_does_not_mark_an_unseen_review_seen(
    qwen_catalog: Catalog, usable_facts: Facts
) -> None:
    inp = tall_inputs(qwen_catalog, usable_facts)
    n = len(REVIEW_KEYS)
    term = WindowTerm([*REVIEW_KEYS, "UP", "UP", "UP", "ENTER", "q"])
    term.before[n + 1] = 5  # the draw after the second UP
    term.before[n + 2] = 24
    state = run_session(inp, term)
    assert flow.outcome(state) is flow.Outcome.QUIT  # the Enter scrolled; it did not confirm
    assert "Down to see the rest" in " ".join(strip_ansi(x) for x in term.frames[n + 3])


def test_page_home_and_end_change_nothing_on_a_screen_that_is_not_windowed(
    catalog: Catalog, usable_facts: Facts
) -> None:
    inp = Inputs(catalog, usable_facts, None, None, (), "v")
    term = WindowTerm(["?", "PAGE_DOWN", "HOME", "END", "PAGE_UP", "q"], height=1000)
    run_session(inp, term)
    plain, helped, *after = term.frames
    assert helped != plain  # the help text is open
    assert all(f == helped for f in after[:4])  # none of the four keys closed it


def test_the_plain_form_prints_a_tall_review_a_page_at_a_time(
    qwen_catalog: Catalog, usable_facts: Facts
) -> None:
    # the plain form cannot scroll, so a review that does not fit is printed a page
    # at a time: every line of it is printed once, over the pages
    inp = tall_inputs(qwen_catalog, usable_facts)
    at_review = run(start(inp.catalog, inp.facts, over=list(inp.over)), "ENTER", "ENTER")
    whole = render(view(at_review), width=80, plain=True, color=False)
    assert len(whole) > 21  # it does not fit on a terminal of 24 lines
    term = PlainTerm(["", "", "", ""], height=24)
    state = Session(inp, term, lambda c: {}, plain=True).run()  # type: ignore[arg-type]
    assert flow.outcome(state) is flow.Outcome.DONE
    pages = term.frames[2:]  # the draws of the review
    assert len(pages) == 2  # the first Enter turned the page, the second started the install
    assert all(len(page) <= 22 for page in pages)  # a page and its page line fit the terminal
    printed = [line for page in pages for line in page if not line.startswith("-- page")]
    assert printed == whole  # every line of the review was printed, once
    assert pages[0][-1] == "-- page 1, Enter for the next page --"
    assert pages[1][-1] == "-- page 2 --"


def test_the_plain_form_starts_the_install_only_after_the_last_page_is_printed(
    qwen_catalog: Catalog, usable_facts: Facts
) -> None:
    inp = tall_inputs(qwen_catalog, usable_facts)
    # the third Enter only turns the page: the install has not started yet
    term = PlainTerm(["", "", "", "q"], height=24)
    state = Session(inp, term, lambda c: {}, plain=True).run()  # type: ignore[arg-type]
    assert flow.outcome(state) is flow.Outcome.QUIT  # so the install did not start
    assert term.keys == []  # the fourth line was read, so the run went on
    assert term.frames[-1][-1] == "-- page 2 --"  # the last page was printed


def test_the_plain_form_pages_the_review_again_after_it_is_left_and_entered_again(
    qwen_catalog: Catalog, usable_facts: Facts
) -> None:
    inp = tall_inputs(qwen_catalog, usable_facts)
    # "b" goes back to the folder screen; the review is then read from its first page
    term = PlainTerm(["", "", "", "b", "", "", ""], height=24)
    state = Session(inp, term, lambda c: {}, plain=True).run()  # type: ignore[arg-type]
    assert flow.outcome(state) is flow.Outcome.DONE
    markers = [f[-1] for f in term.frames if f and f[-1].startswith("-- page")]
    assert markers == [
        "-- page 1, Enter for the next page --",
        "-- page 2 --",
        "-- page 1, Enter for the next page --",
        "-- page 2 --",
    ]


def test_the_plain_form_does_not_turn_the_page_on_a_line_it_does_not_know(
    qwen_catalog: Catalog, usable_facts: Facts
) -> None:
    inp = tall_inputs(qwen_catalog, usable_facts)
    # a line the review does not act on leaves the page as it was
    term = PlainTerm(["", "", "x", "", "", ""], height=24)
    Session(inp, term, lambda c: {}, plain=True).run()  # type: ignore[arg-type]
    assert term.frames[2] == term.frames[3]  # the screen drawn again is the same page


def test_the_plain_form_keeps_the_save_field_on_its_own_path(
    qwen_catalog: Catalog, usable_facts: Facts, tmp_path: Path
) -> None:
    inp = tall_inputs(qwen_catalog, usable_facts)
    copy = tmp_path / "copy.json"
    term = PlainTerm(["", "", "s", str(copy), "", "", ""], height=24)
    state = Session(inp, term, lambda c: {}, plain=True).run()  # type: ignore[arg-type]
    assert copy.exists()  # the path was committed
    assert flow.outcome(state) is flow.Outcome.DONE
    field = term.frames[3]
    assert any("Type the value" in x for x in field)  # the field is drawn as it always was
    assert not any(x.startswith("-- page") for x in field)


def test_the_plain_form_holds_enter_on_a_terminal_too_short_for_a_page(
    qwen_catalog: Catalog, usable_facts: Facts
) -> None:
    inp = tall_inputs(qwen_catalog, usable_facts)
    # three lines leave no room for a page: Enter is held, but back and quit still work
    term = PlainTerm(["", "", "", "q"], height=3)
    state = Session(inp, term, lambda c: {}, plain=True).run()  # type: ignore[arg-type]
    assert flow.outcome(state) is flow.Outcome.QUIT
    assert term.keys == []  # the Enter was held, so the quit was read
    assert flow.HINT_REVIEW_TALLER in " ".join(term.frames[2])


# ------------------------------------------- #4197 round 2: seen is decided on what is drawn


def joined(frame: list[str]) -> str:
    return " ".join(strip_ansi(x) for x in frame)


def test_a_review_is_never_windowed_under_the_hint_that_asks_for_a_taller_terminal(
    qwen_catalog: Catalog, usable_facts: Facts
) -> None:
    # At 70 columns the long unseen hint wraps to one line more than the "taller" hint, so a
    # terminal of 7 lines used to get a real window under the "make it taller" hint, and
    # scrolling to its end never counted as having seen the review.
    inp = tall_inputs(qwen_catalog, usable_facts)
    n = len(REVIEW_KEYS)
    for width in range(40, 100, 3):
        for rows in range(4, 14):
            term = WindowTerm([*REVIEW_KEYS, "ENTER", "ENTER", "q"], height=rows, width=width)
            term.before[n - 1] = rows
            run_session(inp, term)
            for frame in term.frames[n:]:
                windowed = "more below" in joined(frame) or "more above" in joined(frame)
                says_taller = FALLBACK_HINT in joined(frame)
                assert not (windowed and says_taller), (width, rows)


def test_a_terminal_of_seven_lines_at_70_columns_holds_enter_until_it_is_taller(
    qwen_catalog: Catalog, usable_facts: Facts
) -> None:
    inp = tall_inputs(qwen_catalog, usable_facts)
    n = len(REVIEW_KEYS)
    term = WindowTerm([*REVIEW_KEYS, "ENTER", "END", "ENTER", "END", "ENTER"], height=7, width=70)
    term.before[n + 2] = 24  # grown as the third key is read: the next draw is a window, unseen
    state = run_session(inp, term)
    assert flow.outcome(state) is flow.Outcome.DONE and term.keys == []
    short = term.frames[n : n + 3]
    assert all(FALLBACK_HINT in joined(f) and "more below" not in joined(f) for f in short)
    grown = term.frames[n + 3 :]
    assert "Down to see the rest" in joined(grown[0]) and FALLBACK_HINT not in joined(grown[0])
    assert "Enter start the install" in joined(grown[-1])


def test_the_save_field_cancelled_on_an_unseen_tall_review_still_gates_enter(
    qwen_catalog: Catalog, usable_facts: Facts
) -> None:
    inp = tall_inputs(qwen_catalog, usable_facts)
    # s opens the field, an empty Enter cancels it; the next Enter must scroll, not install
    term = WindowTerm([*REVIEW_KEYS, "s", "ENTER", "ENTER", "q"])
    state = run_session(inp, term)
    assert flow.outcome(state) is flow.Outcome.QUIT
    assert term.keys == []
    assert last_row_shown(term.frames[-1])


def test_a_saved_copy_on_an_unseen_tall_review_does_not_lift_the_gate(
    qwen_catalog: Catalog, usable_facts: Facts, tmp_path: Path
) -> None:
    inp = tall_inputs(qwen_catalog, usable_facts)
    path = str(tmp_path / "copy.json")
    term = WindowTerm([*REVIEW_KEYS, "s", *path, "ENTER", "ENTER", "q"])
    state = run_session(inp, term)
    assert (tmp_path / "copy.json").exists()  # the path was committed
    assert flow.outcome(state) is flow.Outcome.QUIT  # the Enter after it scrolled
    assert term.keys == []
    assert last_row_shown(term.frames[-1])


def windows_to_the_bottom(inp: Inputs, rows: int, width: int) -> int:
    """How many Page Downs it takes to draw the last row of the review."""
    term = WindowTerm([*REVIEW_KEYS, *["PAGE_DOWN"] * 30, "q"], height=rows, width=width)
    term.before[len(REVIEW_KEYS) - 1] = rows
    run_session(inp, term)
    review = term.frames[len(REVIEW_KEYS) :]
    shown = [i for i, f in enumerate(review) if "more below" not in joined(f)]
    assert shown, "the review never reached its bottom"
    return shown[0]


def test_every_enter_of_a_run_is_gated_by_a_draw(
    qwen_catalog: Catalog, usable_facts: Facts
) -> None:
    inp = tall_inputs(qwen_catalog, usable_facts)
    rows = 12
    scrolls = windows_to_the_bottom(inp, rows, 80)
    assert scrolls >= 3  # several windows, or the test says nothing
    term = WindowTerm([*REVIEW_KEYS, *["ENTER"] * (scrolls + 1), "q"], height=rows)
    state = run_session(inp, term)
    assert flow.outcome(state) is flow.Outcome.DONE
    assert term.keys == ["q"]  # the Enter after the last scroll confirmed
    review = term.frames[len(REVIEW_KEYS) :]
    assert len(review) == scrolls + 1  # the first draw, one per scrolling Enter; none to confirm
    assert all("more below" in joined(f) for f in review[:-1])
    assert "more below" not in joined(review[-1])


def test_a_row_that_wraps_to_many_lines_is_reachable_and_counts_only_when_drawn(
    qwen_catalog: Catalog, usable_facts: Facts
) -> None:
    inp = tall_inputs(qwen_catalog, usable_facts)
    width, rows = 40, 12
    n = len(REVIEW_KEYS)
    scrolls = windows_to_the_bottom(inp, rows, width)
    # walking down a window at a time draws every line of the review
    walk = WindowTerm([*REVIEW_KEYS, *["PAGE_DOWN"] * scrolls, "q"], height=rows, width=width)
    walk.before[n - 1] = rows
    session = Session(inp, walk, lambda chosen: {}, plain=False)  # type: ignore[arg-type]
    session.run()
    assert session._frame_info is not None  # the last draw's parts: the review's own lines
    parts = session._frame_info[1]
    assert max(last - first + 1 for first, last in parts.spans) >= 3  # a row of 3+ lines
    body = [strip_ansi(x).rstrip() for x in parts.body]
    drawn = {strip_ansi(x).rstrip() for f in walk.frames[n:] for x in f}
    assert set(body) <= drawn
    # Enter confirms only on the Enter after the draw that held the last line
    term = WindowTerm([*REVIEW_KEYS, *["ENTER"] * (scrolls + 1), "q"], height=rows, width=width)
    term.before[n - 1] = rows
    done = run_session(inp, term)
    assert flow.outcome(done) is flow.Outcome.DONE and term.keys == ["q"]
    frames = [[strip_ansi(x).rstrip() for x in f] for f in term.frames[n:]]
    assert len(frames) == scrolls + 1
    assert all(body[-1] not in f for f in frames[:-1])
    assert body[-1] in frames[-1]


def test_a_review_row_that_wraps_to_many_lines_is_read_a_line_at_a_time(
    qwen_catalog: Catalog, usable_facts: Facts
) -> None:
    # Down moves a row at a time, but a row longer than the window is not skipped
    # over: every line of the review is on screen by the time it is at the bottom
    inp = tall_inputs(qwen_catalog, usable_facts)
    width, rows = 40, 12
    n = len(REVIEW_KEYS)
    term = WindowTerm([*REVIEW_KEYS, *["DOWN"] * 40, "q"], height=rows, width=width)
    term.before[n - 1] = rows
    run_session(inp, term)
    at_review = run(start(inp.catalog, inp.facts, over=list(inp.over)), "ENTER", "ENTER")
    parts = render_parts(view(at_review), width=width, plain=False, color=True)
    body = [strip_ansi(x).rstrip() for x in parts.body]
    drawn = {strip_ansi(x).rstrip() for f in term.frames[n:] for x in f}
    assert max(last - first + 1 for first, last in parts.spans) >= 3  # a row of 3+ lines
    assert set(body) <= drawn  # every line of the review was on screen
