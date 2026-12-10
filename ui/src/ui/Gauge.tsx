import './Gauge.css'

export interface GaugeProps {
  /** 0..100, or null when the sensor gives nothing. */
  pct: number | null
  label: string
  sub?: string
}

const SIZE = 150
const STROKE = 10
const R = SIZE / 2 - STROKE - 4
const C = 2 * Math.PI * R
const ARC = C * 0.75

/** A 270 degree radial gauge, as the 1.9 NPU duty gauge. */
export function Gauge({ pct, label, sub }: GaugeProps) {
  const p = Math.max(0, Math.min(1, (pct ?? 0) / 100))
  const rotate = `rotate(135 ${SIZE / 2} ${SIZE / 2})`
  return (
    <div className="u-gauge" role="img" aria-label={`${label} ${pct == null ? '' : Math.round(pct)}`}>
      <svg viewBox={`0 0 ${SIZE} ${SIZE}`} aria-hidden="true">
        <circle className="u-gauge-track" cx={SIZE / 2} cy={SIZE / 2} r={R} strokeWidth={STROKE} strokeDasharray={`${ARC} ${C}`} strokeLinecap="round" transform={rotate} />
        <circle className="u-gauge-fill" cx={SIZE / 2} cy={SIZE / 2} r={R} strokeWidth={STROKE} strokeDasharray={`${p * ARC} ${C}`} strokeLinecap="round" transform={rotate} />
      </svg>
      <div className="u-gauge-text">
        <b>{pct == null ? '–' : `${Math.round(pct)}%`}</b>
        <span>{label}</span>
        {sub ? <i>{sub}</i> : null}
      </div>
    </div>
  )
}
