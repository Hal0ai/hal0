// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { mockState, resolveMock } from '../../../mocks/v2/handlers'
import {
  SHARED_BANK,
  bankLabel,
  consolidationSummary,
  deleteDataset,
  isPromoted,
  observationsOn,
  toBankCounts,
  toBankRow,
  toMemoryItem,
  memoryHow,
  privateBank,
  projectTag,
  useBanks,
  useDeleteMemory,
  useMemorySearch,
  useSetBankConsolidation,
  type BankRow,
} from '../memory'
import type { MemoryItem } from '../types'

const state = mockState()

/** The mock handlers answer the routes, so the test sees the same data the UI sees. */
function serveFetch(): ReturnType<typeof vi.fn> {
  const fetchMock = vi.fn(async (input: unknown, init?: { method?: string; body?: unknown }) => {
    const url = new URL(String(input), 'http://box.example')
    const method = String(init?.method ?? 'GET')
    const body = typeof init?.body === 'string' ? JSON.parse(init.body) : (init?.body ?? null)
    const hit = resolveMock(method, url.pathname + url.search, body, state)
    return new Response(JSON.stringify(hit ? hit.body : { error: { code: 'not_found', message: 'Not found' } }), {
      status: hit ? hit.status : 404,
      headers: { 'Content-Type': 'application/json' },
    })
  })
  vi.stubGlobal('fetch', fetchMock)
  return fetchMock
}

const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 20)) })

afterEach(() => vi.unstubAllGlobals())

describe('memory hooks', () => {
  test('test_private_bank_id_is_hal0_agent_name', async () => {
    serveFetch()
    let banks: BankRow[] = []
    function Probe() {
      const q = useBanks()
      if (q.status === 'ok') banks = q.data
      return null
    }
    const m = mount(<Probe />)
    await settle()
    expect(banks.map((b) => b.id)).toContain(SHARED_BANK)
    expect(banks.map((b) => b.id)).toContain(privateBank('hal0'))
    expect(privateBank('hal0')).toBe('hal0:agent:hal0')
    expect(SHARED_BANK).toBe('hal0:shared')
    m.unmount()
  })

  test('test_summary_counts_banks_with_consolidation_on', () => {
    const banks = [
      { id: 'a', consolidation: true },
      { id: 'b', consolidation: false },
      { id: 'c', consolidation: true },
    ] as never
    expect(consolidationSummary(banks)).toEqual({ on: 2, total: 3 })
    expect(consolidationSummary([])).toEqual({ on: 0, total: 0 })
  })

  test('test_learned_memories_are_the_promoted_ones', () => {
    const base = { id: 'm', text: 't', bank: 'hal0:shared', tags: [], kind: 'fact', agent: 'hal0', created_at: '' } as MemoryItem
    expect(isPromoted(base)).toBe(false)
    expect(isPromoted({ ...base, kind: 'learned' })).toBe(true)
    expect(memoryHow({ ...base, kind: 'learned' })).toBe('consolidated')
    expect(memoryHow({ ...base, durable: false })).toBe('hook')
    expect(memoryHow(base)).toBe('asked')
  })

  test('test_project_tag_from_tags', () => {
    const base = { id: 'm', text: 't', bank: 'hal0:shared', kind: 'fact', agent: 'hal0', created_at: '' } as MemoryItem
    expect(projectTag({ ...base, tags: ['topic:repo'] })).toBeNull()
    expect(projectTag({ ...base, tags: ['topic:repo', 'project:website'] })).toBe('website')
  })

  test('test_set_consolidation_invalidates_banks', async () => {
    const fetchMock = serveFetch()
    let run: ((b: { id: string; consolidation: boolean }) => Promise<unknown>) | null = null
    let banks: BankRow[] = []
    function Probe() {
      const q = useBanks()
      if (q.status === 'ok') banks = q.data
      run = useSetBankConsolidation().run
      return null
    }
    const m = mount(<Probe />)
    await settle()
    const before = fetchMock.mock.calls.filter((c) => String(c[0]).includes('/api/memory/banks')).length
    await act(async () => {
      await run!({ id: privateBank('hal0'), consolidation: true })
    })
    await settle()
    const after = fetchMock.mock.calls.filter((c) => String(c[0]).includes('/api/memory/banks')).length
    expect(after).toBeGreaterThan(before)
    expect(banks.find((b) => b.id === privateBank('hal0'))?.consolidation).toBe(true)
    m.unmount()
  })

  test('test_bank_label_names_the_shared_bank_or_its_agent', () => {
    expect(bankLabel({ id: SHARED_BANK, name: 'shared', kind: 'shared', agent: null, consolidation: true, memories: 1 })).toBe('shared')
    expect(bankLabel({ id: privateBank('scout'), name: 'scout', kind: 'private', agent: 'scout', consolidation: false, memories: 1 })).toBe('scout')
  })

  test('test_delete_memory_uses_post_memory_delete_and_mock_rejects_old_route', async () => {
    expect(deleteDataset(SHARED_BANK)).toBe('shared')
    expect(deleteDataset(privateBank('builder'))).toBe('hal0:agent:builder')
    expect(deleteDataset('')).toBeUndefined()

    const fresh = mockState()
    expect(resolveMock('DELETE', '/api/memory/banks/hal0%3Ashared/memories/mem-1', null, fresh)).toBeNull()
    expect(resolveMock('POST', '/api/memory/delete', { ids: ['mem-1'], dataset: 'shared' }, fresh)).toEqual({
      status: 200,
      body: { deleted: 1 },
    })
    expect(resolveMock('POST', '/api/memory/delete', { ids: ['mem-5'], dataset: 'hal0:agent:builder' }, fresh)).toEqual({
      status: 200,
      body: { deleted: 1 },
    })
    expect(resolveMock('POST', '/api/memory/delete', { ids: ['mem-1'], dataset: 'bogus-bank' }, fresh)?.status).toBe(400)

    const fetchMock = serveFetch()
    let run: ((b: { bank: string; id: string }) => Promise<unknown>) | null = null
    function Probe() {
      run = useDeleteMemory().run
      return null
    }
    const m = mount(<Probe />)
    await act(async () => {
      await run!({ bank: SHARED_BANK, id: 'mem-1' })
      await run!({ bank: privateBank('builder'), id: 'mem-5' })
    })
    const deleteCalls = fetchMock.mock.calls.filter((c) => String(c[0]) === '/api/memory/delete')
    expect(deleteCalls).toHaveLength(2)
    expect(deleteCalls.map((c) => JSON.parse(String((c[1] as { body: string }).body)))).toEqual([
      { ids: ['mem-1'], dataset: 'shared' },
      { ids: ['mem-5'], dataset: 'hal0:agent:builder' },
    ])
    m.unmount()
  })

  test('test_delete_memory_invalidates_memory_search_queries', async () => {
    const fresh = mockState()
    const fetchMock = vi.fn(async (input: unknown, init?: { method?: string; body?: unknown }) => {
      const url = new URL(String(input), 'http://box.example')
      const method = String(init?.method ?? 'GET')
      const body = typeof init?.body === 'string' ? JSON.parse(init.body) : (init?.body ?? null)
      const hit = resolveMock(method, url.pathname + url.search, body, fresh)
      return new Response(JSON.stringify(hit ? hit.body : { error: { code: 'not_found', message: 'Not found' } }), {
        status: hit ? hit.status : 404,
        headers: { 'Content-Type': 'application/json' },
      })
    })
    vi.stubGlobal('fetch', fetchMock)

    let run: ((b: { bank: string; id: string }) => Promise<unknown>) | null = null
    let results: MemoryItem[] = []
    function Probe() {
      const q = useMemorySearch(SHARED_BANK, 'main branch')
      if (q.status === 'ok') results = q.data
      run = useDeleteMemory().run
      return null
    }
    const m = mount(<Probe />)
    await settle()
    expect(results.some((x) => x.id === 'mem-1')).toBe(true)
    const searchCallsBefore = fetchMock.mock.calls.filter((c) => String(c[0]).includes('/recall')).length
    await act(async () => {
      await run!({ bank: SHARED_BANK, id: 'mem-1' })
    })
    await settle()
    const searchCallsAfter = fetchMock.mock.calls.filter((c) => String(c[0]).includes('/recall')).length
    expect(searchCallsAfter).toBeGreaterThan(searchCallsBefore)
    expect(results.some((x) => x.id === 'mem-1')).toBe(false)
    m.unmount()
  })
})

