// The run routes of the 2.0 mock: the tree, the questions, and the merge gate.
// The samples here are the ones the runs kit shows in the chat thread and in Activity.
import { V2 } from '../../api/v2/endpoints'
import type { ApprovalRequest, MergeView, Run, RunTreeNode, Step } from '../../api/v2/types'
import type { MockHandler, MockState } from './handlers'
import { PRICING_DELEGATION, isPricingState } from './pricing-turn'

const at = (minutes: number): string => new Date(Date.parse('2026-12-08T09:00:00Z') + minutes * 60_000).toISOString()

export interface RunsSample {
  runs: Run[]
  tree: RunTreeNode
  steps: Record<string, Step[]>
  approvals: ApprovalRequest[]
  queueReasons: Record<string, string>
  merge: MergeView | null
}

const run = (over: Partial<Run>): Run => ({
  id: 'run-4f2a',
  parent_id: null,
  root_id: 'run-4f2a',
  agent: 'hal0',
  install_id: 'inst-1',
  project: 'website',
  slot: 'agent',
  task: 'Tidy the landing page',
  writes: false,
  state: 'running',
  started_at: at(0),
  ended_at: null,
  rich: true,
  ...over,
})

const APPROVALS: ApprovalRequest[] = [
  {
    id: 'ap-1',
    run_id: 'run-4f2c',
    root_run_id: 'run-4f2a',
    agent: 'scout',
    summary: 'Check the prices against the plan before the merge',
    tool: 'write_file',
    created_at: at(3),
    state: 'pending',
  },
]

const STEPS: Record<string, Step[]> = {
  'run-4f2b': [
    { tool_id: 'tool-1', name: 'read_file', summary: 'read the header of the page', state: 'ok', duration_ms: 120 },
    { tool_id: 'tool-2', name: 'write_file', summary: 'wrote the new header', state: 'ok', duration_ms: 900 },
  ],
  'run-4f2c': [{ tool_id: 'tool-3', name: 'web_search', summary: 'checked the prices', state: 'running', duration_ms: null }],
}

const MERGE: MergeView = {
  state: 'needs-operator',
  reason: 'Protected path changed: deploy/site.conf. This always asks.',
  diff_stat: '2 files, +42 -7',
  tests: 'green',
  files: [
    { path: 'src/header.html', added: 30, removed: 5, protected: false },
    { path: 'deploy/site.conf', added: 12, removed: 2, protected: true },
  ],
}

/** The steady state: a lead run, three children, one question and one merge to answer. */
export const RUNS_SAMPLE: RunsSample = {
  runs: [
    run({}),
    run({ id: 'run-4f2b', parent_id: 'run-4f2a', agent: 'builder', slot: 'code', task: 'Rewrite the header', writes: true, state: 'done', started_at: at(1), ended_at: at(4) }),
    run({ id: 'run-4f2c', parent_id: 'run-4f2a', agent: 'scout', slot: 'fast', task: 'Check the links', state: 'running', started_at: at(2) }),
    run({ id: 'run-4f2d', parent_id: 'run-4f2a', agent: 'claude-code', install_id: 'inst-2', slot: '', task: 'Write the tests for the toggle', writes: true, state: 'queued-for-swap', started_at: null }),
  ],
  tree: {
    ...run({}),
    children: [
      run({ id: 'run-4f2b', parent_id: 'run-4f2a', agent: 'builder', slot: 'code', task: 'Rewrite the header', writes: true, state: 'done', started_at: at(1), ended_at: at(4) }),
      run({ id: 'run-4f2c', parent_id: 'run-4f2a', agent: 'scout', slot: 'fast', task: 'Check the links', state: 'running', started_at: at(2) }),
      run({ id: 'run-4f2d', parent_id: 'run-4f2a', agent: 'claude-code', install_id: 'inst-2', slot: '', task: 'Write the tests for the toggle', writes: true, state: 'queued-for-swap', started_at: null }),
    ],
  },
  steps: STEPS,
  approvals: APPROVALS,
  queueReasons: { 'run-4f2d': 'the code slot is changing its model' },
  merge: MERGE,
}

/** The delegation and merging states of the prototype's "Chat: delegation and merging" group. */
export type DelegationState = 'ic-live' | 'ic-ask' | 'ic-swap' | 'ic-manual' | 'ic-smart' | 'ic-escalated'

