import type { CSSProperties } from 'react'
import './AieGrid.css'

/** The columns of the NPU array and the rows of tiles in each, as the 1.9 band drew them. */
export const AIE_COLS = 8
export const AIE_ROWS = 4

export interface AieOwner {
  name: string
  /** A CSS colour (a token reference). */
  hue: string
  serving: boolean
}

export interface AieGridProps {
  /** One owner per column (length 8); the same object across the columns one slot holds; null = free. */
  owners: ReadonlyArray<AieOwner | null>
  /** False greys the grid: the probe could not read the columns. */
  available: boolean
  /** 0..1, how hard the NPU is working; it sets how fast the claimed tiles breathe. */
  act?: number
  shared?: boolean
  /** The word for a column nobody holds. */
  freeLabel: string
  label: string
}

/** A pseudo-random number in [0,1) from a seed, stable across renders. */
const hash01 = (n: number): number => {
  const x = Math.sin(n) * 43758.5453
  return x - Math.floor(x)
}

/** The breathing of one claimed tile: opacity swing, period and phase. The aggregate level is real; the
 *  per-tile spread is decoration, since the kernel keeps no per-tile counter. */
export function tileAnim(act: number, base: number, c: number, r: number): Record<string, string> {
  const amp = Math.min(0.45, 0.05 + 0.6 * act)
  const ppm = 3 + 46 * act
  const baseDur = 60 / ppm
  const spread = 0.3 + 0.5 * act
  const dur = baseDur * (1 - spread / 2 + hash01(c * 12.9898 + r * 78.233) * spread)
  return {
    '--lo': String(Math.max(0.06, base - amp).toFixed(3)),
    '--hi': String(Math.min(1, base + amp).toFixed(3)),
    '--dur': `${dur.toFixed(2)}s`,
    '--delay': `${(-hash01(c * 39.346 + r * 11.135) * dur).toFixed(2)}s`,
  }
}

/** Runs of consecutive columns with the same owner. */
export function aieParts(owners: ReadonlyArray<AieOwner | null>): { start: number; span: number; owner: AieOwner | null }[] {
  const parts: { start: number; span: number; owner: AieOwner | null }[] = []
  let i = 0
  while (i < owners.length) {
    const owner = owners[i]
    let span = 1
    while (i + span < owners.length && owners[i + span] === owner) span++
    parts.push({ start: i, span, owner })
    i += span
  }
  return parts
}

/** The AIE tile grid: 4 rows by 8 columns, the claimed columns in their owner's hue. It shows ALLOCATED
 *  columns, never per-tile load. */
export function AieGrid({ owners, available, act = 0, shared = false, freeLabel, label }: AieGridProps) {
  const cols = Array.from({ length: AIE_COLS }, (_, c) => c)
  const rows = Array.from({ length: AIE_ROWS }, (_, r) => r)
  return (
    <div className={`u-aie${available ? '' : ' u-aie-off'}${shared ? ' u-aie-shared' : ''}`} role="img" aria-label={label} data-testid="aie-grid" data-shared={shared ? 'true' : 'false'}>
      <div className="u-aie-heads" aria-hidden="true">
        {cols.map((c) => <span key={c}>{c}</span>)}
      </div>
      <div className="u-aie-cols">
        {cols.map((c) => {
          const owner = owners[c] ?? null
          return (
            <div className="u-aie-col" key={c} data-col={c} data-owner={owner?.name}>
              {rows.map((r) => {
                const base = !owner ? 0 : owner.serving ? 0.82 : 0.5
                const anim = owner ? tileAnim(act, base, c, r) : {}
                return (
                  <span
                    key={r}
                    className={`u-aie-tile${owner ? (owner.serving ? ' u-aie-active' : ' u-aie-claimed') : ''}`}
                    style={{ '--hue': owner?.hue, '--base': String(base), ...anim } as CSSProperties}
                  />
                )
              })}
            </div>
          )
        })}
      </div>
      <div className="u-aie-parts">
        {aieParts(owners).map((p) => (
          <span key={p.start} className={`u-aie-part${p.owner ? '' : ' u-aie-free'}`} style={{ '--span': p.span, '--hue': p.owner?.hue } as CSSProperties}>
            {p.owner ? `${p.owner.name} · ${p.span}c` : freeLabel}
          </span>
        ))}
      </div>
    </div>
  )
}
