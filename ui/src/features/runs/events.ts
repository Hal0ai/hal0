// The run event stream: one event parsed, then reduced into text and rich state.
// The text and the rich state are reduced separately, so a broken rich event
// never costs the user the text (ADR-0069, the chat plain-text fallback).
import type { ApprovalRequest, MemoryItem, MergeView, RichState, Run, RunEvent, Step } from '../../api/v2/types'

/** Every event type the run stream can carry. The stream hook listens for exactly these. */
export const RUN_EVENT_TYPES = [
  'text.delta',
  'tool.started',
  'tool.completed',
  'memory.recalled',
  'memory.saved',
  'memory.save_blocked',
  'approval.request',
  'approval.decided',
  'run.state',
  'image.generated',
  'merge.changed',
  'run.completed',
] as const

export type RunEventType = (typeof RUN_EVENT_TYPES)[number]

/** The rich state before any event. `lastSeq` is -1: no event has been applied yet. */
export const EMPTY_RICH: RichState = {
  steps: [],
  recalled: [],
  saved: [],
  saveBlocked: null,
  approvals: [],
  children: [],
  images: [],
  merge: null,
  lastSeq: -1,
}

const isObj = (v: unknown): v is Record<string, unknown> => typeof v === 'object' && v !== null
const isStr = (v: unknown): v is string => typeof v === 'string'
const isNum = (v: unknown): v is number => typeof v === 'number' && Number.isFinite(v)
const isBool = (v: unknown): v is boolean => typeof v === 'boolean'

const APPROVAL_STATES = ['pending', 'approved', 'denied']
const MEMORY_KINDS = ['fact', 'decision', 'outcome', 'plan']

function parseMemoryItem(v: unknown): MemoryItem | null {
  if (!isObj(v) || !isStr(v.id)) return null
  return {
    id: v.id,
    text: isStr(v.text) ? v.text : '',
    bank: isStr(v.bank) ? v.bank : '',
    tags: Array.isArray(v.tags) ? v.tags.filter(isStr) : [],
    kind: isStr(v.kind) && (MEMORY_KINDS as readonly string[]).includes(v.kind) ? (v.kind as MemoryItem['kind']) : 'fact',
    agent: isStr(v.agent) ? v.agent : '',
    install: isStr(v.install) ? v.install : null,
    run: isStr(v.run) ? v.run : null,
    promoted_from: isStr(v.promoted_from) ? v.promoted_from : null,
    created_at: isStr(v.created_at) ? v.created_at : '',
    ...(isStr(v.why) && v.why ? { why: v.why } : {}),
    ...(isNum(v.score) ? { score: v.score } : {}),
  }
}

function parseApproval(v: unknown): ApprovalRequest | null {
  if (!isObj(v) || !isStr(v.id) || !isStr(v.run_id) || !isStr(v.agent)) return null
  return {
    id: v.id,
    run_id: v.run_id,
    root_run_id: isStr(v.root_run_id) ? v.root_run_id : v.run_id,
    agent: v.agent,
    summary: isStr(v.summary) ? v.summary : '',
    tool: isStr(v.tool) ? v.tool : '',
    created_at: isStr(v.created_at) ? v.created_at : '',
    state: isStr(v.state) && (APPROVAL_STATES as readonly string[]).includes(v.state) ? (v.state as ApprovalRequest['state']) : 'pending',
    decided_by: isStr(v.decided_by) ? v.decided_by : null,
    decided_at: isStr(v.decided_at) ? v.decided_at : null,
  }
}

function parseMerge(v: unknown): MergeView | null {
  if (!isObj(v) || !isStr(v.state)) return null
  switch (v.state) {
    case 'needs-operator':
      return {
        state: 'needs-operator',
        reason: isStr(v.reason) ? v.reason : '',
        diff_stat: isStr(v.diff_stat) ? v.diff_stat : '',
        tests: v.tests === 'green' || v.tests === 'red' ? v.tests : 'none',
        files: Array.isArray(v.files)
          ? v.files.filter(isObj).map((f) => ({
              path: isStr(f.path) ? f.path : '',
              added: isNum(f.added) ? f.added : 0,
              removed: isNum(f.removed) ? f.removed : 0,
              protected: f.protected === true,
            }))
          : [],
      }
    case 'merged':
      return { state: 'merged', sha: isStr(v.sha) ? v.sha : '', undo_tag: isStr(v.undo_tag) ? v.undo_tag : '', mode: v.mode === 'smart' || v.mode === 'auto' ? v.mode : 'manual' }
    case 'denied':
      return { state: 'denied', reason: isStr(v.reason) ? v.reason : '' }
    case 'declined':
      return { state: 'declined' }
    case 'undone':
      return { state: 'undone' }
    default:
      return null
  }
}

/**
 * One event from the stream, or null when the payload is not an event this build knows.
 * A null is not an error: the stream keeps going, and three nulls in one run turn the
 * turn into plain text.
 */
