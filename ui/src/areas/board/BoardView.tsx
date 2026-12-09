import { useEffect, useMemo, useState } from 'react'
import { useRoute, type Route } from '../../app/route'
import { BOARD, useBoard, useBoardAction, useBoards, withBoard, type BoardData, type BoardFault, type BoardTask } from '../../api/v2/board'
import { Banner, Button, IconButton, PageHeader, Select, Tabs, Unavailable } from '../../ui'
import { BoardModals, type BoardModal } from './BoardModals'
import { COPY } from './copy'
import { FilterBar } from './FilterBar'
import { NO_FILTERS, facets, filterColumns, type Filters } from './filters'
import { Kanban } from './Kanban'
import { RunsTab } from './RunsTab'
import type { CardAction } from './rules'
import { canMove } from './rules'
import { SettingsTab } from './SettingsTab'
import { TaskDrawer } from './TaskDrawer'
import { TaskModals, type TaskModal } from './TaskModals'

export const BOARD_TABS = ['kanban', 'runs', 'settings'] as const
export type BoardTab = (typeof BOARD_TABS)[number]

/** The tab of a route; anything unknown is the first tab. */
export function tabOf(value: string | undefined): BoardTab {
  return (BOARD_TABS as readonly string[]).includes(value ?? '') ? (value as BoardTab) : 'kanban'
}

const TAB_LIST = BOARD_TABS.map((t) => ({ value: t, label: COPY.tab[t] }))

const FAULT_TEXT: Record<Exclude<BoardFault, 'error'>, string> = {
  not_installed: String(COPY.text.notInstalled),
  no_token: String(COPY.text.noToken),
  unreachable: String(COPY.text.unreachable),
}

const ENABLED: ReadonlySet<CardAction> = new Set<CardAction>(['start', 'unblock', 'block', 'complete', 'reopen', 'reclaim', 'specify', 'split'])

