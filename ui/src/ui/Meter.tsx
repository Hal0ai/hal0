import type { CSSProperties } from 'react'
import type { Tone } from './StateMark'
import './Meter.css'

export interface MeterProps {
  parts: { key: string; value: number; tone: Tone; tip: string }[]
  total: number
}

export function Meter({ parts, total }: MeterProps) {
  const safe = total > 0 ? total : 1
  return (
    <div className="u-meter" role="group">
      {parts.map((p) => (
        <span
          key={p.key}
          className={`u-meter-part u-meter-${p.tone}`}
          data-tip={p.tip}
          tabIndex={0}
          style={{ '--grow': Math.max(0, p.value) / safe } as CSSProperties}
        />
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
