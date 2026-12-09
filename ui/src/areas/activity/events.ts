import type { ActivityRecord } from '../../api/hooks/useActivity'
import type { Tone } from '../../ui'
import { COPY } from './copy'

export type MergeMode = 'auto' | 'smart' | 'manual'

/** One event, ready for the list. */
export interface EventRow {
  id: string
  record: ActivityRecord
  /** The agent that did it, or null when the operator did it from the dashboard. */
  actor: string | null
  /** Minutes ago. */
  minutes: number
  merge: MergeMode | null
}

const MERGE_ACTIONS = new Set(['merge.auto', 'merge.smart', 'merge.manual'])

/** The agent an actor names, or null when the operator or the system did it. */
export function actorName(actor: string | null | undefined): string | null {
  if (!actor) return null
  if (actor === 'dashboard' || actor === 'cli' || actor === 'you') return null
  if (actor === 'system' || actor === 'box') return 'hal0'
  if (actor.startsWith('mcp:')) return actor.slice(4)
  return actor
}

/** The merge mode of an event, or null when it is not a merge. */
export function mergeMode(action: string | null | undefined): MergeMode | null {
  if (!action || !MERGE_ACTIONS.has(action)) return null
  const mode = action.slice('merge.'.length)
  return mode === 'auto' || mode === 'smart' || mode === 'manual' ? mode : null
}

/** The stream and the history in one list: one row per id, newest first. */
export function mergeEvents(history: ActivityRecord[], stream: ActivityRecord[]): ActivityRecord[] {
  const seen = new Set<number>()
  const out: ActivityRecord[] = []
  for (const r of [...stream, ...history]) {
    if (!r || seen.has(r.id)) continue
    seen.add(r.id)
    out.push(r)
  }
  return out.sort((a, b) => {
    const at = Date.parse(a.ts ?? '')
    const bt = Date.parse(b.ts ?? '')
    if (Number.isFinite(at) && Number.isFinite(bt) && at !== bt) return bt - at
    return (b.id ?? 0) - (a.id ?? 0)
  })
}

const str = (v: unknown): string => (typeof v === 'string' ? v.trim() : '')
const obj = (v: unknown): Record<string, unknown> => (v && typeof v === 'object' ? (v as Record<string, unknown>) : {})

/** The task a board event is about: its title when the payload carries one (the upstream result is `{ task }`), else its id. */
export function boardTaskLabel(r: ActivityRecord): string {
  for (const side of [r.after, r.before]) {
    const o = obj(side)
    const title = str(obj(o.task).title) || str(o.title)
    if (title) return title
  }
  return str(r.target)
}

/** Who did it, in words: the agent, or "you" for the dashboard and the command line. */
export function actorWords(actor: string | null | undefined): string {
  const agent = actorName(actor)
  if (agent) return agent
  return actor === 'system' ? 'hal0' : 'you'
}

/**
 * The line a person reads for an event. A board event says who did what to which task, because
 * the verb alone ("Updated a task") names neither (#4574); every other event keeps its message.
 */
export function eventLine(r: ActivityRecord): string {
  const base = r.message ?? r.action ?? ''
  if (r.category !== 'board') return base
  const task = boardTaskLabel(r)
  return `${base}${task ? `: ${task}` : ''} (${actorWords(r.actor)})`
}

/**
 * Whether a record answers a search: the words a person reads, and the event type behind them
 * (`board.task.create`), so a type narrows the list as well as text does (#4588). The backend
 * matches the same fields; this keeps the list honest when rows arrive from the live stream or cache.
 */
export function matchesSearch(r: ActivityRecord, q: string | null | undefined): boolean {
  const needle = (q ?? '').trim().toLowerCase()
  if (!needle) return true
  const hay = [r.message, r.action, r.category, r.target, eventLine(r)].filter(Boolean).join(' ').toLowerCase()
  return hay.includes(needle)
}

