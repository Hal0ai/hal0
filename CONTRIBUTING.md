# Contributing to hal0

hal0 is licensed [Apache 2.0](./LICENSE). The current version is in
[`CHANGELOG.md`](./CHANGELOG.md) — this file deliberately does not repeat it,
because a version pinned here goes stale on every cut and has (it said
`v1.0.0-rc.6` for six releases). The runtime model is one podman container per
slot.

Pull requests from outside contributors are welcome. A maintainer reviews
each one and may merge it. For a large change, open an issue first so the
approach can be agreed before you write it. Every PR needs:

- **Sign off every commit** — `git commit -s` (Developer Certificate of
  Origin; see [below](#developer-certificate-of-origin-dco))
- One PR per feature; small, reviewable diffs
- Run `make lint test` before pushing
- Update the maintainer planning doc (`docs/.devdocs/PLAN.md`, local-only) if your change moves the scope
- Slot/dispatcher/provider changes require unit tests plus a real-runtime
  pass on a real box (`make release-test` against a test host running
  your build, with the affected row reading `pass` rather than `skip` —
  see [γ](#γ--release-gate-make-release-test). γ has rows only for
  vulkan, rocm, flm, moonshine and kokoro; for a provider it does not
  cover (e.g. qwen3tts, comfyui, CUDA), say so in the PR and describe the
  manual check you ran. Tier-1 reliability is non-negotiable)
- UI changes need Playwright coverage for any new critical path

## Anti-scar rules

hal0's architecture is sound, but rapid iteration leaves *scars*: dead
abstractions, duplicate sources of truth, oversized modules, divergent
implementations, stale docs, and shims that outlive their purpose. These
rules keep new work from adding scars. They apply to every PR — CI
enforces the ones marked **(gated)**.

1. **One owner per fact.** Every fact — a config value, a slot roster, a
   model-store path, a port claim — has exactly one authoritative home.
   Any other place that needs it derives a view; it never keeps a second
   copy to sync. If you find yourself writing the same truth twice, make
   one the owner and the other a projection.

2. **Delete before refactoring.** If code is unused, remove it — don't
   restructure around it. A smaller surface is worth more than a tidier
   dead one. Land the deletion first, then build on the clearing.

3. **No speculative generality.** One adapter does not justify a public
   seam. Introduce an interface, a provider ABC, or a plugin point only
   when a *second* working implementation ships — not in anticipation of
   one.

4. **Shims are temporary and expire (gated).** Any intentional
   compatibility shim carries a `# HAL0-SUNSET: v<major>.<minor>[.<patch>]`
   marker naming the release by which it must be gone. `make check-sunset`
   (`scripts/check_sunset.py`, run in CI) fails once the project version
   reaches that sunset, forcing removal. Do not add a compat path without
   a sunset.

5. **The scar baseline only goes down (gated).** The count of scar
   markers (`removed in #`, `DEPRECATED`, `legacy`, `backward-compat`,
   `compat shim`) in `src/` is frozen in `scripts/scar_baseline.txt`. CI
   fails if the live count exceeds it. A de-scar PR *lowers* the baseline
   (`python scripts/check_sunset.py --update-baseline`, then commit the
   drop); new work must not raise it — a genuinely new shim carries a
   `HAL0-SUNSET` marker instead (rule 4). A false-positive line may be
   waived inline with `# scar-ok: <reason>` (the reason is required; a
   bare `# scar-ok` still counts) — waived lines are reported in CI output.

6. **Deep modules, small interfaces.** Splitting a big file is only the
   first step. Each resulting module must expose a narrow, intent-oriented
   interface that hides substantial behavior — moving code into more files
   without shrinking the interface is not a fix.

7. **TOML for human config, SQLite for machine state.** Operator-authored
   configuration stays in TOML (`/etc/hal0/*.toml`). Machine-owned runtime
   state and model metadata belong in SQLite. Don't store hand-edited
   config in a database or machine state in a TOML file.

8. **Deny-by-default exposure.** New routes are classified in the one
   exposure table; anything unclassified defaults to admin-only.
   Non-loopback binding requires authentication, and the OPEN set must not
   grow. Never widen exposure as a side effect of another change.

9. **No ghost-doc citations.** A decision is either recorded in a real,
   tracked document (an ADR in `docs/adr/`, or the gitignored
   `docs/internal/adr/` for a decision that carries lab topology/IP data)
   or explained inline where it takes effect. Do not cite a doc, ADR, or
   design note that does not exist in either tree. Most standing decisions
   are explained inline in [`ARCHITECTURE.md`](./ARCHITECTURE.md); only cite
   an ADR number when the file actually exists. Touched documentation must
   match the code it describes.

10. **Test behavior, not framework internals.** Probe routes and effects
    through the public surface; never assert on `app.routes` shape or other
    framework-internal structures that shift between dependency versions.
    CI installs from the lockfile (`uv sync --frozen`) so CI and local do
    not skew. This class bit twice: a floating FastAPI gave CI lazy
    `_IncludedRouter` wrappers (zero `app.routes`) while local synced eager
    routes — sinking a route-collision test and a golden-path assertion that
    were CI-only. Assert on behavior, pin the environment.

11. **Find the owner before adding a parallel.** Before you add a test, a
    migration, a config table, or a module for some fact, grep for an
    existing owner. A duplicate that later drifts is a scar (see rule 1). A
    board row once dispatched a route-collision test that already existed;
    the duplicate failed CI and had to be removed. Migration numbers are
    allocated once, at dispatch, on the board — two files at one version is a
    broken migrate.

## Developer Certificate of Origin (DCO)

hal0 uses the [Developer Certificate of Origin](https://developercertificate.org/)
(DCO) — **not** a CLA. The DCO is a lightweight per-commit attestation
that you wrote the patch or otherwise have the right to submit it under
the project's Apache-2.0 license.

Sign off each commit by adding a `Signed-off-by` trailer with your real
name and email:

```
Signed-off-by: Jane Developer <jane@example.com>
```

`git commit -s` adds this automatically (configure `user.name` /
`user.email` first). The full text you are certifying is at
<https://developercertificate.org/>.

> A DCO status check may be enabled on PRs once the external-PR merge
> window opens; until then, sign-offs are documented but not gated.

## Filing issues

Use the issue forms on GitHub (bug report, enhancement). Three rules keep the
tracker honest, and they apply to agent sessions exactly as to people:

1. **One defect per issue.** No "sweep: N items" bundles; a sweep is one
   tracking issue with a checklist.
2. **Say what happens if nobody fixes it**, how to reproduce it (or the
   `file:line`), and roughly how big the fix is. Triage uses that to assign
   `P0` (breaks, loses data, security or privacy), `P1` (wrong or confusing
   for a user) or `P2` (nice to have), and a milestone.
3. **Cosmetic findings are not filed** unless the same change fixes them.

Issue, pull request and comment text is published, exactly as the tracked
files are. Keep host names, LAN addresses and local paths out of it. For a
security finding, write what is now enforced, never how to reach the
weakness; [`SECURITY.md`](./SECURITY.md) says how to report one.

Every open issue carries exactly one status label (`needs-triage`,
`needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`) and, once
triaged, exactly one priority label. New issues also carry at least one
`area:` label (`area:installer`, `area:updater`, `area:memory`,
`area:slots`, `area:api`, `area:agents`, `area:ui`, `area:runners`,
`area:security`, `area:ci`, `area:docs`), so that everything touching one
part of hal0 can be listed. `ready-for-agent` marks work an agent
can finish on its own with tests. A weekly routine triages the inbox, lists
the `ready-for-agent` issues to take next, compares the pinned runner images
with their upstream releases, and posts a summary on the pinned "Weekly
triage digest" issue, which is the quickest way to see the state of the
queue. It opens no pull requests.

## Planning a release

The plan lives on GitHub, not in session notes. Four things carry it.

**Milestones are releases.** Every open release milestone has a due date, or
a `Date:` sentence in its description saying what sets the date. The
description ends with a scope log: one dated line for each change of scope,
saying who decided it. `Backlog` holds triaged work with no release.

Priority and milestone are set separately. Priority says how bad a defect
is; the milestone says when the fix ships. A `P1` can ride a patch release,
and a `P2` can be planned into a minor when someone is already in that file.
A `P0` has a default: it goes to the current patch milestone. Putting it on
a later one is the operator's decision, recorded as a Decision comment on
the issue.

**Every open issue and pull request has a milestone.** The one exception is
an issue still labelled `needs-triage`. A pull request takes the next tag
that will contain it, docs and CI changes included. When a fix ships in a
different release than its issue was planned for, move the issue: a closed
issue's milestone records where it shipped.

**Each release has one tracking issue**, titled `Release vX.Y.Z: tracking`.
The milestone description names it on a line of its own, written
`Tracking issue: #N`, which is the form `scripts/plan-lint.sh` looks for. It
holds:

- the scope, split into must and stretch when there is a stretch set;
- the scope log;
- the release candidates in order, once there are any;
- owed proofs: checks that a merged change still owes on a real box;
- the operator's decisions for that release, open and settled.

Whoever coordinates the release keeps it current. A far-off release gets its
tracking issue when work on it opens.

**Landmarks are epics.** Work larger than one pull request, and any proposal
waiting for approval, gets one parent issue labelled `epic` with the work as
sub-issues. The epic carries the release milestone; each sub-issue keeps its
own priority and status. A plan written somewhere else is summarised in its
epic, because a reader of the tracker cannot open a private document. The
organisation's roadmap project shows the epics for each release.

Three habits keep those four honest:

- **A decision is written on the issue it settles**, as a comment that
  starts `Decision (YYYY-MM-DD, who):`, and the issue's labels, milestone and
  body are brought in line with it. A decision heard second-hand is marked
  "relayed". A relayed decision is a record, not an approval: for anything
  that needs the operator's yes (a release merge or tag, a change to CI or
  credentials, an operation on a host, a security disclosure), whoever will
  act asks the operator directly.
- **An issue is claimed by a draft pull request that links it.** A
  `ready-for-agent` issue with no linked pull request and no claiming comment
  is free to take.
- **A release gate written in the source gets an issue.** A `HAL0-SUNSET`
  marker, or a decision record that says a release does not ship without
  something, has an open issue on the milestone it names.

`scripts/plan-lint.sh` checks these rules against the live tracker. Run it
before opening a release pull request and during triage.

## Test tiers

Every PR runs the unit tier (α) and the UI checks in CI; the release-gate
tier (γ) runs on a real box and is the last gate before a tagged release.
The four checks GitHub requires before a PR to `main` can merge are the CI
`python (3.12)`, `python (3.14)` and `ui` jobs and the Playwright
`γ-suite (chromium)` job
(see [E2E tests](#e2e-tests); despite the γ in its name, that suite runs
against mocked backends and is not the release gate).

| Tier | What it does | Where it runs | When | Local cmd |
|---|---|---|---|---|
| α  Unit | `pytest` over `tests/`, with mocked systemd/HTTP/runtime clients | any host; host-dependent tests self-skip when their daemon is absent; CI `python` job (`.github/workflows/ci.yml`) | every commit / PR; required for merge | `make test` |
| γ  Release-gate | The 8-row backend matrix in `scripts/release-test.sh` | `hal0-test` LXC over SSH | per release candidate, not per-commit | `make release-test` |
| δ  Harness | `--dev` install → CLI → removal of the dev prefix; slot load and the real `uninstall.sh` are recorded `deferred` under `--dev` (uninstall runs only with `HAL0_HARNESS_PROD=1`); the deferred slot load fails the run unless `--allow-deferred` | the developer's own host | on demand | `make harness` |

There is no β (integration) tier. The old one — a `make test-integration`
target and an `integration.yml` workflow running a real slot lifecycle on
a CI runner — was retired in v0.2 and not replaced (the note above the test
targets in the `Makefile` records this). A real slot load and chat
are exercised only by the γ gate: the δ harness installs with `--dev`, where `hal0 slot load` cannot start a systemd slot
unit, so it records that row as `deferred`, skips the chat round-trip, and
fails unless the run passes `--allow-deferred` (or sets
`HAL0_HARNESS_ALLOW_DEFERRED=1`); an allowed run names those rows on its OK
line (`tests/harness/runtime-test.sh`, `scripts/harness-gate.py`, #2349).
Run γ when a change needs that coverage; #2377 tracks making `--dev` slot
load work.

### α — unit (`make test`)

```sh
make test            # runs `pytest tests/ -n auto -q`
```

Pytest with mocked systemd/HTTP/runtime clients; nearly every test
needs no daemon. Tests that shell out to a real host facility carry a
marker (`podman`, `systemd`, `network`, registered in `pyproject.toml`)
and are **not** filtered out by `make test` — e.g.
`tests/openwebui/test_prewire_smoke.py` does a real `docker pull` and
`docker run` whenever Docker is reachable. CI runs the same unfiltered
`pytest tests/`; to leave the host-dependent tests out of a local run:

```sh
pytest tests/ -m "not integration and not podman and not systemd and not network"
```

A test must stay harmless when the code under test is wrong, because that
is what a red run is. It never reads from an endless source (`/dev/zero`,
`/dev/urandom`, `yes`): a stand-in produces a bounded amount, and a fake
that stands in for a remote program cuts its own output. Every subprocess a
test starts has a timeout. A test that can write a lot keeps its temporary
files off a memory-backed `/tmp` (set `TMPDIR` to a directory on disk).

(`integration` is registered by `tests/slots/conftest.py` and
`tests/openwebui/conftest.py`; today only
`tests/openwebui/test_prewire_smoke.py` uses it, and it skips itself
when Docker is unreachable.)

### γ — release-gate (`make release-test`)

SSHes into the hal0-test LXC and walks a matrix of eight rows:
**vulkan, rocm, flm (NPU slot answers a chat), moonshine (STT), kokoro (TTS),
unload, updater, openwebui** (the `add_row` calls in
`scripts/release-test.sh`). Each row produces a structured record; the
full report lands in `tests/release-gate-report.json`.

Three things to know before citing γ as validation:

- It tests **whatever build is installed on the test host**. It runs the
  remote `/usr/lib/hal0/venv/bin/hal0` (override with `HAL0_TEST_BIN`)
  and logs its `--version`, but never copies or installs your checkout.
  Install the build under review on the host first.
- It asserts load (and chat or the per-row smoke), then unload: the
  `unload` row requires `hal0 slot unload` to exit 0 for every slot the
  run loaded and `slot list --json` to then show it `offline` (`skip` when
  nothing loaded). The EXIT cleanup still unloads and deletes afterwards as
  a safety net, with failures ignored.
- A row whose image, model or hardware is missing is recorded `skip`, and
  the script exits 0 when no row is `fail`. A run counts as validation for
  a slot or provider change only if that change's row reads `pass` in
  `tests/release-gate-report.json`. On an NPU box with the FLM runner pinned,
  the `flm` row uses the slot's configured model or an installed chat model from
  `/api/slots/flm/models`; if neither exists, it warns `NPU lane NOT TESTED`.
  A missing seeded slot or unreadable catalog fails the row. Once the slot
  reports ready the row sends one chat completion to the slot's own port,
  naming the tag the slot lists for the loaded model, and fails unless the
  reply carries a completion. It does not go through the gateway: a slot can
  report ready while its model did not load, and the gateway would answer a
  request for an unregistered `flm` slot from the `agent` slot.

```sh
# Set HAL0_TEST_SSH_KEY to whatever key authorises you on your test host
# (defaults to ~/.ssh/id_ed25519; override via env or make var).
make release-test

# Override host / key:
make release-test HAL0_TEST_HOST=192.0.2.10 HAL0_TEST_SSH_KEY=~/.ssh/my-test-key

# Point at a non-default hal0 CLI on the test host (default: the installer's
# FHS venv binary /usr/lib/hal0/venv/bin/hal0, else `hal0` on the remote PATH):
make release-test HAL0_TEST_BIN=/path/to/hal0

# Pretty-print the most recent report:
make release-test-report
```

Row status is one of `pass | fail | skip | deferred`:

- **skip** — a required dependency isn't pinned in `manifest.json` yet
  (e.g. a new FastFlowLM `.deb` version waiting on a smoke). Non-blocking.
- **deferred** — a cross-team dependency isn't merged yet. Non-blocking, but flagged in the report.
- **fail** — exits the script non-zero; blocks the release.

The hal0-test LXC is shared with other agents; `make release-test`
uses a per-run prefix (`ci-h-<job-id>` in CI, `ci-h-local-<pid>` from
a developer machine) and tears every slot it created down on exit,
even on failure.
Pre-flight logs the resolved remote CLI and its `--version`, so the
run log records which build was exercised.

### Pre-tag check

`scripts/release-check.sh` is the ritual you run **before** cutting a
tag. It walks the per-release gate:

- backend tests green
- UI build clean
- Lemonade embeddable tarball + FastFlowLM `.deb` pinned in `manifest.json` with non-empty sha256s
- `release-test` last run within 24 h and all-pass
- git working tree clean, tag doesn't yet exist, `pyproject.toml`
  version matches the proposed tag

If any of these fail, fix and re-run before `git tag`.

## Area → required validation

The PR template's §14.1 high-risk checklist tells a reviewer *whether* a
change is high-risk. This table tells a contributor *what to run* before
opening the PR, by the surface touched — same risk vocabulary
(low/med/high) the template already uses, so picking a risk grade and
knowing what validation backs it up are the same lookup.

| Area | Risk | Required validation |
|---|---|---|
| `src/hal0/api/` | med–high | α (every PR). A new route must be classified in `src/hal0/security/exposure.py` — the deny-by-default ratchet test (`tests/security/test_exposure.py`) fails an unclassified route rather than letting it default open. |
| `src/hal0/api/auth.py`, `src/hal0/security/`, login routes, auth middleware | high | α, plus the auth-specific suite (`tests/security/test_kb1_hardening_tail.py`, `test_upstream_auth_contract.py`, `test_secrets_protected_keys.py`). §14.1 high-risk — run γ (`make release-test`) before merge. |
| `src/hal0/slots/`, `slot_state`, `/v1/load\|unload` | med–high | α. A change to slot lifecycle behaviour also needs a real load → chat, which only γ (`make release-test`, on a host running your build) exercises — the δ harness defers slot load under `--dev`. γ's `unload` row is the only tier that asserts unload. A change to backend selection (`hardware.recommend`) additionally needs a γ / `rc-validate` `slots` lane pass, since that logic decides which GPU lane a fresh install lands on. |
| `src/hal0/capabilities/`, `model_meta`, `model_fit` | med | α. Changes to device/profile resolution should re-run the γ matrix row for the affected backend (ROCm/Vulkan/CPU/NPU) — see [Validation matrix](docs/reference/validation-matrix.mdx). |
| `installer/`, systemd units | high | §14.1 high-risk trigger (installer / RCE-class: shell-out, downloads, signature verification, privilege changes). `shellcheck` on every `.sh` touched is a **manual convention, not a CI gate today** — run it yourself (`bash -n` at minimum if `shellcheck` isn't installed). Changes to `installer/bootstrap.sh` specifically must stay byte-identical to the logic `scripts/check-bootstrap-parity.sh` diffs against the live one-liner (`.github/workflows/bootstrap-parity.yml`). A `rc-validate` fresh-install lane pass is expected for anything beyond a comment/log-message change. |
| `src/hal0/updater/`, the release manifest | high | §14.1 high-risk trigger. α, plus the γ script's `updater` row (check-only by design — see `scripts/release-test.sh`) and the `rc-validate` kit's `upgrade`/`post-upgrade` lanes, which are the only place an in-place convergence (schema-version-gated resets included) is exercised end to end. |
| `src/hal0/api/routes/board_chat.py`, `src/hal0/mcp/admin.py` | high | §14.1 high-risk trigger by name — any addition to `AUTONOMOUS_WRITE_TOOLS` (`src/hal0/mcp/admin.py`) requires the reviewer to run the full γ release-gate before merge, per the PR template. |
| `src/hal0/config/`, pydantic models | low–high | α always. A schema-version bump needs a migration test under `tests/` for the old→new shape; a new compatibility shim needs a `HAL0-SUNSET` marker and a clean `python3 scripts/check_sunset.py` (anti-scar rule 4). |
| `ui/src/`, Playwright specs | med | `npm run lint && npm run typecheck && npm run test:unit && npm run build`; a new critical path needs a Playwright spec under `ui/tests/e2e/specs/*-v3.spec.ts` (see `ui/tests/e2e/README.md`). |
| `docs/`, `CONTRIBUTING.md`, `ARCHITECTURE.md` | low | No code tests required, but a change to operator-visible behavior (CLI verb, flag, config key, endpoint, page) must land its matching doc update in the **same PR** — a docs-only PR that changes behavior description without a code change should fact-check every command/flag/path it cites against the current tree before opening. |
| `.github/workflows/`, `release.yml` | low–high depending on target | CI-workflow changes can't verify themselves in the run they change — get a second pair of eyes and watch the run through to a real conclusion rather than trusting a self-referential green. Never skip hooks or bypass signing. Anything touching `release.yml`'s asset/signing/pointer steps is high-risk regardless of diff size; run `scripts/release-check.sh` before any tag-affecting change ships. |

## Cutting a release from a branch

Most releases are tagged on `main`. A patch release that must not carry
everything merged since the last tag is cut from a branch instead. v1.8.4 was
the first: two security fixes on v1.8.3, and nothing else from `main`. The
steps below are the ones that cut used, in order (record: #4166).

1. **Create the base branch at the previous tag.** Name it after the line,
   `release/X.Y`, and start it at the last tag of that line (for v1.8.4,
   `release/1.8` at `v1.8.3`). Nothing is committed to it directly.
2. **Open one pull request into that base.** It carries only the fixes the
   release is for, as their own commits, plus one release commit. The release
   commit changes what a release commit on `main` changes: the version in
   `pyproject.toml`, `uv.lock` (the project's own entry), `manifest.json`,
   `ui/package.json` and `ui/package-lock.json`; a `## [X.Y.Z]` section in
   `CHANGELOG.md`; the current-release line in `README.md`; and an "Upgrading
   to X.Y.Z" section in `docs/guides/update-and-rollback-release-notes.mdx`.
   No runner image, pin or bundled component moves unless the release is for
   that.
3. **Let the required checks run on that pull request.** This is why the
   pull request exists: it is the only way the four required checks run on
   the commit that will be tagged. Check that the merge ref has the same tree
   as the head, so what was checked is what is tagged.
4. **Run the release gates on its head.** The whole suite, tier γ on a real
   box running the build (`make release-test`), and
   `scripts/release-check.sh --channel stable --tag vX.Y.Z`. Two of that
   script's gates assume `main`: its target check compares the tag with
   `origin/main`, and passes only because the tag does not exist yet when the
   script runs; its GitHub-checks gate reads the checks on `origin/main`, not
   on the release branch. The checks on the pull request in step 3 are what
   cover the tagged commit. #4257 tracks teaching the script about a release
   branch.
5. **Fast-forward the base to the head; do not squash.** Then the tagged
   commit is the commit that was checked. Push a signed annotated tag on that
   commit, and watch the release workflow to a conclusion.
6. **Deliver as for any release.** Follow "Release delivery" below: the stable
   pointer, the live installer, and an update and a rollback on a box running
   the previous release. Publish any security advisories once the release
   assets are live.
7. **Bring `main` up to date.** Each fix follows on `main` as an ordinary pull
   request (a forward-port). Then one record pull request on `main` records
   the release. What it carries depends on whether the release is newer than
   `main`: compare the release's version with the `version` in `main`'s
   `pyproject.toml`, as `X.Y.Z` numbers (1.10.0 is newer than 1.9.0).
   - **The release is newer than `main`** (v1.8.4, cut while `main` still
     said 1.8.3): the record makes the same eight file changes as the release
     commit. The five version files and the `README.md` release line move up
     to the release, so a nightly cut from `main`, whose base version
     `nightly.yml` reads from `pyproject.toml`, does not sort below it.
   - **The release is not newer than `main`** (a patch on an older line, such
     as 1.8.5 after 1.9.0): the five version files and the `README.md` release
     line are left alone. Moving them back would make every later nightly
     carry the older base. The record adds only the release's `CHANGELOG.md`
     section, in its place among the released versions, and its "Upgrading
     to X.Y.Z" section on the release-notes page.

   Either way, the `CHANGELOG.md` section and the release-notes section are
   byte-identical to the release branch's.

Both checks below were missing on the v1.8.4 cut. Neither has been decided
yet:

- **A code scan for a release branch.** No code-scanning run exists for
  `release/X.Y`. For v1.8.4 the fixes were scanned only on `main`, through
  their forward-ports. Whether a release branch gets its own scan is an open
  question.
- **A check that every fix reached `main`.** Nothing verifies that each fix in
  a branch release has been forward-ported. For v1.8.4 it was checked by
  hand. Whether a check enforces it is an open question.

A patch on an older line, published after a newer minor release, must not move
the stable pointer or become GitHub's latest release. #4224 tracks that.

**A minor release is still tagged on `main`, but it can be tested first on
an integration branch, in one sitting.** Before anything is public, an
integration branch holds `main` as frozen on the freeze date, plus the fixes
held until the release. That branch gets the whole suite, the release check's
local gates, the tier-γ run on a test box with any shared device freed, and an
update and rollback on a box running the previous release. At the sitting, the
held fixes and the release commit enter `main` as their own pull requests.
They are opened together and merged in order as each goes green. Before the
tag, the tagged tree is compared with the tested one. The tag is cut at
`main`'s head, so the release check's two `origin/main` gates apply as
written. v1.9.0 is planned this way; its tracking issue, #4041, has the dates.

## Release delivery

Tagging is not delivering. The tag publishes immutable, signed assets;
what reaches a user is a *channel pointer* and a *live installer*, and
both have sat stale behind a green tag before (#2057, #2101). This
section is the post-tag half of the ritual: who owns each step, and the
probe that says it worked.

**Owner: whoever cut the tag**, until every probe below passes. It is
not the CI system's job — `release.yml`'s `authorize-pointer` job
(`.github/workflows/release.yml:773`) is deliberately read-only
re-verification of what GitHub and PyPI already hold, and it mutates no
external pointer. Nothing in this repository can advance a channel on
your behalf.

### 1. The stable pointer

`releases.hal0.dev` is not a file you edit. `hal0-web`'s middleware
resolves each channel by scanning GitHub releases for an asset of that
name, so **publishing `stable.json` + `stable.json.bundle` as assets on
the GA release is the pointer advance.** `release.yml` uploads exactly
the manifests that `ReleasePolicy.manifest_targets` names
(`src/hal0/release/policy.py:92` — a final `vX.Y.Z` emits `stable` and
`preview`), generated at `release.yml:436`, signed at `:501`, uploaded
at `:637`.

So the *mechanism* is automatic and the *verification* is yours:

```
curl -s  https://releases.hal0.dev/stable.json | jq -r .version   # → X.Y.Z
curl -sI https://releases.hal0.dev/stable.json.bundle             # → 200
```

Both must pass. `stable.json` alone is not a delivered channel:
`installer/bootstrap.sh` is fail-closed and authenticates the manifest
against its sibling bundle before parsing it, so a manifest without a
bundle breaks every one-line install exactly as a 404 would.

If the manifest 404s or serves an older version, the release did not
emit it — check `manifest_targets` for the tag you actually cut
(a `-rc.N` tag emits `preview` only, by design; do not widen it to make
a probe pass) and confirm the assets are on the GitHub release.

`.github/workflows/stable-pointer-watch.yml` runs these two probes daily
and opens a tracking issue once a GA tag is more than six hours old with
no matching pointer. It is a backstop for a forgotten release, not a
substitute for checking on the day.

### 2. The live installer

`https://hal0.dev/install.sh` must become byte-identical to
`installer/bootstrap.sh` at the GA tag. `mirror-bootstrap` publishes it,
but only once `stable.json.bundle` returns 200 — publishing the
canonical fail-closed script against an unsigned channel would break
every new install, so the gate refuses until step 1 is done. It opens by
itself: `release.yml:1137` re-arms the mirror after the release is
verified.

```
bash scripts/check-bootstrap-parity.sh    # exit 0 = in sync
```

A closed gate shows up as a **skipped** `mirror` job, not a failure —
read the run summary, which names the outcome. If the gate is genuinely
stale, dispatch `mirror-bootstrap` with `force: true`.

Daily drift is watched by `.github/workflows/bootstrap-parity.yml`,
which opens one tracking issue after three consecutive reds and closes
it when parity returns.

### 3. Rehearse the mirror before GA day

GA day should not be the first execution of the push path. Dispatch
`mirror-bootstrap` with `gate_channel: preview` (already signed) and
`dry_run: true`: it runs checkout → sync → `bash -n` → diff and stops
short of the push. A non-`stable` gate channel is *refused* outside a
dry run, because bootstrap.sh installs from `stable` by default.

### 4. From a user's position

The probes above prove the infrastructure moved. They do not prove an
upgrade works. Before calling a release delivered, on a real box:

- a fresh install using the published one-liner verbatim, on the stable
  channel, with no `HAL0_RELEASES_URL` override and no pinned asset URL
- `hal0 update --check` from the *previous* stable release reports the
  new version rather than "up to date"

## E2E tests

The `ui/tests/e2e/` Playwright suite covers the seven critical paths
(E2E γ) — FirstRun wizard, slot lifecycle, model
management, settings + restart banner, logs SSE tail, hardware probe,
update banner. All seven run on every PR via
`.github/workflows/playwright.yml` in <8 minutes against mocked
backends.

```bash
cd ui
npm install                  # one-time, picks up @playwright/test
npm run test:e2e:install     # downloads Chromium (~150 MB, one-time)

npm run test:e2e             # full suite, headless
npm run test:e2e:ui          # Playwright UI mode (local dev)
npx playwright test firstrun # one spec only
```

### Mock vs live backend

Default mode mocks every `/api/*` endpoint via `page.route` — no
backend required. To exercise the real API against the `hal0-test`
LXC (or any live install):

```bash
HAL0_E2E_LIVE=1 npm run test:e2e
```

The `hal0-test` LXC is the standing target for
release-gate runs. The Vite dev server's `vite.config.js` proxy
already forwards `/api/*` + `/v1/*` to that host, so live mode just
needs the env var. Live-mode adjusts test timeouts (180s per spec,
30min wall-clock) to fit real model pulls and slot warm-up.

### Adding a spec

1. Drop a new file in `ui/tests/e2e/specs/`. Import `test`, `expect`,
   `json` from `../fixtures/apiMock` and the SSE helpers from
   `../fixtures/sseHarness` if you need an event stream.
2. Override the routes you care about by calling `page.route(...)`
   inside the test body — these take precedence over the fixture's
   defaults (Playwright matches routes in reverse-registration order).
3. Keep each spec <90s. If you need a `data-testid`, document the
   addition in the PR description so the lid on UI churn stays low.

## Reasoning tools

Some chunks of hal0 have a *teaching prototype* checked in alongside
the production code — a tiny TUI you can drive by keystroke to feel
out the data model before changing it. These aren't tests; they're
debugger-replacements for design questions.

- `scripts/prototype_ttft/` — TTFT + KV-cache aggregation model that
  feeds the dashboard's per-slot tiles and fleet-avg throughput card.
  The prototype's own `README.md` in that directory documents the data
  model it exercises.

  ```sh
  ssh -t hal0 'cd /opt/hal0 && make proto-ttft'        # logic TUI
  ssh    hal0 'cd /opt/hal0 && make proto-ttft-live'   # client-side validator
  ```

If you're tweaking the rule that decides "should this slot count
toward the fleet average?", start in the TUI.

## Stable-patch triage

Release-candidate bands change by channel count and aren't the right
lens for triaging *one* patch. Use this decision tree for every PR
that lands on `main` (channel-count-independent per D8).
Each question is yes/no; route at the first "yes" or fall through to
**decline**.

1. **Does it fix a crash, data loss, or security issue?**
   → **Backport** to the current `stable` band. Requires the §14.1
   surfaces checklist in `.github/PULL_REQUEST_TEMPLATE.md` to be
   re-checked on the backport branch.
2. **Is it low-risk and localized** (one component, no API/schema
   change, no new dependency)?
   → **Next release.** Lands on the next `beta` → `stable` promotion.
3. **Is the same fix already on `main` and unreleased?**
   → **Next release.** Close as duplicate of the mainline commit; no
   backport branch.
4. **Does it need a release note** (user-visible behaviour change,
   new surface, deprecation, versioned schema bump)?
   → **Next release, noted.** Add a bullet to `CHANGELOG.md` and link
   it from the PR description's "Rollback" line.
5. None of the above.
   → **Decline.** Politely close with the reason; offer a follow-up
   issue if the work still has value outside the stable band.

The first question wins. A security fix on an unsupported channel is
still a backport; a cosmetic tweak is never a backport.

## Hardware support class

hal0 classifies the hardware it can drive on a slot, separate from
the **bench** (A/B/C) and **test tier** (α/γ/δ) — both already
overloaded. We call it **support class** and it is the verdict
`evaluate_model_fit` in `src/hal0/model_fit.py` returns for a
`(model, slot_type, device, profile)` tuple. The three outcomes are
`allowed`, `degraded`, and `blocked`; a support-class table just maps
each outcome to the operator-visible promise.

| Class    | Outcome `evaluate_model_fit` | Operator promise |
|----------|------------------------------|------------------|
| supported | `allowed`                    | Runs as configured; no caveats in the UI or logs. |
| partial   | `degraded`                   | Runs but with a reason chip (e.g. GPU/CPU mismatch); flagged before launch. |
| blocked   | `blocked`                    | Refused at registration with a stable reason code; not a slot. |

Don't relabel the bench tiers or test tiers as "support class" — the
naming is intentional and the triage tree above assumes it.

