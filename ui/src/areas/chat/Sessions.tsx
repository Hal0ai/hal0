// The conversation list: grouped by day, project or agent, with the agent of each conversation,
// when it was last used and what can be done with it. Pins, order and project moves are kept on this
// browser (sessionPrefs.ts) until the box stores conversations.
import { useState, type DragEvent } from 'react'
import { groupSessions } from '../../api/v2/chat'
import type { AreaQuery } from '../../api/v2'
import type { Session } from '../../api/v2/types'
import { Button, ConfirmModal, EmptyState, Icon, Menu, Segmented, TextInput, Unavailable } from '../../ui'
import { monogram } from '../../ui/AgentMark'
import { agentLane } from '../../ui/lane'
import { COPY, TEXT } from './copy'
import { byOrder, hasPrefs, moveProject, moveSession, setFolded, setProject, togglePin, usePrefs } from './sessionPrefs'

export type GroupBy = 'date' | 'project' | 'agent'

export interface SessionsProject {
  slug: string
  name: string
}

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
  /** The projects, so one with no chats still has a group. */
  projects?: SessionsProject[]
  /** The clock the list measures the last use against. */
  now?: Date
  /** The close button of the phone overlay; without it the button is not drawn. */
  onClose?(): void
  /** Each project action shows only where the area can do it. */
  onOpenProject?(slug: string): void
  onNewChatIn?(slug: string): void
  onEditProject?(slug: string): void
  onNewProject?(): void
  onDeleteProject?(slug: string): void
}

const WEEKDAY = new Intl.DateTimeFormat('en-GB', { weekday: 'short' })
const DAY_MONTH = new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'short' })

/** The date at the right of a row: Today, Yesterday, the weekday inside the week, then day and month. */
function shortDate(iso: string, now: Date): string {
  const t = Date.parse(iso)
  if (!Number.isFinite(t)) return '\u2014'
  const day = (d: Date) => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime()
  const ago = Math.round((day(now) - day(new Date(t))) / 86_400_000)
  if (ago <= 0) return COPY.label.today
  if (ago === 1) return COPY.label.yesterday
  if (ago < 7) return WEEKDAY.format(t)
  return DAY_MONTH.format(t)
}

const DATE_LABEL: Record<string, string> = {
  today: COPY.label.today,
  yesterday: COPY.label.yesterday,
  week: COPY.label.earlierWeek,
  older: COPY.label.older,
}

