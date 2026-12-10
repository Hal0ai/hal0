import { useState } from 'react'
import { AgentMark, Button, Drawer, Icon, IconButton, KeyValue, TextInput } from '../../ui'
import { isPromoted, memoryHow, useBankGraph, useMemoryHistory } from '../../api/v2/memory'
import type { MemoryItem } from '../../api/v2/types'
import { shortDate } from './filter'
import { TagChip } from './TagChip'
import { COPY, text } from './copy'

export interface MemoryDrawerProps {
  item: MemoryItem
  /** The loaded page of the bank: where the linked memories' text comes from. */
  page: MemoryItem[]
  onClose: () => void
  onEdit: (text: string) => void
  onDelete: () => void
  /** Copy this memory to the shared bank. Only offered for a memory in a private bank. */
  onPromote: () => void
  onMarkWrong: () => void
  onRestore: () => void
  /** Open another memory, a source of this one. */
  onOpenMemory: (id: string) => void
}

/** The source of a memory as a person reads it: the tool that saved it, or consolidation. */
function fromLabel(item: MemoryItem): string {
  if (isPromoted(item)) return COPY.text.fromConsolidation
  return item.source || COPY.text.fromNone
}

/** One memory: what it says, who wrote it, what it links to, and what may be done with it. */
export function MemoryDrawer(props: MemoryDrawerProps) {
  const { item, page, onClose, onEdit, onDelete, onPromote, onMarkWrong, onRestore, onOpenMemory } = props
  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState(item.text)
  const [fold, setFold] = useState(false)
  const learned = isPromoted(item)
  const wrong = item.state === 'invalidated'
  const how = memoryHow(item)

  const historyQ = useMemoryHistory(item.bank, item.id, learned && fold)
  const graphQ = useBankGraph(item.bank, !learned)
  const byId = new Map(page.map((m) => [m.id, m]))
  const sources = (item.sources ?? []).map((id) => ({ id, text: byId.get(id)?.text ?? '' }))
  const edges = graphQ.status === 'ok' ? graphQ.data.edges.filter((e) => e.a === item.id || e.b === item.id) : []
  const nodeText = new Map(graphQ.status === 'ok' ? graphQ.data.nodes.map((n) => [n.id, n.text]) : [])
  const linked = learned
    ? sources
    : [...new Set(edges.map((e) => (e.a === item.id ? e.b : e.a)))].map((id) => ({ id, text: byId.get(id)?.text ?? nodeText.get(id) ?? '' }))

  return (
    <Drawer
      title={COPY.label.memory}
      open
      onClose={onClose}
      footer={
        <>
          <IconButton icon="edit" label={COPY.action.edit} onClick={() => setEditing((e) => !e)} />
          {wrong ? (
            <IconButton icon="back" label={COPY.action.restore} onClick={onRestore} />
          ) : (
            <IconButton icon="x" label={COPY.action.markWrong} onClick={onMarkWrong} />
          )}
          {item.bank.startsWith('hal0:agent:') ? (
            <IconButton icon="up" label={COPY.action.promote} onClick={onPromote} />
          ) : null}
          <span className="mm-spacer" />
          <IconButton icon="trash" tone="danger" label={COPY.action.delete} onClick={onDelete} />
        </>
      }
    >
      {wrong ? (
        <div className="mm-wrong-strip" data-tip={COPY.tip.markedWrong}>
          <Icon name="x" />
          <span>{COPY.tip.wrongStrip}</span>
          <IconButton icon="back" label={COPY.action.restore} onClick={onRestore} />
        </div>
      ) : null}
      {editing ? (
        <>
          <TextInput value={draft} onChange={setDraft} label={COPY.label.memoryText} />
          <div className="mm-filters">
            <Button
              variant="primary"
              size="sm"
              disabled={!draft.trim()}
              onClick={() => {
                onEdit(draft.trim())
                setEditing(false)
              }}
            >
              {COPY.action.save}
            </Button>
            <Button variant="ghost" size="sm" onClick={() => setEditing(false)}>
              {COPY.action.cancel}
            </Button>
          </div>
        </>
      ) : (
        <p className="mm-drawer-text">{item.text}</p>
      )}

      <KeyValue
        rows={[
          { label: COPY.header.when, value: shortDate(item.created_at), tip: item.created_at },
          { label: COPY.label.writtenBy, value: item.agent ? <AgentMark name={item.agent} tip={item.agent} /> : learned ? COPY.text.fromConsolidation : COPY.text.fromNone },
          { label: COPY.header.bank, value: item.bank },
          { label: COPY.label.from, value: fromLabel(item) },
        ]}
      />

      <section className="mm-sec">
        <h3 className="mm-sec-title" data-tip={COPY.tip.whoSaved}>
          {COPY.label.whoSaved}
        </h3>
        <p className="mm-sec-body">
          <Icon name={how === 'asked' ? 'hand' : how === 'hook' ? 'bolt' : 'refresh'} />
          {text.howLabel(how)}
        </p>
      </section>

      <section className="mm-sec">
        <h3 className="mm-sec-title">{COPY.label.tags}</h3>
        <div className="mm-chips mm-chips-wrap">
          {item.tags.filter((t) => !t.startsWith('visibility:')).map((t) => (
            <TagChip key={t} tag={t} />
          ))}
        </div>
      </section>

      {item.entities && item.entities.length > 0 ? (
        <section className="mm-sec">
          <h3 className="mm-sec-title" data-tip={COPY.tip.mentions}>
            {COPY.label.mentions}
          </h3>
          <div className="mm-chips mm-chips-wrap">
            {item.entities.map((e) => (
              <span key={e} className="u-chip">
                {e}
              </span>
            ))}
          </div>
        </section>
      ) : null}

      <section className="mm-sec">
        <h3 className="mm-sec-title" data-tip={learned ? COPY.tip.sourcesLink : COPY.tip.linked}>
          {learned ? text.madeFrom(linked.length) : text.linkedTo(linked.length)}
        </h3>
        {linked.length === 0 ? (
          <p className="mm-sec-body">{COPY.text.noLinks}</p>
        ) : (
          <ul className="mm-links">
            {linked.slice(0, 12).map((l) => (
              <li key={l.id}>
                <button type="button" className="mm-link" onClick={() => onOpenMemory(l.id)}>
                  <Icon name="link" />
                  <span>{l.text || COPY.text.sourcesUnread}</span>
                </button>
              </li>
            ))}
          </ul>
        )}
      </section>

      {learned ? (
        <section className="mm-sec">
          <button type="button" className="mm-hfold" aria-expanded={fold} onClick={() => setFold((f) => !f)} data-tip={COPY.tip.history}>
            <Icon name={fold ? 'down' : 'right'} />
            {COPY.label.history}
            {historyQ.status === 'ok' ? <span className="mm-count">{text.historyCount(historyQ.data.length)}</span> : null}
          </button>
          {fold ? (
            historyQ.status === 'ok' ? (
              historyQ.data.length === 0 ? (
                <p className="mm-sec-body">{COPY.text.noHistory}</p>
              ) : (
                <ul className="mm-history">
                  {historyQ.data.map((h, i) => (
                    <li key={`${h.when}-${i}`}>
                      <span className="mm-count">{shortDate(h.when)}</span>
                      <span>{text.historyAdded(h.added)}</span>
                      {h.before ? <p className="mm-history-before">{h.before}</p> : null}
                    </li>
                  ))}
                </ul>
              )
            ) : (
              <p className="mm-sec-body">{COPY.text.searching}</p>
            )
          ) : null}
        </section>
      ) : null}
    </Drawer>
  )
}