describe('engine rows', () => {
  test('test_bank_row_reads_the_engine_fields', () => {
    const row = toBankRow({ bank_id: 'hal0:agent:hermes', name: 'hermes', fact_count: 61 })
    expect(row).toMatchObject({ id: 'hal0:agent:hermes', kind: 'private', agent: 'hermes', memories: 61 })
    expect(toBankRow({ bank_id: 'hal0:shared', fact_count: 0 })).toMatchObject({ kind: 'shared', agent: null })
  })

  test('test_memory_row_reads_writer_and_time_from_the_engine_row', () => {
    const m = toMemoryItem(
      { id: 'f', text: 't', fact_type: 'observation', state: 'invalidated', source_memory_ids: ['a'], metadata: { source: 'hermes' }, mentioned_at: '2026-12-08T09:00:00Z', tags: ['agent:hermes', 'kind:ephemeral', 'visibility:private'] },
      'hal0:shared',
    )
    expect(m).toMatchObject({ agent: 'hermes', kind: 'learned', durable: false, state: 'invalidated', sources: ['a'], source: 'hermes', created_at: '2026-12-08T09:00:00Z', bank: 'hal0:shared' })
  })

  test('test_counters_and_switch_come_from_stats_and_config', () => {
    expect(toBankCounts({ pending_operations: 1, pending_consolidation: 2, failed_operations: 3, failed_consolidation: 4 })).toMatchObject({ waiting: 3, failed: 7, waiting_consolidation: 2, failed_consolidation: 4, failed_operations: 3, last_consolidated_at: null })
    expect(observationsOn({ config: { enable_observations: true } })).toBe(true)
    expect(observationsOn({})).toBe(false)
  })
})
