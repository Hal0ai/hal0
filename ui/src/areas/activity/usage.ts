import type { SlotActivity } from '../../api/hooks/useSlotActivity'
import type { StatsSummary } from '../../api/hooks/useStatsSummary'

export type UsageWindow = '1h' | '24h' | '7d'
export type UsageBy = 'slot' | 'agent' | 'model'

export const USAGE_WINDOWS: readonly UsageWindow[] = ['1h', '24h', '7d']
export const USAGE_BY: readonly UsageBy[] = ['slot', 'agent', 'model']

export interface UsageRow {
  key: string
  /** Null when the backend does not count tokens for this row. */
  tokens: number | null
  requests: number
  errors: number
  /** Milliseconds. Null when the backend has no latency for this row. */
  p50: number | null
  p95: number | null
}

export interface UsageStats {
  totals: { requests: number; errors: number; tokens: number | null }
  bySlot: UsageRow[]
  byModel: UsageRow[]
  /** Null when the backend has no caller field, so usage by agent cannot be counted. */
  byAgent: UsageRow[] | null
}

export function usageWindow(value: string | undefined): UsageWindow {
  return (USAGE_WINDOWS as readonly string[]).includes(value ?? '') ? (value as UsageWindow) : '1h'
}

export function usageBy(value: string | undefined): UsageBy {
  return (USAGE_BY as readonly string[]).includes(value ?? '') ? (value as UsageBy) : 'slot'
}

/** The rows of one view, busiest first. A row without a token count sorts last. */
export function usageRows(stats: UsageStats | null, by: UsageBy): UsageRow[] {
  if (!stats) return []
  const rows = by === 'slot' ? stats.bySlot : by === 'model' ? stats.byModel : (stats.byAgent ?? [])
  return [...rows].sort((a, b) => (b.tokens ?? -1) - (a.tokens ?? -1))
}

/** True when the backend cannot answer this view. */
export function usageUnavailable(stats: UsageStats | null, by: UsageBy): boolean {
  if (!stats) return false
  return by === 'agent' && stats.byAgent === null
}

const num = (v: unknown): number | null => (typeof v === 'number' && Number.isFinite(v) ? v : null)

/**
 * The two kept rollups in one shape. The per-slot rollup (`/api/stats/activity`)
 * carries tokens and requests per slot; the summary (`/api/stats`) carries the
 * window totals and the per-model rows. Neither carries a caller, so usage by
 * agent is not available.
 */
export function statsToUsage(summary: StatsSummary | undefined, slots: SlotActivity | undefined): UsageStats {
  const byModel: UsageRow[] = (summary?.by_model ?? []).map((m) => ({
    key: m.model_id,
    tokens: null,
    requests: (m.ok ?? 0) + (m.errors ?? 0),
    errors: m.errors ?? 0,
    p50: num(m.ttft_ms?.p50),
    p95: num(m.ttft_ms?.p95),
  }))
  const bySlot: UsageRow[] = Object.entries(slots?.slots ?? {}).map(([name, lane]) => ({
    key: name,
    tokens: num(lane.tokens),
    requests: lane.requests ?? 0,
    errors: lane.errors ?? 0,
    p50: num(lane.ttft_p50_ms),
    p95: null,
  }))
  return {
    totals: {
      requests: summary?.totals?.requests ?? 0,
      errors: summary?.totals?.errors ?? 0,
      tokens: num(summary?.totals?.tokens_completed),
    },
    bySlot,
    byModel,
    byAgent: null,
  }
}

/** The tokens of each bucket of the window, oldest first. */
export function usageBuckets(summary: StatsSummary | undefined): { ts: string; tokens: number }[] {
  return (summary?.buckets ?? []).map((b) => ({ ts: b.ts, tokens: b.tokens_completed ?? 0 }))
}
