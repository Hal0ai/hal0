// A turn of an agent's reply: the route line, the tools it called, what it recalled and saved,
// the images it made, and the text itself.
import { useState } from 'react'
import type { RichState } from '../../api/v2/types'
import type { Turn } from '../../api/v2/chat'
import { useDeleteMemory } from '../../api/v2/memory'
import { ApprovalCard } from '../../features/runs/ApprovalCard'
import { Chip, Icon, StateMark, duration } from '../../ui'
import { COPY } from './copy'
import { Markdown } from './Markdown'
import { MergeSlot, RunTreeSlot, StoppedSlot } from './RunSlot'
import { RouteLine } from './RouteLine'
import { TagChip } from './TagChip'
import './thread.css'

export interface RichTurnProps {
  turn: Turn
  text: string
  rich: RichState
  live: boolean
  /** The name of a project, when the area knows it, for the project tag. */
  projectNames?: Record<string, string>
  onOpenGrants?(agent: string): void
}

/** One tool call. A row with something to show opens to its input and output. */
function StepRow({ s }: { s: RichState['steps'][number] }) {
  const [open, setOpen] = useState(false)
  const body = Boolean(s.args || s.output)
  const head = (
    <>
      <StateMark
        tone={s.skipped ? 'idle' : s.state === 'running' ? 'live' : s.state === 'ok' ? 'ok' : 'err'}
        tip={s.skipped ? COPY.state.skipped : s.state === 'running' ? COPY.state.running : s.state === 'ok' ? COPY.state.done : COPY.state.failed}
      />
      <span className="chat-step-name">{s.name}</span>
      <span className="chat-step-summary">{s.summary}</span>
      {s.skipped ? <span className="chat-step-skip">{COPY.label.skipped}</span> : null}
      {s.duration_ms !== null ? <span className="chat-step-time">{duration(s.duration_ms / 1000)}</span> : null}
    </>
  )
  return (
    <li className={`chat-step${s.skipped ? ' chat-step-skipped' : ''}`}>
      {body ? (
        <button type="button" className="chat-step-head" aria-expanded={open} onClick={() => setOpen((v) => !v)}>
          {head}
        </button>
      ) : (
        <div className="chat-step-head">{head}</div>
      )}
      {s.state === 'running' ? <span className="chat-step-bar" role="progressbar" aria-label={s.name} /> : null}
      {open ? (
        <div className="chat-step-body">
          {s.args ? (
            <div>
              <b>{COPY.label.args}</b> <code>{s.args}</code>
            </div>
          ) : null}
          {s.output ? (
            <div>
              <b>{COPY.label.output}</b>
              <pre>{s.output}</pre>
            </div>
          ) : null}
        </div>
      ) : null}
    </li>
  )
}

/** The tools the agent called, one row each, with the state as a mark. */
function Steps({ steps }: { steps: RichState['steps'] }) {
  if (steps.length === 0) return null
  return (
    <ol className="chat-steps">
      {steps.map((s) => (
        <StepRow key={s.tool_id} s={s} />
      ))}
    </ol>
  )
}

/** One memory: the bank it lives in, its text, why it came up, how well it matched, and its tags. */
function MemoryRow({ item, names, onForget }: { item: RichState['recalled'][number]; names?: Record<string, string>; onForget?(): void }) {
  return (
    <li className="chat-memrow">
      <span className="chat-mem-bank">{item.bank === 'shared' || item.bank.endsWith(':shared') ? COPY.label.shared : COPY.label.private}</span>
      <span className="chat-mem-text">
        {item.text}
        {item.why ? <span className="chat-mem-why">{item.why}</span> : null}
      </span>
      {typeof item.score === 'number' ? <span className="chat-mem-score">{`${Math.round(item.score * 100)}% ${COPY.label.match}`}</span> : null}
      {item.tags.length > 0 ? (
        <span className="chat-mem-tags">
          {item.tags.map((t) => (
            <TagChip key={t} tag={t} names={names} />
          ))}
        </span>
      ) : null}
      {onForget ? (
        <button type="button" className="chat-forget" onClick={onForget}>
          {COPY.label.forget}
        </button>
      ) : null}
    </li>
  )
}

