// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { useQueryClient } from '@tanstack/react-query'
import { mount } from '../../../test/mount'
import { mockState, resolveMock } from '../../../mocks/v2/handlers'
import {
  SHARED_BANK,
  bankLabel,
  consolidationSummary,
  isPromoted,
  observationsOn,
  toBankCounts,
  toBankRow,
  toMemoryItem,
  memoryHow,
  privateBank,
  projectTag,
  datasetOf,
  useAddMemory,
  useBanks,
  useDeleteMemory,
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

describe('memory writes use the routes the box serves', () => {
  const sent = (f: ReturnType<typeof vi.fn>) => f.mock.calls.map((c) => ({ method: String((c[1] as { method?: string } | undefined)?.method ?? 'GET'), path: new URL(String(c[0]), 'http://x').pathname, body: (c[1] as { body?: string } | undefined)?.body }))

  test('test_a_bank_is_sent_as_the_namespace_the_route_knows', () => {
    expect(datasetOf(SHARED_BANK)).toBe('shared')
    expect(datasetOf(privateBank('scout'))).toBe('private:scout')
  })

  test('test_add_posts_to_memory_add_with_the_bank_as_dataset', async () => {
    const f = serveFetch()
    let run!: (b: { bank: string; text: string }) => Promise<unknown>
    const Probe = () => { run = useAddMemory().run; return null }
    const m = mount(<Probe />)
    await act(async () => { await run({ bank: SHARED_BANK, text: 'a fact' }) })
    const call = sent(f).find((c) => c.method === 'POST')
    expect(call?.path).toBe('/api/memory/add')
    expect(JSON.parse(String(call?.body))).toEqual({ text: 'a fact', dataset: 'shared' })
    m.unmount()
  })

  test('test_delete_posts_ids_to_memory_delete', async () => {
    const f = serveFetch()
    let run!: (b: { bank: string; id: string }) => Promise<unknown>
    const Probe = () => { run = useDeleteMemory().run; return null }
    const m = mount(<Probe />)
    const id = 'mem-1'
    await act(async () => { await run({ bank: SHARED_BANK, id }) })
    const call = sent(f).find((c) => c.method === 'POST')
    expect(call?.path).toBe('/api/memory/delete')
    expect(JSON.parse(String(call?.body))).toEqual({ ids: [id], dataset: 'shared' })
    // the mock answers {deleted: 1} only for an id it held, and the second delete finds nothing
    expect(resolveMock('POST', '/api/memory/delete', { ids: [id], dataset: 'shared' }, state)?.body).toEqual({ deleted: 0 })
    m.unmount()
  })

  test('test_a_deleted_memory_leaves_the_search_results', async () => {
    serveFetch()
    let run!: (b: { bank: string; id: string }) => Promise<unknown>
    let qc!: ReturnType<typeof useQueryClient>
    const key = ['memory', 'search', SHARED_BANK, 'fact']
    const Probe = () => { run = useDeleteMemory().run; qc = useQueryClient(); return null }
    const m = mount(<Probe />, { queryData: [[key, []]] })
    expect(qc.getQueryState(key)?.isInvalidated).toBe(false)
    await act(async () => { await run({ bank: SHARED_BANK, id: 'mem-1' }) })
    expect(qc.getQueryState(key)?.isInvalidated).toBe(true)
    m.unmount()
  })

  test('test_a_delete_from_an_agents_bank_names_the_bank', async () => {
    const f = serveFetch()
    let run!: (b: { bank: string; id: string }) => Promise<unknown>
    const Probe = () => { run = useDeleteMemory().run; return null }
    const m = mount(<Probe />)
    await act(async () => { await run({ bank: privateBank('scout'), id: 'x' }) })
    const call = sent(f).find((c) => c.method === 'POST')
    expect(JSON.parse(String(call?.body))).toEqual({ ids: ['x'], dataset: 'hal0:agent:scout' })
    m.unmount()
  })

  test('test_a_refused_delete_carries_the_servers_words', async () => {
    serveFetch()
    let run!: (b: { bank: string; id: string }) => Promise<unknown>
    const Probe = () => { run = useDeleteMemory().run; return null }
    const m = mount(<Probe />)
    let message = ''
    await act(async () => { await run({ bank: 'hal0:private', id: 'x' }).catch((e: Error) => { message = e.message }) })
    expect(message).toContain('unknown namespace')
    m.unmount()
  })

  test('test_the_mock_refuses_what_the_box_refuses', () => {
    const s = mockState()
    expect(resolveMock('POST', '/api/memory2/save', { text: 'x' }, s)?.status).toBe(403)
    expect(resolveMock('DELETE', '/api/memory/banks/hal0%3Ashared/memories/mem-1', null, s)?.status).toBe(405)
    expect(resolveMock('POST', '/api/memory/add', { text: 'x', source: 'me' }, s)?.status).toBe(400)
    expect(resolveMock('POST', '/api/memory/add', { text: 'x', dataset: 'hal0:shared' }, s)?.status).toBe(400)
    expect(resolveMock('POST', '/api/memory/delete', { ids: [] }, s)?.status).toBe(400)
    expect(resolveMock('POST', '/api/memory/delete', { ids: ['x'], dataset: 'private:scout' }, s)?.status).toBe(400)
    expect(resolveMock('POST', '/api/memory/delete', { ids: ['x'], dataset: 'hal0:agent:UPPER' }, s)?.status).toBe(400)
  })
})