export function parseRunEvent(raw: unknown): RunEvent | null {
  if (!isObj(raw)) return null
  const { seq, type, run_id } = raw
  if (!isNum(seq) || !isStr(type) || !isStr(run_id)) return null
  switch (type) {
    case 'text.delta':
      return isStr(raw.text) ? { seq, type, run_id, text: raw.text } : null
    case 'tool.started':
      return isStr(raw.tool_id) && isStr(raw.name) && isStr(raw.summary)
        ? { seq, type, run_id, tool_id: raw.tool_id, name: raw.name, summary: raw.summary, ...(isStr(raw.args) && raw.args ? { args: raw.args } : {}) }
        : null
    case 'tool.completed':
      return isStr(raw.tool_id) && isNum(raw.duration_ms) && isBool(raw.ok)
        ? {
            seq,
            type,
            run_id,
            tool_id: raw.tool_id,
            duration_ms: raw.duration_ms,
            ok: raw.ok,
            ...(isStr(raw.output) && raw.output ? { output: raw.output } : {}),
            ...(raw.skipped === true ? { skipped: true } : {}),
          }
        : null
    case 'memory.recalled':
    case 'memory.saved': {
      if (!Array.isArray(raw.items)) return null
      const items = raw.items.map(parseMemoryItem)
      return items.some((i) => i === null) ? null : { seq, type, run_id, items: items as MemoryItem[] }
    }
    case 'memory.save_blocked':
      return isStr(raw.reason) ? { seq, type, run_id, reason: raw.reason } : null
    case 'approval.request':
    case 'approval.decided': {
      const approval = parseApproval(raw.approval)
      return approval ? { seq, type, run_id, approval } : null
    }
    case 'run.state':
      return isObj(raw.run) ? { seq, type, run_id, run: raw.run as unknown as Run } : null
    case 'image.generated':
      return isStr(raw.url) && isStr(raw.alt) ? { seq, type, run_id, url: raw.url, alt: raw.alt } : null
    case 'merge.changed': {
      const merge = parseMerge(raw.merge)
      return merge ? { seq, type, run_id, merge } : null
    }
    case 'run.completed':
      return isStr(raw.output) ? { seq, type, run_id, output: raw.output } : null
    default:
      return null
  }
}

/** The text of a turn. Only the deltas and the final output touch it. */
export function reduceText(text: string, ev: RunEvent): string {
  if (ev.type === 'text.delta') return text + ev.text
  if (ev.type === 'run.completed') return ev.output.length > 0 ? ev.output : text
  return text
}

function withTool(steps: Step[], ev: Extract<RunEvent, { type: 'tool.started' | 'tool.completed' }>): Step[] {
  const at = steps.findIndex((s) => s.tool_id === ev.tool_id)
  if (ev.type === 'tool.started') {
    const step: Step = { tool_id: ev.tool_id, name: ev.name, summary: ev.summary, state: 'running', duration_ms: null, ...(ev.args ? { args: ev.args } : {}) }
    if (at < 0) return [...steps, step]
    const out = [...steps]
    // A late start never undoes a finished step.
    out[at] = { ...out[at], ...step, state: out[at].state === 'running' ? 'running' : out[at].state }
    return out
  }
  const step: Step = {
    tool_id: ev.tool_id,
    name: '',
    summary: '',
    state: ev.ok ? 'ok' : 'failed',
    duration_ms: ev.duration_ms,
    ...(ev.output ? { output: ev.output } : {}),
    ...(ev.skipped ? { skipped: true } : {}),
  }
  if (at < 0) return [...steps, step]
  const out = [...steps]
  out[at] = { ...out[at], state: step.state, duration_ms: ev.duration_ms, ...(ev.output ? { output: ev.output } : {}), ...(ev.skipped ? { skipped: true } : {}) }
  return out
}

function withApproval(approvals: ApprovalRequest[], approval: ApprovalRequest): ApprovalRequest[] {
  const at = approvals.findIndex((a) => a.id === approval.id)
  if (at < 0) return [...approvals, approval]
  const out = [...approvals]
  out[at] = { ...out[at], ...approval }
  return out
}

function withChild(children: Run[], run: Run): Run[] {
  const at = children.findIndex((c) => c.id === run.id)
  if (at < 0) return [...children, run]
  const out = [...children]
  out[at] = { ...out[at], ...run }
  return out
}

/**
 * The rich state of a turn. An event that was already applied (the same seq twice, or an
 * older seq after a newer one) changes nothing and returns the same object, so a replayed
 * stream cannot duplicate a step, a chip or a piece of text.
 */
export function reduceRich(s: RichState, ev: RunEvent): RichState {
  if (ev.seq <= s.lastSeq) return s
  const next: RichState = { ...s, lastSeq: ev.seq }
  switch (ev.type) {
    case 'tool.started':
    case 'tool.completed':
      next.steps = withTool(s.steps, ev)
      break
    case 'memory.recalled':
      next.recalled = [...s.recalled, ...ev.items]
      break
    case 'memory.saved':
      next.saved = [...s.saved, ...ev.items]
      break
    case 'memory.save_blocked':
      next.saveBlocked = ev.reason
      break
    case 'approval.request':
    case 'approval.decided':
      next.approvals = withApproval(s.approvals, ev.approval)
      break
    case 'run.state':
      if (ev.run.parent_id) next.children = withChild(s.children, ev.run)
      break
    case 'image.generated':
      next.images = [...s.images, { url: ev.url, alt: ev.alt }]
      break
    case 'merge.changed':
      next.merge = ev.merge
      break
    default:
      break
  }
  return next
}
