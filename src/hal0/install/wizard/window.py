"""A window onto a screen taller than the terminal. Pure: no input, no output.

The head (title, intro) and the foot (error, field, key hint) stay on screen;
the rows between them scroll. A line above or below the rows says there are
more. The window is one line shorter than the terminal, so the last line of a
draw never scrolls the screen. A row's first line is never hidden under the
"more above" line, because the lines marking the edges are extra, not drawn
over a row.
"""

from __future__ import annotations

from dataclasses import dataclass

from .render import DIM, RESET, Parts

MORE_ABOVE = "   -- more above (Up) --"
MORE_BELOW = "   -- more below (Down) --"
_MIN_ROOM = 4  # lines for the rows, markers included, below which there is no window


@dataclass(frozen=True)
class Frame:
    """What to draw, and where the window stands."""

    lines: list[str]
    top: int  # the first body line shown
    windowed: bool  # False: the whole screen is drawn
    at_bottom: bool  # the last body line is on screen (True when not windowed)
    room: int  # lines available for the rows, markers included
    fallback: bool = False  # too tall and no room for a window: the whole screen is drawn anyway


def _room(parts: Parts, height: int, head: int) -> int:
    return height - 1 - head - len(parts.foot)


def max_top(count: int, room: int) -> int:
    """The largest `top` there is: the one that shows the last line."""
    return 0 if count <= room else count - room + 1


def clamp(top: int, count: int, room: int) -> int:
    return min(max(top, 0), max_top(count, room))


def row_top(spans: list[tuple[int, int]], top: int, count: int, room: int, *, down: bool) -> int:
    """The `top` one row further down or up: a row's first line, or an end.

    A row longer than the window is not skipped over: the move is held to the
    window's step, so the lines of that row that are not on screen yet are shown
    on the way. A row that fits is still moved a row at a time.

    The step is the smallest a window can be, so that the window left behind and
    the window that comes always touch: a window one line taller than the step
    would leave a line unread between them.
    """
    step = max(room - 2, 1)
    if down:
        later = [first for first, _ in spans if first > top]
        target = later[0] if later else count
        return clamp(min(target, top + step), count, room)
    earlier = [first for first, _ in spans if first < top]
    target = earlier[-1] if earlier else 0
    return clamp(max(target, top - step), count, room)


def follow(top: int, span: tuple[int, int], count: int, room: int) -> int:
    """`top` moved, if need be, so the lines of `span` are on screen."""
    inner = room - 2  # both markers up: always enough
    first, last = span
    if first < top or last - first > inner:
        top = first
    elif last > top + inner:
        top = last - inner
    return clamp(top, count, room)


def show(
    parts: Parts,
    *,
    height: int,
    width: int,
    top: int,
    color: bool,
    span: tuple[int, int] | None = None,
    bottom: bool = False,
) -> Frame:
    """The lines to draw on a terminal `height` lines tall.

    `span` is a row that must be on screen; `bottom` pins the window to the end.
    """
    count = len(parts.body)
    head = parts.head
    if len(head) + count + len(parts.foot) <= height - 1:
        return Frame(parts.lines(), 0, False, True, count)
    room = _room(parts, height, len(head))
    if room < _MIN_ROOM:
        head = []  # a very short terminal: the rows and the hint matter more
        room = _room(parts, height, 0)
    if room < _MIN_ROOM:
        return Frame(parts.lines(), 0, False, True, count, fallback=True)
    top = max_top(count, room) if bottom else clamp(top, count, room)
    if span is not None and not bottom:
        top = follow(top, span, count, room)
    above = top > 0
    size = room - above
    below = top + size < count
    size -= below
    lines = list(head)
    if above:
        lines.append(_marker(MORE_ABOVE, width, color))
    lines.extend(parts.body[top : top + size])
    if below:
        lines.append(_marker(MORE_BELOW, width, color))
    lines.extend(parts.foot)
    return Frame(lines, top, True, not below, room)


def _marker(text: str, width: int, color: bool) -> str:
    text = text[: max(width - 1, 1)]
    return f"{DIM}{text}{RESET}" if color else text
