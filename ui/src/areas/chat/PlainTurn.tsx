// A reply that arrived as text only. The rich view broke or was never there, so the whole text
// is shown as it came, with no markup and no lost words.
import type { Turn } from '../../api/v2/chat'
import { StateMark } from '../../ui'
import { COPY } from './copy'
import type { RichState } from '../../api/v2/types'
import { RouteLine } from './RouteLine'
import { RunStatus, type ItemStatus } from './RunStatus'

export interface PlainTurnProps {
  turn: Turn
  text: string
  pendingApprovals: number
  status?: ItemStatus | null
  rich?: RichState
  onOpenRuns(): void
}

export function PlainTurn({ turn, text, pendingApprovals, status, rich, onOpenRuns }: PlainTurnProps) {
  return (
    <article className="chat-turn chat-turn-agent chat-turn-plain">
      <RouteLine agent={turn.agent} slot={turn.slot} model={turn.model} speed={turn.tokens_per_s} />
      <div className="chat-plain-note">
        <StateMark tone="warn" tip={COPY.tip.plain} />
        <span className="chat-plain-label">{COPY.label.plainText}</span>
      </div>
      {status && rich ? <RunStatus {...status} slot={turn.slot ?? ''} text={text} rich={rich} /> : null}
      <pre className="chat-plain">{text}</pre>
      {pendingApprovals > 0 ? (
        <button type="button" className="chat-plain-link" onClick={onOpenRuns}>
          {`${pendingApprovals} ${COPY.label.approvals}`}
        </button>
      ) : null}
    </article>
  )
}
