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
