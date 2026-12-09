import { useState } from 'react'
import type { BoardColumn, BoardTask } from '../../api/v2/board'
import { COLUMNS } from '../../api/v2/board'
import { Segmented } from '../../ui'
import { COPY } from './copy'
import { canMove } from './rules'
import { TaskCard, type TaskCardProps } from './TaskCard'

export interface KanbanProps extends Omit<TaskCardProps, 'task' | 'draggable' | 'onDragStart' | 'onDragEnd'> {
  /** A card was dropped on a column it may move to (the same rules as the card actions). */
  onMove(task: BoardTask, to: string): void
  columns: BoardColumn[]
  /** The one column shown on a phone. */
  active: string
  onActive(column: string): void
}

const label = (c: string): string => String((COPY.label as Record<string, string>)[c] ?? c)

export function Kanban({ columns, active, onActive, onMove, ...card }: KanbanProps) {
  const [dragging, setDragging] = useState<BoardTask | null>(null)
  const [over, setOver] = useState<string | null>(null)
  const byName = new Map(columns.map((c) => [c.name, c.tasks] as const))
  const names = COLUMNS.filter((n) => byName.has(n))
  return (
    <div className="bd-kanban">
      <div className="bd-colpick">
        <Segmented
          label={COPY.label.column}
          value={active}
          options={names.map((n) => ({ value: n, label: `${label(n)} ${byName.get(n)?.length ?? 0}` }))}
          onChange={onActive}
        />
      </div>
      <div className="bd-cols">
        {names.map((n) => {
          const tasks: BoardTask[] = byName.get(n) ?? []
          return (
            <section
              key={n}
              className="bd-col"
              data-column={n}
              data-active={n === active ? 'true' : 'false'}
              data-drop={dragging && over === n && canMove(dragging.status, n) ? 'true' : undefined}
              data-droppable={dragging ? (canMove(dragging.status, n) ? 'yes' : 'no') : undefined}
              data-tip={dragging && !canMove(dragging.status, n) ? String(COPY.tip.noDrop) : undefined}
              aria-label={label(n)}
              onDragOver={(e) => {
                if (!dragging || !canMove(dragging.status, n)) return
                e.preventDefault()
                setOver(n)
              }}
              onDragLeave={() => setOver((o) => (o === n ? null : o))}
              onDrop={(e) => {
                e.preventDefault()
                if (dragging && canMove(dragging.status, n)) onMove(dragging, n)
                setDragging(null)
                setOver(null)
              }}
            >
              <h2 className="bd-col-head">
                <span>{label(n)}</span>
                <span className="bd-col-count" data-tip={COPY.tip.cards}>{tasks.length}</span>
              </h2>
              <div className="bd-col-body">
                {tasks.length === 0 ? (
                  <span className="bd-col-empty" data-tip={dragging && !canMove(dragging.status, n) ? String(COPY.tip.noDrop) : COPY.tip.emptyColumn}>
                    {dragging && canMove(dragging.status, n) ? String(COPY.text.dropHere) : String(COPY.text.noTasks)}
                  </span>
                ) : (
                  tasks.map((t) => (
                    <TaskCard
                      key={t.id}
                      task={t}
                      {...card}
                      draggable
                      onDragStart={setDragging}
                      onDragEnd={() => {
                        setDragging(null)
                        setOver(null)
                      }}
                    />
                  ))
                )}
              </div>
            </section>
          )
        })}
      </div>
    </div>
  )
}
