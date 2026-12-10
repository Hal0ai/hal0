import { useRef, useState, type PointerEvent } from 'react'
import { Icon, count } from '../../ui'
import type { DayBucket } from '../../api/v2/memory'
import { dayOf, shortDate } from './filter'
import { COPY, text } from './copy'

export interface DensityStripProps {
  days: DayBucket[]
  /** The brush as days (`YYYY-MM-DD`): both empty when none. */
  from: string
  to: string
  onBrush: (from: string, to: string) => void
}

const BAR = 10
const HEIGHT = 100

/** The bar under a pointer, 0 to n-1. */
export function indexAt(x: number, left: number, width: number, n: number): number {
  if (n <= 0 || width <= 0) return 0
  return Math.max(0, Math.min(n - 1, Math.floor(((x - left) / width) * n)))
}

const total = (d: DayBucket) => d.fact + d.event + d.learned

/** How many memories were written each day of the last 30. Drag across it to show only those days. */
export function DensityStrip({ days, from, to, onBrush }: DensityStripProps) {
  const n = days.length
  const keys = days.map((d) => dayOf(d.time))
  const ref = useRef<SVGSVGElement | null>(null)
  const [drag, setDrag] = useState<[number, number] | null>(null)

  const at = (k: string, fallback: number): number => {
    const i = keys.indexOf(k)
    return i < 0 ? fallback : i
  }
  const brushed: [number, number] | null = from || to ? [at(from, 0), at(to, n - 1)] : null
  const sel = drag ? ([Math.min(...drag), Math.max(...drag)] as [number, number]) : brushed
  const written = sel ? days.slice(sel[0], sel[1] + 1).reduce((s, d) => s + total(d), 0) : 0
  const max = Math.max(1, ...days.map(total))

  const set = (range: [number, number] | null) => {
    if (!range || (range[0] === 0 && range[1] === n - 1)) onBrush('', '')
    else onBrush(keys[range[0]] ?? '', keys[range[1]] ?? '')
  }
  const index = (e: PointerEvent<SVGSVGElement>) => {
    const r = ref.current?.getBoundingClientRect()
    return indexAt(e.clientX, r?.left ?? 0, r?.width ?? 0, n)
  }
  const last = (d: number): [number, number] => [Math.max(0, n - d), n - 1]
  const isLast = (d: number) => !!sel && sel[1] === n - 1 && sel[0] === Math.max(0, n - d)

  if (n === 0) return null
  return (
    <div className="mm-density">
      <div className="mm-density-head">
        <span className="mm-fig-k" data-tip={COPY.tip.density}>
          {COPY.label.when}
        </span>
        <span className="mm-presets" role="group" aria-label={COPY.label.when}>
          {([['24h', 1], ['7d', 7]] as const).map(([label, d]) => (
            <button key={label} type="button" className="mm-kind-btn" aria-pressed={isLast(d)} onClick={() => set(last(d))}>
              {label}
            </button>
          ))}
          <button type="button" className="mm-kind-btn" aria-pressed={!sel} onClick={() => onBrush('', '')}>
            30d
          </button>
        </span>
        {sel ? (
          <span className="mm-count">
            {`${shortDate(keys[sel[0]])} – ${shortDate(keys[sel[1]])} · ${text.writtenFig(count(written))}`}
            <button type="button" className="u-iconbtn" aria-label={COPY.action.clearDates} data-tip={COPY.action.clearDates} onClick={() => onBrush('', '')}>
              <Icon name="close" />
            </button>
          </span>
        ) : (
          <span className="mm-count">{COPY.text.dragToFilter}</span>
        )}
      </div>
      <svg
        ref={ref}
        className="mm-bars"
        viewBox={`0 0 ${n * BAR} ${HEIGHT}`}
        preserveAspectRatio="none"
        role="img"
        aria-label={text.densityLabel(n)}
        onPointerDown={(e) => {
          const i = index(e)
          setDrag([i, i])
        }}
        onPointerMove={(e) => drag && setDrag([drag[0], index(e)])}
        onPointerUp={() => {
          if (drag) set([Math.min(...drag), Math.max(...drag)])
          setDrag(null)
        }}
        onPointerLeave={() => {
          if (drag) set([Math.min(...drag), Math.max(...drag)])
          setDrag(null)
        }}
      >
        {days.map((d, i) => {
          const v = total(d)
          const h = Math.max(v > 0 ? 5 : 2, (v / max) * HEIGHT)
          const inside = !sel || (i >= sel[0] && i <= sel[1])
          return <rect key={d.time} className={inside ? 'mm-bar mm-bar-in' : 'mm-bar'} x={i * BAR + 1} y={HEIGHT - h} width={BAR - 2} height={h} data-tip={`${shortDate(d.time)} · ${count(v)}`} />
        })}
        {sel ? <rect className="mm-brush" x={sel[0] * BAR} y={0} width={(sel[1] - sel[0] + 1) * BAR} height={HEIGHT} /> : null}
      </svg>
    </div>
  )
}