export function eventRows(records: ActivityRecord[], now: Date): EventRow[] {
  return records.map((r) => {
    const ts = Date.parse(r.ts ?? '')
    const minutes = Number.isFinite(ts) ? Math.max(0, Math.round((now.getTime() - ts) / 60000)) : 0
    return {
      id: String(r.id),
      record: r,
      actor: actorName(r.actor),
      minutes,
      merge: mergeMode(r.action),
    }
  })
}

const csvCell = (v: string | null | undefined) => `"${String(v ?? '').replace(/"/g, '""')}"`

/** The export of the rows the filters left. */
export function buildExport(rows: EventRow[], fmt: 'csv' | 'json'): string {
  if (fmt === 'json') {
    return JSON.stringify(
      rows.map((r) => ({
        id: r.id,
        ts: r.record.ts,
        kind: r.record.kind,
        category: r.record.category,
        action: r.record.action,
        target: r.record.target,
        actor: r.record.actor,
        severity: r.record.severity,
        outcome: r.record.outcome,
        message: r.record.message,
        duration_ms: r.record.duration_ms,
        request_id: r.record.request_id,
      })),
      null,
      2,
    )
  }
  const head = ['id', 'ts', 'category', 'action', 'target', 'actor', 'severity', 'outcome', 'message']
  const lines = [head.map(csvCell).join(',')]
  for (const r of rows) {
    lines.push(
      [
        r.id,
        r.record.ts,
        r.record.category,
        r.record.action,
        r.record.target,
        r.record.actor,
        r.record.severity,
        r.record.outcome,
        r.record.message,
      ]
        .map(csvCell)
        .join(','),
    )
  }
  return lines.join('\n')
}

/** The distinct values a filter offers, from the rows on screen. */
export function distinct(rows: EventRow[], pick: (r: EventRow) => string | null | undefined): string[] {
  const set = new Set<string>()
  for (const r of rows) {
    const v = pick(r)
    if (v) set.add(v)
  }
  return [...set].sort()
}

/** The tip of the who cell: the raw actor and the request it belongs to. */
export function whoTip(r: EventRow): string {
  return [r.record.actor, r.record.request_id].filter(Boolean).join(' · ')
}

/** The before or after of an event, as text. */
export function formatValue(value: unknown): string {
  if (value === null || value === undefined) return ''
  if (typeof value === 'string') return value
  return JSON.stringify(value, null, 2)
}

export const SEVERITIES = ['info', 'warn', 'error', 'ok'] as const
export type EventSeverity = (typeof SEVERITIES)[number]

export function severityOf(value: string | undefined): EventSeverity | null {
  return (SEVERITIES as readonly string[]).includes(value ?? '') ? (value as EventSeverity) : null
}

/** The mark of an event outcome. The outcome word lives in the tip, never in the row. */
export function outcomeTone(outcome: string | null | undefined): Tone {
  if (outcome === 'ok') return 'ok'
  if (outcome === 'error') return 'err'
  if (outcome === 'pending') return 'warn'
  return 'idle'
}

export function outcomeTip(outcome: string | null | undefined): string {
  if (outcome === 'ok') return COPY.state.done
  if (outcome === 'error') return COPY.state.failed
  if (outcome === 'pending') return COPY.state.pending
  return COPY.state.unknown
}

export const EVENT_RANGES = ['1d', '7d', '30d', 'all'] as const
export type EventRange = (typeof EVENT_RANGES)[number]

/** The window the Events list covers; the default is the last 7 days. */
export function eventRange(value: string | undefined): EventRange {
  return (EVENT_RANGES as readonly string[]).includes(value ?? '') ? (value as EventRange) : '7d'
}

const RANGE_MS: Record<Exclude<EventRange, 'all'>, number> = { '1d': 86_400_000, '7d': 7 * 86_400_000, '30d': 30 * 86_400_000 }

/** True when the time falls in the range; a time that does not parse stays in. */
export function inRange(ts: string | null | undefined, range: EventRange, now: Date): boolean {
  if (range === 'all') return true
  const t = Date.parse(ts ?? '')
  return !Number.isFinite(t) || now.getTime() - t <= RANGE_MS[range]
}
