import { describe, expect, test } from 'vitest'
import { parseHash, toHash } from '../route'

describe('route', () => {
  test('test_empty_hash_is_chat', () => {
    expect(parseHash('')).toEqual({ area: 'chat', params: {} })
    expect(parseHash('#')).toEqual({ area: 'chat', params: {} })
  })
  test('test_unknown_area_is_chat', () => {
    expect(parseHash('#nope/x').area).toBe('chat')
  })
  test('test_round_trip_area_tab_id_params', () => {
    const r = { area: 'memory' as const, tab: 'banks', id: 'shared', params: { q: 'a b' } }
    expect(parseHash(toHash(r))).toEqual(r)
    expect(parseHash(toHash({ area: 'slots', id: 'x', params: {} }))).toEqual({ area: 'slots', tab: undefined, id: 'x', params: {} })
  })
  test('test_params_are_url_decoded_once', () => {
    expect(parseHash('#agents/a%2520b').tab).toBe('a%20b')
    expect(parseHash('#chat?x=%2541').params.x).toBe('%41')
  })
})
