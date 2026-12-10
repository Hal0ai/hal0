// The knowledge pages of a bank, as the tree the engine keeps them in: folders that open and
// close, and pages that open in the reader. Ported from v1.9.0
// ui/src/dash/memory-area/knowledge/PageTree.jsx.
//
// A tree, to the keyboard as to the eye: Tab reaches it once (one row holds the tab stop), Up
// and Down move through the rows, Right and Left open, close and step in and out of folders,
// Home and End jump to the ends, Enter or Space opens a page. Moving does not open anything.
//
// The open page is marked three ways: `aria-selected`, a fill, and the word "open".
import { useMemo, useRef, useState, type KeyboardEvent } from 'react'
import { Icon } from '../../../ui'
import type { KnowledgeNode } from '../../../api/v2/memory'
import { COPY } from '../copy'
import { treeKeyAction, treeRows, type TreeRow } from './tree'
import './knowledge.css'

export interface PageTreeProps {
  tree: KnowledgeNode[]
  openId: string | null
  onOpen: (id: string) => void
  /** What the tree is called to a screen reader. */
  label: string
}

export function PageTree({ tree, openId, onOpen, label }: PageTreeProps) {
  const [collapsed, setCollapsed] = useState<ReadonlySet<string>>(() => new Set())
  const [focusId, setFocusId] = useState<string | null>(null)
  const items = useRef(new Map<string, HTMLDivElement>())

  const rows = useMemo(() => treeRows(tree, collapsed), [tree, collapsed])
  const flags = useMemo(() => {
    const m = new Map<string, { stale: boolean; failed: boolean }>()
    const walk = (nodes: KnowledgeNode[]) => nodes.forEach((n) => { m.set(n.id, { stale: n.stale, failed: n.failed }); walk(n.children) })
    walk(tree)
    return m
  }, [tree])

  // One row holds the tab stop: the one last focused, else the open page, else the first.
  const tabStop = rows.find((r) => r.id === focusId) ?? rows.find((r) => r.id === openId) ?? rows[0] ?? null

  const toggle = (id: string) =>
    setCollapsed((prev) => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })

  const activate = (row: TreeRow) => {
    setFocusId(row.id)
    if (row.kind === 'folder') toggle(row.id)
    else onOpen(row.id)
  }

  const onKeyDown = (event: KeyboardEvent, row: TreeRow) => {
    const action = treeKeyAction(rows, row.id, event.key)
    if (!action) return
    event.preventDefault()
    if (action.type === 'focus') {
      setFocusId(action.id)
      items.current.get(action.id)?.focus()
    } else if (action.type === 'toggle') toggle(action.id)
    else onOpen(action.id)
  }

  return (
    <div className="kn-tree" role="tree" aria-label={label} data-testid="kn-tree">
      {rows.map((row) => {
        const open = row.kind === 'page' && row.id === openId
        const flag = row.kind === 'page' ? flags.get(row.id) : undefined
        return (
          <div
            key={row.id}
            ref={(el) => {
              if (el) items.current.set(row.id, el)
              else items.current.delete(row.id)
            }}
            className="kn-node"
            role="treeitem"
            aria-level={row.level}
            aria-posinset={row.posInSet}
            aria-setsize={row.setSize}
            aria-expanded={row.kind === 'folder' ? row.expanded : undefined}
            aria-selected={row.kind === 'page' ? open : undefined}
            tabIndex={tabStop && tabStop.id === row.id ? 0 : -1}
            data-kind={row.kind}
            data-node-id={row.id}
            // The indent is the row's depth (the stylesheet reads it); a tree deeper than eight folders stops indenting.
            data-level={Math.min(row.level, 8)}
            onClick={() => activate(row)}
            onFocus={() => setFocusId(row.id)}
            onKeyDown={(event) => onKeyDown(event, row)}
          >
            <span className="kn-node-ic" aria-hidden="true" data-folded={row.kind === 'folder' && !row.expanded ? 'yes' : undefined}>
              <Icon name={row.kind === 'folder' ? 'caret' : 'file'} />
            </span>
            <span className="kn-node-name">{row.name}</span>
            {row.kind === 'folder' ? <span className="kn-node-meta">{COPY.text.folderPages(row.pageCount)}</span> : null}
            {flag?.failed ? <span className="kn-node-flag" data-tone="err">{COPY.text.pageFailed}</span> : null}
            {flag?.stale && !flag.failed ? <span className="kn-node-flag" data-tone="warn">{COPY.text.pageStale}</span> : null}
            {open ? <span className="kn-node-open">{COPY.text.openWord}</span> : null}
          </div>
        )
      })}
    </div>
  )
}
