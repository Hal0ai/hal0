import { Fragment, type CSSProperties, type ReactNode } from 'react'
import { Icon } from './Icon'
import './ListGrid.css'

export interface Column<R> {
  key: string
  header: string // one word; '' for mark and action columns
  /** A short sentence behind an info mark next to the header word. */
  info?: string
  kind: 'mark' | 'pill' | 'text' | 'num' | 'chips' | 'actions'
  cell: (row: R) => ReactNode
  tip?: (row: R) => string // full text for an ellipsised cell
  phone: 'line' | number | 'drop' // 'line' stays on the first line; a number is the fold order
}

export interface ListGridProps<R> {
  id: string
  columns: Column<R>[]
  /** A group label may be plain text or a block of markup (a provider header). */
  groups: { key: string; label?: ReactNode; rows: R[] }[]
  rowKey: (r: R) => string
  onRowClick?: (r: R) => void
  empty: ReactNode
  /** False hides the column heads (a list whose rows say what each cell is). */
  head?: boolean
}

/** The one list. Column widths are the tokens `--cols-<id>` and `--cols-<id>-phone`; rows share them by subgrid. */
export function ListGrid<R>({ id, columns, groups, rowKey, onRowClick, empty, head = true }: ListGridProps<R>) {
  if (import.meta.env?.DEV) {
    const at = columns.findIndex((c) => c.kind === 'mark')
    if (at > 0) throw new Error(`ListGrid "${id}": the mark column must be first (found at ${at})`)
  }
  const total = groups.reduce((n, g) => n + g.rows.length, 0)
  if (total === 0) return <div className="u-list-empty">{empty}</div>
  return (
    <div className="u-list" role="table" data-list={id} style={{ '--list-cols': `var(--cols-${id})`, '--list-cols-phone': `var(--cols-${id}-phone)` } as CSSProperties}>
      <div className={`u-list-row u-list-head${head ? '' : ' u-list-headless'}`} role="row" data-list={id}>
        {columns.map((c) => (
          <div key={c.key} className="u-list-cell" role="columnheader" data-col={c.key} data-kind={c.kind} data-phone={String(c.phone)} data-tip={c.header || undefined}>
            {c.header}
            {c.info && c.header ? (
              <span className="u-list-info" data-tip={c.info} tabIndex={0} aria-label={c.info}>
                <Icon name="info" />
              </span>
            ) : null}
          </div>
        ))}
      </div>
      {groups.map((g) => (
        <Fragment key={g.key}>
          {g.label ? (
            <div className="u-list-group" role="row" data-list={id}>
              <div role="cell">{g.label}</div>
            </div>
          ) : null}
          {g.rows.map((r) => (
            <div
              key={rowKey(r)}
              className={`u-list-row${onRowClick ? ' u-list-click' : ''}`}
              role="row"
              data-list={id}
              tabIndex={onRowClick ? 0 : undefined}
              onClick={onRowClick ? () => onRowClick(r) : undefined}
              onKeyDown={
                onRowClick
                  ? (e) => {
                      if (e.key === 'Enter' && e.target === e.currentTarget) onRowClick(r)
                    }
                  : undefined
              }
            >
              {columns.map((c) => {
                const content = c.cell(r)
                // An ellipsised cell always carries its full text: a plain-text cell is its own tip.
                const tip = c.tip?.(r) ?? (typeof content === 'string' || typeof content === 'number' ? String(content) : undefined)
                return (
                  <div
                    key={c.key}
                    className={`u-list-cell${c.kind === 'num' ? ' u-list-num' : ''}${c.kind === 'text' || c.kind === 'pill' ? ' u-list-trunc' : ''}`}
                    role="cell"
                    data-col={c.key}
                    data-kind={c.kind}
                    data-phone={String(c.phone)}
                    data-tip={tip}
                  >
                    {content}
                  </div>
                )
              })}
            </div>
          ))}
        </Fragment>
      ))}
    </div>
  )
}
