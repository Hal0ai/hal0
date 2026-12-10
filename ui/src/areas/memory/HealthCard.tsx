import { Button, CopyButton, StateMark, Unavailable, relTime, type Tone } from '../../ui'
import type { HealthRead, MemoryHealthReport } from '../../api/v2/memory'
import { COPY, text } from './copy'
import {
  buildPath,
  embedderNotice,
  embedderView,
  healthVerdict,
  type PathStep,
  type Segment,
  type Chip,
  type StepLinkTarget,
} from './health'

export interface HealthCardProps {
  /** What the health route said; the card draws every state it can be in. */
  read: { status: 'loading' } | { status: 'ok'; data: HealthRead } | { status: 'unavailable'; reason: string; retry(): void }
  /** A read is in flight (a recheck, or the poll). */
  checking: boolean
  /** Reload the answer now. */
  recheck: () => void
  onGo: (to: StepLinkTarget) => void
}

const LINK_LABEL: Record<StepLinkTarget, string> = { slots: COPY.action.openSlots, models: COPY.action.openModelsLink, knowledge: COPY.action.openKnowledge }

const MARK: Record<Chip['tone'], Tone> = { ok: 'ok', warn: 'warn', err: 'err', info: 'idle', neutral: 'idle' }

/** A verdict or step word, as a mark: the word is the mark's tip. */
function Mark({ chip }: { chip: Chip }) {
  return <StateMark tone={MARK[chip.tone]} tip={chip.word} />
}

function Segments({ segments }: { segments: Segment[] }) {
  return (
    <>
      {segments.map((s, at) => {
        if (typeof s === 'string') return s
        if ('code' in s) {
          return (
            <span className="mm-hp-code" key={at}>
              {s.code}
            </span>
          )
        }
        return (
          <b className="mm-hp-em" key={at}>
            {s.em}
          </b>
        )
      })}
    </>
  )
}

function Command({ command, note }: { command: string; note: string }) {
  return (
    <div className="mm-hp-extra">
      <span className="mm-hp-eyebrow">{COPY.label.commandToReview}</span>
      <div className="mm-hp-cmd">
        <code>{command}</code>
        <CopyButton value={command} label={COPY.label.copyCommand} />
      </div>
      <span className="mm-hp-note">{note}</span>
    </div>
  )
}

function Check() {
  return <span className="mm-hp-tick" aria-hidden="true" />
}

function ClearRow({ step, numbered }: { step: PathStep; numbered: boolean }) {
  return (
    <li className="mm-hp-step mm-hp-clear" data-step={step.id} data-state="clear">
      <Check />
      <p className="mm-hp-line">
        <span className="mm-hp-eyebrow">{text.stepClear(step.position, numbered ? step.of : null)}</span>{' '}
        <b>{step.title}</b> <Segments segments={step.body} />
        {step.note ? ` ${step.note}` : null}
      </p>
    </li>
  )
}

function OpenRow({ step, onGo }: { step: PathStep; onGo: (to: StepLinkTarget) => void }) {
  const current = step.state === 'current'
  return (
    <li className={current ? 'mm-hp-step mm-hp-current' : 'mm-hp-step'} data-step={step.id} data-state={step.state} aria-current={current ? 'step' : undefined}>
      <span className="mm-hp-marker" aria-hidden="true">
        {step.position}
      </span>
      <div className="mm-hp-main">
        <div className="mm-hp-head">
          <span className="mm-hp-eyebrow">{text.stepOf(step.position, step.of, current)}</span>
          {step.chip ? <Mark chip={step.chip} /> : null}
        </div>
        <b className="mm-hp-title">{step.title}</b>
        <p className="mm-hp-body" data-testid={`mm-hp-${step.id}-text`}>
          <Segments segments={step.body} />
        </p>
        {step.waitsOn ? <span className="mm-hp-note">{`${step.waitsOn}.`}</span> : null}
        {step.figures.length > 0 ? (
          <dl className="mm-hp-figs">
            {step.figures.map((f) => (
              <div key={f.label}>
                <dt>{f.label}</dt>
                <dd>{f.value}</dd>
              </div>
            ))}
          </dl>
        ) : null}
        {current && step.errors.length > 0 ? (
          <div className="mm-hp-extra">
            <span className="mm-hp-eyebrow">{COPY.label.whatReported}</span>
            <ul className="mm-hp-errors">
              {step.errors.map((g) => (
                <li key={g.message}>
                  <span className="mm-hp-code">{g.message}</span> {text.seenTimes(g.count)}
                </li>
              ))}
            </ul>
          </div>
        ) : null}
        {step.command ? <Command command={step.command.command} note={step.command.note} /> : null}
        {step.note ? <span className="mm-hp-note">{step.note}</span> : null}
        {step.links.length > 0 ? (
          <div className="mm-hp-links">
            {step.links.map((l) => (
              <Button key={l.to} variant="ghost" size="sm" onClick={() => onGo(l.to)}>
                {LINK_LABEL[l.to]}
              </Button>
            ))}
          </div>
        ) : null}
      </div>
    </li>
  )
}

