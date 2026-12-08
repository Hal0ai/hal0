// The line that names who answered and where from: a monogram with a tip, the agent name, the
// slot the reply came from, and the model behind it in a tip.
import { AgentMark, SlotPill } from '../../ui'
import { reachOf, useAgentInfo } from './agentInfo'
import { ComposerPopover } from './ComposerPopover'
import { COPY, TEXT } from './copy'
import { PTEXT } from './popoverCopy'
import './popovers.css'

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
              <div className="chat-pop-who">
                <AgentMark name={record.name} />
                <span className="chat-pop-who-t">
                  <b>{record.name}</b>
                  <span>{`${record.kind === 'hermes-profile' ? TEXT.hermes : record.kind} · ${COPY.label.slotWord} ${record.grants.default_slot}`}</span>
                </span>
              </div>
              {record.instructions ? <p className="chat-pop-blurb">{record.instructions}</p> : null}
              <div className="chat-pop-rule" />
              <button
                type="button"
                className="chat-pop-opt"
                onClick={() => {
                  close()
                  info.onReach(record.name)
                }}
              >
                <span className="chat-pop-opt-t">
                  <b>{`${PTEXT.whatWord} ${record.name} ${PTEXT.canReachWord}`}</b>
                  <span>{`${reachOf(record)} ${reachOf(record) === 1 ? PTEXT.thingsOne : PTEXT.thingsMany}`}</span>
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
                  <b>{`${COPY.action.edit} ${record.name}`}</b>
                  <span>{PTEXT.editSub}</span>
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
          {speed ? ` · ${speed} tok/s` : ''}
        </span>
      ) : null}
    </div>
  )
}
