// The thread of a conversation: what the operator said and what the agents answered.
import type { Turn } from '../../api/v2/chat'
import type { RichState } from '../../api/v2/types'
import { EmptyState, Icon } from '../../ui'
import { TEXT } from './copy'
import { PlainTurn } from './PlainTurn'
import { RichTurn } from './RichTurn'
import type { ItemStatus } from './RunStatus'
import { TurnBoundary } from './TurnBoundary'

/** One line of the thread, ready to draw. */
export interface ThreadItem {
  turn: Turn
  text: string
  rich: RichState
  mode: 'rich' | 'plain'
  live: boolean
  pendingApprovals: number
  /** The status line of a turn that is open or just ended; absent for history. */
  status?: ItemStatus | null
}

export interface ThreadProps {
  items: ThreadItem[]
  /** The name of a project, when the area knows it, for the project tag. */
  projectNames?: Record<string, string>
  onOpenGrants(agent: string): void
  onOpenRuns(): void
}

function UserTurn({ turn }: { turn: Turn }) {
  return (
    <article className="chat-turn chat-turn-user">
      <div className="chat-bubble">
        {turn.files && turn.files.length > 0 ? (
          <ul className="chat-files">
            {turn.files.map((f) => (
              <li key={f} className="chat-file">
                <Icon name="file" />
                <span>{f}</span>
              </li>
            ))}
          </ul>
        ) : null}
        {turn.image ? <img className="chat-attach" src={turn.image.url} alt={turn.image.name} /> : null}
        <span className="chat-user-text">{turn.text}</span>
      </div>
    </article>
  )
}

function AgentTurn({
  item,
  projectNames,
  onOpenGrants,
  onOpenRuns,
}: { item: ThreadItem } & Pick<ThreadProps, 'projectNames' | 'onOpenGrants' | 'onOpenRuns'>) {
  const plain = (
    <PlainTurn turn={item.turn} text={item.text} pendingApprovals={item.pendingApprovals} status={item.status} rich={item.rich} onOpenRuns={onOpenRuns} />
  )
  if (item.mode === 'plain') return plain
  return (
    <TurnBoundary text={item.text} fallback={() => plain}>
      <RichTurn
        turn={item.turn}
        text={item.text}
        rich={item.rich}
        live={item.live}
        status={item.status}
        projectNames={projectNames}
        onOpenGrants={onOpenGrants}
      />
    </TurnBoundary>
  )
}

export function Thread({ items, projectNames, onOpenGrants, onOpenRuns }: ThreadProps) {
  if (items.length === 0) return <EmptyState title={TEXT.emptyThread} />
  return (
    <div className="chat-thread">
      {items.map((item) =>
        item.turn.role === 'user' ? (
          <UserTurn key={item.turn.id} turn={item.turn} />
        ) : (
          <AgentTurn
            key={item.turn.id}
            item={item}
            projectNames={projectNames}
            onOpenGrants={onOpenGrants}
            onOpenRuns={onOpenRuns}
          />
        ),
      )}
    </div>
  )
}
