// The bank's knowledge at a glance: pages, mental models, directives, the last refresh that
// worked. Ported from v1.9.0 KnowledgeTab.jsx (the "Knowledge summary" strip).
import { COPY } from '../copy'
import './knowledge.css'

export interface SummaryCell {
  id: string
  label: string
  /** null when the figure could not be read. */
  value: string | number | null
  note: string
}

export function SummaryStrip({ cells }: { cells: SummaryCell[] }) {
  return (
    <dl className="kn-sum" aria-label={COPY.text.summaryLabel}>
      {cells.map((c) => (
        <div className="kn-sum-cell" key={c.id} data-cell={c.id}>
          <dt className="kn-sum-label">{c.label}</dt>
          <dd className="kn-sum-value">{c.value ?? '-'}</dd>
          <dd className="kn-sum-note">{c.note}</dd>
        </div>
      ))}
    </dl>
  )
}
