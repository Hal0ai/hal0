import { toSlot } from '../../app/links'
import { toHash } from '../../app/route'
import { StateMark, Strip } from '../../ui'
import { COPY } from './copy'
import type { VerdictProblem } from './verdict'

export interface VerdictStripProps {
  problems: VerdictProblem[]
}

/** The one line at the top of Activity: what needs a look, or that nothing does. */
export function VerdictStrip({ problems }: VerdictStripProps) {
  if (problems.length === 0) {
    return <Strip items={[{ tone: 'ok', label: COPY.label.allClear, tip: COPY.tip.allClear }]} empty={COPY.label.allClear} />
  }
  return (
    <ul className="ac-verdict">
      {problems.map((p) => (
        <li key={`${p.label}-${p.tip}`} className="ac-verdict-item">
          <StateMark tone={p.tone} tip={p.tip} />
          <span className="ac-verdict-label" data-tip={p.tip} tabIndex={0}>
            {p.label}
          </span>
          <a className="ac-verdict-link" href={p.href} data-tip={COPY.tip.seeLog}>
            {COPY.action.log}
          </a>
          {p.slot ? (
            <a className="ac-verdict-link" href={toHash(toSlot(p.slot))} data-tip={COPY.tip.openSlot}>
              {COPY.action.slot}
            </a>
          ) : null}
        </li>
      ))}
    </ul>
  )
}
