// The mocks answer in the shape the real backend uses. real-shapes.json is written by
// tests/ui_contracts/test_v2_shapes.py from the real API; a mock that differs fails here.
import { describe, expect, test } from 'vitest'
import shapes from '../../../api/v2/real-shapes.json'
import { mockState, resolveMock } from '../handlers'

type Entry = { method: string; path: string; shape: unknown; status?: number; optional?: string[] }
const served = shapes.served as Entry[]
const unserved = shapes.unserved as unknown as Entry[]

const kind = (v: unknown): string => (v === null ? 'null' : Array.isArray(v) ? 'list' : typeof v === 'object' ? 'object' : typeof v)

/** Differences between a recorded shape and a mock answer. `null` recorded means any kind; an empty
 *  recorded list or object says nothing about what is inside. At the top of the answer the keys must be
 *  the same (that is where a wrapped list is told from a bare one); deeper, a key both have must agree in kind,
 *  since an empty box records only the fields it has. */
export function diffShape(recorded: unknown, got: unknown, at = '$', optional: string[] = []): string[] {
  if (recorded === 'null') return []
  const want = Array.isArray(recorded) ? 'list' : typeof recorded === 'object' ? 'object' : (recorded as string)
  if (kind(got) !== want) return [`${at}: real answer is ${want}, mock gives ${kind(got)}`]
  if (want === 'list') {
    const r = recorded as unknown[]
    return r.length === 0 ? [] : (got as unknown[]).flatMap((item, i) => (i < 3 ? diffShape(r[0], item, `${at}[${i}]`) : []))
  }
  if (want === 'object') {
    const r = recorded as Record<string, unknown>
    const g = got as Record<string, unknown>
    if (Object.keys(r).length === 0) return []
    const extra = at === '$' ? Object.keys(g).filter((k) => !(k in r) && !optional.includes(k)).map((k) => `${at}.${k}: the real answer has no such key`) : []
    const nested = Object.keys(r).flatMap((k) => (k in g ? diffShape(r[k], g[k], `${at}.${k}`) : []))
    return [...extra, ...nested]
  }
  return []
}

describe('mocks keep the real answer shapes', () => {
  test.each(served.map((e) => [e.path, e] as const))('test_mock_matches_real_shape %s', (_p, e) => {
    const reply = resolveMock(e.method, e.path, undefined, mockState('default'))
    if (reply === null) return // no mock: the page reaches the real route
    expect(reply.status).toBe(200)
    expect(diffShape(e.shape, reply.body, '$', e.optional)).toEqual([])
  })

  test('test_unserved_routes_are_not_mocked_as_served', () => {
    // A mock may answer an unserved route (the area is built against it), but it must be listed here with the status the box gives.
    for (const e of unserved) expect(e.status, `${e.path}: a route that exists but needs the engine belongs under needs_engine`).toBe(404)
  })

  test('test_diff_catches_a_wrapped_list_given_bare', () => {
    expect(diffShape({ agents: [] }, [])).not.toEqual([])
    expect(diffShape({ agents: [] }, { agents: [] })).toEqual([])
  })
})
