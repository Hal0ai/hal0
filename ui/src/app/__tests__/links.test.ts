import { readdirSync, readFileSync, statSync } from 'node:fs'
import { join } from 'node:path'
import { describe, expect, test } from 'vitest'
import {
  toAgentGrants,
  toBackends,
  toMemory,
  toPromotedMemories,
  toRunInActivity,
  toRunInChat,
  toSlot,
  toSlotLog,
} from '../links'
import { parseHash, toHash } from '../route'

const roundTrip = (r: ReturnType<typeof toSlot>) => expect(parseHash(toHash(r))).toEqual({ tab: undefined, id: undefined, ...r })

describe('links', () => {
  test('test_agent_grants_round_trips', () => {
    const r = toAgentGrants('code helper')
    expect(r).toMatchObject({ area: 'agents', id: 'code helper' })
    roundTrip(r)
  })
  test('test_run_in_activity_round_trips', () => {
    const r = toRunInActivity('run/1')
    expect(r).toMatchObject({ area: 'activity', tab: 'runs', id: 'run/1' })
    roundTrip(r)
  })
  test('test_run_in_chat_carries_session_and_run', () => {
    const r = toRunInChat('s 1', 'r1')
    expect(r.area).toBe('chat')
    expect(r.params).toEqual({ id: 's 1', run: 'r1' })
    roundTrip(r)
  })
  test('test_slot_and_log_round_trip', () => {
    expect(toSlot('chat')).toMatchObject({ area: 'slots', tab: 'slots', id: 'chat' })
    roundTrip(toSlot('chat'))
    expect(toSlotLog('chat')).toMatchObject({ area: 'activity', tab: 'logs', params: { source: 'slot:chat' } })
    roundTrip(toSlotLog('chat'))
  })
  test('test_backends_round_trips', () => {
    expect(toBackends()).toMatchObject({ area: 'slots', tab: 'backends' })
    roundTrip(toBackends())
  })
  test('test_memory_links_round_trip', () => {
    expect(toMemory('m1')).toMatchObject({ area: 'memory', tab: 'memories', id: 'm1' })
    roundTrip(toMemory('m1'))
    const p = toPromotedMemories('web')
    expect(p).toMatchObject({ area: 'memory', tab: 'memories', params: { bank: 'hal0:shared', promoted: '1', tag: 'project:web' } })
    roundTrip(p)
  })
})

function sources(dir: string): string[] {
  return readdirSync(dir).flatMap((n) => {
    const p = join(dir, n)
    if (statSync(p).isDirectory()) return n === '__tests__' ? [] : sources(p)
    return /\.(ts|tsx)$/.test(n) ? [p] : []
  })
}

describe('areas', () => {
  test('test_no_area_builds_a_cross_area_hash_by_hand', () => {
    const bad = sources('src/areas').filter((f) => /['"`]#\/?(chat|agents|slots|memory|activity|settings)\b/.test(readFileSync(f, 'utf8')))
    expect(bad).toEqual([])
  })
  test('test_slots_open_their_own_log_through_the_link_helper', () => {
    // The Logs tab reads `source`; a route built by hand sent `slot`, and opened the merged log.
    const bad = sources('src/areas/slots').filter((f) => /tab:\s*['"`]logs['"`]/.test(readFileSync(f, 'utf8')))
    expect(bad).toEqual([])
  })
})