function Ready({ report, checking, recheck, onGo }: { report: MemoryHealthReport } & Pick<HealthCardProps, 'checking' | 'recheck' | 'onGo'>) {
  const path = buildPath(report)
  const verdict = healthVerdict(report, path)
  const attention = verdict.kind === 'attention'
  const note = embedderNotice(embedderView(report.embedder))
  const checked = report.checked_at ? relTime(report.checked_at, new Date()) : null
  const List = attention ? 'ol' : 'ul'
  return (
    <section className="mm-hp" aria-label={COPY.label.health} data-testid="mm-health" data-state={verdict.kind} data-incomplete={verdict.qualifier ? 'true' : undefined}>
      <div className="mm-hp-top">
        <div className="mm-hp-lead">
          <span className="mm-hp-eyebrow">{COPY.label.health}</span>
          <b className="mm-hp-title" data-testid="mm-health-lead">
            {verdict.lead}
          </b>
          <span className="mm-hp-body" data-testid="mm-health-detail">
            {verdict.detail}
          </span>
          {verdict.qualifier ? (
            <span className="mm-hp-body" data-testid="mm-health-qualifier">
              {verdict.qualifier}
            </span>
          ) : null}
        </div>
        <div className="mm-hp-side">
          {checked ? (
            <time className="mm-hp-note" dateTime={report.checked_at} data-testid="mm-health-checked">
              {text.checkedAgo(checked)}
            </time>
          ) : null}
          {verdict.chip ? <Mark chip={verdict.chip} /> : null}
          <Button variant="ghost" size="sm" icon="refresh" pending={checking} onClick={recheck}>
            {checking ? COPY.action.checking : COPY.action.checkAgain}
          </Button>
        </div>
      </div>
      {path.length > 0 ? (
        <List className="mm-hp-path" role="list" aria-label={attention ? COPY.label.healthSteps : COPY.label.healthChecked} data-testid="mm-health-path">
          {path.map((step) => (step.state === 'clear' ? <ClearRow key={step.id} step={step} numbered={attention} /> : <OpenRow key={step.id} step={step} onGo={onGo} />))}
        </List>
      ) : null}
      {note ? (
        <p className="mm-hp-quiet" data-testid="mm-health-embedder" data-kind="quiet">
          <Segments segments={note} />
        </p>
      ) : null}
    </section>
  )
}

/** Memory's health: the verdict and the repair path, or the reason there is none. */
export function HealthCard(props: HealthCardProps) {
  const { read, checking, recheck, onGo } = props
  if (read.status === 'loading') {
    return (
      <section className="mm-hp" aria-busy="true" data-testid="mm-health-loading">
        <span className="mm-hp-note">{COPY.text.healthLoading}</span>
      </section>
    )
  }
  if (read.status === 'unavailable') {
    return (
      <section className="mm-hp" data-testid="mm-health-failed">
        <Unavailable reason={String(COPY.text.healthFailed)} retry={read.retry} />
        <span className="mm-hp-note">{COPY.tip.healthFailed}</span>
      </section>
    )
  }
  const data = read.data
  if (data.kind === 'off' || data.kind === 'unsupported') {
    return (
      <section className="mm-hp" data-testid={data.kind === 'off' ? 'mm-health-off' : 'mm-health-unsupported'}>
        <b className="mm-hp-title">{data.kind === 'off' ? COPY.text.healthOff : COPY.text.healthUnsupported}</b>
        <span className="mm-hp-note">{data.kind === 'off' ? COPY.tip.healthOff : COPY.tip.healthUnsupported}</span>
      </section>
    )
  }
  if (data.kind === 'unreachable') {
    return (
      <section className="mm-hp" aria-label={COPY.label.health} data-testid="mm-health-unreachable">
        <div className="mm-hp-top">
          <div className="mm-hp-lead">
            <span className="mm-hp-eyebrow">{COPY.label.health}</span>
            <b className="mm-hp-title">{COPY.text.healthDown}</b>
            <span className="mm-hp-body">{COPY.tip.healthDown}</span>
          </div>
          <div className="mm-hp-side">
            <StateMark tone="err" tip={COPY.label.unreachable} />
            <Button variant="ghost" size="sm" icon="refresh" pending={checking} onClick={recheck}>
              {checking ? COPY.action.checking : COPY.action.checkAgain}
            </Button>
          </div>
        </div>
        <ul className="mm-hp-path" role="list">
          <li className="mm-hp-step mm-hp-current">
            <div className="mm-hp-main">
              <b className="mm-hp-title">{COPY.text.healthDownStep}</b>
              <Command command="hal0 doctor" note={COPY.tip.doctorNote} />
            </div>
          </li>
        </ul>
      </section>
    )
  }
  return <Ready report={data.report} checking={checking} recheck={recheck} onGo={onGo} />
}
