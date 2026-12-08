import type { CSSProperties } from 'react'
import type { Tone } from './StateMark'
import './Meter.css'

export interface MeterProps {
  /** `lane` colours a part by its slot's lane (data-lane); `label` is written in it. */
  parts: { key: string; value: number; tone: Tone; tip: string; lane?: string; label?: string }[]
  total: number
  /** A bordered bar with square joins, as the memory bar. */
  framed?: boolean
}

export function Meter({ parts, total, framed }: MeterProps) {
  const safe = total > 0 ? total : 1
  return (
    <div className={`u-meter${framed ? ' u-meter-framed' : ''}`} role="group">
      {parts.map((p) => (
        <span
          key={p.key}
          className={`u-meter-part u-meter-${p.tone}`}
          data-tip={p.tip}
          data-lane={p.lane}
          tabIndex={0}
          style={{ '--grow': Math.max(0, p.value) / safe } as CSSProperties}
        >
          {p.label}
        </span>
      ))}
    </div>
  )
}

export interface SparkProps {
  points: number[]
  label: string
}

export function Spark({ points, label }: SparkProps) {
  const max = Math.max(1, ...points)
  const n = points.length
  const path = points
    .map((v, i) => `${i === 0 ? 'M' : 'L'}${n > 1 ? (i / (n - 1)) * 100 : 0} ${100 - (v / max) * 100}`)
    .join(' ')
  return (
    <svg className="u-spark" viewBox="0 0 100 100" preserveAspectRatio="none" role="img" aria-label={label} data-tip={label}>
      {n > 0 ? <path d={path} fill="none" stroke="currentColor" strokeWidth="2" vectorEffect="non-scaling-stroke" /> : null}
    </svg>
  )
}
