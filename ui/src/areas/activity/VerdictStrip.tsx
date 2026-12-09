import { toSlot } from '../../app/links'
import { toHash } from '../../app/route'
import { StateMark } from '../../ui'
import { POOL_LABEL, useBoxMemory } from '../../api/v2/boxMemory'
import { COPY } from './copy'
import type { VerdictProblem } from './verdict'

export interface VerdictSummary {
  loaded: number
  total: number
  serving: number
  free: number | null
}

export interface VerdictStripProps {
  problems: VerdictProblem[]
  summary: VerdictSummary
}

/** The card at the top of Now: what needs a look, or that nothing does, and three numbers. */
export function VerdictStrip({ problems, summary }: VerdictStripProps) {
  const box = useBoxMemory()
  const clear = problems.length === 0
  const head = clear
    ? COPY.label.quiet
    : `${problems.length} ${problems.length === 1 ? String(COPY.text.needLookOne) : String(COPY.text.needLook)}`
  return (
    <section className="ac-verdict" data-clear={clear ? 'true' : 'false'}>
      <header className="ac-verdict-head">
        <StateMark tone={clear ? 'ok' : 'err'} tip={clear ? COPY.label.quiet : COPY.text.lookSub as string} />
        <div className="ac-verdict-title">
          <b>{head}</b>
          <span>{String(clear ? COPY.text.quietSub : COPY.text.lookSub)}</span>
        </div>
        <dl className="ac-verdict-stats">
          <div>
            <dt>{COPY.label.slotsLoaded}</dt>
            <dd>{summary.total > 0 ? `${summary.loaded}/${summary.total}` : ''}</dd>
          </div>
          <div>
            <dt>{COPY.label.servingNow}</dt>
            <dd>{summary.serving}</dd>
          </div>
          <div>
            <dt>{box ? `${POOL_LABEL[box.pool]} free` : COPY.label.memFree}</dt>
            <dd>{summary.free === null ? '' : `${summary.free.toFixed(1)} GB`}</dd>
          </div>
        </dl>
      </header>
      {problems.map((p) => (
        <div key={`${p.label}-${p.tip}`} className="ac-verdict-item">
          <StateMark tone={p.tone} tip={p.tip} />
          <span className="ac-verdict-label" data-tip={p.tip} tabIndex={0}>
            {p.label}
          </span>
          <span className="ac-spacer" />
          <a className="ac-verdict-link" href={p.href} data-tip={COPY.tip.seeLog}>
            {COPY.action.log}
          </a>
          {p.slot ? (
            <a className="ac-verdict-link" href={toHash(toSlot(p.slot))} data-tip={COPY.tip.openSlot}>
              {COPY.action.slot}
            </a>
          ) : null}
        </div>
      ))}
    </section>
  )
}
