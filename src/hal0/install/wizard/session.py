"""The screens on an open terminal: the draw, read and press loop.

It owns the signal handling for a run, the plain (numbered) form's mapping from
typed lines to keys, and the saved copy of the answers. It never writes the
final document and does not know the command line.
"""

from __future__ import annotations

import contextlib
import re
import signal
import termios
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from types import FrameType

from . import flow
from .catalog import Catalog
from .document import Document, DocumentError, Override, get, write_document
from .facts import Facts
from .flow_model import Outcome, Row, Screen, State, View
from .render import Parts, render, render_parts
from .term import Terminal, TerminalUnavailable
from .window import Frame, clamp, row_top, show

_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)

# Up and Down first; the four after them move by a window.
_SCROLL_KEYS = ("UP", "DOWN", "PAGE_UP", "PAGE_DOWN", "HOME", "END")

# Lines a page of the plain form leaves free: the page line, the blank line the
# draw adds under it, and the line the input prompt takes.
_PLAIN_RESERVED = 3

MakeDocument = Callable[[Mapping[str, object]], Document]


class Interrupted(Exception):
    """A signal, Ctrl-C, end of input or a lost terminal ended the run."""


@dataclass(frozen=True)
class Inputs:
    catalog: Catalog
    facts: Facts
    saved: Document | None
    given: Document | None
    over: tuple[Override, ...]
    hal0_version: str
    facts_known: bool = True
    mode: str = ""


@contextlib.contextmanager
def _raising_signals() -> Iterator[None]:
    """Turn SIGINT, SIGTERM and SIGHUP into an exception, then put the old handlers back."""

    def raise_interrupt(signum: int, frame: FrameType | None) -> None:
        raise Interrupted

    previous: dict[signal.Signals, object] = {}
    try:
        for sig in _SIGNALS:
            previous[sig] = signal.signal(sig, raise_interrupt)
    except ValueError:  # not the main thread: no handlers to install
        pass
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)  # type: ignore[arg-type]


def _wants_plain(environ: Mapping[str, str]) -> bool:
    return (
        environ.get("HAL0_PLAIN") == "1"
        or bool(environ.get("NO_COLOR"))
        or environ.get("TERM", "") in ("", "dumb")
    )


def _numbered(rows: Sequence[Row], number: str) -> int | None:
    """The index of the Nth row that is not an information row."""
    chosen = [i for i, row in enumerate(rows) if row.kind != "info"]
    n = int(number)
    return chosen[n - 1] if 1 <= n <= len(chosen) else None


def plain_keys(line: str, view: View) -> tuple[int | None, list[str]]:
    """Turn one typed line into (a row to move the cursor to, keys to press)."""
    if view.editing is not None:
        return None, [*line, "ENTER"]
    text = line.strip()
    if not text:
        return None, ["ENTER"]
    if text in ("b", "q", "?", "s"):
        return None, [text]
    asking = text.startswith("?")
    digits = text[1:] if asking else text
    if not (digits.isascii() and digits.isdigit()):
        return None, []
    index = _numbered(view.rows, digits)
    if index is None:
        return None, []
    if asking:
        return index, ["?"]
    return index, ["ENTER" if view.rows[index].kind == "choice" else "SPACE"]


_UNCHECKED = "This box could not be checked, so some choices may not suit it."


def _intro_notes(inp: Inputs) -> tuple[str, ...]:
    """Lines added to the first screen's intro."""
    earlier = _earlier_note(inp)
    return (*(() if earlier is None else (earlier,)), *(() if inp.facts_known else (_UNCHECKED,)))


def _earlier_note(inp: Inputs) -> str | None:
    """The intro line for a fresh install that was given saved answers."""
    if inp.saved is None or inp.facts.install_state != "fresh":
        return None
    saved_at = get(inp.saved, "meta.saved_at")
    day = saved_at[:10] if isinstance(saved_at, str) and len(saved_at) >= 10 else ""
    when = day if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) else "an unknown date"
    return f"Filled in from answers from an earlier install on {when}."


