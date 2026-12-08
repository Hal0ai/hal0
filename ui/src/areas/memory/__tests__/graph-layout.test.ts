import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'
import { layout } from '../graph-layout'

const SIZE = { w: 760, h: 460 }

function nodes(n: number) {
  return Array.from({ length: n }, (_, i) => ({ id: `m${i}` }))
}

function chain(ns: { id: string }[]) {
  return ns.slice(1).map((n, i) => ({ a: ns[i].id, b: n.id }))
}

describe('graph layout', () => {
  it('is deterministic', () => {
    const ns = nodes(12)
    const links = chain(ns)
    expect(layout(ns, links, SIZE, 120)).toEqual(layout(ns, links, SIZE, 120))
  })

  it('keeps every node inside the bounds', () => {
    const ns = nodes(40)
    for (const p of layout(ns, chain(ns), SIZE, 120)) {
      expect(p.x).toBeGreaterThanOrEqual(0)
      expect(p.x).toBeLessThanOrEqual(SIZE.w)
      expect(p.y).toBeGreaterThanOrEqual(0)
      expect(p.y).toBeLessThanOrEqual(SIZE.h)
    }
  })

  it('handles zero and one node', () => {
    expect(layout([], [], SIZE, 120)).toEqual([])
    const one = layout([{ id: 'a' }], [], SIZE, 120)
    expect(one).toHaveLength(1)
    expect(Number.isFinite(one[0].x)).toBe(true)
    expect(Number.isFinite(one[0].y)).toBe(true)
  })

  it('places 500 nodes in a fixed tick budget', () => {
    const ns = nodes(500)
    const placed = layout(ns, chain(ns), SIZE, 30)
    expect(placed).toHaveLength(500)
  })

  it('reads colours from tokens only', () => {
    const src = readFileSync(new URL('../GraphView.tsx', import.meta.url), 'utf8')
    expect(src).not.toMatch(/#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(/)
  })
})
