import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'
import { layout, linksFromTags } from '../graph-layout'

const SIZE = { w: 760, h: 460 }

function nodes(n: number) {
  return Array.from({ length: n }, (_, i) => ({ id: `m${i}`, tags: [`t${i % 5}`] }))
}

describe('graph layout', () => {
  it('is deterministic', () => {
    const ns = nodes(12)
    const links = linksFromTags(ns)
    expect(layout(ns, links, SIZE, 120)).toEqual(layout(ns, links, SIZE, 120))
  })

  it('keeps every node inside the bounds', () => {
    const ns = nodes(40)
    for (const p of layout(ns, linksFromTags(ns), SIZE, 120)) {
      expect(p.x).toBeGreaterThanOrEqual(0)
      expect(p.x).toBeLessThanOrEqual(SIZE.w)
      expect(p.y).toBeGreaterThanOrEqual(0)
      expect(p.y).toBeLessThanOrEqual(SIZE.h)
    }
  })

  it('handles zero and one node', () => {
    expect(layout([], [], SIZE, 120)).toEqual([])
    const one = layout([{ id: 'a', tags: [] }], [], SIZE, 120)
    expect(one).toHaveLength(1)
    expect(Number.isFinite(one[0].x)).toBe(true)
    expect(Number.isFinite(one[0].y)).toBe(true)
  })

  it('places 500 nodes in a fixed tick budget', () => {
    const ns = nodes(500)
    const placed = layout(ns, linksFromTags(ns), SIZE, 30)
    expect(placed).toHaveLength(500)
  })

  it('links memories that share a tag', () => {
    const links = linksFromTags([
      { id: 'a', tags: ['x'] },
      { id: 'b', tags: ['x', 'y'] },
      { id: 'c', tags: ['z'] },
    ])
    expect(links).toEqual([{ a: 'a', b: 'b' }])
  })

  it('reads colours from tokens only', () => {
    const src = readFileSync(new URL('../GraphView.tsx', import.meta.url), 'utf8')
    expect(src).not.toMatch(/#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(/)
  })
})
