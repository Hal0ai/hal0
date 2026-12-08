// @vitest-environment happy-dom
import { act, type ComponentProps } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { mockState, resolveMock } from '../../../mocks/v2/handlers'
import type { BankRow } from '../../../api/v2/memory'
import type { MemoryItem } from '../../../api/v2/types'
import { MemoryView } from '../MemoryView'
import { MemoriesTab } from '../MemoriesTab'
import { COPY } from '../copy'

const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 20)) })

async function click(el: HTMLElement): Promise<void> {
  await act(async () => {
    el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
  })
}

function serveFetch(): ReturnType<typeof vi.fn> {
  const state = mockState()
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

afterEach(() => vi.unstubAllGlobals())

const BANKS: BankRow[] = [
  { id: 'hal0:shared', name: 'shared', kind: 'shared', agent: null, consolidation: true, memories: 3, last_result: null, waiting: 0, failed: 0 },
  { id: 'hal0:agent:hal0', name: 'hal0', kind: 'private', agent: 'hal0', consolidation: false, memories: 1, last_result: null, waiting: 0, failed: 0 },
]

const ITEMS: MemoryItem[] = [
  { id: 'mem-1', text: 'The site deploys from the main branch.', bank: 'hal0:shared', tags: ['project:website', 'topic:deploy'], kind: 'fact', agent: 'hal0', install: null, run: null, promoted_from: null, created_at: '2026-12-08T09:00:00Z' },
  { id: 'mem-2', text: 'Prices come from lib/prices.ts.', bank: 'hal0:shared', tags: ['project:website', 'agent:builder'], kind: 'decision', agent: 'builder', install: 'inst-1', run: 'run-4f2b', promoted_from: null, created_at: '2026-12-08T09:00:00Z' },
  { id: 'mem-3', text: 'The pricing toggle is a client component.', bank: 'hal0:shared', tags: ['project:website'], kind: 'fact', agent: 'builder', install: 'inst-1', run: 'run-4f2b', promoted_from: 'mem-9', created_at: '2026-12-08T09:00:00Z' },
  { id: 'mem-4', text: 'Only the hal0 bank sees this one.', bank: 'hal0:agent:hal0', tags: ['topic:private'], kind: 'plan', agent: 'hal0', install: null, run: null, promoted_from: null, created_at: '2026-12-08T09:00:00Z' },
]

function tab(over: Partial<ComponentProps<typeof MemoriesTab>> = {}) {
  return {
    items: ITEMS,
    banks: BANKS,
    view: 'list' as const,
    onView: vi.fn(),
    bank: 'hal0:shared',
    filters: { tag: '', kind: '', promoted: false },
    onBank: vi.fn(),
    onFilter: vi.fn(),
    onOpen: vi.fn(),
    onAdd: vi.fn(),
    onExport: vi.fn(),
    ...over,
  }
}

describe('memories tab', () => {
  test('test_filters_round_trip_through_the_route', async () => {
    serveFetch()
    window.location.hash = ''
    const m = mount(<MemoryView route={{ area: 'memory', tab: 'memories', params: {} }} />)
    await settle()
    const kind = m.all('select')[1] as HTMLSelectElement
    await act(async () => {
      kind.value = 'decision'
      kind.dispatchEvent(new Event('change', { bubbles: true }))
    })
    expect(window.location.hash).toContain('kind=decision')
    m.unmount()
  })

  test('test_promoted_filter_shows_only_promoted', async () => {
    serveFetch()
    const m = mount(<MemoryView route={{ area: 'memory', tab: 'memories', params: { bank: 'hal0:shared', promoted: '1' } }} />)
    await settle()
    const rows = m.all('.u-list-row:not(.u-list-head)')
    expect(rows.length).toBe(1)
    expect(rows[0].textContent).toContain('The pricing toggle is a client component')
    m.unmount()
  })

  test('test_private_memory_of_another_agent_is_not_listed_for_a_selected_agent_view', async () => {
    serveFetch()
    const m = mount(<MemoryView route={{ area: 'memory', tab: 'memories', params: { bank: 'hal0:agent:hal0' } }} />)
    await settle()
    const rows = m.all('.u-list-row:not(.u-list-head)')
    expect(rows.length).toBe(2)
    expect(rows[0].textContent).toContain('Morning summaries')
    expect(m.q('.u-list').textContent).not.toContain('The site deploys')
    m.unmount()
  })

  test('test_origin_bar_links_to_the_run_in_activity', async () => {
    serveFetch()
    window.location.hash = ''
    const m = mount(<MemoryView route={{ area: 'memory', tab: 'memories', params: { bank: 'hal0:shared' } }} />)
    await settle()
    const m2 = mount(<MemoryView route={{ area: 'memory', tab: 'memories', id: 'mem-2', params: { bank: 'hal0:shared' } }} />)
    await settle()
    const open = [...document.querySelectorAll('button')].find((b) => b.textContent?.includes(COPY.action.openRun)) as HTMLElement
    expect(open).toBeTruthy()
    await click(open)
    expect(window.location.hash).toContain('#activity/runs/run-4f2b')
    m2.unmount()
    m.unmount()
  })

  test('test_promoted_item_links_to_its_source', async () => {
    serveFetch()
    window.location.hash = ''
    const m = mount(<MemoryView route={{ area: 'memory', tab: 'memories', params: { bank: 'hal0:shared' } }} />)
    await settle()
    const m2 = mount(<MemoryView route={{ area: 'memory', tab: 'memories', id: 'mem-4', params: { bank: 'hal0:shared' } }} />)
    await settle()
    const open = [...document.querySelectorAll('button')].find((b) => b.textContent?.includes(COPY.action.openSource)) as HTMLElement
    expect(open).toBeTruthy()
    await click(open)
    expect(window.location.hash).toContain('mem-5')
    m2.unmount()
    m.unmount()
  })

  test('test_run_and_install_ids_only_in_tips', () => {
    const m = mount(<MemoriesTab {...tab()} />)
    expect(m.q('.u-list').textContent).not.toContain('run-4f2b')
    expect(m.q('.u-list').textContent).not.toContain('inst-1')
    const agent = m.all('.u-list-row:not(.u-list-head) [data-col="agent"]')[1]
    expect(agent.getAttribute('data-tip')).toContain('run-4f2b')
    expect(agent.getAttribute('data-tip')).toContain('inst-1')
    m.unmount()
  })

  test('test_long_memory_text_single_line_with_tip', () => {
    const long = 'x'.repeat(200)
    const m = mount(<MemoriesTab {...tab({ items: [{ ...ITEMS[0], text: long }] })} />)
    const cell = m.q('.u-list-row:not(.u-list-head) [data-col="text"]')
    expect(cell.getAttribute('data-tip')).toBe(long)
    expect(cell.className).toContain('u-list-trunc')
    m.unmount()
  })

  test('test_no_chip_shows_raw_kind_text', () => {
    const m = mount(<MemoriesTab {...tab()} />)
    for (const chip of m.all('.u-chip')) {
      expect(chip.textContent ?? '').not.toMatch(/^[a-z]+:/)
    }
    const tags = m.all('[data-col="tags"] .u-chip')
    expect(tags.length).toBeGreaterThan(0)
    expect(tags.map((c) => c.textContent)).toContain('website')
    expect(m.q('[data-col="tags"] .u-chip[data-tip]')?.getAttribute('data-tip')).toContain('project:website')
    m.unmount()
  })

  test('test_empty_bank_needs_typed_name', async () => {
    serveFetch()
    const m = mount(<MemoryView route={{ area: 'memory', params: {} }} />)
    await settle()
    const triggers = m.all('[data-col="actions"] button')
    await click(triggers[0])
    const item = m.all('.u-menu-item').find((el) => el.textContent === COPY.action.emptyBank) as HTMLElement
    await click(item)
    await settle()
    const confirm = [...document.querySelectorAll('button')].find((b) => b.textContent === COPY.action.emptyBank) as HTMLButtonElement
    expect(confirm.disabled).toBe(true)
    const input = document.querySelector('.u-modal input') as HTMLInputElement
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set
      setter?.call(input, 'shared')
      input.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await settle()
    expect(confirm.disabled).toBe(false)
    m.unmount()
  })

  test('test_delete_failure_keeps_row', async () => {
    const fetchMock = serveFetch()
    fetchMock.mockImplementation(async (input: unknown, init?: { method?: string; body?: unknown }) => {
      const url = new URL(String(input), 'http://box.example')
      if (String(init?.method ?? 'GET') === 'DELETE') {
        return new Response(JSON.stringify({ error: { code: 'x', message: 'delete failed' } }), {
          status: 500,
          headers: { 'Content-Type': 'application/json' },
        })
      }
      const body = typeof init?.body === 'string' ? JSON.parse(init.body) : (init?.body ?? null)
      const hit = resolveMock(String(init?.method ?? 'GET'), url.pathname + url.search, body, mockState())
      return new Response(JSON.stringify(hit ? hit.body : {}), {
        status: hit ? hit.status : 404,
        headers: { 'Content-Type': 'application/json' },
      })
    })
    const m = mount(<MemoryView route={{ area: 'memory', tab: 'memories', id: 'mem-1', params: { bank: 'hal0:shared' } }} />)
    await settle()
    const before = m.all('.u-list-row:not(.u-list-head)').length
    await click(m.all('.u-list-row:not(.u-list-head) [data-col="actions"] button')[0])
    await settle()
    const del = [...document.querySelectorAll('button')].find((b) => b.textContent === COPY.action.delete) as HTMLElement
    await click(del)
    await settle()
    expect(m.all('.u-list-row:not(.u-list-head)').length).toBe(before)
    m.unmount()
  })
})
