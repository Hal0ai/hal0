// What the page shows when there is nobody to talk to: the agents did not load (with the reason and
// a retry), or the box has no agent yet (with the way to add one).
import { Button } from '../../ui'
import { toHash } from '../../app/route'
import { COPY, TEXT } from './copy'

export type NoAgentProps = { kind: 'empty' } | { kind: 'failed'; reason: string; retry(): void }

export function NoAgent(props: NoAgentProps) {
  const toAgents = () => {
    window.location.hash = toHash({ area: 'agents', params: {} })
  }
  if (props.kind === 'failed') {
    return (
      <div className="chat-home" data-state="failed" role="alert">
        <h1 className="chat-hero">{TEXT.agentsFailedTitle}</h1>
        <p className="chat-lede">{TEXT.agentsFailedLede}</p>
        <p className="chat-lede">{props.reason}</p>
        <div className="chat-noagent-actions">
          <Button variant="primary" icon="refresh" onClick={props.retry}>
            {COPY.action.retry}
          </Button>
          <Button variant="ghost" onClick={toAgents}>
            {COPY.label.manageAgents}
          </Button>
        </div>
      </div>
    )
  }
  return (
    <div className="chat-home" data-state="empty">
      <h1 className="chat-hero">{TEXT.noAgentTitle}</h1>
      <p className="chat-lede">{TEXT.noAgent}</p>
      <div className="chat-noagent-actions">
        <Button variant="primary" icon="plus" onClick={toAgents}>
          {COPY.label.addAgent}
        </Button>
      </div>
    </div>
  )
}
