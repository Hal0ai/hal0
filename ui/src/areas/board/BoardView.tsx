import { useMemo, useState } from 'react'
import { useRoute, type Route } from '../../app/route'
import { BOARD, useBoard, useBoardAction, useBoards, withBoard, type BoardData, type BoardFault, type BoardTask } from '../../api/v2/board'
import { Banner, Button, EmptyState, PageHeader, Select, Unavailable } from '../../ui'
import { COPY } from './copy'
import { Kanban } from './Kanban'
import { TaskDrawer } from './TaskDrawer'
import { TaskModals, type TaskModal } from './TaskModals'
import type { CardAction } from './rules'
import { canMove } from './rules'

const FAULT_TEXT: Record<Exclude<BoardFault, 'error'>, string> = {
  not_installed: String(COPY.text.notInstalled),
  no_token: String(COPY.text.noToken),
  unreachable: String(COPY.text.unreachable),
}

/** Actions the page runs today: the status moves. */
const ENABLED: ReadonlySet<CardAction> = new Set<CardAction>(['start', 'unblock', 'block', 'complete', 'reopen'])

const isEmpty = (d: BoardData): boolean => d.columns.every((c) => c.tasks.length === 0)

export function BoardView({ route }: { route: Route }) {
  const [, go] = useRoute()
  const boards = useBoards()
  const slug = route.params.board || (boards.status === 'ok' ? boards.data.current : undefined)
  const board = useBoard(slug)
  const action = useBoardAction()
  const [active, setActive] = useState('ready')
  const [modal, setModal] = useState<TaskModal | null>(null)
  const assignees = board.status === 'ok' ? board.data.assignees : []

  const options = useMemo(() => (boards.status === 'ok' ? boards.data.boards.filter((b) => !b.archived).map((b) => ({ value: b.slug, label: b.name || b.slug })) : []), [boards])

  const move = async (task: BoardTask, to: string) => {
    if (!canMove(task.status, to)) return
    await action.run('PATCH', withBoard(BOARD.task(task.id), slug), { status: to })
  }
  const onAction = (task: BoardTask, a: CardAction) => {
    const to = a === 'start' || a === 'unblock' || a === 'reopen' ? 'ready' : a === 'block' ? 'blocked' : a === 'complete' ? 'done' : null
    if (to) void move(task, to)
  }
  const open = (t: BoardTask) => go({ area: 'board', id: t.id, params: slug ? { board: slug } : {} })

  const switcher =
    options.length > 1 ? (
      <Select label={COPY.label.boards} value={slug ?? ''} options={options} onChange={(v) => go({ area: 'board', params: { board: v } })} />
    ) : null

  let body
  if (board.status === 'loading') body = null
  else if (board.status === 'fault' && !board.stale) {
    body = board.fault === 'error' ? <Unavailable reason={board.message || String(COPY.text.failed)} retry={board.retry} /> : <Unavailable reason={FAULT_TEXT[board.fault]} retry={board.retry} />
  } else {
    const data = board.status === 'ok' ? board.data : (board as { stale: BoardData }).stale
    body = (
      <>
        {board.status === 'fault' ? <Banner tone="warn" title={String(COPY.text.reconnecting)} action={<Button variant="ghost" size="sm" icon="refresh" onClick={board.retry}>{COPY.action.retry}</Button>} /> : null}
        {action.error ? <Banner tone="err" title={action.error} /> : null}
        {isEmpty(data) ? (
          <EmptyState title={String(COPY.text.empty)} />
        ) : (
          <Kanban columns={data.columns} active={active} onActive={setActive} enabled={ENABLED} busy={action.pending} onOpen={open} onAction={onAction} onMove={(t, to) => void move(t, to)} />
        )}
      </>
    )
  }

  return (
    <div className="bd-area">
      <PageHeader title={COPY.label.area} tip={String(COPY.tip.page)} actions={
          <>
            {switcher}
            <Button variant="primary" icon="plus" onClick={() => setModal({ kind: 'add' })}>{COPY.action.add}</Button>
          </>
        } />
      {body}
      {route.id ? <TaskDrawer id={route.id} board={slug} onClose={() => go({ area: 'board', params: slug ? { board: slug } : {} })} onOpen={(id) => go({ area: 'board', id, params: slug ? { board: slug } : {} })} onModal={setModal} /> : null}
      <TaskModals modal={modal} board={slug} assignees={assignees} onClose={() => setModal(null)} onDeleted={() => go({ area: 'board', params: slug ? { board: slug } : {} })} />
    </div>
  )
}