type Kind = 'pin' | 'date' | 'agent' | 'proj' | 'none'
interface Group {
  key: string
  kind: Kind
  title: string
  rows: Session[]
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
  projects = [],
  now = new Date(),
  onClose,
  onOpenProject,
  onNewChatIn,
  onEditProject,
  onNewProject,
  onDeleteProject,
}: SessionsProps) {
  const [renaming, setRenaming] = useState<string | null>(null)
  const [draft, setDraft] = useState('')
  const [deleting, setDeleting] = useState<Session | null>(null)
  const [query, setQuery] = useState('')
  const [dragId, setDragId] = useState<string | null>(null)
  const [dropKey, setDropKey] = useState<string | null>(null)
  const prefs = usePrefs()

  const q = query.trim().toLowerCase()
  // What this browser kept wins over what the box says.
  const effective = (sessions.status === 'ok' ? sessions.data : []).map((s) =>
    s.id in prefs.project ? { ...s, project: prefs.project[s.id] || null } : s,
  )
  const ordered = byOrder(effective, prefs.order)
  const rows = q ? ordered.filter((s) => s.title.toLowerCase().includes(q)) : ordered
  const allIds = ordered.map((s) => s.id)
  const pinned = rows.filter((s) => prefs.pinned.includes(s.id))
  const rest = rows.filter((s) => !prefs.pinned.includes(s.id))

  const nameOf = (slug: string) => projects.find((p) => p.slug === slug)?.name ?? groupLabels[slug] ?? slug
  const projectSlugs = byOrder(
    [...projects.map((p) => p.slug), ...rest.map((s) => s.project ?? '').filter((s) => s && !projects.some((p) => p.slug === s))]
      .filter((s, i, a) => a.indexOf(s) === i)
      .map((id) => ({ id })),
    prefs.projectOrder,
  ).map((p) => p.id)

  const groups: Group[] = []
  if (pinned.length) groups.push({ key: 'pin', kind: 'pin', title: COPY.label.pinned, rows: pinned })
  if (groupBy === 'project') {
    for (const slug of projectSlugs) {
      const mine = rest.filter((s) => s.project === slug)
      if (mine.length || (!q && projects.some((p) => p.slug === slug))) groups.push({ key: slug, kind: 'proj', title: nameOf(slug), rows: mine })
    }
    const none = rest.filter((s) => !s.project)
    if (none.length) groups.push({ key: '', kind: 'none', title: COPY.label.noProject, rows: none })
  } else {
    for (const g of groupSessions(rest, groupBy, now))
      groups.push({ key: g.key, kind: groupBy, title: groupBy === 'date' ? DATE_LABEL[g.key] ?? g.key : g.key, rows: g.rows })
  }

  const slugsShown = projectSlugs.filter((s) => projects.some((p) => p.slug === s))
  const dropProps = (g: Group) =>
    groupBy === 'project' && (g.kind === 'proj' || g.kind === 'none')
      ? {
          onDragOver: (e: DragEvent) => {
            if (!dragId) return
            e.preventDefault()
            setDropKey(g.key)
          },
          onDragLeave: () => setDropKey((k) => (k === g.key ? null : k)),
          onDrop: (e: DragEvent) => {
            if (!dragId) return
            e.preventDefault()
            setProject(dragId, g.key)
            setDragId(null)
            setDropKey(null)
          },
        }
      : {}

  const row = (s: Session, group: Group) => {
    const at = group.rows.findIndex((r) => r.id === s.id)
    const groupIds = group.rows.map((r) => r.id)
    const isPinned = prefs.pinned.includes(s.id)
    const projectItems = projects.length || s.project ? [...projects.map((p) => ({ slug: p.slug, name: p.name })), { slug: '', name: COPY.label.noProject }] : []
    return (
      <li
        key={s.id}
        className="chat-srow"
        data-active={s.id === activeId ? 'true' : undefined}
        data-dragging={dragId === s.id ? 'true' : undefined}
        draggable={renaming !== s.id}
        onDragStart={(e) => {
          setDragId(s.id)
          e.dataTransfer?.setData('text/plain', s.id)
        }}
        onDragEnd={() => {
          setDragId(null)
          setDropKey(null)
        }}
      >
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
          <button type="button" className="chat-sess" onClick={() => onOpen(s.id)} data-tip={[s.title, s.agent, s.project ? nameOf(s.project) : COPY.label.noProject].join(' · ')}>
            <span className="u-agent chat-sess-mark" data-lane={agentLane(s.agent)} data-variant="tile" aria-hidden="true">
              {monogram(s.agent)}
            </span>
            <span className="chat-sess-title">{s.title}</span>
            <span className="chat-sess-when">{shortDate(s.updated_at, now)}</span>
          </button>
        )}
        <span className="chat-row-actions">
          <Menu
            label={COPY.label.conversations}
            trigger={
              <button type="button" className="chat-row-menu" aria-label={COPY.label.actions} data-tip={COPY.label.actions}>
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
              { key: 'pin', label: isPinned ? COPY.action.unpin : COPY.action.pin, icon: 'pin', onSelect: () => togglePin(s.id) },
              { key: 'up', label: COPY.action.moveUp, icon: 'up' as const, disabled: at <= 0, onSelect: () => moveSession(groupIds, s.id, -1, allIds) },
              {
                key: 'down',
                label: COPY.action.moveDown,
                icon: 'down' as const,
                disabled: at >= groupIds.length - 1,
                onSelect: () => moveSession(groupIds, s.id, 1, allIds),
              },
              ...projectItems.map((p, i) => ({
                key: `project:${p.slug}`,
                label: p.name,
                checked: (s.project ?? '') === p.slug,
                heading: i === 0 ? COPY.label.project : undefined,
                onSelect: () => setProject(s.id, p.slug),
              })),
              { key: 'delete', label: COPY.action.delete, icon: 'trash' as const, danger: true, onSelect: () => setDeleting(s) },
            ]}
          />
        </span>
      </li>
    )
  }

  const head = (g: Group) => {
    const count = <span className="chat-sgroup-n">{g.rows.length}</span>
    if (g.kind !== 'proj') {
      return (
        <h3 className="chat-sgroup-title">
          <span>
            {g.kind === 'pin' ? <Icon name="pin" /> : g.kind === 'none' ? <Icon name="folder" /> : null}
            {g.title}
          </span>
          {count}
        </h3>
      )
    }
    const folded = prefs.folded.includes(g.key) && !q
    const known = projects.some((p) => p.slug === g.key)
    const at = slugsShown.indexOf(g.key)
    const items = [
      onOpenProject && { key: 'open', label: COPY.action.projectDetails, onSelect: () => onOpenProject(g.key) },
      onNewChatIn && { key: 'new', label: COPY.action.newChatHere, icon: 'plus' as const, onSelect: () => onNewChatIn(g.key) },
      onEditProject && { key: 'edit', label: COPY.action.editProject, icon: 'edit' as const, onSelect: () => onEditProject(g.key) },
      { key: 'up', label: COPY.action.moveUp, icon: 'up' as const, disabled: at <= 0, onSelect: () => moveProject(slugsShown, g.key, -1) },
      { key: 'down', label: COPY.action.moveDown, icon: 'down' as const, disabled: at < 0 || at >= slugsShown.length - 1, onSelect: () => moveProject(slugsShown, g.key, 1) },
      onDeleteProject && { key: 'delete', label: COPY.action.deleteProject, icon: 'trash' as const, danger: true, onSelect: () => onDeleteProject(g.key) },
    ].filter((i): i is NonNullable<typeof i> => Boolean(i))
    return (
      <h3 className="chat-sgroup-title">
        <span>
          <button
            type="button"
            className="chat-gcaret"
            data-folded={folded ? 'true' : undefined}
            aria-expanded={!folded}
            aria-label={`${folded ? COPY.action.expand : COPY.action.collapse} ${g.title}`} data-tip={`${folded ? COPY.action.expand : COPY.action.collapse} ${g.title}`}
            onClick={() => setFolded(g.key, !folded)}
          >
            <Icon name="caret" />
          </button>
          {onOpenProject && known ? (
            <button type="button" className="chat-gtitle" onClick={() => onOpenProject(g.key)}>
              {g.title}
            </button>
          ) : (
            g.title
          )}
        </span>
        {count}
        {known ? (
          <span className="chat-gactions">
            {onNewChatIn ? (
              <button type="button" className="chat-gbtn" aria-label={`${COPY.action.newChatHere} ${g.title}`} data-tip={`${COPY.action.newChatHere} ${g.title}`} onClick={() => onNewChatIn(g.key)}>
                <Icon name="plus" />
              </button>
            ) : null}
            <Menu
              label={COPY.label.projectMenu}
              trigger={
                <button type="button" className="chat-gbtn chat-gmenu" aria-label={`${COPY.label.projectMenu} ${g.title}`} data-tip={`${COPY.label.projectMenu} ${g.title}`}>
                  <Icon name="dots" />
                </button>
              }
              items={items}
            />
          </span>
        ) : null}
      </h3>
    )
  }

  const shownNote = note ?? (hasPrefs(prefs) && effective.length > 0 ? TEXT.sessionsKept : undefined)

  return (
    <div className="chat-sessions">
      <div className="chat-sessions-head">
        <span className="chat-newbtn">
          <Button variant="primary" icon="plus" onClick={onNew}>
            {COPY.action.newChat}
          </Button>
        </span>
        {onClose ? (
          <button type="button" className="chat-sessclose" aria-label={COPY.action.close} data-tip={COPY.action.close} onClick={onClose}>
            <Icon name="close" />
          </button>
        ) : null}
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
      <div className="chat-gb">
        <Segmented
          variant="fill"
          label={COPY.label.groupBy}
          value={groupBy}
          onChange={(v) => onGroupBy(v)}
          options={[
            { value: 'project', label: COPY.label.byProject },
            { value: 'agent', label: COPY.label.byAgent },
            { value: 'date', label: COPY.label.byDate },
          ]}
        />
      </div>
      <div className="chat-slist">
        {sessions.status === 'unavailable' ? <Unavailable reason={sessions.reason} retry={sessions.retry} /> : null}
        {sessions.status === 'ok' && rows.length === 0 && groups.length === 0 ? <EmptyState title={q ? TEXT.noMatch : TEXT.noSessions} /> : null}
        {groups.map((g) => {
          const folded = g.kind === 'proj' && prefs.folded.includes(g.key) && !q
          return (
            <section
              key={`${g.kind}:${g.key}`}
              className="chat-sgroup"
              data-list="sessions"
              data-kind={g.kind}
              data-drop={dropKey === g.key && (g.kind === 'proj' || g.kind === 'none') ? 'true' : undefined}
              {...dropProps(g)}
            >
              {head(g)}
              {folded ? null : g.rows.length > 0 ? (
                <ul>{g.rows.map((s) => row(s, g))}</ul>
              ) : (
                <p className="chat-sempty">{TEXT.emptyProject}</p>
              )}
            </section>
          )
        })}
        {groupBy === 'project' && !q && onNewProject && effective.length > 0 ? (
          <button type="button" className="chat-newproj" onClick={onNewProject}>
            <Icon name="plus" />
            {COPY.label.newProject}
          </button>
        ) : null}
        {shownNote ? <p className="chat-snote">{shownNote}</p> : null}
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
