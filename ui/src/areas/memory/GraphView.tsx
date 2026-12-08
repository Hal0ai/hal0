import { token } from '../../ui/tokens'
import type { MemoryItem } from '../../api/v2/types'
import { layout, linksFromTags } from './graph-layout'
import { COPY } from './copy'

export interface GraphViewProps {
  items: MemoryItem[]
  onOpen: (id: string) => void
}

/** The graph's own coordinate space. The picture scales to the card; nothing here is a page length. */
const W = 760
const H = 460
const TICKS = 120

/** A short label under a node. */
function short(text: string): string {
  const words = text.replace(/[.,:;]/g, '').split(' ').filter(Boolean)
  let out = ''
  for (const w of words) {
    if ((out + ' ' + w).length > 24) break
    out = out ? `${out} ${w}` : w
  }
  return out.length < text.length ? `${out}…` : out
}

/** The memories as a graph: one node each, linked when they share a tag. */
export function GraphView({ items, onOpen }: GraphViewProps) {
  if (items.length === 0) return <p className="mm-graph-empty">{COPY.text.noGraph}</p>
  const nodes = items.map((m) => ({ id: m.id, tags: m.tags }))
  const placed = layout(nodes, linksFromTags(items), { w: W, h: H }, TICKS)
  const at = new Map(placed.map((p) => [p.id, p]))
  const links = linksFromTags(items)
  const fill = token('mem')

  return (
    <svg className="mm-graph" viewBox={`0 0 ${W} ${H}`} role="group" aria-label={COPY.label.graph}>
      {links.map((l, i) => {
        const a = at.get(l.a)
        const b = at.get(l.b)
        if (!a || !b) return null
        return <line key={`${l.a}-${l.b}-${i}`} className="mm-graph-line" x1={a.x} y1={a.y} x2={b.x} y2={b.y} />
      })}
      {items.map((m) => {
        const p = at.get(m.id)
        if (!p) return null
        return (
          <g
            key={m.id}
            className="mm-graph-node"
            role="button"
            tabIndex={0}
            aria-label={m.text}
            data-tip={m.text}
            onClick={() => onOpen(m.id)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault()
                onOpen(m.id)
              }
            }}
          >
            <circle cx={p.x} cy={p.y} r={6} fill={fill} />
            <text className="mm-graph-label" x={p.x} y={p.y + 18} textAnchor="middle">
              {short(m.text)}
            </text>
          </g>
        )
      })}
    </svg>
  )
}
