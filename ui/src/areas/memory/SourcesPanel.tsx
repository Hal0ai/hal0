import { useState } from 'react'
import { Button, Card, Icon, Unavailable, count, toast } from '../../ui'
import { useBankDocuments, useReprocessDocument, type BankDocument } from '../../api/v2/memory'
import { COPY, text } from './copy'

/** How many documents the list shows, widest last: the engine is asked for 50 at most. */
const LIMITS = [5, 15, 25, 50]

export interface SourcesPanelProps {
  bank: string
  /** The document the list is narrowed to, or empty. */
  focus: string
  /** How many memories show while a document is focused. */
  matches: number
  onFocus: (id: string) => void
}

function Row({ doc, on, bank, onFocus }: { doc: BankDocument; on: boolean; bank: string; onFocus: (id: string) => void }) {
  const reprocess = useReprocessDocument()
  return (
    <li className={on ? 'mm-doc mm-doc-on' : 'mm-doc'}>
      <button type="button" className="mm-doc-main" aria-pressed={on} data-tip={doc.id} onClick={() => onFocus(on ? '' : doc.id)}>
        <Icon name="file" />
        <span className="mm-doc-id">{doc.id}</span>
        <span className="mm-count">{text.memoriesFig(doc.memories)}</span>
        <span className="mm-count">{doc.created_at.slice(0, 10)}</span>
      </button>
      {on ? (
        <button type="button" className="u-iconbtn" aria-label={COPY.action.clear} data-tip={COPY.action.clear} onClick={() => onFocus('')}>
          <Icon name="close" />
        </button>
      ) : (
        <Button
          variant="ghost"
          size="sm"
          pending={reprocess.pending}
          tip={COPY.tip.reprocess}
          onClick={() => {
            void reprocess
              .run({ bank, id: doc.id })
              .then(() => toast(text.reprocessQueued(doc.id)))
              .catch((e: unknown) => toast(text.reprocessFailed(e instanceof Error ? e.message : 'see the log')))
          }}
        >
          {COPY.action.reprocess}
        </Button>
      )}
    </li>
  )
}

/** The documents the memories of a bank were extracted from. Pick one to see only its memories. */
export function SourcesPanel({ bank, focus, matches, onFocus }: SourcesPanelProps) {
  const docsQ = useBankDocuments(bank)
  const [limit, setLimit] = useState(LIMITS[0])
  if (docsQ.status === 'unavailable') {
    return (
      <Card title={COPY.label.sourcesPanel} tip={COPY.tip.sources}>
        <Unavailable reason={docsQ.reason} retry={docsQ.retry} />
      </Card>
    )
  }
  const docs = docsQ.status === 'ok' ? docsQ.data : []
  if (docsQ.status === 'ok' && docs.length === 0) return null
  const focused = focus ? docs.find((d) => d.id === focus) : undefined
  const extracted = docs.reduce((s, d) => s + d.memories, 0)
  const next = LIMITS.find((n) => n > limit) ?? LIMITS[LIMITS.length - 1]
  return (
    <Card
      title={COPY.label.sourcesPanel}
      tip={COPY.tip.sources}
      actions={<span className="mm-count">{focused ? COPY.text.oneFocused : text.sourcesFig(docs.length, count(extracted))}</span>}
    >
      {focused ? (
        <>
          <ul className="mm-docs">
            <Row doc={focused} on bank={bank} onFocus={onFocus} />
          </ul>
          <p className="mm-note">
            {text.fromThisSource(matches)}{' '}
            <button type="button" className="mm-link" onClick={() => onFocus('')}>
              {COPY.action.showAllSources}
            </button>
          </p>
        </>
      ) : (
        <>
          <ul className="mm-docs">
            {docs.slice(0, limit).map((d) => (
              <Row key={d.id} doc={d} on={false} bank={bank} onFocus={onFocus} />
            ))}
          </ul>
          {docs.length > limit ? (
            <button type="button" className="mm-kind-btn" onClick={() => setLimit(next)}>
              {text.moreSources(docs.length - limit, Math.min(docs.length, next))}
            </button>
          ) : null}
        </>
      )}
    </Card>
  )
}
