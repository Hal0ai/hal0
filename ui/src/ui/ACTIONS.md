# Action icons

One icon per verb, used everywhere. A row, a table or a drawer shows an action as an
icon-only `IconButton`; the `label` is the accessible name and the tooltip, and carries the
object's name where the row has one ("Unload agent").

| Verb | Icon | Tone | Place |
| --- | --- | --- | --- |
| load, start | `play` | `framed="ok"` for a start in a list | primary action, first |
| stop, unload | `stop` | none | next to restart |
| restart, reload | `refresh` | none | after stop |
| pull, download | `download` | none | |
| export | `export` | none | |
| import | `import` | none | |
| repair, fix | `tool` | none | tooltip says what it repairs |
| edit, rename | `edit` | none | |
| swap | `put` | none | |
| logs | `file` | none | |
| copy | `copy` | none | |
| mark wrong | `x` | none | memory drawer, beside edit |
| restore | `back` | none | replaces mark wrong |
| delete, remove | `trash` | `tone="danger"` | last, apart from the others |
| more | `dots` | none | opens a `Menu`, always the last control |

## Rules

- Two verbs never share an icon in one row or one drawer bar. Stop and unload stay distinct
  from delete.
- Order in a drawer bar: primary action first, the quiet ones after, delete last.
- `pending` and `disabledReason` stay as they were: the tip says why a button is off.
- A `Menu` is read, not scanned: every action item keeps its text label and carries the verb's
  icon beside it. A choice among items (a project in a move-to list) carries a check instead.
- Settings > Updates `Install` (pin a version) stays a text button and has no icon: it names the verb the confirm repeats. While the version box is empty it is off, and the row says why in text.
- A confirmation dialog keeps text buttons: a confirm must say what it does.
- Where the icon alone does not say enough (repair, restart gateway), the tooltip carries the
  full sentence.
- Every icon-only `<button>` carries `data-tip` as well as `aria-label`; `IconButton` does both. The lint fails a native button with an `aria-label` and no `data-tip`.
- `src/ui/__tests__/action-icons.test.ts` fails when a `<Button>` in `areas/**` renders
  `COPY.action.<verb>` text for a verb in this table. Dialog footers are on its allow-list.
