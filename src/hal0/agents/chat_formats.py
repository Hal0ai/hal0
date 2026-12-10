"""The hal0-owned part of a Hermes profile's instructions: the formats the 2.0 chat shows.

One short section, fenced by two marker lines, goes at the end of a profile's ``SOUL.md``.
Everything outside the markers is the operator's (or Hermes's) and is never touched:

* :func:`with_section` returns text with the section appended, or the section replaced in
  place when the markers are already there. Running it again changes nothing.
* :func:`ensure_section` does that to a profile's ``SOUL.md`` on disk. It skips a file that is
  absent (Hermes seeds it), unreadable, or would pass the instructions size cap.

The default profile gets the section through its rendered template (see
``hermes_provision._phase_context_link``); a profile created from the UI gets it once, in
``hermes_profile_create.create_profile``. An operator who edits the default profile's file
keeps their text as it is; nothing here rewrites an operator-edited file.
"""

from __future__ import annotations

from pathlib import Path

from hal0.security import nofollow

BEGIN = "<!-- hal0:chat-formats:begin -->"
END = "<!-- hal0:chat-formats:end -->"

#: Kept short on purpose: it is read on every turn.
BODY = """\
# Chat formats

The hal0 chat shows rich formatting. Use it when it helps, and plain text otherwise.

- Table: to compare things, or to list items that each have fields (slots, models, runs).
- Code block with a language: for every command, path or config the reader may copy.
- Callout: `> [!WARNING]` before a risky step, `> [!NOTE]` or `> [!TIP]` for an aside.
- Task list: `- [ ]` for steps the reader still has to do.
- Short lists and headings for long answers. Keep short answers short.

Never put a table in a code block, and never use HTML for layout.
"""

SECTION = f"{BEGIN}\n{BODY}{END}\n"


def with_section(text: str) -> str:
    """``text`` with the section at its end, or its markers' contents refreshed in place."""
    start = text.find(BEGIN)
    if start != -1:
        end = text.find(END, start)
        if end != -1:
            end += len(END)
            if text[end : end + 1] == "\n":
                end += 1
            return text[:start] + SECTION + text[end:]
    base = text.rstrip("\n")
    return f"{base}\n\n{SECTION}" if base else SECTION


def ensure_section(path: Path, *, cap: int | None = None) -> bool:
    """Put the section into the file at ``path``; True when the file changed."""
    try:
        current = nofollow.read_text(path)
    except (OSError, UnicodeDecodeError):
        return False
    if current is None:
        return False
    updated = with_section(current)
    if updated == current:
        return False
    if cap is not None and len(updated.encode("utf-8")) > cap:
        return False
    try:
        nofollow.write_file(path, updated, create_dirs=False)
    except OSError:
        return False
    return True
