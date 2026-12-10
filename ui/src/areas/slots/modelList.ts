// What narrows and orders the Models list: the kind chips, where a model runs, the sort.
// Ported from 1.9 (ui/src/dash/model-sort.js, ui/src/dash/models.jsx FILTER_CHIPS, catalog-pure.ts).
// Sort by params and added follow 1.9 (model-sort.js parseParamCount, modelSortKey, fmtAdded). A row with no
// value sinks to the end either way. No list route sends a parameter count yet, so params sorts nothing there.
// No React in here.
import type { ModelRow } from './rows'

export type KindId = 'mtp' | 'drafter' | 'moe' | 'dense' | 'embed' | 'rerank' | 'voice' | 'vision'
export type RunsOnId = 'gpu' | 'cpu' | 'npu'
export type StateId = 'inuse' | 'update'
export type SortField = 'name' | 'size' | 'params' | 'added'
export type SortDir = 'asc' | 'desc'

/** Architecture ids the backend already knows are MoE (src/hal0/hardware/recommend.py _MOE_ARCHITECTURES). */
const MOE_ARCHITECTURES = new Set(['qwen3next', 'mixtral', 'deepseek-moe'])

/** An explicit `mtp` fact wins in either direction; an unset fact falls back to the `mtp` tag. */
export function isMtp(m: ModelRow): boolean {
  const f = m.facts
  if (f?.mtp === true || f?.mtp === false) return f.mtp
  return (f?.tags ?? []).some((t) => t.toLowerCase() === 'mtp')
}

/** The architecture decides when the row has one; else the moe, a3b or mtp tag, or an a3b id. */
export function isMoe(m: ModelRow): boolean {
  const arch = (m.facts?.architecture ?? '').trim().toLowerCase()
  if (arch) return MOE_ARCHITECTURES.has(arch)
  const tags = (m.facts?.tags ?? []).map((t) => t.trim().toLowerCase())
  if (tags.includes('moe') || tags.includes('a3b') || tags.includes('mtp')) return true
  return /a3b/i.test(m.id)
}

export const isDrafter = (m: ModelRow): boolean => Boolean(m.facts?.draft)

export const KIND_CHIPS: { id: KindId; check(m: ModelRow): boolean }[] = [
  { id: 'mtp', check: isMtp },
  { id: 'drafter', check: isDrafter },
  { id: 'moe', check: isMoe },
  { id: 'dense', check: (m) => !isMtp(m) && !isMoe(m) },
  { id: 'embed', check: (m) => m.facts?.type === 'embedding' },
  { id: 'rerank', check: (m) => m.facts?.type === 'reranking' },
  { id: 'voice', check: (m) => m.facts?.type === 'tts' || m.facts?.type === 'transcription' },
  { id: 'vision', check: (m) => m.vision },
]

export const RUNS_ON_CHIPS: RunsOnId[] = ['gpu', 'cpu', 'npu']
export const STATE_CHIPS: StateId[] = ['inuse', 'update']

/** The lanes read as the three devices people name: every gpu-* lane is the GPU. */
export function runsOn(m: ModelRow): RunsOnId[] {
  const lanes = m.facts?.runsOn ?? []
  const out = new Set<RunsOnId>()
  for (const l of lanes) {
    if (l === 'cpu') out.add('cpu')
    else if (l === 'npu') out.add('npu')
    else if (l.startsWith('gpu')) out.add('gpu')
  }
  return RUNS_ON_CHIPS.filter((id) => out.has(id))
}

export interface ListFilter {
  kind: KindId[]
  runsOn: RunsOnId[]
  state: StateId[]
}

export const NO_FILTER: ListFilter = { kind: [], runsOn: [], state: [] }
export const filterActive = (f: ListFilter): boolean => f.kind.length + f.runsOn.length + f.state.length > 0

/** Three groups, each multi-select with OR inside it; a row must pass every group that has a choice. */
export function matchesFilter(m: ModelRow, f: ListFilter): boolean {
  if (f.kind.length > 0 && !f.kind.some((id) => KIND_CHIPS.find((c) => c.id === id)?.check(m))) return false
  if (f.runsOn.length > 0) {
    const on = runsOn(m)
    if (!f.runsOn.some((id) => on.includes(id))) return false
  }
  if (f.state.length > 0) {
    const hit = f.state.some((id) => (id === 'inuse' ? m.slots.length > 0 : m.update))
    if (!hit) return false
  }
  return true
}

export const toggle = <T extends string>(list: T[], id: T): T[] => (list.includes(id) ? list.filter((x) => x !== id) : [...list, id])

/** "27B", "350M", "1.5B", "74K" or a plain number as a count; null when it does not parse. */
export function parseParamCount(v: unknown): number | null {
  if (typeof v === 'number') return Number.isFinite(v) ? v : null
  if (typeof v !== 'string') return null
  const m = v.trim().match(/^([\d.]+)\s*([kmbt])?b?$/i)
  if (!m) return null
  const n = parseFloat(m[1])
  if (!Number.isFinite(n)) return null
  const mult = { k: 1e3, m: 1e6, b: 1e9, t: 1e12 }[(m[2] ?? 'b').toLowerCase()] ?? 1e9
  return n * mult
}

/** "today", "3d ago" for the last month, then "Nov 2026". A dash when unknown. */
export function fmtAdded(created: number | null | undefined, nowS: number = Date.now() / 1000): string {
  if (typeof created !== 'number' || !(created > 0)) return '–'
  const d = nowS - created
  if (d < 0) return '–'
  if (d < 86400) return 'today'
  const days = Math.floor(d / 86400)
  if (days < 31) return `${days}d ago`
  const dt = new Date(created * 1000)
  const mon = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'][dt.getUTCMonth()]
  return `${mon} ${dt.getUTCFullYear()}`
}

function sortKey(m: ModelRow, field: SortField): string | number | null {
  if (field === 'name') return m.name.toLowerCase()
  if (field === 'params') return parseParamCount(m.params)
  if (field === 'added') return typeof m.created === 'number' && m.created > 0 ? m.created : null
  return m.bytes !== null && m.bytes > 0 ? m.bytes : null
}

/** A stable sort. A row with no value for the field sinks to the end in either direction. */
export function sortModels(rows: ModelRow[], field: SortField, dir: SortDir): ModelRow[] {
  const sign = dir === 'desc' ? -1 : 1
  return rows
    .map((m, i) => ({ m, i, k: sortKey(m, field) }))
    .sort((a, b) => {
      if (a.k === null && b.k === null) return a.i - b.i
      if (a.k === null) return 1
      if (b.k === null) return -1
      if (a.k < b.k) return -1 * sign
      if (a.k > b.k) return 1 * sign
      return a.i - b.i
    })
    .map((x) => x.m)
}
