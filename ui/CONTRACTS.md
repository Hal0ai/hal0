# hal0 2.0 UI contract

Rules every area follows, the shared component set, and the route contract. Lint tests under
`src/ui/__tests__/` enforce the rules that can be enforced; `tests/e2e/helpers/` measures the rest in a browser.

## Rules

6. State is a coloured mark or an empty grey circle, never a word. The state word lives in the mark's hover tip, and a state mark is the first column of a list that has one.
7. An agent is a monogram with a tip naming it. No name lists. Nothing using it: an empty cell.
8. Cells that clip text carry the full text as a tip.
9. Column headers are one short word where possible.
10. Every list is a `ListGrid` whose columns come from `--cols-<id>` tokens, so rows and groups align.
11. Hover text is `data-tip`, reachable by keyboard focus.
12. A backend is shown as engine and device, "llama.cpp · Vulkan". Never "recipe", "runner" or colon notation. Vocabulary: slot, model, agent, install, run, merge mode, protected paths, test command, shared bank, private bank, consolidation, model catalog.
13. Labels, tabs and actions are at most three words and 24 characters; tips at most 160 characters.
14. A route the backend has not landed answers 404 or 501; the area shows `Unavailable` with a retry, never a blank.
15. Everything works at 1440x900 and 390x844.
16. One token file, `src/ui/tokens.css`. No other file holds a colour, length, duration, font, radius, shadow, z-index or grid column width. Enforced by `token-lint.test.ts`.
17. One shared component set, `src/ui/`. Areas do not restyle or re-implement a shared component and declare no grid templates. Enforced by `list-lint.test.ts`.
18. Visible text lives in `copy.ts` files, not in JSX. Enforced by `copy-lint.test.ts`.

A new global token or shared component is a follow-up change to the foundation, never a local copy.

## Shared components (`src/ui/index.ts`)

| Group | Components |
|---|---|
| Controls | `Button`, `IconButton`, `Chip`, `Switch`, `Segmented`, `Tabs`, `Field`, `TextInput`, `Select`, `CopyButton` |
| Containers | `Card`, `KeyValue`, `Banner`, `Strip`, `EmptyState`, `Unavailable`, `Meter`, `Spark` |
| Overlays | `Tip`, `Menu`, `Drawer`, `Modal`, `ConfirmModal`, `ToastHost` with `toast()` |
| Marks | `StateMark`, `AgentMark`, `AgentMarks`, `SlotPill`, `Icon` |
| Lists | `ListGrid`, `Column` |
| Format | `backendLabel`, `duration`, `relTime`, `bytes`, `count` |

Area data helpers: `useAreaQuery` and `useAreaMutation` in `src/api/v2/index.ts`.

## Route contract (`src/api/v2/endpoints.ts`, constant `V2`)

"exact" means the backend slice-1 plan names the route; "proposed" means it names only the service function and the UI plan picked the path.

| Constant | Route | Status |
|---|---|---|
| `agents`, `agentGrants` | `GET/POST /api/agents`, `PATCH /api/agents/{name}/grants` | exact |
| `installs`, `installRevoke`, `installRotate` | `GET/POST /api/agents/{name}/installs`, `POST /api/installs/{id}/revoke`, `POST /api/installs/{id}/rotate` | exact; `via`, `has_model_key`, `fingerprint`, `headless` proposed |
| `memorySave`, `memoryRecall`, `memory` | `POST /api/memory/save`, `POST /api/memory/recall`, `GET /api/memory/{id}` | exact |
| `banks`, `bank` | `GET /api/memory/banks`, `PATCH /api/memory/banks/{id}` | proposed |
| `projects`, `project` | `GET/POST /api/projects`, `PATCH/DELETE /api/projects/{slug}` | proposed |
| `runMerge`, `runMergeDo`, `runMergeDecline`, `runMergeUndo` | `GET/POST /api/runs/{id}/merge`, `POST .../merge/decline`, `POST .../merge/undo` | proposed |
| `runs`, `run`, `runTree`, `runEvents`, `runSteer`, `runAnswer`, `runStop` | `GET/POST /api/runs`, `GET /api/runs/{id}`, `.../tree`, `.../events`, `POST .../steer`, `.../answer`, `.../stop` | proposed |
| `runApprovals`, `approvalDecide` | `GET /api/runs/{id}/approvals`, `POST /api/approvals/{id}/decide` | proposed |
| `pluginHealth` | `GET /api/agents/{name}/plugin-health` | proposed |
| `sessions`, `session` | `GET /api/chat/sessions`, `GET/PATCH/DELETE /api/chat/sessions/{id}` | proposed; no slice-1 lane owns it |
| consent form | `GET /oauth/authorize`, `POST /oauth/consent` | exact; server-rendered, not called by the UI |

Mocks: `src/mocks/v2/` answers every route above. `VITE_MOCK_HAL0=1` serves them in the page; Playwright serves the same handlers through `page.route` (`tests/e2e/fixtures/v2Mock.ts`) so a spec can fail one route.
