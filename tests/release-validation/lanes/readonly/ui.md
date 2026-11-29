# Lane: ui (read-only, Playwright)

Live smoke of the dashboard against the real box. This complements — does not replace — the 108
mocked specs in `ui/tests/e2e/`. Those prove the components behave against fixtures; this proves
the shipped build renders **real data from a real install**, which is where rc.4's UI findings
all lived.

Load the Playwright MCP tools via ToolSearch: `browser_navigate`, `browser_snapshot`,
`browser_console_messages`, `browser_take_screenshot`, `browser_click`, `browser_tabs`,
`browser_close`.

## Rules

**Click navigation links only.** Do not toggle switches, submit forms, or press action buttons
(no load/unload/save/delete). If a page needs an interaction to reveal its state, record it as
`skipped` and note that the stateful UI path is untested.

## Checks

1. Navigate to `$API` (from `CONTEXT.md`), wait for render, take an accessibility snapshot.
2. Visit every top-level nav section. On each: does it render **real** data (do the slots shown
   match `hal0 slot list`?), error toasts, blank panes, spinners still going after 15 s.
3. `browser_console_messages` on each page — report every error, and warnings that indicate a
   real problem (failed fetches, unhandled rejections, hydration mismatches).
4. **Version and interpolation.** The version string must be shown and correct (rc.4 Settings
   showed "hal0 version —"). Look for empty template interpolations — rc.4's benchmarks header
   rendered "· GB · hal0 v". Check pluralisation ("1 banks").
5. **Telemetry honesty, per page — and per PREDICATE.** Assert on **every page that draws an
   accelerator tile** that what it claims matches `/api/hardware`. The correct capability
   predicate is `compute_capable || vulkan_capable`: `compute_capable` only means host rocm-smi
   answered, and a vulkan-serving box (both current fresh boxes) genuinely uses the iGPU. Two
   failure directions, both reportable: a tile rendering accelerator numbers on a box where BOTH
   flags are false (the original #1841 item 1 — no such box remains in the fleet, so this half
   is code-read only), and the INVERSE — a page claiming "No GPU compute access" while slots
   generate tokens on that GPU (`known-issues: slots-gpu-telemetry-on-vulkan-box-is-correct`).
   rc.4's fix covered two pages and missed a third; a single-surface check scored it fixed.
   This is the highest-value check in the lane: the UI is confidently wrong rather than visibly
   broken. Also compare `/api/stats/hardware` gpu_util/power directly against the box's own
   request and token counters — that flags shared/foreign telemetry without needing a second
   tenant to be busy.
