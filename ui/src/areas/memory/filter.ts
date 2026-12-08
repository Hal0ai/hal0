import type { MemoryItem } from '../../api/v2/types'

/** What narrows the list. Every field is empty when it narrows nothing. */
export interface MemoryFilters {
  /** The search words. A match is the engine's, by meaning. */
  q: string
  tag: string
  kind: string
  /** Show the memories marked wrong too. */
  wrong: boolean
}

export const EMPTY_FILTERS: MemoryFilters = { q: '', tag: '', kind: '', wrong: false }

export const KINDS = ['fact', 'event', 'learned'] as const

/** Memories that match the tag, kind and wrong-state filters. The search words are not applied here: the engine did that. */
export function applyFilters(items: MemoryItem[], f: MemoryFilters): MemoryItem[] {
  return items.filter((m) => {
    if (!f.wrong && m.state === 'invalidated') return false
    if (f.kind && m.kind !== f.kind) return false
    if (f.tag && !m.tags.includes(f.tag)) return false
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
