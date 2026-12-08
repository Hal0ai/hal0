// The conversation list: grouped by day, project or agent, with the agent of each conversation,
// when it was last used and what can be done with it.
import { useState } from 'react'
import { groupSessions } from '../../api/v2/chat'
import type { AreaQuery } from '../../api/v2'
import type { Session } from '../../api/v2/types'
import { AgentMark, Button, ConfirmModal, EmptyState, Icon, ListGrid, Menu, Segmented, TextInput, Unavailable, relTime, type Column } from '../../ui'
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
  groupLabels = {},
  now = new Date(),
}: SessionsProps) {
  const [renaming, setRenaming] = useState<string | null>(null)
  const [draft, setDraft] = useState('')
  const [deleting, setDeleting] = useState<Session | null>(null)

  const rows = sessions.status === 'ok' ? sessions.data : []
  const groups = groupSessions(rows, groupBy, now)

  const columns: Column<Session>[] = [
    {
      key: 'agent',
      header: COPY.header.agent,
      kind: 'mark',
      phone: 'line',
      cell: (s) => <AgentMark name={s.agent} />,
      tip: (s) => s.agent,
    },
    {
      key: 'title',
      header: COPY.header.title,
      kind: 'text',
      phone: 'line',
      cell: (s) =>
        renaming === s.id ? (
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
          <span className={s.id === activeId ? 'chat-title-active' : undefined}>{s.title}</span>
        ),
      tip: (s) => s.title,
    },
    {
      key: 'when',
      header: COPY.header.when,
      kind: 'num',
      phone: 1,
      cell: (s) => relTime(s.updated_at, now),
      tip: (s) => relTime(s.updated_at, now),
    },
    {
      key: 'actions',
      header: '',
      kind: 'actions',
      phone: 'line',
      cell: (s) => (
        <span className="chat-row-actions" onClick={(e) => e.stopPropagation()}>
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
              {
                key: 'delete',
                label: COPY.action.delete,
                icon: 'trash',
                danger: true,
                onSelect: () => setDeleting(s),
              },
            ]}
          />
        </span>
      ),
    },
  ]

  return (
    <div className="chat-sessions">
      <div className="chat-sessions-head">
        <Button variant="primary" size="sm" icon="plus" onClick={onNew}>
          {COPY.action.newChat}
        </Button>
        <Segmented
          label={COPY.label.groupBy}
          value={groupBy}
          onChange={(v) => onGroupBy(v)}
          options={[
            { value: 'date', label: COPY.label.byDate },
            { value: 'project', label: COPY.label.byProject },
            { value: 'agent', label: COPY.label.byAgent },
          ]}
        />
      </div>
      {sessions.status === 'unavailable' ? <Unavailable reason={sessions.reason} retry={sessions.retry} /> : null}
      {sessions.status === 'ok' && rows.length === 0 ? <EmptyState title={TEXT.noSessions} /> : null}
      <ListGrid
        id="sessions"
        columns={columns}
        groups={groups.map((g) => ({
          key: g.key,
          label: groupBy === 'date' ? DATE_LABEL[g.key] ?? g.key : g.key === '' ? COPY.label.noProject : groupLabels[g.key] ?? g.key,
          rows: g.rows,
        }))}
        rowKey={(s) => s.id}
        onRowClick={(s) => onOpen(s.id)}
        empty={<EmptyState title={TEXT.noSessions} />}
      />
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