export function BoardView({ route }: { route: Route }) {
  const [, go] = useRoute()
  const boards = useBoards()
  const slug = route.params.board || (boards.status === 'ok' ? boards.data.current : undefined)
  const tab = tabOf(route.tab)
  // A board that is gone (deleted here or elsewhere): stop reading it and fall back to the default board.
  const known = !route.params.board || (boards.status === 'ok' && boards.data.boards.some((b) => b.slug === route.params.board))
  const [filters, setFilters] = useState<Filters>(NO_FILTERS)
  const board = useBoard(slug, known, filters.archived)
  const boardGone = (boards.status === 'ok' && !known) || (board.status === 'fault' && board.gone)
  useEffect(() => {
    if (boardGone && route.params.board) go({ area: 'board', params: {} })
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [boardGone, route.params.board])
  const action = useBoardAction()
  const [active, setActive] = useState('ready')
  const [modal, setModal] = useState<TaskModal | null>(null)
  const [boardModal, setBoardModal] = useState<BoardModal | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const assignees = board.status === 'ok' ? board.data.assignees : []
  const params: Record<string, string> = slug ? { board: slug } : {}
  const here = (next: Partial<Route> = {}) => go({ area: 'board', tab: tab === 'kanban' ? undefined : tab, params, ...next })

  const options = useMemo(() => (boards.status === 'ok' ? boards.data.boards.filter((b) => !b.archived).map((b) => ({ value: b.slug, label: b.name || b.slug })) : []), [boards])
  const current = boards.status === 'ok' ? boards.data.boards.find((b) => b.slug === slug) : undefined
  const allTasks = board.status === 'ok' ? board.data.columns.flatMap((c) => c.tasks) : []

  const move = async (task: BoardTask, to: string) => {
    if (!canMove(task.status, to)) return
    await action.run('PATCH', withBoard(BOARD.task(task.id), slug), { status: to })
  }
  const verb = async (task: BoardTask, kind: 'reclaim' | 'specify' | 'split') => {
    setNotice(null)
    const path = kind === 'reclaim' ? BOARD.reclaim(task.id) : kind === 'specify' ? BOARD.specify(task.id) : BOARD.decompose(task.id)
    const out = (await action.run('POST', withBoard(path, slug), {})) as { ok?: boolean; reason?: string | null } | undefined
    if (out && out.ok === false) setNotice(out.reason || String(kind === 'specify' ? COPY.text.specifyNo : COPY.text.splitNo))
  }
  const onAction = (task: BoardTask, a: CardAction) => {
    if (a === 'reclaim' || a === 'specify' || a === 'split') return void verb(task, a)
    const to = a === 'start' || a === 'unblock' || a === 'reopen' ? 'ready' : a === 'block' ? 'blocked' : 'done'
    void move(task, to)
  }
  const open = (t: BoardTask) => go({ area: 'board', id: t.id, tab: tab === 'kanban' ? undefined : tab, params })
  const pick = (v: string) => go({ area: 'board', params: { board: v } })

  const switcher = (
    <>
      {options.length > 1 ? <Select label={COPY.label.boards} value={slug ?? ''} options={options} onChange={pick} /> : null}
      <IconButton icon="plus" label={COPY.action.createBoard} onClick={() => setBoardModal({ kind: 'create' })} />
      {current && options.length > 1 ? <IconButton icon="trash" label={COPY.action.deleteBoard} onClick={() => setBoardModal({ kind: 'delete', board: current })} /> : null}
    </>
  )

  let body = null
  if (tab === 'runs') body = <RunsTab board={slug} onOpen={(id) => go({ area: 'board', id, tab: 'runs', params })} />
  else if (tab === 'settings') body = <SettingsTab />
  else if (board.status === 'fault' && !board.stale) {
    body = <Unavailable reason={board.fault === 'error' ? board.message || String(COPY.text.failed) : FAULT_TEXT[board.fault]} retry={board.retry} />
  } else if (board.status !== 'loading') {
    const data = board.status === 'ok' ? board.data : (board as { stale: BoardData }).stale
    body = (
      <>
        {board.status === 'fault' ? <Banner tone="warn" title={String(COPY.text.reconnecting)} action={<Button variant="ghost" size="sm" icon="refresh" onClick={board.retry}>{COPY.action.retry}</Button>} /> : null}
        <FilterBar filters={filters} {...facets(data.columns)} onChange={setFilters} />
        <Kanban columns={filterColumns(data.columns, filters)} byProfile={filters.byProfile} active={active} onActive={setActive} enabled={ENABLED} busy={action.pending} onOpen={open} onAction={onAction} onMove={(t, to) => void move(t, to)} />
      </>
    )
  }

  return (
    <div className="bd-area">
      <PageHeader
        title={COPY.label.area}
        tip={String(COPY.tip.page)}
        tabs={<Tabs label={COPY.label.sections} value={tab} tabs={TAB_LIST} onChange={(v) => go({ area: 'board', tab: v === 'kanban' ? undefined : v, params })} />}
        actions={
          <>
            {switcher}
            {tab === 'kanban' && allTasks.length > 0 ? <IconButton icon="menu" label={COPY.action.bulk} onClick={() => setBoardModal({ kind: 'bulk' })} /> : null}
            <Button variant="primary" icon="plus" onClick={() => setModal({ kind: 'add' })}>{COPY.action.add}</Button>
          </>
        }
      />
      {action.error ? <Banner tone="err" title={action.error} /> : null}
      {notice ? <Banner tone="warn" title={notice} /> : null}
      {body}
      {route.id ? <TaskDrawer id={route.id} board={slug} onClose={() => here({ id: undefined })} onOpen={(id) => here({ id })} onModal={setModal} /> : null}
      <TaskModals modal={modal} board={slug} assignees={assignees} onClose={() => setModal(null)} onDeleted={() => here({ id: undefined })} />
      <BoardModals modal={boardModal} board={slug} tasks={allTasks} assignees={assignees} onClose={() => setBoardModal(null)} onSwitched={(s) => go({ area: 'board', params: s ? { board: s } : {} })} />
    </div>
  )
}
