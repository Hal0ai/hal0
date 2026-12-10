import type { MemoryItem } from '../../api/v2/types'

/** What narrows the list. Every field is empty when it narrows nothing. */
export interface MemoryFilters {
  /** The search words. A match is the engine's, by meaning. */
  q: string
  tag: string
  /** The kinds shown, a comma list such as `fact,event`. Empty shows every kind. */
  kind: string
  /** Show the memories marked wrong too. */
  wrong: boolean
  /** The first day shown (`YYYY-MM-DD`), or empty. */
  from: string
  /** The last day shown, or empty. */
  to: string
  /** The document the memories came from, or empty. */
  src: string
  /** The order of the list. */
  sort: MemorySort
}

export type MemorySort = 'newest' | 'connected'

export const EMPTY_FILTERS: MemoryFilters = { q: '', tag: '', kind: '', wrong: false, from: '', to: '', src: '', sort: 'newest' }

export const KINDS = ['fact', 'event', 'learned'] as const
export type Kind = (typeof KINDS)[number]

/** The kinds named in a filter. */
export function kindSet(kind: string): Set<string> {
  return new Set(kind.split(',').filter((k) => (KINDS as readonly string[]).includes(k)))
}

/** The kind filter with one kind switched on or off. All three on is the same as none, so it is stored as none. */
export function toggleKind(kind: string, k: Kind): string {
  const on = kindSet(kind)
  if (on.has(k)) on.delete(k)
  else on.add(k)
  return on.size === KINDS.length ? '' : KINDS.filter((x) => on.has(x)).join(',')
}

/** The day of a timestamp, as `YYYY-MM-DD`. A time that does not parse gives an empty string. */
export function dayOf(iso: string): string {
  const t = Date.parse(iso)
  return Number.isFinite(t) ? new Date(t).toISOString().slice(0, 10) : ''
}

/** The rows on one page of a list, and the range they cover. A page past the end is the last page. */
export const PAGE_SIZE = 10
export function pageOf<T>(rows: T[], page: number): { rows: T[]; page: number; pages: number; first: number; last: number } {
  const pages = Math.max(1, Math.ceil(rows.length / PAGE_SIZE))
  const at = Math.min(Math.max(1, Math.floor(page) || 1), pages)
  const start = (at - 1) * PAGE_SIZE
  const slice = rows.slice(start, start + PAGE_SIZE)
  return { rows: slice, page: at, pages, first: rows.length === 0 ? 0 : start + 1, last: start + slice.length }
}

/** The list in the order asked: newest first, or the most connected first (`order` is the engine's ranking, best first). */
export function sortItems(items: MemoryItem[], sort: MemorySort, order: string[]): MemoryItem[] {
  const newest = (a: MemoryItem, b: MemoryItem) => Date.parse(b.created_at) - Date.parse(a.created_at) || 0
  if (sort === 'connected' && order.length > 0) {
    const rank = new Map(order.map((id, i) => [id, i]))
    return [...items].sort((a, b) => (rank.get(a.id) ?? order.length) - (rank.get(b.id) ?? order.length) || newest(a, b))
  }
  return [...items].sort(newest)
}

/** Memories that match the tag, kind and wrong-state filters. The search words are not applied here: the engine did that. */
export function applyFilters(items: MemoryItem[], f: MemoryFilters): MemoryItem[] {
  const kinds = kindSet(f.kind)
  return items.filter((m) => {
    if (!f.wrong && m.state === 'invalidated') return false
    if (kinds.size > 0 && !kinds.has(m.kind)) return false
    if (f.tag && !m.tags.includes(f.tag)) return false
    if (f.src && m.document_id !== f.src) return false
    if (f.from || f.to) {
      const day = dayOf(m.created_at)
      if (!day || (f.from && day < f.from) || (f.to && day > f.to)) return false
    }
    return true
  })
}

/** The fallback when the engine cannot search: the words must all appear in the text. */
export function matchWords(items: MemoryItem[], q: string): MemoryItem[] {
  const words = q.toLowerCase().split(/\s+/).filter(Boolean)
  if (words.length === 0) return items
  return items.filter((m) => {
    const hay = m.text.toLowerCase()
    return words.every((w) => hay.includes(w))
  })
}

/** How many memories carry each kind. */
export function kindCounts(items: MemoryItem[]): Record<(typeof KINDS)[number], number> {
  const out = { fact: 0, event: 0, learned: 0 }
  for (const m of items) out[m.kind] += 1
  return out
}

/** The tags worth filtering by, most used first. `visibility:*` only routes the engine, so it stays out. */
export function tagCounts(items: MemoryItem[]): { tag: string; n: number }[] {
  const n = new Map<string, number>()
  for (const m of items) for (const t of m.tags) if (!t.startsWith('visibility:')) n.set(t, (n.get(t) ?? 0) + 1)
  return [...n].map(([tag, c]) => ({ tag, n: c })).sort((a, b) => b.n - a.n || a.tag.localeCompare(b.tag))
}

/** A short date for a row: "Dec 8". A date that does not parse gives a dash. */
export function shortDate(iso: string): string {
  const t = Date.parse(iso)
  if (!Number.isFinite(t)) return '–'
  return new Date(t).toLocaleDateString('en-US', { month: 'short', day: 'numeric' })
}
