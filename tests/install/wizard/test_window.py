"""The window onto a screen taller than the terminal (#4197): the pure part, the keys,
and a cursor screen whose window follows its cursor."""

from __future__ import annotations

import pytest

from hal0.install.wizard.catalog import Catalog
from hal0.install.wizard.facts import Facts
from hal0.install.wizard.render import Parts, strip_ansi
from hal0.install.wizard.session import Inputs, Session
from hal0.install.wizard.term import decode_keys
from hal0.install.wizard.window import clamp, follow, max_top, row_top, show

from .test_resolved_starter import WindowTerm


def parts(rows: int, head: int = 3, foot: int = 2) -> Parts:
    body = [f"row {i}" for i in range(rows)]
    return Parts(
        [f"head {i}" for i in range(head)],
        body,
        [f"foot {i}" for i in range(foot)],
        [(i, i + 1) for i in range(rows)],
    )


def test_a_screen_that_fits_is_drawn_whole() -> None:
    p = parts(rows=10)  # 15 lines, 15 <= 24 - 1
    frame = show(p, height=24, width=80, top=5, color=False)
    assert frame.lines == p.lines() and not frame.windowed and frame.at_bottom


def test_a_screen_as_tall_as_the_terminal_is_windowed() -> None:
    p = parts(rows=19)  # 24 lines: drawing them would scroll the first one away
    frame = show(p, height=24, width=80, top=0, color=False)
    assert frame.windowed and len(frame.lines) == 23


@pytest.mark.parametrize("rows", [20, 30, 100])
def test_every_row_is_reached_and_the_head_and_foot_stay(rows: int) -> None:
    p = parts(rows)
    seen: set[str] = set()
    top = 0
    while True:
        frame = show(p, height=24, width=80, top=top, color=False)
        assert len(frame.lines) <= 23
        assert frame.lines[:3] == p.head and frame.lines[-2:] == p.foot
        seen.update(frame.lines)
        if frame.at_bottom:
            break
        top = row_top(p.spans, frame.top, rows, frame.room, down=True)
    assert set(p.body) <= seen


def test_the_edges_are_marked() -> None:
    p = parts(rows=40)
    first = show(p, height=24, width=80, top=0, color=False)
    middle = show(p, height=24, width=80, top=10, color=False)
    last = show(p, height=24, width=80, top=999, color=False)
    assert "more below" in first.lines[-3] and not any("more above" in x for x in first.lines)
    assert "more above" in middle.lines[3] and "more below" in middle.lines[-3]
    assert "more above" in last.lines[3] and not any("more below" in x for x in last.lines)
    assert last.lines[-3] == "row 39" and last.at_bottom and not first.at_bottom


def test_a_row_is_never_hidden_under_the_edge_line() -> None:
    p = parts(rows=40)
    for top in range(0, 25):
        frame = show(p, height=24, width=80, top=top, color=False)
        shown = [x for x in frame.lines if x.startswith("row ")]
        assert shown[0] == f"row {frame.top}"


def test_a_short_terminal_drops_the_head_before_it_drops_the_rows() -> None:
    p = parts(rows=30, head=8, foot=3)
    frame = show(p, height=10, width=80, top=0, color=False)
    assert frame.windowed and len(frame.lines) <= 9
    assert frame.lines[-3:] == p.foot and frame.lines[0] != "head 0"


def test_a_terminal_too_short_for_any_window_draws_the_whole_screen() -> None:
    p = parts(rows=30, head=2, foot=4)
    frame = show(p, height=6, width=80, top=0, color=False)
    assert not frame.windowed and frame.fallback and frame.lines == p.lines()


def test_a_window_needs_four_lines_for_the_rows() -> None:
    p = parts(rows=30, head=2, foot=2)  # the head is dropped before the rows are
    assert show(p, height=6, width=80, top=0, color=False).fallback  # 3 lines of room
    frame = show(p, height=7, width=80, top=0, color=False)  # 4 lines of room
    assert frame.windowed and not frame.fallback and len(frame.lines) == 6


