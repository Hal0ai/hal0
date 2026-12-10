// Pure helpers for the NPU activity chart and the lane table (#4628), ported from the 1.9
// activity-chart-pure.ts and npu-activity-pure.ts. The chart draws into a fixed 1000 by height box
// stretched to its frame, so x is the bucket index scaled to 0..1000 and y grows downward from the top.
import type { NpuOccSlot } from './npu'

export const CHART_W = 1000
export const CHART_H = 96

export type ActivityWindow = '5m' | '15m' | '1h'
export const ACTIVITY_WINDOWS: readonly ActivityWindow[] = ['5m', '15m', '1h']

/** One slot of GET /api/stats/activity (src/hal0/metrics/read.py slot_activity). */
export interface SlotActivityLane {
  /** Token rate per bucket, oldest to newest. */
  tps: number[]
  peak_tps: number
  tokens: number
  requests: number
  errors: number
  ttft_p50_ms: number | null
}
export interface SlotActivity {
  window: ActivityWindow
  bucket_s: number
  fleet?: { gpu_util?: Array<number | null>; npu_util?: Array<number | null> }
  slots?: Record<string, SlotActivityLane>
}

export interface StackInput {
  key: string
  values: ReadonlyArray<number>
}
export interface StackedPath {
  key: string
  /** Closed band between this series' top and the one below it. */
  area: string
  /** The band's top edge. */
  line: string
}

/** Axis top: the stacked peak plus headroom, rounded up to a step of 10 (5 below 10). */
export function niceMax(peak: number): number {
  if (!(peak > 0)) return 10
  const padded = peak * 1.15
  const step = padded <= 10 ? 5 : 10
  return Math.ceil(padded / step) * step
}

/** Stack the series bottom-up in the given order. Every series must have the same length. */
export function stackSeries(series: ReadonlyArray<StackInput>, height: number): { paths: StackedPath[]; yMax: number } {
  const n = series[0]?.values.length ?? 0
  if (!n) return { paths: [], yMax: niceMax(0) }
  const totals = Array.from({ length: n }, (_, i) => series.reduce((a, s) => a + (s.values[i] || 0), 0))
  const yMax = niceMax(Math.max(...totals))
  const x = (i: number) => (n === 1 ? CHART_W : (i / (n - 1)) * CHART_W).toFixed(1)
  const y = (v: number) => (height - (v / yMax) * height).toFixed(1)
  const cum = new Array<number>(n).fill(0)
  const paths = series.map((s) => {
    const bottom = cum.slice()
    for (let i = 0; i < n; i++) cum[i] += s.values[i] || 0
    let line = `M${x(0)},${y(cum[0])}`
    for (let i = 1; i < n; i++) line += ` L${x(i)},${y(cum[i])}`
    let area = line
    for (let i = n - 1; i >= 0; i--) area += ` L${x(i)},${y(bottom[i])}`
    return { key: s.key, area: `${area} Z`, line }
  })
  return { paths, yMax }
}

const TICKS: Record<ActivityWindow, string[]> = {
  '5m': ['-5m', '-4m', '-3m', '-2m', '-1m', 'now'],
  '15m': ['-15m', '-12m', '-9m', '-6m', '-3m', 'now'],
  '1h': ['-60m', '-48m', '-36m', '-24m', '-12m', 'now'],
}
export function windowTicks(w: ActivityWindow): string[] {
  return TICKS[w]
}

/** Seconds since last use as a short age; "–" when never used. */
export function ageLabel(sec: number | null | undefined): string {
  if (sec == null || !Number.isFinite(sec) || sec < 0) return '–'
  if (sec < 5) return 'now'
  if (sec < 60) return `${Math.round(sec)}s`
  if (sec < 3600) return `${Math.round(sec / 60)}m`
  return `${Math.round(sec / 3600)}h`
}

