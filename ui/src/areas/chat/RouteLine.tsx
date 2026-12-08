// The line that names who answered and where from: a monogram with a tip, the agent name, the
// slot the reply came from, and the model behind it in a tip.
import { AgentMark, SlotPill } from '../../ui'
import { reachOf, useAgentInfo } from './agentInfo'
import { ComposerPopover } from './ComposerPopover'
import { TEXT } from './copy'

export interface RouteLineProps {
  agent?: string
  slot?: string
  model?: string
  speed?: number
}

export function RouteLine({ agent, slot, model, speed }: RouteLineProps) {
  const info = useAgentInfo()
  const record = agent ? info?.agents.find((a) => a.name === agent) : undefined
  const tip = [model, speed ? `${speed} tok/s` : null].filter(Boolean).join(' · ')
  return (
    <div className="chat-route">
      {agent ? <AgentMark name={agent} /> : null}
      {agent && record && info ? (
        <ComposerPopover
          label={agent}
          className="chat-pop-agent"
          trigger={
            <button type="button" className="chat-route-name chat-route-btn">
              {agent}
            </button>
          }
        >
          {(close) => (
            <>
              <div className="chat-pop-head">
                <b>{record.name}</b>
                {` · ${record.kind === 'hermes-profile' ? TEXT.hermes : record.kind} · ${record.grants.default_slot}`}
              </div>
              <button
                type="button"
                className="chat-pop-opt"
                onClick={() => {
                  close()
                  info.onReach(record.name)
                }}
              >
                <span className="chat-pop-opt-t">
                  <b>{`${reachOf(record)} ${TEXT.reachThings}`}</b>
                </span>
              </button>
              <button
                type="button"
                className="chat-pop-opt"
                onClick={() => {
                  close()
                  info.onEdit(record.name)
                }}
              >
                <span className="chat-pop-opt-t">
                  <b>{TEXT.editAgent}</b>
                </span>
              </button>
            </>
          )}
        </ComposerPopover>
      ) : agent ? (
        <span className="chat-route-name">{agent}</span>
      ) : null}
      {slot ? <SlotPill slot={slot} kind="model" /> : null}
      {model ? (
        <span className="chat-route-meta" data-tip={tip} tabIndex={0}>
          {model}
        </span>
      ) : null}
    </div>
  )
}
