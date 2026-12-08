// The conversation list: grouped by day, project or agent, with the agent of each conversation,
// when it was last used and what can be done with it.
import { useState } from 'react'
import { groupSessions } from '../../api/v2/chat'
import type { AreaQuery } from '../../api/v2'
import type { Session } from '../../api/v2/types'
import { Button, ConfirmModal, EmptyState, Icon, Menu, Segmented, TextInput, Unavailable, relTime } from '../../ui'
import { COPY, TEXT } from './copy'

export type GroupBy = 'date' | 'project' | 'agent'

export interface SessionsProps {
  sessions: AreaQuery<Session[]>
  groupBy: GroupBy
  activeId: string | null
  onOpen(id: string): void
  onNew(): void
  onRename(id: string, title: string): Promise<void>
  onDelete(id: string): Promise<void>
  onGroupBy(v: GroupBy): void
  /** A quiet line under the list: why it holds less than expected. */
  note?: string
  /** The name of a group, when the area knows it. */
  groupLabels?: Record<string, string>
  /** The clock the list measures the last use against. */
  now?: Date
}

const DATE_LABEL: Record<string, string> = {
  today: COPY.label.today,
  yesterday: COPY.label.yesterday,
  week: COPY.label.earlierWeek,
  older: COPY.label.older,
}

export function Sessions({
  sessions,
  groupBy,
  activeId,
  onOpen,
  onNew,
  onRename,
  onDelete,
  onGroupBy,
  note,
  groupLabels = {},
  now = new Date(),
}: SessionsProps) {
  const [renaming, setRenaming] = useState<string | null>(null)
  const [draft, setDraft] = useState('')
  const [deleting, setDeleting] = useState<Session | null>(null)
  const [query, setQuery] = useState('')

  const all = sessions.status === 'ok' ? sessions.data : []
  const q = query.trim().toLowerCase()
  const rows = q ? all.filter((s) => s.title.toLowerCase().includes(q)) : all
  const groups = groupSessions(rows, groupBy, now)

  const row = (s: Session) => (
    <li key={s.id} className="chat-srow" data-active={s.id === activeId ? 'true' : undefined}>
      {renaming === s.id ? (
        <span
          className="chat-rename"
          onKeyDown={(e) => {
            if (e.key === 'Enter') {
              e.preventDefault()
              void onRename(s.id, draft).then(
                () => setRenaming(null),
                () => {},
              )
            } else if (e.key === 'Escape') {
              e.preventDefault()
              setRenaming(null)
            }
          }}
        >
          <TextInput value={draft} onChange={setDraft} label={COPY.label.title} />
        </span>
      ) : (
        <button type="button" className="chat-sess" onClick={() => onOpen(s.id)} data-tip={s.title}>
          <span className="chat-sess-title">{s.title}</span>
          <span className="chat-sess-meta">
            <span className="chat-sess-dot" />
            {s.agent}
            <span aria-hidden="true">·</span>
            {relTime(s.updated_at, now)}
          </span>
        </button>
      )}
      <span className="chat-row-actions">
        <Menu
          label={COPY.label.conversations}
          trigger={
            <button type="button" className="chat-row-menu" aria-label={COPY.label.actions}>
              <Icon name="dots" />
            </button>
          }
          items={[
            {
              key: 'rename',
              label: COPY.action.rename,
              icon: 'edit',
              onSelect: () => {
                setDraft(s.title)
                setRenaming(s.id)
              },
            },
            { key: 'delete', label: COPY.action.delete, icon: 'trash', danger: true, onSelect: () => setDeleting(s) },
          ]}
        />
      </span>
    </li>
  )

  return (
    <div className="chat-sessions">
      <div className="chat-sessions-head">
        <Button variant="primary" icon="plus" onClick={onNew}>
          {COPY.action.newChat}
        </Button>
      </div>
      <label className="chat-search">
        <Icon name="search" />
        <input
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder={COPY.label.searchChats}
          aria-label={COPY.label.searchChats}
        />
      </label>
      <Segmented
        label={COPY.label.groupBy}
        value={groupBy}
        onChange={(v) => onGroupBy(v)}
        options={[
          { value: 'project', label: COPY.label.byProject },
          { value: 'agent', label: COPY.label.byAgent },
          { value: 'date', label: COPY.label.byDate },
        ]}
      />
      <div className="chat-slist">
        {sessions.status === 'unavailable' ? <Unavailable reason={sessions.reason} retry={sessions.retry} /> : null}
        {note ? <p className="chat-snote">{note}</p> : null}
        {sessions.status === 'ok' && rows.length === 0 ? <EmptyState title={q ? TEXT.noMatch : TEXT.noSessions} /> : null}
        {groupSessions(rows, groupBy, now).map((g) => (
          <section key={g.key} className="chat-sgroup" data-list="sessions">
            <h3 className="chat-sgroup-title">
              <span>
                {groupBy === 'date' ? DATE_LABEL[g.key] ?? g.key : g.key === '' ? COPY.label.noProject : groupLabels[g.key] ?? g.key}
              </span>
              <span className="chat-sgroup-n">{g.rows.length}</span>
            </h3>
            <ul>{g.rows.map(row)}</ul>
          </section>
        ))}
      </div>
      {deleting ? (
        <ConfirmModal
          title={COPY.action.delete}
          open
          onClose={() => setDeleting(null)}
          onConfirm={async () => {
            await onDelete(deleting.id)
          }}
          confirmLabel={COPY.action.delete}
        >
          <p className="chat-confirm">{deleting.title}</p>
        </ConfirmModal>
      ) : null}
    </div>
  )
}