/** A saved memory the operator can take back, once. */
function SavedRow({ item, names }: { item: RichState['saved'][number]; names?: Record<string, string> }) {
  const del = useDeleteMemory()
  const [gone, setGone] = useState(false)
  if (gone) return <li className="chat-memrow chat-mem-gone">{`${item.text} · ${COPY.label.forgotten}`}</li>
  const forget = async () => {
    try {
      await del.run({ bank: item.bank, id: item.id })
      setGone(true)
    } catch {
      /* the row stays; the memory is still there */
    }
  }
  return <MemoryRow item={item} names={names} onForget={item.id && item.bank ? () => void forget() : undefined} />
}

/** A generated image: click to open it large, save it from the caption. */
function Figure({ img }: { img: RichState['images'][number] }) {
  const [big, setBig] = useState(false)
  return (
    <figure className="chat-image">
      <button type="button" className="chat-image-open" onClick={() => setBig(true)}>
        <img src={img.url} alt={img.alt} />
      </button>
      <figcaption>
        <span>{img.alt}</span>
        <a className="chat-image-dl" href={img.url} download>
          {COPY.label.download}
        </a>
      </figcaption>
      {big ? (
        <div className="chat-lightbox" role="dialog" aria-modal="true" aria-label={img.alt}>
          <button type="button" className="chat-lightbox-x" aria-label={COPY.label.closeImage} data-tip={COPY.label.closeImage} onClick={() => setBig(false)}>
            <img src={img.url} alt={img.alt} />
          </button>
        </div>
      ) : null}
    </figure>
  )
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
        {live && rich.recalled.length === 0 && text === '' && rich.steps.length === 0 ? (
          <Chip tone="mem" tip={COPY.tip.recalled}>
            <span role="status">{COPY.label.recalling}</span>
          </Chip>
        ) : null}
        {rich.recalled.length > 0 ? (
          <Chip tone="mem" tip={COPY.tip.recalled}>
            <button type="button" className="chat-chip-btn" aria-expanded={openRecalled} onClick={() => setOpenRecalled((v) => !v)}>
              <Icon name="recall" />
              {`${COPY.label.recalled} ${rich.recalled.length}`}
            </button>
          </Chip>
        ) : null}
        {rich.saveBlocked ? (
          <Chip tone="warn" tip={rich.saveBlocked}>
            <button type="button" className="chat-chip-btn" onClick={() => onOpenGrants?.(turn.agent ?? '')}>
              <Icon name="warn" />
              {COPY.label.notSaved}
            </button>
          </Chip>
        ) : null}
        {rich.saved.length > 0 ? (
          <Chip tone="mem" tip={COPY.tip.saved}>
            <button type="button" className="chat-chip-btn" aria-expanded={openSaved} onClick={() => setOpenSaved((v) => !v)}>
              <Icon name="save" />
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
            <SavedRow key={m.id} item={m} names={projectNames} />
          ))}
        </ul>
      ) : null}
      {rich.images.map((img) => (
        <Figure key={img.url} img={img} />
      ))}
      <div className="chat-text">
        <Markdown text={text} />
      </div>
      {live ? (
        <span className="chat-live" data-tip={COPY.state.running} role="status">
          <span className="chat-caret" aria-hidden="true" />
          <span className="chat-live-word">{COPY.label.working}</span>
        </span>
      ) : null}
      {rich.approvals
        .filter((a) => a.state !== 'pending')
        .map((a) => (
          <ApprovalCard key={a.id} approval={a} agentKind="hermes-profile" onDecide={async () => {}} />
        ))}
      <StoppedSlot runId={turn.run_id ?? null} />
      <MergeSlot runId={turn.run_id ?? null} known={rich.merge} />
    </article>
  )
}
