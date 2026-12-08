// A turn of an agent's reply: the route line, the tools it called, what it recalled and saved,
// the images it made, and the text itself.
import { useState } from 'react'
import type { RichState } from '../../api/v2/types'
import type { Turn } from '../../api/v2/chat'
import { Chip, Icon, StateMark, duration } from '../../ui'
import { COPY } from './copy'
import { Markdown } from './Markdown'
import { RouteLine } from './RouteLine'
import { TagChip } from './TagChip'

export interface RichTurnProps {
  turn: Turn
  text: string
  rich: RichState
  live: boolean
  /** The name of a project, when the area knows it, for the project tag. */
  projectNames?: Record<string, string>
  onOpenGrants?(agent: string): void
}

/** The tools the agent called, one row each, with the state as a mark. */
function Steps({ steps }: { steps: RichState['steps'] }) {
  if (steps.length === 0) return null
  return (
    <ol className="chat-steps">
      {steps.map((s) => (
        <li key={s.tool_id} className="chat-step">
          <StateMark
            tone={s.state === 'running' ? 'live' : s.state === 'ok' ? 'ok' : 'err'}
            tip={s.state === 'running' ? COPY.state.running : s.state === 'ok' ? COPY.state.done : COPY.state.failed}
          />
          <span className="chat-step-name">{s.name}</span>
          <span className="chat-step-summary">{s.summary}</span>
          {s.duration_ms !== null ? <span className="chat-step-time">{duration(s.duration_ms / 1000)}</span> : null}
        </li>
      ))}
    </ol>
  )
}

/** One memory: the bank it lives in, its text and its tags. */
function MemoryRow({ item, names }: { item: RichState['recalled'][number]; names?: Record<string, string> }) {
  return (
    <li className="chat-memrow">
      <span className="chat-mem-bank">{item.bank === 'shared' ? COPY.label.shared : COPY.label.private}</span>
      <span className="chat-mem-text">{item.text}</span>
      {item.tags.length > 0 ? (
        <span className="chat-mem-tags">
          {item.tags.map((t) => (
            <TagChip key={t} tag={t} names={names} />
          ))}
        </span>
      ) : null}
    </li>
  )
}

/**
 * The seam where lane R mounts the run tree and the merge card of a turn. Task C6 replaces this
 * with the components from ui/src/features/runs; no other chat file names them before then.
 */
export function RunTreeSlot({ runId }: { runId: string | null }) {
  return null
}

export function RichTurn({ turn, text, rich, live, projectNames, onOpenGrants }: RichTurnProps) {
  const [openRecalled, setOpenRecalled] = useState(false)
  const [openSaved, setOpenSaved] = useState(false)
  return (
    <article className="chat-turn chat-turn-agent">
      <RouteLine agent={turn.agent} slot={turn.slot} model={turn.model} speed={turn.tokens_per_s} />
      <RunTreeSlot runId={turn.run_id ?? null} />
      <Steps steps={rich.steps} />
      <div className="chat-mems">
        {rich.recalled.length > 0 ? (
          <Chip tone="mem" tip={COPY.tip.recalled}>
            <button
              type="button"
              className="chat-chip-btn"
              aria-expanded={openRecalled}
              onClick={() => setOpenRecalled((v) => !v)}
            >
              {`${COPY.label.recalled} ${rich.recalled.length}`}
            </button>
          </Chip>
        ) : null}
        {rich.saveBlocked ? (
          <Chip tone="warn" tip={rich.saveBlocked}>
            <button type="button" className="chat-chip-btn" onClick={() => onOpenGrants?.(turn.agent ?? '')}>
              {COPY.label.notSaved}
            </button>
          </Chip>
        ) : null}
        {rich.saved.length > 0 ? (
          <Chip tone="mem" tip={COPY.tip.saved}>
            <button type="button" className="chat-chip-btn" aria-expanded={openSaved} onClick={() => setOpenSaved((v) => !v)}>
              {`${COPY.label.saved} ${rich.saved.length}`}
            </button>
          </Chip>
        ) : null}
      </div>
      {openRecalled ? (
        <ul className="chat-memrows">
          {rich.recalled.map((m) => (
            <MemoryRow key={m.id} item={m} names={projectNames} />
          ))}
        </ul>
      ) : null}
      {openSaved ? (
        <ul className="chat-memrows">
          {rich.saved.map((m) => (
            <MemoryRow key={m.id} item={m} names={projectNames} />
          ))}
        </ul>
      ) : null}
      {rich.images.map((img) => (
        <figure key={img.url} className="chat-image">
          <img src={img.url} alt={img.alt} />
        </figure>
      ))}
      <div className="chat-text">
        <Markdown text={text} />
      </div>
      {live ? (
        <span className="chat-live" data-tip={COPY.state.running}>
          <Icon name="bolt" />
        </span>
      ) : null}
    </article>
  )
}
