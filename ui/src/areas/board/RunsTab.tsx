import { BOARD, workersKey, useBoardRead, withBoard, type ActiveWorker } from '../../api/v2/board'
import { AgentMark, EmptyState, Icon, StateMark, Unavailable, relTime } from '../../ui'
import { COPY } from './copy'

export function RunsTab({ board, onOpen }: { board?: string | null; onOpen(taskId: string): void }) {
  const r = useBoardRead<ActiveWorker[]>(workersKey(board), withBoard(BOARD.workers, board), {
    refetchMs: 5000,
    pick: (raw) => ((raw as { workers?: ActiveWorker[] } | null)?.workers ?? []),
  })
  if (r.status === 'loading') return null
  if (r.status === 'fault') return <Unavailable reason={r.message || String(COPY.text.failed)} retry={r.retry} />
  if (r.data.length === 0) return <EmptyState title={String(COPY.text.noWorkers)} />
  return (
    <ul className="bd-workers">
      {r.data.map((w) => (
        <li key={String(w.run_id ?? w.task_id)} className="bd-worker">
          <StateMark tone="live" tip={COPY.label.running} />
          <button type="button" className="bd-link bd-worker-title" onClick={() => w.task_id && onOpen(String(w.task_id))}>
            {String(w.task_title ?? w.task_id ?? '')}
          </button>
          {w.profile ? <AgentMark name={String(w.profile)} tip={String(w.profile)} /> : null}
          <span className="bd-worker-time" data-tip={COPY.label.started}>
            <Icon name="bolt" />
            {typeof w.started_at === 'number' ? relTime(new Date(w.started_at * 1000).toISOString(), new Date()) : ''}
          </span>
        </li>
      ))}
    </ul>
  )
}
