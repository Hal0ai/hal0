// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { canSee, chatSlots, groupSessions, useSessions } from '../chat'
import type { Session, SlotLike } from '../types'

const NOW = new Date('2026-12-09T12:00:00Z') // a Wednesday
const session = (id: string, updated_at: string, project: string | null = null, agent = 'hal0'): Session => ({
  id,
  title: id,
  agent,
  project,
  updated_at,
})

const slot = (name: string, type: string, labels?: string[]): SlotLike =>
  ({ name, type, labels, device: 'gpu-rocm', model: 'qwen3.8-27b-q4_k_m', state: 'loaded', metrics: {} }) as unknown as SlotLike

function Probe() {
  const q = useSessions()
  return <span id="s">{q.status === 'ok' ? `ok:${q.data.length}` : q.status === 'unavailable' ? `unavailable:${q.reason}` : 'loading'}</span>
}

afterEach(() => vi.unstubAllGlobals())

describe('session grouping', () => {
  test('test_group_by_date_buckets', () => {
    const list = [
      session('a', '2026-12-09T08:00:00Z'),
      session('b', '2026-12-08T08:00:00Z'),
      session('c', '2026-12-07T08:00:00Z'),
      session('d', '2026-11-30T08:00:00Z'),
    ]
    const groups = groupSessions(list, 'date', NOW)
    expect(groups.map((g) => g.key)).toEqual(['today', 'yesterday', 'week', 'older'])
    expect(groups.map((g) => g.rows.map((r) => r.id))).toEqual([['a'], ['b'], ['c'], ['d']])
  })

  test('test_group_by_project_and_by_agent', () => {
    const list = [
      session('a', '2026-12-09T08:00:00Z', 'website', 'hal0'),
      session('b', '2026-12-09T08:00:00Z', 'website', 'builder'),
      session('c', '2026-12-09T08:00:00Z', null, 'hal0'),
    ]
    expect(groupSessions(list, 'project', NOW).map((g) => [g.key, g.rows.length])).toEqual([
      ['website', 2],
      ['', 1],
    ])
    expect(groupSessions(list, 'agent', NOW).map((g) => [g.key, g.rows.length])).toEqual([
      ['hal0', 2],
      ['builder', 1],
    ])
  })
})

describe('chat slots', () => {
  test('test_chat_slots_exclude_utility_kinds', () => {
    const slots = [
      slot('agent', 'llm'),
      slot('embed', 'embedding'),
      slot('rerank', 'reranking'),
      slot('stt', 'transcription'),
      slot('tts', 'tts'),
      slot('img', 'image'),
    ]
    expect(chatSlots(slots).map((s) => s.name)).toEqual(['agent'])
  })

  test('test_can_see_reads_the_model_vision_flag', () => {
    expect(canSee(slot('agent', 'llm', ['chat']))).toBe(false)
    expect(canSee(slot('code', 'llm', ['chat', 'vision']))).toBe(true)
  })
})

describe('sessions query', () => {
  test('test_sessions_unavailable_when_route_missing', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(new Response(JSON.stringify({ error: { code: 'not_found', message: 'Not found' } }), { status: 404 })),
    )
    const m = mount(<Probe />)
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20))
    })
    expect(m.q('#s').textContent).toBe('unavailable:This part is not built yet.')
    m.unmount()
  })
})