6. **Widget vs section agreement.** A summary widget must not contradict the full section or the
   API behind it. Concretely: the Overview "Services" widget must be non-empty whenever
   `/api/services` returns at least one entry (rc.5's was unconditionally dead, #1836), and the
   Slots page counts must be internally consistent — rendered rows == card header count ==
   dock "slots N" == tab badge.
7. **Badge agreement — including set membership.** Every status badge must agree with the
   system: bench worker badge vs `systemctl is-active hal0-bench-worker` (it lives on the
   Benchmarks page's Run Queue tab, and "stopped" beside a running unit is the armed state —
   `known-issues: ui-bench-worker-badge-on-benchmarks-page`), slot badges vs slot state, and the
   agent card health badge vs BOTH `/api/agents` `unit_active` and the dock's service chips.
   For the dock: diff the service-chip ID SET against `/api/services/health` keys, not just
   each chip's colour — a service omitted from the group can never move the count, so an outage
   reads "3 / 3 ready" (regression `ui-footer-services-omits-comfyui`). Before diffing the
   dock chips, curl `/api/services` vs `/api/services/health` directly (this is now check 13
   in `lanes/readonly/api.md` — cross-reference it rather than re-deriving) — if a service id is
   missing from `/api/services/health` itself, the gap is the API's, not the dock's, and a
   UI-only fix would not close it (regression `services-health-omits-hindsight`: hindsight is
   never in the health payload under any configuration). An amber "READY" dot on
   the Hermes card is by design (`known-issues.yaml: ui-agents-card-amber-ready-dot`), and the dot's
   title/aria-label reading the raw class ("stale", "soon") is wontfix #1841 item 2
   (`ui-agents-card-dot-css-class-tooltip`): probe the `.sdot` spans, not `.pip`, and record `known`.
   And where one screen shows the same quantity twice (the Slots page memory ruler vs the
   Inference Engine card footer's "N GB free"), assert they reconcile — rc.6's footer read the
   entire pool as free beside a ruler showing 6.3 GB (regression
   `ui-inference-card-free-memory-wrong`).
8. **Accessibility floor, asserted not eyeballed.** Every interactive element in the persistent
   top bar and nav rail must have a non-empty accessible name, and the name must not be an
   internal CSS class. Do it as one viewport-parameterised `page.evaluate` that enumerates
   every rail/top-bar interactive element and computes `aria-label || innerText || title`
   (NOT `textContent` — it ignores display:none and reads a hidden label as a name, which is
   how an rc.6 probe scored the unnamed anchors as fixed). Run it at full width AND at a
   **rail-width viewport (721–1080 px)**: the rail hides `.lbl` spans there, and the whole
   sidebar is display:none at <=720 px, so 721–1080 is the only band where the defect exists.
9. Screenshot each section for the report.

If another lane is mutating the box during your window, say so. Every "does the UI show real
data" comparison is only valid if the baseline is re-read at the same instant.

Close the browser when done.

10. **GPU tiles on a vulkan-only box** — regression `ui-no-gpu-on-vulkan-only-box` (#2674). If
   `/api/hardware` shows `compute_capable=false`, `vulkan_capable=true`, no `/dev/kfd` while a
   vulkan slot serves, the Overview igpu row and health-strip cell and the Settings Live-hardware
   and Power & thermal GPU rows must show values. Read the rendered text with Playwright, not the
   bundle.
11. **Classification agreement across surfaces.** (a) Settings Overview 'Services' shows ComfyUI as
   warning 'down' while the dock counts 4/4 ready: both must classify 'stopped - starts on
   demand' the same way. (b) Doctor panel cards named like HAL0-API-UNREACHABLE /
   HAL0-RUNNERS-NONE-HEALTHY render with healthy evidence and '14/14 slot(s) healthy' while most
   slots are offline: this is the documented "configured and not errored" count
   (`known-issues: doctor-runners-healthy-counts-offline`); report only if a label claims "serving" or an
   errored slot is counted healthy. (c) Dock 'N / M
   ready' slots denominator changes between pages (3/3, 1/2, 2/7): assert it is stable or labelled.
   Record each as `warn` unless it contradicts a status the user acts on.
12. **Known, record as `known`:** `svc-openwebui` rail link has no accessible name at 721-1080 px
   (`ui-rail-openwebui-link-unnamed`, #1841 wontfix). Probe that band with the accessibility tree
   (`ariaSnapshot`), not textContent; report only the `still_report_if` conditions.

13. **Dock SLOTS chip, all pages in one pass.** Record `[data-testid=foot-health-runtimes]` on every nav page, with a fetch of `/api/slots` inside each page. The value is page-independent and moves only when slots change (`footer-slots-chip-counts-configured-slots`); a disagreement with `/api/slots` unchanged is a finding. On `#slots/inference` the slot rail's `N / M ready` (`[data-testid=slot-rail-count]`) must equal the dock's slots fraction.
14. **Services panel vs dock.** For any service with `state: "stopped"` in `/api/services/health` (ComfyUI on a fresh box) compare the Settings > Overview Services chip with the dock pip; the panel showing a warn "down" is #2705.
15. **Tooling fallback.** If Playwright MCP tools are absent use the container: `docker run --rm --network host mcr.microsoft.com/playwright:v<version>-noble` with a script, where `<version>` is the `@playwright/test` version locked in `ui/package-lock.json` (see `ui/tests/e2e/README.md`). Nav rail rows are `div.sb-row` hash routes, not links: take an `ariaSnapshot` and check each row exposes a role and is keyboard-focusable.

16. **Overview percentages agree.** Settings > Overview "CPU/GPU utilization" within 5 points of the dashboard igpu/cpu tiles read in the same second from `/api/stats/hardware` (#2726: fractions rendered as 0%/1%).

17. **Counts on one screen.** The Slots Inference tab badge equals rendered rows plus the cordoned flm slot, or is labelled; the Overview SLOTS denominator (1/10) and the dock denominator (1 / 1) are equal or labelled. Observation unless two numbers contradict without a label.

18. **Selectors and ground truth.** Nav rail rows and service links are selected by `data-testid` (`nav-*`, `svc-*`), not `id`. The dock (`[data-testid=dock]`; the chips keep their `foot-health-*` ids) has only two aggregate chips (`foot-health-runtimes`, `foot-health-services`), so "diff the chip id set" is the wrong assertion: compare the services N/M with the key count of `/api/services/health`. For the dashboard iGPU tile, read `gpu_busy_percent` from sysfs on the box as ground truth to separate #2726 (fraction rendered as percent) from foreign telemetry. Playwright 1.64 removed `page.accessibility.snapshot()`: use `ariaSnapshot()` / `innerText` / aria attributes.

19. **GPU triple sample.** Sample sysfs `gpu_busy_percent` and `/api/stats/hardware` `gpu_util` in the same second, three times in a row; a single read can differ by a whole workload.

20. **Dashboard vs Agents badge.** Diff each agent's Overview status word with its Agents-page card badge. A difference only when the overview has `degraded` non-empty is known (#3808); any other difference is new.

21. **Dock denominators.** Record the status-dock slot denominator before and after every window where another lane loads a slot, and attribute each change to that lane before filing.

22. **Models panel numbers.** Open Settings > Memory > Models > Decision model; 'Largest request' must show the saved value, not blank (open #3805).

23. **Playwright without the MCP tools.** The browser MCP tools are often absent; use the docker `playwright:v<version>-noble` image (the version locked in `ui/package-lock.json`) with an existing `node_modules` mount (see `hal0-playwright-via-docker` notes) rather than skipping the lane.
24. **Throughput numbers agree.** Compare the Slots page THROUGHPUT tok/s hero with the Overview tok/s and the per-slot tok/s read in the same few seconds; report a disagreement beyond sampling noise.

## Carry-forward

Anything found here that can be expressed against fixtures should be promoted into
`ui/tests/e2e/` as a spec in the fix PR, and then removed from this brief. This lane should
only hold checks that genuinely require a live install.

## Added in kit 18

* Assert the Memory Health extraction_slot_unresolved copy against `llm_reachable`, `failures_6h` and a fact count that grows; a 'failing' page with growing facts is #3851.
* Record which lane created each zz* slot before reading dock denominators.
* Compare the Slots throughput hero with the API latest bucket immediately after a request ends (#3859).

## Added in kit 19

* The Overview hero GPU text must agree with the GPU tile on the same page (a hero read "gpu — · 86°C" beside a 100% tile).
* A degraded-by-soft-reason Hermes reads amber "ready" on Overview by design (#3808 decided); do not report it.

## Added in kit 21

* On every page that draws an NPU tile, compare npu_util with the holder list AND the host autosuspend (cat /sys/class/accel/accel0/device/power/autosuspend_delay_ms, runtime_status): util is runtime-PM residency of a device shared by ct105/ct150/ct151, so >0 with zero local holders is by-design while another guest is active (known npu-util-is-runtime-pm-residency-shared-device).
* Compare the Slots hero main number with its own 'gpu N' breakdown in the same render (different sources).
* If MCP browser tools are absent, run the lane with local playwright-core and cached chromium (ui/node_modules + ~/.cache/ms-playwright); headless works on the devops box, no Docker.
* Footer 'N / N ready' with a grey comfyui pip is by-design when comfyui is stopped; the Overview widget '3 / 4 up' differs from the dock on the same screen for the same reason.

## Added in kit 22

* Record the dock SLOTS denominator with a timestamp beside the concurrent lanes' slot loads so denominator drift can be attributed.
