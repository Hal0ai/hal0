// The empty chat: who you are talking to, the slot behind them, and a few ways to begin.
import { Icon, IconButton, SlotPill } from '../../ui'
import type { Agent, SlotLike } from '../../api/v2'
import { AgentMark } from '../../ui'
import { toHash } from '../../app/route'
import { COPY, STARTERS, TEXT } from './copy'

/** Slot states in which a model is resident and can answer (src/hal0/slots/watchdog.py:158). */
export const LIVE_STATES = ['ready', 'serving', 'idle', 'warming', 'loaded']

export interface HomeProps {
  agent: Agent | null
  slot: SlotLike | null
  reach: number
  onOpenReach(): void
  onOpenAgent(name: string): void
  onAsk(text: string): void | Promise<void>
}

export function Home({ agent, slot, reach, onOpenReach, onOpenAgent, onAsk }: HomeProps) {
  if (!agent) {
    return (
      <div className="chat-home">
        <h1 className="chat-hero">{COPY.label.chat}</h1>
        <p className="chat-lede">{TEXT.noAgent}</p>
        <button type="button" className="chat-starter" onClick={() => (window.location.hash = toHash({ area: 'agents', params: {} }))}>
          <span className="chat-starter-q">{COPY.label.manageAgents}</span>
        </button>
      </div>
    )
  }
  const off = !slot || !LIVE_STATES.includes(slot.state)
  return (
    <div className="chat-home">
      <h1 className="chat-hero">{`What should ${agent.name} do?`}</h1>
      <p className="chat-lede">{TEXT.lede}</p>
      <div className="chat-board">
        <div className="chat-board-row">
          <span className="chat-jack">
            <AgentMark name={agent.name} />
            <span>{agent.name}</span>
          </span>
          <span className="chat-cord" aria-hidden="true" />
          {slot ? (
            <span className="chat-sjack" data-off={off ? 'true' : undefined}>
              <span className="chat-sock" />
              <SlotPill slot={slot.name} kind="model" off={off} />
            </span>
          ) : (
            <span className="chat-sjack" data-off="true">
              <span className="chat-sock" />
              {TEXT.noAgentSlot}
            </span>
          )}
        </div>
        {slot?.model ? <div className="chat-board-model">{slot.model}</div> : null}
        <div className="chat-board-actions">
          <button type="button" className="chat-reachbtn" data-tip={COPY.tip.reachCount} onClick={onOpenReach}>
            <Icon name="link" />
            <span className="chat-reachbtn-n">{reach}</span>
          </button>
          <IconButton icon="edit" label={COPY.label.manageAgents} onClick={() => onOpenAgent(agent.name)} />
        </div>
      </div>
      <div className="chat-starters" role="group" aria-label={COPY.label.starters}>
        {STARTERS.map((s) => (
          <button key={s.ask} type="button" className="chat-starter" disabled={off} onClick={() => void onAsk(s.ask)}>
            <span className="chat-starter-q">{s.ask}</span>
            <span className="chat-starter-s">{s.note}</span>
          </button>
        ))}
      </div>
    </div>
  )
}