class Session:
    """One run of the screens on an open terminal."""

    def __init__(self, inp: Inputs, term: Terminal, document: MakeDocument, *, plain: bool) -> None:
        self.inp = inp
        self.document = document
        self.term = term
        self.plain = plain
        self.notice: str | None = None
        self._screen: flow.Screen | None = None  # the screen of the last draw
        self._top = 0  # the first row line shown, on a screen taller than the terminal
        self._seen = False  # this visit of the review has shown its last row
        self._offset = 0  # the first review line not printed yet, in the plain form
        self._next = 0  # the first line of the page after the one on screen
        self._pages = 0  # the pages of the review printed in this visit
        self._printed = False  # this visit of the review has printed its last page
        self._width = 0  # the width of the last draw: a new one wraps the rows again
        self._frame_info: tuple[Frame, Parts] | None = None

    def _view(self, state: State, first: Screen, notes: tuple[str, ...]) -> View:
        shown = flow.view(state)
        if state.screen is first:
            shown = replace(shown, intro=(*shown.intro, *notes))
        if self.notice is not None and shown.error is None:
            shown = replace(shown, error=self.notice)
        return shown

    @staticmethod
    def _terminal_call[T](call: Callable[[], T]) -> T:
        """Run one of the terminal's own calls; a lost terminal is an interruption.

        Only errors raised by these calls mean that. Any other exception from the
        screens is a bug and must reach the caller's last-resort handler.
        """
        try:
            return call()
        except (OSError, termios.error):
            raise Interrupted from None

    def _keys(self, state: State, shown: View) -> tuple[State, list[str]]:
        if not self.plain:
            key = self._terminal_call(self.term.read_key)
            if key in ("INTERRUPT", "EOF"):
                raise Interrupted
            return state, [key]
        secret = flow.secret_field_open(state)
        line = self._terminal_call(partial(self.term.read_line, "> ", echo=not secret))
        if line is None:
            raise Interrupted
        cursor, keys = plain_keys(line, shown)
        return (state if cursor is None else replace(state, cursor=cursor)), keys

    def _save_copy(self, state: State) -> None:
        path = flow.chosen(state).get(flow.SAVE_COPY_KEY)
        if path is None:
            return
        try:
            write_document(self.document(flow.chosen(state)), Path(str(path)))
            self.notice = None
        except DocumentError as exc:
            self.notice = str(exc)

    def _press(self, state: State, key: str) -> State:
        """Press a key; write the copy each time the save field is confirmed."""
        saving = flow.save_field_open(state)
        after = flow.press(state, key)
        # Confirming a good path is the only thing that replaces the answers while
        # the field is open; a cancelled or refused entry leaves them as they were.
        if saving and after.editing is None and after.answers is not state.answers:
            self._save_copy(after)
        return after

    def _frame(self, state: State, shown: View) -> list[str]:
        """The lines to draw: the whole screen, a page of it, or a window onto it.

        Only the cursor form windows; the plain form pages a review that does not
        fit on the terminal. A window follows the cursor row; on the review, which
        has no cursor, it moves only with the scroll keys. On the review the key
        hint says how to see the rest until the last row has been on screen.
        """
        width = self._terminal_call(self.term.width)
        if state.screen is not self._screen:  # a new visit: start at the top, nothing seen
            self._screen = state.screen
            self._top = 0
            self._seen = False
            self._offset = 0
            self._next = 0
            self._pages = 0
            self._printed = False
            self._frame_info = None
        if width != self._width:  # the rows are wrapped again: the visit starts over
            self._width = width
            self._top = 0
            self._seen = False
            self._offset = 0
            self._next = 0
            self._pages = 0
            self._printed = False
        if self.plain:
            return self._plain_frame(state, shown, width)
        height = self._terminal_call(self.term.height)
        review = state.screen is flow.Screen.REVIEW
        parts = render_parts(shown, width=width, plain=False, color=True)
        gated = review and not self._seen and state.editing is None
        if gated and len(parts.lines()) > height - 1:
            parts = render_parts(
                replace(shown, hint=flow.HINT_REVIEW_UNSEEN), width=width, plain=False, color=True
            )
        frame = self._window(state, parts, width, height, review)
        if review and frame.fallback:
            # No room for a window, judged with the hint that goes with an unseen review: the
            # review cannot be seen, so Enter is held (see `_key`) and the hint says why. The
            # whole screen is drawn either way, so only its hint changes.
            if state.editing is None:
                parts = render_parts(
                    replace(shown, hint=flow.HINT_REVIEW_TALLER),
                    width=width,
                    plain=False,
                    color=True,
                )
                frame = replace(frame, lines=parts.lines())
        elif review and frame.at_bottom and not self._seen and state.editing is None:
            self._seen = True
            if frame.windowed:  # the hint now says Enter installs
                parts = render_parts(shown, width=width, plain=False, color=True)
                frame = self._window(state, parts, width, height, review)
        self._frame_info = (frame, parts)
        return frame.lines

    def _plain_frame(self, state: State, shown: View, width: int) -> list[str]:
        """The plain form's screen: the whole screen, or one page of a tall review.

        The plain form cannot scroll: a screen taller than the terminal prints its
        first lines above the top of the terminal, out of sight. A review that does
        not fit is printed a page at a time instead, and Enter turns the page until
        the last page has been printed.

        The page is a slice of the lines the review already draws, and the next page
        starts where the last one ended: a terminal that changes size between two
        pages then shows more or fewer lines, never a line that was not shown. The
        offset moves only when an Enter turns the page, so a screen drawn again for
        any other reason shows the same page.
        """
        if state.screen is not flow.Screen.REVIEW or state.editing is not None:
            return render(shown, width=width, plain=True, color=False)
        height = self._terminal_call(self.term.height)
        size = height - _PLAIN_RESERVED
        if size < 1:  # no room for a page: the review cannot be read on this terminal
            self._printed = False  # so Enter is held until the terminal is taller
            hint = f" {flow.HINT_REVIEW_TALLER}"
            return [hint[: max(width - 1, 1)]]
        lines = render(shown, width=width, plain=True, color=False)
        if len(lines) <= size:
            self._offset, self._next, self._printed = 0, 0, True  # it fits: Enter starts it
            return lines
        start = self._offset
        if start >= len(lines):  # the whole review was printed: show its last page again
            start = max(len(lines) - size, 0)
        page = lines[start : start + size]
        self._next = start + len(page)
        self._printed = self._next >= len(lines)  # the last page is printed by this draw
        marker = f"-- page {self._pages + 1}"
        if not self._printed:
            marker += ", Enter for the next page"
        marker += " --"
        return [*page, marker[: max(width - 1, 1)]]

    def _window(self, state: State, parts: Parts, width: int, height: int, review: bool) -> Frame:
        span = None
        if not review and state.cursor < len(parts.spans):
            span = parts.spans[state.cursor]
        frame = show(
            parts,
            height=height,
            width=width,
            top=self._top,
            color=True,
            span=span,
            bottom=state.editing is not None,
        )
        if state.editing is None:  # an open field pins the window to the end; keep `top` as it was
            self._top = frame.top
        return frame

    def _gated(self, state: State) -> bool:
        """Whether Enter on the review must wait: its last row has not been shown."""
        info = self._frame_info
        return (
            state.screen is flow.Screen.REVIEW
            and info is not None
            and info[0].windowed
            and not self._seen
            and state.editing is None
        )

    def _scroll(self, key: str) -> None:
        """Move the review's window; the next draw clamps it."""
        info = self._frame_info
        assert info is not None
        frame, parts = info
        count, room = len(parts.body), frame.room
        page = max(room - 2, 1)
        if key == "HOME":
            top = 0
        elif key == "END":
            top = count
        elif key == "PAGE_UP":
            top = self._top - page
        elif key == "PAGE_DOWN":
            top = self._top + page
        else:
            top = row_top(parts.spans, self._top, count, room, down=key == "DOWN")
        self._top = clamp(top, count, room)

    def _plain_gated(self, state: State) -> bool:
        """Whether Enter on the review must wait: its last page has not been printed."""
        return state.screen is flow.Screen.REVIEW and state.editing is None and not self._printed

    def _key(self, state: State, key: str) -> State:
        """One key: a scroll or a held Enter on a window, else the screens' own."""
        if self.plain:
            if key == "ENTER" and self._plain_gated(state):
                self._offset = self._next  # the next page starts where this one ended
                self._pages += 1
                return state
            return self._press(state, key)
        info = self._frame_info
        if info is None:
            return self._press(state, key)
        frame = info[0]
        if key in _SCROLL_KEYS[2:] and (not frame.windowed or state.editing is not None):
            return state  # nothing to scroll: as before these keys were decoded
        if state.editing is not None:
            return self._press(state, key)
        if state.screen is flow.Screen.REVIEW and frame.fallback and key == "ENTER":
            return state  # the review cannot be shown: it cannot be confirmed
        if not frame.windowed:
            return self._press(state, key)
        if state.screen is flow.Screen.REVIEW:
            if key in _SCROLL_KEYS:
                self._scroll(key)
                return state
            if key == "ENTER" and self._gated(state):
                self._scroll("PAGE_DOWN")
                return state
            return self._press(state, key)
        if key in _SCROLL_KEYS[2:]:  # a window of rows is a number of cursor moves
            rows = len(info[1].spans)
            count = {"HOME": rows, "END": rows}.get(key, max(info[0].room - 2, 1))
            for _ in range(count):
                state = self._press(state, "UP" if key in ("HOME", "PAGE_UP") else "DOWN")
            return state
        return self._press(state, key)

    def run(self) -> State:
        inp = self.inp
        state = flow.start(
            inp.catalog, inp.facts, saved=inp.saved, given=inp.given, over=inp.over, mode=inp.mode
        )
        first, notes = state.screen, _intro_notes(inp)
        while flow.outcome(state) is Outcome.RUNNING:
            shown = self._view(state, first, notes)
            lines = self._frame(state, shown)
            self._terminal_call(partial(self.term.draw, lines))
            state, keys = self._keys(state, shown)
            self.notice = None  # a failed save is shown once, until the next key
            for key in keys:
                state = self._key(state, key)
        return state


def run_screens(
    inp: Inputs, tty: str, environ: Mapping[str, str], document: MakeDocument
) -> State | None:
    """Run the screens; None when the terminal could not be used after all."""
    plain = _wants_plain(environ)
    try:
        with _raising_signals(), Terminal(tty, raw=not plain) as term:
            return Session(inp, term, document, plain=plain).run()
    except TerminalUnavailable:
        return None
