import type { BoardColumn, BoardTask } from '../../api/v2/board'

export interface Filters {
  search: string
  tenant: string
  assignee: string
  archived: boolean
  byProfile: boolean
  attention: boolean
}

export const ALL = ''
export const NO_FILTERS: Filters = { search: '', tenant: ALL, assignee: ALL, archived: false, byProfile: false, attention: false }

/** Whether anything narrows the board; "lanes by profile" only regroups, so it does not count. */
export const isFiltered = (f: Filters): boolean => Boolean(f.search || f.tenant || f.assignee || f.archived || f.attention)

export function matches(t: BoardTask, f: Filters): boolean {
  const q = f.search.trim().toLowerCase()
  if (q && !(t.title || '').toLowerCase().includes(q) && !(t.id || '').toLowerCase().includes(q)) return false
  if (f.tenant && t.tenant !== f.tenant) return false
  if (f.assignee && (t.assignee ?? '') !== f.assignee) return false
  if (f.attention && t.status !== 'blocked' && t.status !== 'review') return false
  if (!f.archived && t.status === 'archived') return false
  return true
}

export function filterColumns(columns: BoardColumn[], f: Filters): BoardColumn[] {
  return columns.map((c) => ({ ...c, tasks: c.tasks.filter((t) => matches(t, f)) }))
}

/** Tenants and assignees present on the board, sorted, for the two selects. */
export function facets(columns: BoardColumn[]): { tenants: string[]; assignees: string[] } {
  const tasks = columns.flatMap((c) => c.tasks)
  const uniq = (xs: (string | null | undefined)[]) => [...new Set(xs.filter((x): x is string => Boolean(x)))].sort()
  return { tenants: uniq(tasks.map((t) => t.tenant)), assignees: uniq(tasks.map((t) => t.assignee)) }
}

/** A column's cards grouped by assignee, in name order, the unassigned last. */
export function byAssignee(tasks: BoardTask[]): { assignee: string; tasks: BoardTask[] }[] {
  const groups = new Map<string, BoardTask[]>()
  for (const t of tasks) groups.set(t.assignee ?? '', [...(groups.get(t.assignee ?? '') ?? []), t])
  return [...groups.entries()].sort(([a], [b]) => (a === '' ? 1 : b === '' ? -1 : a.localeCompare(b))).map(([assignee, ts]) => ({ assignee, tasks: ts }))
}