const kid = (over: Partial<Run>): Run => run({ parent_id: 'run-4f2a', writes: true, started_at: at(1), ...over })
const withKids = (kids: RunTreeNode['children'], lead: Partial<Run> = {}) => ({ ...run(lead), children: kids })
const FINISHED = [
  kid({ id: 'run-4f2b', agent: 'builder', slot: 'code', task: 'Rewrite the header', state: 'done', ended_at: at(4) }),
  kid({ id: 'run-4f2c', agent: 'scout', slot: 'fast', task: 'Check the links', writes: false, state: 'done', ended_at: at(3) }),
]
const sampleFrom = (tree: RunTreeNode, over: Partial<RunsSample>): RunsSample => ({
  runs: [tree, ...tree.children],
  tree,
  steps: STEPS,
  approvals: [],
  queueReasons: {},
  merge: null,
  ...over,
})
const LIVE_KIDS = [
  kid({ id: 'run-4f2b', agent: 'builder', slot: 'code', task: 'Rewrite the header', state: 'running' }),
  kid({ id: 'run-4f2c', agent: 'claude-code', install_id: 'inst-2', slot: '', task: 'Write the tests for the toggle', state: 'running' }),
]
const DONE_LEAD = { state: 'done' as const, ended_at: at(5) }
const MANUAL_MERGE: MergeView = {
  state: 'needs-operator',
  reason: 'This project merges by hand.',
  diff_stat: '1 file, +30 -5',
  tests: 'green',
  files: [{ path: 'src/header.html', added: 30, removed: 5, protected: false }],
}

export const DELEGATION: Record<DelegationState, RunsSample> = {
  'ic-live': sampleFrom(withKids(LIVE_KIDS), {}),
  'ic-ask': sampleFrom(withKids(LIVE_KIDS), {
    approvals: [{ ...APPROVALS[0], run_id: 'run-4f2b', agent: 'builder', summary: 'Write deploy/site.conf' }],
  }),
  'ic-swap': sampleFrom(
    withKids([
      { ...kid({ id: 'run-4f2b', agent: 'builder', slot: 'code', task: 'Rewrite the header', state: 'queued-for-swap', started_at: null }), queue_reason: 'the code slot is changing its model' },
    ]),
    { queueReasons: { 'run-4f2b': 'the code slot is changing its model' } },
  ),
  'ic-manual': sampleFrom(withKids(FINISHED, DONE_LEAD), { merge: MANUAL_MERGE }),
  'ic-smart': sampleFrom(withKids(FINISHED, DONE_LEAD), { merge: { state: 'merged', sha: 'abc1234', undo_tag: 'hal0/undo-1', mode: 'smart' } }),
  'ic-escalated': sampleFrom(withKids(FINISHED, DONE_LEAD), { merge: MERGE }),
}

const LONG_AGENT = 'very-long-agent-name-here'
const LONG_TASK = 'Rewrite the pricing page with a yearly and a monthly toggle and every test around it'

/** The long values: names, tasks and paths at their worst, and a tree with many rows. */
export const RUNS_LONG: RunsSample = {
  runs: [
    run({ task: LONG_TASK, agent: LONG_AGENT }),
    ...Array.from({ length: 12 }, (_, i) =>
      run({
        id: `run-long-${i}`,
        parent_id: 'run-4f2a',
        agent: LONG_AGENT,
        slot: 'code',
        task: `${LONG_TASK} (${i + 1})`,
        writes: i % 2 === 0,
        state: i % 3 === 0 ? 'done' : i % 3 === 1 ? 'running' : 'queued',
        started_at: at(i + 1),
        ended_at: i % 3 === 0 ? at(i + 3) : null,
      }),
    ),
  ],
  tree: {
    ...run({ task: LONG_TASK, agent: LONG_AGENT }),
    children: Array.from({ length: 12 }, (_, i) =>
      run({
        id: `run-long-${i}`,
        parent_id: 'run-4f2a',
        agent: LONG_AGENT,
        slot: 'code',
        task: `${LONG_TASK} (${i + 1})`,
        writes: i % 2 === 0,
        state: i % 3 === 0 ? 'done' : i % 3 === 1 ? 'running' : 'queued',
        started_at: at(i + 1),
        ended_at: i % 3 === 0 ? at(i + 3) : null,
      }),
    ),
  },
  steps: STEPS,
  approvals: APPROVALS,
  queueReasons: {},
  merge: {
    state: 'needs-operator',
    reason: 'Protected path changed: src/app/pricing/components/billing-toggle/yearly-monthly-switch.tsx. This always asks.',
    diff_stat: '12 files, +2140 -187',
    tests: 'green',
    files: [
      { path: 'src/app/pricing/components/billing-toggle/yearly-monthly-switch.tsx', added: 2100, removed: 180, protected: true },
      { path: 'src/app/pricing/page.tsx', added: 40, removed: 7, protected: false },
    ],
  },
}

