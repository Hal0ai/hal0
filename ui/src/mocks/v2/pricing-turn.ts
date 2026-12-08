// The Pricing-page conversation of the prototype: one agent turn with Recalled and Saved chips, two tool
// steps, prose with inline code, the run tree (builder, scout and claude-code) and the merge. The six
// delegation states (ic-live ... ic-escalated) are the same turn at six moments. Fictional names only.
import type { Turn } from '../../api/v2/chat'
import type { ApprovalRequest, MemoryItem, MergeView, Run, RunTreeNode, Session, Step } from '../../api/v2/types'
import type { RunsSample } from './runs'

export const PRICING_SESSION = 'sess-1'
export const PRICING_TITLE = 'Pricing page with a monthly/yearly toggle'
/** The run the turn leads. The branch is hal0/run-4f2a. */
export const PRICING_RUN = 'run-4f2a'
/** The moment the live states are drawn at; a spec fixes the page clock here so durations stay put. */
export const PRICING_NOW = '2026-12-08T09:10:00Z'

export type PricingState = 'ic-live' | 'ic-ask' | 'ic-swap' | 'ic-manual' | 'ic-smart' | 'ic-escalated'

const BASE = Date.parse('2026-12-08T09:00:00Z')
const NOW = Date.parse(PRICING_NOW)
/** A moment `m` minutes and `s` seconds after nine o'clock. */
const at = (m: number, s = 0): string => new Date(BASE + (m * 60 + s) * 1000).toISOString()
/** A moment that is `m` minutes and `s` seconds before the fixed now. */
const ago = (m: number, s = 0): string => new Date(NOW - (m * 60 + s) * 1000).toISOString()

const run = (over: Partial<Run>): Run => ({
  id: PRICING_RUN,
  parent_id: null,
  root_id: PRICING_RUN,
  agent: 'hal0',
  install_id: 'inst-1',
  project: 'website',
  slot: 'agent',
  task: 'Build the pricing page with a monthly and yearly toggle',
  writes: false,
  state: 'done',
  started_at: at(0),
  ended_at: at(6, 52),
  rich: true,
  base: 'main',
  ...over,
})

const BUILDER = { id: `${PRICING_RUN}-1`, agent: 'builder', slot: 'code', task: 'Build the pricing page and the monthly/yearly toggle', writes: true }
const SCOUT = { id: `${PRICING_RUN}-2`, agent: 'scout', slot: 'fast', task: 'Check the copy and prices against the plan', writes: false }
const CODE = { id: `${PRICING_RUN}-3`, agent: 'claude-code', slot: '', install_id: 'inst-2', task: 'Write Playwright tests for the toggle', writes: true }

const kid = (base: Partial<Run>, over: Partial<Run>): Run & { queue_reason?: string } => run({ parent_id: PRICING_RUN, ...base, ...over })
const tree = (kids: (Run & { queue_reason?: string })[], lead: Partial<Run> = {}): RunTreeNode => ({ ...run(lead), children: kids })

const DONE_KIDS = [
  kid(BUILDER, { state: 'done', started_at: at(0, 20), ended_at: at(3, 32) }),
  kid(SCOUT, { state: 'done', started_at: at(0, 20), ended_at: at(1, 1) }),
  kid(CODE, { state: 'done', started_at: at(3, 40), ended_at: at(6, 8) }),
]
const SCOUT_DONE = kid(SCOUT, { state: 'done', started_at: at(0, 20), ended_at: at(1, 1) })

const STEPS: Record<string, Step[]> = {
  [BUILDER.id]: [
    { tool_id: 'b-1', name: 'read_file', summary: 'app/pricing/page.tsx', state: 'ok', duration_ms: 400 },
    { tool_id: 'b-2', name: 'write_file', summary: 'app/pricing/toggle.tsx', state: 'ok', duration_ms: 900 },
  ],
  [SCOUT.id]: [{ tool_id: 's-1', name: 'read_file', summary: 'docs/plan.md', state: 'ok', duration_ms: 300 }],
  [CODE.id]: [{ tool_id: 'c-1', name: 'write_file', summary: 'tests/pricing.spec.ts', state: 'ok', duration_ms: 1200 }],
}

