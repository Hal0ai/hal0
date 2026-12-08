import { useMemo, useState } from 'react'
import { Icon } from '../../ui'
import { LINK_TYPES, useBankGraph, type LinkType } from '../../api/v2/memory'
import { layout } from './graph-layout'
import { COPY, text } from './copy'

export interface GraphViewProps {
  bank: string
  onOpen: (id: string) => void
}

/** The graph's own coordinate space. The picture scales to the card; nothing here is a page length. */
const W = 900
const H = 420
const TICKS = 120

const LENS_LABEL: Record<LinkType, string> = {
  entity: COPY.label.linkEntity,
  semantic: COPY.label.linkSemantic,
  temporal: COPY.label.linkTemporal,
  caused_by: COPY.label.linkCaused,
}

/** A short label under a node. */
function short(t: string): string {
  const words = t.replace(/[.,:;]/g, '').split(' ').filter(Boolean)
  let out = ''
  for (const w of words) {
    if ((out + ' ' + w).length > 24) break
    out = out ? `${out} ${w}` : w
  }
  return out.length < t.length ? `${out}…` : out
}

/** The bank as a graph: one node per memory, one line per link the engine drew, and a toggle for each kind of link. */
export function GraphView({ bank, onOpen }: GraphViewProps) {
  const q = useBankGraph(bank, true)
  const [on, setOn] = useState<Set<LinkType>>(() => new Set(LINK_TYPES))
  const [picked, setPicked] = useState<string | null>(null)
  const graph = q.status === 'ok' ? q.data : null

  const edges = useMemo(() => (graph ? graph.edges.filter((e) => on.has(e.type)) : []), [graph, on])
  const placed = useMemo(
    () => (graph ? layout(graph.nodes, graph.edges.map((e) => ({ a: e.a, b: e.b })), { w: W, h: H }, TICKS) : []),
    [graph],
  )

  if (q.status === 'loading') return <p className="mm-graph-empty">{COPY.text.searching}</p>
  if (q.status === 'unavailable') return <p className="mm-graph-empty">{q.reason}</p>
  if (!graph || graph.nodes.length === 0) return <p className="mm-graph-empty">{COPY.text.noGraph}</p>

  const at = new Map(placed.map((p) => [p.id, p]))
  const degree = new Map<string, number>()
  for (const e of edges) {
    degree.set(e.a, (degree.get(e.a) ?? 0) + 1)
    degree.set(e.b, (degree.get(e.b) ?? 0) + 1)
  }
  const pick = graph.nodes.find((n) => n.id === picked) ?? null
  const near = pick ? edges.filter((e) => e.a === pick.id || e.b === pick.id) : []
  const nameOf = (id: string) => graph.nodes.find((n) => n.id === id)?.text ?? ''
  const toggle = (t: LinkType) =>
    setOn((cur) => {
      const next = new Set(cur)
      if (next.has(t)) next.delete(t)
      else next.add(t)
      return next
    })

  return (
    <div className="mm-graph-wrap">
      <div className="mm-lens" role="group" aria-label={COPY.label.links}>
        <span className="mm-count">{text.graphHead(graph.nodes.length, edges.length)}</span>
        {LINK_TYPES.map((t) => (
          <button key={t} type="button" className="mm-lens-btn" data-link={t} aria-pressed={on.has(t)} onClick={() => toggle(t)}>
            <i className="mm-lens-swatch" />
            {LENS_LABEL[t]}
          </button>
        ))}
      </div>
      <svg className="mm-graph" viewBox={`0 0 ${W} ${H}`} role="group" aria-label={COPY.label.graph}>
        {edges.map((e, i) => {
          const a = at.get(e.a)
          const b = at.get(e.b)
          if (!a || !b) return null
          const hot = pick !== null && (e.a === pick.id || e.b === pick.id)
          return (
            <line
              key={`${e.a}-${e.b}-${e.type}-${i}`}
              className="mm-graph-line"
              data-link={e.type}
              data-hot={hot ? 'true' : undefined}
              x1={a.x}
              y1={a.y}
              x2={b.x}
              y2={b.y}
            />
          )
        })}
        {graph.nodes.map((n) => {
          const p = at.get(n.id)
          if (!p) return null
          const r = 5 + Math.min(6, degree.get(n.id) ?? 0)
          return (
            <g
              key={n.id}
              className={`mm-graph-node${n.id === picked ? ' mm-graph-node-picked' : ''}`}
              role="button"
              tabIndex={0}
              aria-pressed={n.id === picked}
              aria-label={n.text}
              data-tip={n.text}
              onClick={() => setPicked(n.id === picked ? null : n.id)}
              onKeyDown={(e) => {
                if (e.key === 'Enter' || e.key === ' ') {
                  e.preventDefault()
                  setPicked(n.id === picked ? null : n.id)
                }
              }}
            >
              <circle cx={p.x} cy={p.y} r={r} />
              <text className="mm-graph-label" x={p.x} y={p.y + r + 12} textAnchor="middle">
                {short(n.text)}
              </text>
            </g>
          )
        })}
      </svg>
      <div className="mm-graph-card">
        {pick ? (
          <>
            <p className="mm-drawer-text">{pick.text}</p>
            <ul className="mm-links">
              {near.slice(0, 6).map((e, i) => {
                const other = e.a === pick.id ? e.b : e.a
                return (
                  <li key={`${other}-${i}`}>
                    <span className="mm-lens-btn mm-lens-tag" data-link={e.type}>
                      <i className="mm-lens-swatch" />
                      {e.type === 'entity' && e.entity ? e.entity : LENS_LABEL[e.type]}
                    </span>
                    <button type="button" className="mm-link" onClick={() => setPicked(other)}>
                      <span>{nameOf(other)}</span>
                    </button>
                  </li>
                )
              })}
              {near.length === 0 ? <li className="mm-sec-body">{COPY.text.noLinksShown}</li> : null}
            </ul>
            <button type="button" className="u-btn u-btn-ghost u-btn-sm" onClick={() => onOpen(pick.id)}>
              <Icon name="right" />
              {COPY.action.open}
            </button>
          </>
        ) : (
          <p className="mm-sec-body">{COPY.text.graphPick}</p>
        )}
        {graph.more > 0 ? <p className="mm-sec-body">{text.graphMore(graph.more)}</p> : null}
      </div>
    </div>
  )
}
