// The engine's document tree and the text of a page, as pure functions.
// Ported from v1.9.0 ui/src/dash/memory-area/knowledge-pure.ts (treeRows, treeKeyAction,
// stripFrontMatter, pageBody, watchOutcome, lastSuccessAt).
import type { KnowledgeNode } from '../../../api/v2/memory'

const text = (value: unknown): string | null => (typeof value === 'string' && value.trim() ? value : null)

const byName = (a: { name: string }, b: { name: string }) => a.name.localeCompare(b.name, 'en', { numeric: true, sensitivity: 'base' })

/** Folders first, then pages, each by name. The order a file tree is read in. */
export function sortSiblings(nodes: KnowledgeNode[]): KnowledgeNode[] {
  return [...nodes].sort((a, b) => Number(a.kind !== 'folder') - Number(b.kind !== 'folder') || byName(a, b))
}

/** Every page in the tree, in the order the tree shows them. */
export function pagesOf(tree: KnowledgeNode[]): KnowledgeNode[] {
  const out: KnowledgeNode[] = []
  const walk = (nodes: KnowledgeNode[]) => {
    for (const n of sortSiblings(nodes)) {
      if (n.kind === 'page') out.push(n)
      walk(n.children)
    }
  }
  walk(tree)
  return out
}

/** One visible row of the tree, with what an assistive tech needs to place it. */
export interface TreeRow {
  id: string
  kind: 'folder' | 'page'
  name: string
  /** 1 for a root. */
  level: number
  parentId: string | null
  /** Folders only. */
  expanded: boolean
  /** Folders only: how many pages are anywhere under it. */
  pageCount: number
  posInSet: number
  setSize: number
}

const pagesUnder = (node: KnowledgeNode): number => node.children.reduce((sum, c) => sum + (c.kind === 'page' ? 1 : pagesUnder(c)), 0)

/** The rows the tree shows: every node whose ancestors are all open. */
export function treeRows(tree: KnowledgeNode[], collapsed: ReadonlySet<string>): TreeRow[] {
  const out: TreeRow[] = []
  const walk = (nodes: KnowledgeNode[], level: number, parentId: string | null) => {
    const sorted = sortSiblings(nodes)
    sorted.forEach((node, at) => {
      const folder = node.kind !== 'page'
      const expanded = folder && !collapsed.has(node.id)
      out.push({ id: node.id, kind: folder ? 'folder' : 'page', name: node.name, level, parentId, expanded, pageCount: folder ? pagesUnder(node) : 0, posInSet: at + 1, setSize: sorted.length })
      if (expanded) walk(node.children, level + 1, node.id)
    })
  }
  walk(tree, 1, null)
  return out
}

export type TreeKeyAction = { type: 'focus'; id: string } | { type: 'toggle'; id: string } | { type: 'open'; id: string }

/**
 * What a key does on the row that has focus, as in any tree: Up and Down move through the
 * visible rows, Home and End jump to the ends, Right opens a closed folder or steps into an
 * open one, Left closes an open folder or steps out to the parent, Enter and Space open a page
 * or toggle a folder. `null` for a key that is not the tree's, or with nowhere to go.
 */
export function treeKeyAction(rows: TreeRow[], currentId: string | null, key: string): TreeKeyAction | null {
  if (rows.length === 0) return null
  const at = rows.findIndex((row) => row.id === currentId)
  const row = at === -1 ? null : rows[at]
  const focus = (target: TreeRow | undefined): TreeKeyAction | null => (target && target.id !== currentId ? { type: 'focus', id: target.id } : null)
  switch (key) {
    case 'ArrowDown':
      return focus(rows[at === -1 ? 0 : at + 1])
    case 'ArrowUp':
      return focus(rows[at === -1 ? rows.length - 1 : at - 1])
    case 'Home':
      return focus(rows[0])
    case 'End':
      return focus(rows[rows.length - 1])
    case 'ArrowRight':
      if (!row || row.kind !== 'folder') return null
      if (!row.expanded) return { type: 'toggle', id: row.id }
      return rows[at + 1]?.parentId === row.id ? { type: 'focus', id: rows[at + 1].id } : null
    case 'ArrowLeft':
      if (!row) return null
      if (row.kind === 'folder' && row.expanded) return { type: 'toggle', id: row.id }
      return row.parentId ? { type: 'focus', id: row.parentId } : null
    case 'Enter':
    case ' ':
      if (!row) return null
      return row.kind === 'folder' ? { type: 'toggle', id: row.id } : { type: 'open', id: row.id }
    default:
      return null
  }
}

/** `---\nid: ...\n---\n\n## Body` becomes `## Body`. Text with no front matter is returned as it is. */
export function stripFrontMatter(markdown: string): string {
  const match = /^---\r?\n[\s\S]*?\r?\n---[ \t]*(\r?\n|$)/.exec(markdown)
  return match ? markdown.slice(match[0].length).replace(/^\s*\n/, '') : markdown
}

/**
 * The text of a page, from `GET .../knowledge-base/pages/{id}`. The engine sends it as `body`
 * (and again, under front matter, as `markdown`); `content` is accepted too. `null` for a page
 * no refresh has written yet.
 */
export function pageBody(page: unknown): string | null {
  if (!page || typeof page !== 'object') return null
  const fields = page as Record<string, unknown>
  const body = text(fields.body) ?? text(fields.content)
  if (body) return body
  // `markdown` says "No content yet." in words for an empty page; an empty `body` beside it
  // means there is nothing to show.
  if ('body' in fields) return null
  const markdown = text(fields.markdown)
  return markdown ? text(stripFrontMatter(markdown)) : null
}

/** A refresh takes minutes at most. Past this the tab stops waiting. */
export const WATCH_LIMIT_MS = 10 * 60 * 1000

/** A model's marks when its refresh was started, to tell when that refresh ends. */
export interface RefreshWatch {
  refreshedAt: string | null
  stale: boolean
  failed: boolean
  since: number
}

/**
 * What became of a started refresh, read from the model now: still `running`, `done` (it
 * refreshed since, or is no longer out of date), `failed` (it is failed now and was not),
 * or `overdue` (nothing changed for longer than the limit).
 */
export function watchOutcome(
  watch: RefreshWatch,
  now: { refreshedAt: string | null; stale: boolean; failed: boolean } | null | undefined,
  nowMs: number,
): 'running' | 'done' | 'failed' | 'overdue' {
  if (now) {
    if (now.failed && !watch.failed) return 'failed'
    if ((now.refreshedAt && now.refreshedAt !== watch.refreshedAt) || (watch.stale && !now.stale)) return 'done'
  }
  return nowMs - watch.since > WATCH_LIMIT_MS ? 'overdue' : 'running'
}

/** The most recent refresh that worked, across the models. `null` when none has. */
export function lastSuccessAt(rows: { refreshedAt: string | null }[]): string | null {
  let best: string | null = null
  let bestTime = -Infinity
  for (const row of rows) {
    const time = row.refreshedAt ? Date.parse(row.refreshedAt) : NaN
    if (Number.isFinite(time) && time > bestTime) {
      bestTime = time
      best = row.refreshedAt
    }
  }
  return best
}
