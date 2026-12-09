import { AgentMark, Chip, IconButton, StateMark, type Tone } from '../../ui'
import type { BoardTask } from '../../api/v2/board'
import { COPY } from './copy'
import { actionsFor, type CardAction } from './rules'

const TONE: Record<string, Tone> = { running: 'live', ready: 'ok', done: 'idle', blocked: 'err', review: 'warn', scheduled: 'warn', triage: 'idle', todo: 'idle' }

export interface TaskCardProps {
  task: BoardTask
  /** Actions the page can run now; others stay off the card. */
  enabled: ReadonlySet<CardAction>
  busy?: boolean
  onOpen(task: BoardTask): void
  onAction(task: BoardTask, action: CardAction): void
  draggable?: boolean
  onDragStart?(task: BoardTask): void
  onDragEnd?(): void
}

const statusLabel = (s: string): string => String((COPY.label as Record<string, string>)[s] ?? s)

export function TaskCard({ task, enabled, busy, onOpen, onAction, draggable, onDragStart, onDragEnd }: TaskCardProps) {
  const total = task.progress?.total ?? 0
  const done = task.progress?.done ?? 0
  return (
    <article
      className="bd-card"
      data-status={task.status}
      draggable={draggable}
      onDragStart={(e) => {
        e.dataTransfer?.setData('text/plain', task.id)
        onDragStart?.(task)
      }}
      onDragEnd={onDragEnd}
    >
      <button type="button" className="bd-card-open" aria-label={`${COPY.action.open}: ${task.title}`} data-tip={task.title} onClick={() => onOpen(task)}>
        <span className="bd-card-head">
          <StateMark tone={TONE[task.status] ?? 'idle'} tip={statusLabel(task.status)} />
          <span className="bd-card-title">{task.title}</span>
        </span>
        <span className="bd-card-meta">
          {task.assignee ? <AgentMark name={task.assignee} tip={task.assignee} /> : <span className="bd-card-none">{COPY.label.unassigned}</span>}
          {task.priority ? <Chip tone="accent" tip={COPY.label.priority}>{`P${task.priority}`}</Chip> : null}
          {task.comment_count ? <Chip tip={COPY.label.comments}>{String(task.comment_count)}</Chip> : null}
          {total > 0 ? <Chip tone={done === total ? 'ok' : undefined} tip={COPY.label.progress}>{`${done}/${total}`}</Chip> : null}
        </span>
      </button>
      <span className="bd-card-actions">
        {actionsFor(task.status)
          .filter((a) => enabled.has(a.action))
          .map((a) => (
            <IconButton key={a.action} icon={a.icon} label={COPY.action[a.action]} pending={busy} onClick={() => onAction(task, a.action)} />
          ))}
      </span>
    </article>
  )
}