export function fmtRate(v: number | null | undefined): string {
  return v == null || !Number.isFinite(v) ? '–' : v.toFixed(1)
}

export function fmtMs(ms: number | null | undefined): string {
  if (ms == null || !Number.isFinite(ms)) return '–'
  return ms < 1000 ? `${Math.round(ms)} ms` : `${(ms / 1000).toFixed(1)} s`
}

/** Duty cells for a strip: opacity per bucket, or null when no bucket has a reading (the strip
 *  then stays hidden rather than drawing an empty row). */
export function dutyCells(duty: ReadonlyArray<number | null> | undefined): Array<{ v: number | null; opacity: number }> | null {
  if (!duty?.length || duty.every((d) => d == null)) return null
  return duty.map((d) => ({ v: d, opacity: d == null ? 0 : 0.1 + 0.9 * Math.max(0, Math.min(1, d)) }))
}

export interface NpuLaneRow {
  name: string
  engine: 'flm' | 'xdna'
  role: 'chat' | 'stt' | 'embed'
  model: string | null
  /** "8", "8 · shared", or "shares flm" for a row riding its anchor's process. */
  cols: string
  /** Live tok/s from the slot's own metrics while it is serving; null otherwise. */
  nowToks: number | null
  lastUsedAge: number | null
  activity: SlotActivityLane | null
}

type SlotLike = { name: string; toks?: number | null }

const DOWN = new Set(['offline', 'off', ''])

function roleOf(row: Pick<NpuOccSlot, 'name' | 'served_by'>): NpuLaneRow['role'] {
  if (!row.served_by) return 'chat'
  return row.name.endsWith('-embed') ? 'embed' : 'stt'
}

export function npuLaneRows(
  occSlots: ReadonlyArray<NpuOccSlot> | undefined,
  slots: ReadonlyArray<SlotLike> | undefined,
  activity: Record<string, SlotActivityLane> | undefined,
  shared: boolean,
): NpuLaneRow[] {
  const byName = new Map((slots ?? []).map((s) => [s.name, s]))
  return (occSlots ?? [])
    .filter((o) => !DOWN.has(String(o.state ?? '')))
    .map((o) => {
      const toks = byName.get(o.name)?.toks
      const n = (o.cols ?? []).length
      return {
        name: o.name,
        engine: o.engine === 'xdna' ? 'xdna' : 'flm',
        role: roleOf(o),
        model: o.model ?? null,
        cols: o.served_by ? `shares ${o.served_by}` : n ? `${n}${shared ? ' · shared' : ''}` : '–',
        // Only while serving: the backend keeps a slot's last sample after it goes idle.
        nowToks: o.state === 'serving' && typeof toks === 'number' && toks > 0 ? toks : null,
        lastUsedAge: o.last_used_age_s ?? null,
        activity: activity?.[o.name] ?? null,
      }
    })
}

const TPS_CEIL = 60 // tok/s that maps to a full throughput spike

/** How hard the array is working, 0..1: the duty cycle sets the baseline, live tok/s adds spikes. */
export const activityLevel = (dutyPct: number | null | undefined, tpsSum: number): number => {
  const duty = Math.max(0, Math.min(1, (dutyPct || 0) / 100))
  const tps = Math.max(0, Math.min(1, (tpsSum || 0) / TPS_CEIL))
  return Math.max(0, Math.min(1, 0.5 * duty + 0.7 * tps))
}

/** Summed tok/s over the NPU slots that are generating (not the STT and embedding shadows), one decimal; null when none is. */
export function npuToks(slots: ReadonlyArray<{ toks: number | null; type?: string; binary?: string }>): number | null {
  const rates = slots.filter((s) => s.binary === 'xdna' || (s.type !== 'transcription' && s.type !== 'embedding')).map((s) => s.toks).filter((t): t is number => typeof t === 'number' && t > 0)
  return rates.length ? Math.round(rates.reduce((a, b) => a + b, 0) * 10) / 10 : null
}