const ask = (over: Partial<ApprovalRequest>): ApprovalRequest => ({
  id: 'ap-pricing',
  run_id: CODE.id,
  root_run_id: PRICING_RUN,
  agent: 'claude-code',
  summary: 'Run `npx playwright install chromium` in its worktree. Downloads a browser, about 160 MB.',
  tool: 'shell',
  created_at: at(9),
  state: 'pending',
  ...over,
})

const FILES = [
  { path: 'app/pricing/toggle.tsx', added: 46, removed: 0, protected: false },
  { path: 'app/pricing/page.tsx', added: 58, removed: 4, protected: false },
  { path: 'app/pricing/pricing.css', added: 32, removed: 2, protected: false },
  { path: 'tests/pricing.spec.ts', added: 41, removed: 0, protected: false },
  { path: 'docs/plan.md', added: 12, removed: 3, protected: false },
  { path: 'package.json', added: 25, removed: 0, protected: false },
]
const sum = (files: { added: number; removed: number }[]) => ({
  added: files.reduce((a, f) => a + f.added, 0),
  removed: files.reduce((a, f) => a + f.removed, 0),
})

const MANUAL: MergeView = {
  state: 'needs-operator',
  reason: '',
  diff_stat: `${FILES.length} files, +${sum(FILES).added} -${sum(FILES).removed}`,
  tests: 'green',
  files: FILES,
}
const ESCALATED_FILES = [...FILES, { path: 'package-lock.json', added: 312, removed: 198, protected: true }]
const ESCALATED: MergeView = {
  ...MANUAL,
  reason: 'Protected path changed: package-lock.json. This always asks.',
  diff_stat: `7 files, +${sum(ESCALATED_FILES).added} -${sum(ESCALATED_FILES).removed}`,
  files: ESCALATED_FILES,
}
const SMART: MergeView = {
  state: 'merged',
  sha: 'abc1234',
  undo_tag: 'hal0/undo-1',
  mode: 'smart',
}

const sample = (t: RunTreeNode, over: Partial<RunsSample> = {}): RunsSample => ({
  runs: [t, ...t.children],
  tree: t,
  steps: STEPS,
  approvals: [],
  queueReasons: {},
  merge: null,
  ...over,
})

const LIVE_LEAD = { state: 'running' as const, started_at: ago(4, 10), ended_at: null }

/** The six states of "Chat: delegation and merging", each as the data its routes answer with. */
export const PRICING_DELEGATION: Record<PricingState, RunsSample> = {
  'ic-live': sample(
    tree(
      [
        kid(BUILDER, { state: 'running', started_at: ago(1, 24) }),
        SCOUT_DONE,
        kid(CODE, { state: 'waiting-approval', started_at: ago(0, 52) }),
      ],
      LIVE_LEAD,
    ),
    { approvals: [ask({})] },
  ),
  'ic-ask': sample(
    tree(
      [
        kid(BUILDER, { state: 'waiting-approval', started_at: ago(2, 0) }),
        SCOUT_DONE,
        kid(CODE, { state: 'running', started_at: ago(0, 36) }),
      ],
      LIVE_LEAD,
    ),
    {
      approvals: [
        ask({ id: 'ap-builder', run_id: BUILDER.id, agent: 'builder', summary: 'Run `npm install clsx` in its worktree. Adds one package to `package.json`.' }),
      ],
    },
  ),
  'ic-swap': sample(
    tree(
      [
        { ...kid(BUILDER, { state: 'queued-for-swap', started_at: null, ended_at: null }), queue_reason: 'the code slot is not loaded yet' },
        SCOUT_DONE,
        kid(CODE, { state: 'queued', started_at: null, ended_at: null }),
      ],
      { state: 'running', started_at: ago(2, 0), ended_at: null },
    ),
    { queueReasons: { [BUILDER.id]: 'the code slot is not loaded yet' } },
  ),
  'ic-manual': sample(tree(DONE_KIDS), { merge: MANUAL }),
  'ic-smart': sample(tree(DONE_KIDS), { merge: SMART }),
  'ic-escalated': sample(tree(DONE_KIDS), { merge: ESCALATED }),
}

