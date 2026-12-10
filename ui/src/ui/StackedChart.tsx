import type { CSSProperties } from 'react'
import './StackedChart.css'

export interface StackedBand {
  key: string
  /** Closed band between this series' top and the one below it (an SVG path). */
  area: string
  /** The band's top edge. */
  line: string
  hue: string
}

export interface StackedChartProps {
  bands: ReadonlyArray<StackedBand>
  /** The key kept bright; the other bands fade. */
  focus?: string | null
  /** Top of the axis, and the word shown over an empty plot. */
  yMax: number
  empty: string
  ticks: ReadonlyArray<string>
  /** One thin strip under the plot (the NPU duty), an opacity per bucket. */
  strip?: { cells: ReadonlyArray<{ opacity: number }>; hue: string; tip: string } | null
  label: string
}

const H = 96

/** Series stacked bottom-up in a fixed 1000 by 96 box stretched to its frame. The caller does the maths. */
export function StackedChart({ bands, focus = null, yMax, empty, ticks, strip = null, label }: StackedChartProps) {
  return (
    <div className="u-chart" data-testid="stacked-chart">
      <div className="u-chart-frame">
        <div className="u-chart-plot">
          <svg viewBox={`0 0 1000 ${H}`} preserveAspectRatio="none" role="img" aria-label={label}>
            {bands.map((b) => (
              <g key={b.key} data-lane={b.key} data-dim={focus && focus !== b.key ? 'true' : undefined} style={{ '--hue': b.hue } as CSSProperties}>
                <path className="u-chart-area" d={b.area} />
                <path className="u-chart-line" d={b.line} vectorEffect="non-scaling-stroke" />
              </g>
            ))}
          </svg>
          {bands.length === 0 ? <div className="u-chart-empty">{empty}</div> : null}
        </div>
        <div className="u-chart-y" aria-hidden="true">
          <span>{yMax}</span>
          <span>{yMax / 2}</span>
          <span>0</span>
        </div>
      </div>
      {strip ? (
        <div className="u-chart-strip" data-tip={strip.tip} style={{ '--hue': strip.hue } as CSSProperties}>
          {strip.cells.map((c, i) => <span key={i} style={{ '--op': String(c.opacity) } as CSSProperties} />)}
        </div>
      ) : null}
      <div className="u-chart-x" aria-hidden="true">
        {ticks.map((t) => <span key={t}>{t}</span>)}
      </div>
    </div>
  )
}
