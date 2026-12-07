# ADR-0066: A fresh install is reachable on the LAN and locked by default

## Status

**ACCEPTED (2026-12-07).** Records the operator's decision of 2026-12-01,
and the operator accepted this record on 2026-12-07 (both Decision comments
are on #4387). Nothing below is built yet. It amends ADR-0012
(Remove auth and Caddy entirely) for what a fresh install does. It does not
change what an existing install does.

## Context

ADR-0012 removed hal0's own sign-in and left access control to a proxy the
operator runs. Since then the API has regained a key gate, but it ships off:

- `require_auth_enabled()` falls back to OFF when neither `HAL0_REQUIRE_AUTH`
  nor `[security].require_auth` is set, "trusted-LAN open"
  (`src/hal0/api/auth.py:254-264`; the key's schema text is at
  `src/hal0/config/schema.py:4449-4456`).
- The installer seeds a LAN-reachable bind, `0.0.0.0`, into
  `/etc/hal0/api.env` as `HAL0_BIND_HOST`; a bare `hal0 serve` binds loopback
  (`src/hal0/config/network.py:49-58`).
- Route classes decide what a key opens (`src/hal0/security/exposure.py`).

So a fresh install today is reachable on the LAN and open unless the operator
turns enforcement on. The v1.10.0 installer work changes what a fresh install
does (#4030, #4048 admin key shown once on the terminal, #4056 the chat front
end's own sign-in), so the access posture of a fresh install should be decided
and recorded with it instead of inherited from 2026-07-19.

## Decision

1. **A fresh install is reachable on the LAN and locked.** The installer
   binds the API past loopback, as it does now, and writes
   `[security].require_auth = true`, so sign-in is enforced for every route
   class that needs it from the first start. The admin key that signs in is
   the one #4048 creates and shows once on the terminal.
2. **The setup wizard offers a stricter option.** It states in plain words what
   each choice allows. The stricter choice binds loopback only
   (`HAL0_BIND_HOST=127.0.0.1`) and keeps `require_auth = true`. Reaching the
   box from another machine is then the operator's act, through a proxy or a
   tunnel as ADR-0012 describes.
3. **An existing install keeps its setting.** An upgrade never writes
   `[security].require_auth`, the bind host or the admin key. `hal0 doctor`
   and the dashboard warn when an install is reachable past loopback with
   enforcement off, name the setting, and say how to change it.
4. **No setting is removed.** `HAL0_REQUIRE_AUTH`, `[security].require_auth`
   and `HAL0_BIND_HOST` keep their meaning and their precedence. Only what the
   installer writes on a fresh install changes.
5. **The unattended installer** follows the same defaults, with flags to pick
   the stricter option or to turn enforcement off. Turning it off is stated in
   the install log.

## Rejected

- **Locked and loopback only for everyone.** Safest, but a box whose job is to
  serve models to other machines then needs a proxy before it does anything.
- **Reachable and open, as today, with a stronger warning.** Leaves the
  safe posture to the operator's reading of a warning.
- **Locking existing installs on upgrade.** It would change a working box's
  access without its operator's word. A warning is the contract for them.

## Consequences

- A fresh install needs the admin key to use the dashboard and the admin
  routes, from the first run. The first-run flow must show how to sign in
  before it asks for anything (#4048, #4050).
- The breaking-notes list of the v1.10.0 release gets a line, since the
  published one-liner changes what a fresh box does.
- Docs that describe a trusted-LAN default (`docs/operate/auth.mdx`) change
  with the implementing pull request.
- The real-install test matrix (#4030) asserts the fresh-install posture and
  the stricter option, and that an upgraded box keeps its prior setting.

## Relationship to other records

- Amends ADR-0012 for fresh installs. The Status note of ADR-0012 stays
  accurate for an install that never enabled enforcement.
- Keeps ADR-0043 and ADR-0065 as they are: key tiers and the bundled agent's
  account are unchanged.
- Issue: #4387.
