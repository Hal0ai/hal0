import type { ReactNode } from 'react'

export interface RowProps {
  /** The id the search focuses. */
  id: string
  label: string
  tip?: string
  /** One quiet line under the label. */
  desc?: string
  /** The mark that says how the setting applies. */
  mark?: ReactNode
  children: ReactNode
}

/** One setting row: a short label, the apply mark, and the control. */
export function Row({ id, label, tip, desc, mark, children }: RowProps) {
  return (
    <div className="se-row" id={id} tabIndex={-1}>
      <div className="se-row-label">
        <div>
          <b data-tip={tip} tabIndex={tip ? 0 : undefined}>
            {label}
          </b>
          {desc ? <span className="se-row-desc">{desc}</span> : null}
        </div>
        {mark}
      </div>
      <div className="se-row-control">{children}</div>
    </div>
  )
}
