import { describe, expect, test } from 'vitest'
import type { MemoryItem } from '../../../api/v2/types'
import { EMPTY_FILTERS, PAGE_SIZE, applyFilters, dayOf, kindSet, pageOf, sortItems, toggleKind } from '../filter'
import { LABEL_MIN_R, MAP_H, MAP_W, layoutBubbles, shortTagLabel } from '../tag-map'
import { indexAt } from '../DensityStrip'

const item = (id: string, over: Partial<MemoryItem> = {}): MemoryItem => ({
  id,
  text: id,
  bank: 'b',
  tags: [],
  kind: 'fact',
  agent: '',
  created_at: '2026-12-08T09:00:00Z',
  ...over,
})

describe('kind filter', () => {
  test('kinds toggle independently and all three on is stored as none', () => {
    expect([...kindSet('fact,event')].sort()).toEqual(['event', 'fact'])
    expect(toggleKind('', 'fact')).toBe('fact')
    expect(toggleKind('fact', 'event')).toBe('fact,event')
    expect(toggleKind('fact,event', 'fact')).toBe('event')
    expect(toggleKind('fact,event', 'learned')).toBe('')
    expect([...kindSet('bogus')]).toEqual([])
  })

  test('a pair of kinds shows both and not the third', () => {
    const rows = [item('a'), item('b', { kind: 'event' }), item('c', { kind: 'learned' })]
    expect(applyFilters(rows, { ...EMPTY_FILTERS, kind: 'fact,event' }).map((m) => m.id)).toEqual(['a', 'b'])
  })
})

describe('dates and documents', () => {
  const rows = [
    item('a', { created_at: '2026-12-01T23:59:00Z', document_id: 'd1' }),
    item('b', { created_at: '2026-12-05T00:00:00Z', document_id: 'd2' }),
    item('c', { created_at: '2026-12-08T12:00:00Z', document_id: 'd1' }),
    item('d', { created_at: 'not a date' }),
  ]
  test('the day of a time', () => {
    expect(dayOf('2026-12-05T00:00:00Z')).toBe('2026-12-05')
    expect(dayOf('nope')).toBe('')
  })
  test('from and to are whole days, both ends included, and an undated memory drops out', () => {
    expect(applyFilters(rows, { ...EMPTY_FILTERS, from: '2026-12-05', to: '2026-12-08' }).map((m) => m.id)).toEqual(['b', 'c'])
    expect(applyFilters(rows, { ...EMPTY_FILTERS, to: '2026-12-01' }).map((m) => m.id)).toEqual(['a'])
  })
  test('a focused document keeps only its memories', () => {
    expect(applyFilters(rows, { ...EMPTY_FILTERS, src: 'd1' }).map((m) => m.id)).toEqual(['a', 'c'])
  })
})

describe('paging', () => {
  const rows = Array.from({ length: 23 }, (_, i) => i)
  test('ten to a page, with the range', () => {
    expect(PAGE_SIZE).toBe(10)
    expect(pageOf(rows, 1)).toMatchObject({ pages: 3, first: 1, last: 10, page: 1 })
    expect(pageOf(rows, 3)).toMatchObject({ first: 21, last: 23, page: 3 })
  })
  test('a page past the end is the last page, and nothing is page one of one', () => {
    expect(pageOf(rows, 99).page).toBe(3)
    expect(pageOf(rows, -4).page).toBe(1)
    expect(pageOf([], 1)).toMatchObject({ pages: 1, first: 0, last: 0, rows: [] })
  })
})

describe('sort', () => {
  const rows = [item('old', { created_at: '2026-12-01T00:00:00Z' }), item('new', { created_at: '2026-12-08T00:00:00Z' }), item('mid', { created_at: '2026-12-04T00:00:00Z' })]
  test('newest first', () => {
    expect(sortItems(rows, 'newest', []).map((m) => m.id)).toEqual(['new', 'mid', 'old'])
  })
  test('most connected first, the unranked after, newest first among them', () => {
    expect(sortItems(rows, 'connected', ['old']).map((m) => m.id)).toEqual(['old', 'new', 'mid'])
  })
  test('most connected with no ranking yet is newest first', () => {
    expect(sortItems(rows, 'connected', []).map((m) => m.id)).toEqual(['new', 'mid', 'old'])
  })
})

describe('tag map', () => {
  test('a tag loses its namespace and is cut at 16 letters; the whole tag stays when nothing is left', () => {
    expect(shortTagLabel('project:website')).toBe('website')
    expect(shortTagLabel('session:019f8563-e830-4c2a')).toBe('019f8563-e830-4…')
    expect(shortTagLabel('plain')).toBe('plain')
    expect(shortTagLabel('ns:')).toBe('ns:')
  })
  test('bubbles stay inside the map and do not touch', () => {
    const tags = Array.from({ length: 30 }, (_, i) => ({ tag: `t${i}`, count: 30 - i }))
    const b = layoutBubbles(tags)
    expect(b.length).toBeGreaterThanOrEqual(25)
    for (const x of b) {
      expect(x.x - x.r).toBeGreaterThan(0)
      expect(x.x + x.r).toBeLessThan(MAP_W)
      expect(x.y - x.r).toBeGreaterThan(0)
      expect(x.y + x.r).toBeLessThan(MAP_H)
    }
    for (let i = 0; i < b.length; i += 1) for (let j = i + 1; j < b.length; j += 1) expect(Math.hypot(b[i].x - b[j].x, b[i].y - b[j].y)).toBeGreaterThan(b[i].r + b[j].r)
    expect(b[0].r).toBeGreaterThanOrEqual(LABEL_MIN_R)
  })
  test('no tags, no bubbles', () => {
    expect(layoutBubbles([])).toEqual([])
  })
})

describe('density strip', () => {
  test('the bar under the pointer is clamped to the strip', () => {
    expect(indexAt(50, 0, 300, 30)).toBe(5)
    expect(indexAt(-20, 0, 300, 30)).toBe(0)
    expect(indexAt(900, 0, 300, 30)).toBe(29)
    expect(indexAt(10, 0, 0, 30)).toBe(0)
  })
})