const MEMORY: MemoryItem = {
  id: 'mem-plan-4f2a',
  text: 'Plan: pricing page with a monthly and yearly toggle, split three ways.',
  bank: 'shared',
  tags: ['plan'],
  kind: 'plan',
  agent: 'hal0',
  install: null,
  run: PRICING_RUN,
  promoted_from: null,
  created_at: '2026-12-08T09:00:00Z',
  why: 'the topic of this chat',
  score: 0.87,
}
const SAVED: MemoryItem = { ...MEMORY, id: 'mem-plan-save', text: 'Plan for run-4f2a: toggle, copy check and tests.', score: undefined, why: undefined }

const STEPS_OF_TURN: Step[] = [
  { tool_id: 't-1', name: 'hal0-memory.save', summary: 'plan for run-4f2a · shared bank', state: 'ok', duration_ms: 600, args: 'bank=shared, kind=plan', output: 'saved 1 memory to the shared bank' },
  { tool_id: 't-2', name: 'agents.delegate', summary: 'builder · scout · claude-code', state: 'ok', duration_ms: 300, args: 'agents=builder, scout, claude-code' },
]

const LEAD_TEXT = [
  'I saved the plan to the shared bank (`m-plan-4f2a`) and split the work three ways on branch `hal0/run-4f2a`.',
  '`builder` builds the page and the toggle, `scout` checks the copy and prices, `claude-code` writes the Playwright tests.',
]
const AFTER: Record<PricingState, string[]> = {
  'ic-live': ['I am waiting on the children. Their questions show up below.'],
  'ic-ask': ['I am waiting on the children. Their questions show up below.'],
  'ic-swap': ['`builder` is queued for swap: slot `code` is not loaded yet. It starts when the slot can be swapped in. Nothing is wrong.'],
  'ic-manual': ['All three finished and the tests pass (23). Preview: `http://box.example:4173/pricing`', 'The branch `hal0/run-4f2a` is ready for `main`. The merge is below.'],
  'ic-smart': ['All three finished and the tests pass (23). Preview: `http://box.example:4173/pricing`', 'The branch `hal0/run-4f2a` is ready for `main`. The merge is below.'],
  'ic-escalated': ['All three finished and the tests pass (23). Preview: `http://box.example:4173/pricing`', 'The branch `hal0/run-4f2a` is ready for `main`. The merge is below.'],
}

/** The turns of the Pricing-page conversation for one state (the finished, smart-merged one by default). */
export function pricingTurns(state: PricingState = 'ic-smart'): Turn[] {
  return [
    { id: 'pt-1', role: 'user', text: 'Build the pricing page with a monthly and yearly toggle' },
    {
      id: 'pt-2',
      role: 'agent',
      text: [...LEAD_TEXT, ...AFTER[state]].join('\n\n'),
      agent: 'hal0',
      slot: 'agent',
      model: 'qwen3.8-27b-q4_k_m',
      tokens_per_s: 31,
      seconds: 9.2,
      run_id: PRICING_RUN,
      rich: { steps: STEPS_OF_TURN, recalled: [MEMORY], saved: [SAVED] },
    },
  ]
}

export const isPricingState = (v: string): v is PricingState => v in PRICING_DELEGATION

export const pricingSession = (): Session => ({ id: PRICING_SESSION, title: PRICING_TITLE, agent: 'hal0', project: 'website', updated_at: '2026-12-08T09:00:00Z' })
