import { useState } from 'react'
import { AgentMark, Button, Drawer, Icon, KeyValue, TextInput } from '../../ui'
import { isPromoted, memoryHow } from '../../api/v2/memory'
import type { MemoryItem } from '../../api/v2/types'
import { TagChip } from './TagChip'
import { COPY, text } from './copy'

export interface MemoryDrawerProps {
  item: MemoryItem
  onClose: () => void
  onEdit: (text: string) => void
  onDelete: () => void
  onMarkWrong: () => void
  onRestore: () => void
  onOpenRun: (runId: string) => void
  /** The private memory this one was promoted from. */
  onOpenSource: (id: string) => void
  onExport: () => void
  onEmptyBank: () => void
}

/** One memory: what it says, who wrote it, and what may be done with it. */
export function MemoryDrawer(props: MemoryDrawerProps) {
  const { item, onClose, onEdit, onDelete, onMarkWrong, onRestore, onOpenRun, onOpenSource, onExport, onEmptyBank } = props
  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState(item.text)

  return (
    <Drawer
      title={COPY.label.memory}
      open
      onClose={onClose}
      footer={
        <>
          <Button variant="ghost" size="sm" onClick={() => setEditing((e) => !e)}>
            {COPY.action.edit}
          </Button>
          {item.promoted_from ? (
            <Button variant="ghost" size="sm" onClick={onRestore}>
              {COPY.action.restore}
            </Button>
          ) : (
            <Button variant="ghost" size="sm" onClick={onMarkWrong}>
              {COPY.action.markWrong}
            </Button>
          )}
          <Button variant="ghost" size="sm" onClick={onExport}>
            {COPY.action.export}
          </Button>
          <Button variant="ghost" size="sm" onClick={onEmptyBank}>
            {COPY.action.emptyBank}
          </Button>
          <span className="mm-spacer" />
          <Button variant="danger" size="sm" onClick={onDelete}>
            {COPY.action.delete}
          </Button>
        </>
      }
    >
      {editing ? (
        <>
          <TextInput value={draft} onChange={setDraft} label={COPY.label.memoryText} />
          <div className="mm-filters">
            <Button variant="primary" size="sm" disabled={!draft.trim()} onClick={() => onEdit(draft.trim())}>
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

      <div className="mm-origin">
        <span className="mm-origin-label">{COPY.label.origin}</span>
        {item.agent ? <AgentMark name={item.agent} tip={[item.agent, item.install].filter(Boolean).join(' · ')} /> : null}
        {item.install ? <span className="mm-origin-install">{item.install}</span> : null}
        {item.run ? (
          <button type="button" className="u-btn u-btn-ghost u-btn-sm" onClick={() => onOpenRun(item.run as string)}>
            <Icon name="right" />
            {COPY.action.openRun}
          </button>
        ) : null}
      </div>

      {isPromoted(item) ? (
        <div className="mm-origin">
          <span className="mm-origin-label">{COPY.label.promotion}</span>
          <button type="button" className="u-btn u-btn-ghost u-btn-sm" onClick={() => onOpenSource(item.promoted_from as string)}>
            <Icon name="right" />
            {COPY.action.openSource}
          </button>
        </div>
      ) : null}

      <KeyValue
        rows={[
          { label: COPY.header.kind, value: text.kindLabel(item.kind) },
          { label: COPY.header.bank, value: item.bank, tip: COPY.tip.bankId },
          { label: COPY.header.when, value: item.created_at },
          { label: COPY.label.how, value: text.howLabel(memoryHow(item)), tip: COPY.tip.howAsked },
        ]}
      />

      <div className="mm-chips">
        {item.tags.map((t) => (
          <TagChip key={t} tag={t} />
        ))}
      </div>
    </Drawer>
  )
}
