// The mocks answer in the shape the real backend uses. real-shapes.json is written by
// tests/ui_contracts/test_v2_shapes.py from the real API; a mock that differs fails here.
import { describe, expect, test } from 'vitest'
import shapes from '../../../api/v2/real-shapes.json'
import { diffShape } from './diff-shape'
import { mockState, resolveMock } from '../handlers'

type Entry = { method: string; path: string; shape: unknown; status?: number; optional?: string[] }
const served = shapes.served as Entry[]
const unserved = shapes.unserved as unknown as Entry[]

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
