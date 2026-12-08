// The line that names who answered and where from: a monogram with a tip, the agent name, the
// slot the reply came from, and the model behind it in a tip.
import { AgentMark, SlotPill } from '../../ui'

export interface RouteLineProps {
  agent?: string
  slot?: string
  model?: string
  speed?: number
}

export function RouteLine({ agent, slot, model, speed }: RouteLineProps) {
  const tip = [model, speed ? `${speed} tok/s` : null].filter(Boolean).join(' · ')
  return (
    <div className="chat-route">
      {agent ? <AgentMark name={agent} /> : null}
      {agent ? <span className="chat-route-name">{agent}</span> : null}
      {slot ? <SlotPill slot={slot} kind="model" /> : null}
      {model ? (
        <span className="chat-route-meta" data-tip={tip} tabIndex={0}>
          {model}
        </span>
      ) : null}
    </div>
  )
}
