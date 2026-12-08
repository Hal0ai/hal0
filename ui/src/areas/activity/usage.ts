import type { StatsUsage, UsageRowRaw, UsageWindow } from '../../api/hooks/useStatsUsage'

export type { UsageWindow }
export type UsageBy = 'slot' | 'model'

export const USAGE_WINDOWS: readonly UsageWindow[] = ['1h', '24h', '7d', '30d', '90d']
export const USAGE_BY: readonly UsageBy[] = ['slot', 'model']

export interface UsageRow {
  key: string
  requests: number
  errors: number
  tokensIn: number
  tokensOut: number
  /** Tokens per second, null when the rows carry no speed. */
  speed: number | null
  /** Milliseconds to the first token, median; null when none was measured. */
  ttft: number | null
}

export function usageWindow(value: string | undefined): UsageWindow {
  return (USAGE_WINDOWS as readonly string[]).includes(value ?? '') ? (value as UsageWindow) : '24h'
}

export function usageBy(value: string | undefined): UsageBy {
  return (USAGE_BY as readonly string[]).includes(value ?? '') ? (value as UsageBy) : 'slot'
}

const toRow = (r: UsageRowRaw): UsageRow => ({
  key: r.key,
  requests: r.requests,
  errors: r.errors,
  tokensIn: r.tokens_in,
  tokensOut: r.tokens_out,
  speed: r.tps_avg,
  ttft: r.ttft_p50_ms,
})

/** The rows of the table, most tokens first (the route already sorts them). */
export function usageRows(stats: StatsUsage | undefined, by: UsageBy): UsageRow[] {
  return ((by === 'slot' ? stats?.by_slot : stats?.by_model) ?? []).map(toRow)
}

/** A share of the errors, as the tile's sub-line words it. */
export function errorShare(errors: number, requests: number): string {
  return requests > 0 ? `${((errors / requests) * 100).toFixed(1)}%` : ''
}

/** One bar of the chart: its start, and each slot's tokens in it. */
export interface UsageBar {
  ts: string
  total: number
  parts: { slot: string; tokens: number }[]
}

export function usageBars(stats: StatsUsage | undefined, slots: string[]): UsageBar[] {
  return (stats?.buckets ?? []).map((b) => ({
    ts: b.ts,
    total: slots.reduce((a, s) => a + (b.tokens[s] ?? 0), 0),
    parts: slots.map((s) => ({ slot: s, tokens: b.tokens[s] ?? 0 })),
  }))
}

/** The slots that have any tokens in the window, biggest first, so the legend is short. */
export function chartSlots(stats: StatsUsage | undefined): string[] {
  const sum = new Map<string, number>()
  for (const b of stats?.buckets ?? []) for (const [k, v] of Object.entries(b.tokens)) sum.set(k, (sum.get(k) ?? 0) + v)
  return [...sum.entries()].filter(([, v]) => v > 0).sort((a, b) => b[1] - a[1]).map(([k]) => k)
}

/** "30 min", "2 h", "1 d": the width of a bar. */
export function barWidth(seconds: number): string {
  if (seconds >= 86400) return `${Math.round(seconds / 86400)} d`
  if (seconds >= 3600) return `${Math.round(seconds / 3600)} h`
  return `${Math.max(1, Math.round(seconds / 60))} min`
}
