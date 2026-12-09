import type { BoardColumn, BoardTask } from '../../api/v2/board'
import { COLUMNS } from '../../api/v2/board'
import { Icon, Segmented } from '../../ui'
import { COPY } from './copy'
import { TaskCard, type TaskCardProps } from './TaskCard'

export interface KanbanProps extends Omit<TaskCardProps, 'task'> {
  columns: BoardColumn[]
  /** The one column shown on a phone. */
  active: string
  onActive(column: string): void
}

const label = (c: string): string => String((COPY.label as Record<string, string>)[c] ?? c)

export function Kanban({ columns, active, onActive, ...card }: KanbanProps) {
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
            <section key={n} className="bd-col" data-column={n} data-active={n === active ? 'true' : 'false'} aria-label={label(n)}>
              <h2 className="bd-col-head">
                <span>{label(n)}</span>
                <span className="bd-col-count" data-tip={COPY.tip.cards}>{tasks.length}</span>
              </h2>
              <div className="bd-col-body">
                {tasks.length === 0 ? (
                  <span className="bd-col-empty" data-tip={COPY.tip.emptyColumn}>
                    <Icon name="put" />
                  </span>
                ) : (
                  tasks.map((t) => <TaskCard key={t.id} task={t} {...card} />)
                )}
              </div>
            </section>
          )
        })}
      </div>
    </div>
  )
}