/** The state each mock answer owns: the questions and the merges of one mock run. */
const perState = new WeakMap<MockState, { approvals: ApprovalRequest[]; merges: Record<string, MergeView> }>()

const owned = (state: MockState) => {
  let ownedState = perState.get(state)
  if (!ownedState) {
    ownedState = { approvals: structuredClone(sampleOf(state).approvals), merges: {} }
    perState.set(state, ownedState)
  }
  return ownedState
}

const ID = '([^/]+)'
const ok = (body: unknown) => ({ status: 200, body })
const invalid = () => ({ status: 422, body: { error: { code: 'validation_error', message: 'Invalid request' } } })
const missing = () => ({ status: 404, body: { error: { code: 'not_found', message: 'Not found' } } })
const sampleOf = (state: MockState): RunsSample =>
  state.variant === 'long' ? RUNS_LONG : isPricingState(state.variant) ? PRICING_DELEGATION[state.variant] : RUNS_SAMPLE

export const handlers: MockHandler[] = [
  {
    method: 'GET',
    path: new RegExp(`^${V2.runs}$`),
    reply: (_req, state) => {
      const runs = sampleOf(state).runs
      const started = state.runs.filter((r) => !runs.some((s) => s.id === r.id))
      return ok({ runs: [...runs, ...started] })
    },
  },
  {
    method: 'GET',
    path: new RegExp(`^/api/runs/${ID}/tree$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/')[3])
      const sample = sampleOf(state)
      if (id === sample.tree.id) return ok(sample.tree)
      const started = state.runs.find((r) => r.id === id)
      return started ? ok({ ...started, children: [] }) : missing()
    },
  },
  {
    method: 'GET',
    path: new RegExp(`^/api/runs/${ID}/approvals$`),
    reply: (_req, state) => ok({ approvals: owned(state).approvals }),
  },
  {
    method: 'POST',
    path: new RegExp(`^/api/runs/approvals/${ID}$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/')[3])
      const choice = String((req.body as { choice?: unknown } | null)?.choice ?? '')
      const approval = owned(state).approvals.find((a) => a.id === id)
      if (!approval) return missing()
      approval.state = choice === 'deny' ? 'denied' : 'approved'
      return ok(approval)
    },
  },
  {
    method: 'GET',
    path: new RegExp(`^/api/projects/${ID}/runs/${ID}/merge-request$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/')[5])
      const view = owned(state).merges[id] ?? sampleOf(state).merge
      return view ? ok(view) : missing()
    },
  },
  {
    method: 'POST',
    path: new RegExp(`^/api/projects/${ID}/runs/${ID}/merge$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/')[5])
      if (typeof (req.body as { target?: unknown } | null)?.target !== 'string') return invalid()
      const merged: MergeView = { state: 'merged', sha: 'abc1234', undo_tag: 'hal0/undo-1', mode: 'manual' }
      owned(state).merges[id] = merged
      return ok({ sha: merged.sha, undo_tag: merged.undo_tag, mode: merged.mode })
    },
  },
  {
    method: 'POST',
    path: new RegExp(`^/api/projects/${ID}/runs/${ID}/decline$`),
    reply: (req, state) => {
      const id = decodeURIComponent(req.url.pathname.split('/')[5])
      const declined: MergeView = { state: 'declined' }
      owned(state).merges[id] = declined
      return ok(declined)
    },
  },
  {
    method: 'POST',
    path: new RegExp(`^/api/projects/${ID}/undo$`),
    reply: (req) => {
      const tag = (req.body as { undo_tag?: unknown } | null)?.undo_tag
      if (typeof tag !== 'string' || !tag) return invalid()
      // The real backend leaves the stored view as it was; the page records the undo.
      return ok({ undone: tag })
    },
  },
]
