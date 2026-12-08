# ADR-0071: Built-in profiles are edited in place, beside the shipped values

## Status

**PROPOSED (2026-12-08).** The operator approved the behaviour in the
prototype (version 8); this record is the storage decision behind it.

## Context

Built-in profiles come from code on every load and win over a same-named entry
in `profiles.toml`. An edit therefore had nowhere to live, and the only route
was to duplicate the profile under a new name. The approved design lets a person
edit a built-in where it is, see that it was edited, learn when a release ships
a newer default, and restore the shipped values.

## Decision

An edit of a built-in is written to `profiles.toml` under the built-in's own
name, with a `seed_stamp` table recording a short hash of the shipped values at
the time of the edit. On load, a built-in entry on disk counts as an edit only
when it has a stamp and differs from the shipped values. A file that froze a
stale copy of a built-in in an older release has no stamp, so the shipped
values still win there.

- A profile row carries `edited`, `default_updated` (the stamp no longer
  matches the shipped values) and `default` (the shipped values).
- `PUT /api/profiles/{name}` accepts a built-in. An edit that returns to the
  shipped values drops the edit.
- `POST /api/profiles/{name}/restore` removes the edit and the stamp.
- Deleting a built-in is still refused. Renaming one is not offered.
- A newer shipped default never replaces an edit; the row says one is waiting.

## Consequences

A downgrade to a release without this record reads the edited entry as an
ordinary entry that the shipped values override, so the edit is ignored, not
lost. No migration is needed. The stamp table is rewritten on every save and is
absent when nothing is edited.
