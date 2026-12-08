// What the conversation list keeps on this browser until the box stores conversations (#4501):
// which are pinned, the order the person put them in, the project each was moved to, the order of
// the projects and which project groups are folded. Keyed by session id and project slug.
import { useSyncExternalStore } from 'react'

export interface SessionPrefs {
  pinned: string[]
  /** Session ids, first to last, as the person ordered them. */
  order: string[]
  /** Session id to project slug; the empty string is "no project". */
  project: Record<string, string>
  /** Project slugs, first to last. */
  projectOrder: string[]
  /** Project slugs whose group is folded. */
  folded: string[]
}

const KEY = 'hal0.chat.sessionPrefs'
const EMPTY: SessionPrefs = { pinned: [], order: [], project: {}, projectOrder: [], folded: [] }

function load(): SessionPrefs {
  try {
    const raw = JSON.parse(globalThis.localStorage?.getItem(KEY) ?? 'null') as Partial<SessionPrefs> | null
    return { ...EMPTY, ...(raw ?? {}) }
  } catch {
    return EMPTY
  }
}

let state: SessionPrefs = load()
const listeners = new Set<() => void>()

function set(next: SessionPrefs): void {
  state = next
  try {
    globalThis.localStorage?.setItem(KEY, JSON.stringify(next))
  } catch {
    // The browser refused to store it: the choice holds for this visit.
  }
  listeners.forEach((l) => l())
}

export function usePrefs(): SessionPrefs {
  return useSyncExternalStore(
    (l) => {
      listeners.add(l)
      return () => listeners.delete(l)
    },
    () => state,
  )
}

/** True once any choice is kept here, so the list can say where. */
export function hasPrefs(p: SessionPrefs): boolean {
  return p.pinned.length > 0 || p.order.length > 0 || Object.keys(p.project).length > 0 || p.projectOrder.length > 0
}

export function togglePin(id: string): void {
  set({ ...state, pinned: state.pinned.includes(id) ? state.pinned.filter((x) => x !== id) : [...state.pinned, id] })
}

export function setProject(id: string, slug: string): void {
  set({ ...state, project: { ...state.project, [id]: slug } })
}

export function setFolded(slug: string, folded: boolean): void {
  const rest = state.folded.filter((x) => x !== slug)
  set({ ...state, folded: folded ? [...rest, slug] : rest })
}

/** Swap an item with its neighbour in a list of ids; `ids` is the list as it shows now. */
function swapped(ids: string[], id: string, by: -1 | 1): string[] | null {
  const i = ids.indexOf(id)
  const j = i + by
  if (i < 0 || j < 0 || j >= ids.length) return null
  const next = [...ids]
  ;[next[i], next[j]] = [next[j], next[i]]
  return next
}

/** Move a conversation one place within `group` (the ids of its group, as shown). */
export function moveSession(group: string[], id: string, by: -1 | 1, all: string[]): void {
  const next = swapped(group, id, by)
  if (!next) return
  // Rewrite the group's places in the full order, so the other groups keep theirs.
  const slots = all.map((x, i) => [x, i] as const).filter(([x]) => group.includes(x)).map(([, i]) => i)
  const full = [...all]
  slots.forEach((at, k) => (full[at] = next[k]))
  set({ ...state, order: full })
}

export function moveProject(slugs: string[], slug: string, by: -1 | 1): void {
  const next = swapped(slugs, slug, by)
  if (next) set({ ...state, projectOrder: next })
}

/** Test seam: forget everything kept. */
export function resetPrefs(): void {
  set(EMPTY)
}

/** Sort ids the way the person ordered them; ids never ordered keep their place at the front. */
export function byOrder<T extends { id: string }>(rows: T[], order: string[]): T[] {
  const at = (id: string) => order.indexOf(id)
  return rows
    .map((r, i) => [r, i] as const)
    .sort(([a, i], [b, j]) => at(a.id) - at(b.id) || i - j)
    .map(([r]) => r)
}
