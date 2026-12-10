// Pure helpers for the NPU tab (#4628), ported from the 1.9 NPU helpers:
// visibility, tab ids, who holds the array, the status line.
import type { NpuHostFacts } from './npuPanels'

export const NPU_COLS = 8

export const NPU_TABS = [
  { id: 'lanes', label: 'Lanes' },
  { id: 'models', label: 'Models' },
  { id: 'engines', label: 'Engines & profiles' },
] as const
export type NpuTabId = (typeof NPU_TABS)[number]['id']

export function validNpuTab(id: string | null | undefined): NpuTabId | null {
  return NPU_TABS.find((t) => t.id === id)?.id ?? null
}

/** The /api/npu/occupancy payload, the fields the tab reads. */
export interface NpuOccupancy {
  present: boolean
  cols_total?: number
  cols_used?: number
  columns_available?: boolean
  columns_source?: 'container' | 'host' | null
  shared_warning?: string | null
  slots: NpuOccSlot[]
  npu_engines?: { flm?: { image?: string | null; version?: string | null }; xdna?: { image?: string | null; tag?: string | null; pulled?: boolean | null } } | null
  npu_host?: NpuHostFacts | null
}
export interface NpuOccSlot {
  name: string
  cols?: number[]
  engine?: 'flm' | 'xdna'
  state?: string | null
  served_by?: string | null
  model?: string | null
  last_used_age_s?: number | null
}
export interface NpuHardware {
  npu_pmode?: string | null
  npu_fclk?: number | null
  npu_util?: number | null
}

/** The tab shows when the NPU is present or any slot lives on it, so a failed probe keeps the tab, degraded. */
export function npuTabVisible(occ: Pick<NpuOccupancy, 'present'> | undefined, slots: ReadonlyArray<{ device?: string }>): boolean {
  return occ?.present === true || slots.some((s) => s.device === 'npu')
}

const DOWN = new Set(['offline', 'off', ''])

/** Rows that hold the NPU now. Rows the server adds for the anchor's STT and embeddings ride its one process. */
export function npuHolders<T extends { state?: string | null; served_by?: string | null }>(rows: ReadonlyArray<T> | undefined): T[] {
  return (rows ?? []).filter((s) => !s.served_by && !DOWN.has(s.state ?? ''))
}

export interface ArrayHolder { name: string; engine: 'flm' | 'xdna'; serving: boolean; cols: number[] }

/** Every holder with the columns it claims. Two holders may claim the same columns (they time-slice). */
export function arrayHolders(rows: ReadonlyArray<NpuOccSlot> | undefined): ArrayHolder[] {
  const out: ArrayHolder[] = []
  for (const o of rows ?? []) {
    if (o.served_by) continue
    const cols = (o.cols ?? []).filter((c) => c >= 0 && c < NPU_COLS)
    if (!cols.length) continue
    out.push({ name: o.name, engine: o.engine ?? 'flm', serving: String(o.state ?? '').toLowerCase() === 'serving', cols })
  }
  return out
}

/** Who paints each column; where holders overlap the last paints it. */
export function arrayOwners(holders: ReadonlyArray<ArrayHolder>): Array<ArrayHolder | null> {
  const owners: Array<ArrayHolder | null> = Array(NPU_COLS).fill(null)
  for (const h of holders) for (const c of h.cols) owners[c] = h
  return owners
}

export const arrayShared = (holders: ReadonlyArray<{ name: string }>): boolean => new Set(holders.map((h) => h.name)).size > 1

export interface StatusPart { k: string; v: string; tone?: 'ok' | 'warn' }
const DASH = '—'

export function npuStatusParts(occ: NpuOccupancy | undefined, hw: NpuHardware | undefined): StatusPart[] {
  const rows = occ?.slots ?? []
  const host = occ?.npu_host
  const engines = occ?.npu_engines
  const holders = npuHolders(rows)
  const xdnaUp = rows.some((s) => s.engine === 'xdna' && !DOWN.has(s.state ?? ''))
  const node = host?.device_node ?? null
  const driver = host?.driver_loaded
  const device = node ? `${node}${driver === true ? ' · driver loaded' : driver === false ? ' · no driver' : ''}` : DASH
  const pmode = hw?.npu_pmode ?? null
  const fclk = typeof hw?.npu_fclk === 'number' ? hw.npu_fclk : null
  return [
    { k: 'device', v: device, ...(driver === true ? { tone: 'ok' as const } : {}) },
    { k: 'pmode', v: pmode ?? DASH, ...(pmode && pmode !== 'turbo' && xdnaUp ? { tone: 'warn' as const } : {}) },
    { k: 'fclk', v: fclk != null ? `${fclk} MHz` : DASH },
    { k: 'holders', v: occ ? `${holders.length}${holders.length > 1 ? ' · time-sliced' : ''}` : DASH },
    { k: 'flm', v: engines?.flm?.version ?? DASH },
    { k: 'ggml-xdna', v: engines?.xdna?.tag ?? DASH },
  ]
}

/** The columns line under the gauge. */
export function columnsSub(occ: NpuOccupancy | undefined): string {
  if (occ?.columns_available === false) return 'columns not reported'
  const total = occ?.cols_total || NPU_COLS
  const used = typeof occ?.cols_used === 'number' ? occ.cols_used : null
  return `${used ?? DASH}/${total} columns${occ?.columns_source === 'host' ? ' · shared' : ''}`
}