def test_a_screen_that_fits_is_not_a_fallback() -> None:
    assert not show(parts(rows=2), height=24, width=80, top=0, color=False).fallback


def test_bottom_pins_the_window_to_the_end() -> None:
    p = parts(rows=40)
    frame = show(p, height=24, width=80, top=0, color=False, bottom=True)
    assert frame.at_bottom and frame.lines[-3] == "row 39"


def test_a_row_longer_than_the_window_is_not_skipped_over() -> None:
    # a row of five lines in a window that shows two: Down shows the row, not the
    # next row, so that no line of it is left unread
    spans = [(0, 5), (5, 6)]
    count, room = 6, 4
    assert row_top(spans, 0, count, room, down=True) == 2
    assert row_top(spans, 2, count, room, down=True) == 3
    assert row_top(spans, 2, count, room, down=False) == 0


def test_follow_brings_a_span_on_screen() -> None:
    room = 18
    assert follow(0, (30, 31), 40, room) == clamp(31 - (room - 2), 40, room)
    assert follow(20, (3, 4), 40, room) == 3
    assert follow(5, (6, 7), 40, room) == 5  # already visible: stays
    assert max_top(10, 18) == 0


@pytest.mark.parametrize(
    ("raw", "keys"),
    [
        (b"\x1b[5~", ["PAGE_UP"]),
        (b"\x1b[6~", ["PAGE_DOWN"]),
        (b"\x1b[H", ["HOME"]),
        (b"\x1b[F", ["END"]),
        (b"\x1b[1~", ["HOME"]),
        (b"\x1b[4~", ["END"]),
        (b"\x1b[7~", ["HOME"]),
        (b"\x1b[8~", ["END"]),
        (b"\x1bOH", ["HOME"]),
        (b"\x1bOF", ["END"]),
        (b"\x1b[3~", []),  # Delete is still swallowed
        (b"\x1b[1;5A", []),  # a modified arrow is still swallowed
        (b"\x1b[A\x1b[B", ["UP", "DOWN"]),
    ],
)
def test_decode_page_home_and_end(raw: bytes, keys: list[str]) -> None:
    assert decode_keys(raw) == (keys, b"")


def cursor_inputs(catalog: Catalog, facts: Facts) -> Inputs:
    return Inputs(catalog, facts, None, None, (), "v")


def run_cursor_screen(inp: Inputs, keys: list[str], height: int) -> list[list[str]]:
    term = WindowTerm([*keys, "q"], height=height)
    Session(inp, term, lambda c: {}, plain=False).run()  # type: ignore[arg-type]
    return term.frames


def test_a_cursor_screen_keeps_its_selected_row_on_screen(
    catalog: Catalog, usable_facts: Facts
) -> None:
    inp = cursor_inputs(catalog, usable_facts)
    frames = run_cursor_screen(inp, ["DOWN", "DOWN", "DOWN", "UP", "UP", "UP"], height=8)
    assert any("more" in strip_ansi(x) for f in frames for x in f)  # it did window
    for frame in frames:
        assert len(frame) <= 7
        assert any(strip_ansi(x).startswith(" > ") for x in frame)


def test_page_and_end_keys_move_a_cursor_screens_cursor(
    catalog: Catalog, usable_facts: Facts
) -> None:
    inp = cursor_inputs(catalog, usable_facts)
    frames = run_cursor_screen(inp, ["END", "HOME", "PAGE_DOWN", "PAGE_UP"], height=8)
    selected = [next(strip_ansi(x) for x in f if strip_ansi(x).startswith(" > ")) for f in frames]
    assert selected[1] != selected[0]  # End moved to the last row
    assert selected[2] == selected[0]  # Home came back
    assert selected[3] != selected[2] and selected[4] == selected[2]
