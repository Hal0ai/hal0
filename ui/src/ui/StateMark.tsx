import './StateMark.css'

export type Tone = 'ok' | 'warn' | 'err' | 'live' | 'idle'

export interface StateMarkProps {
  tone: Tone
  tip: string
}

/** A coloured dot, or an empty circle for idle. The state word lives in the tip only. */
export function StateMark({ tone, tip }: StateMarkProps) {
  return <span className={`u-mark u-mark-${tone}`} role="img" aria-label={tip} data-tip={tip} tabIndex={0} />
}
