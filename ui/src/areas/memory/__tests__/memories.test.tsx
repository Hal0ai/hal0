// @vitest-environment happy-dom
import { act, type ComponentProps } from 'react'
import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { mockState, resolveMock } from '../../../mocks/v2/handlers'
import { mockMemories } from '../../../mocks/v2/memory'
import type { BankRow } from '../../../api/v2/memory'
import type { MemoryItem } from '../../../api/v2/types'
import { useToastStore } from '../../../ui/toastStore'
import { MemoryView } from '../MemoryView'
import { MemoriesTab } from '../MemoriesTab'
import { COPY } from '../copy'
import { EMPTY_FILTERS } from '../filter'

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

afterEach(() => {
  vi.unstubAllGlobals()
  document.body.innerHTML = ''
})

const wait = (ms: number) => act(async () => { await new Promise((r) => setTimeout(r, ms)) })

function type(input: HTMLInputElement, value: string): Promise<void> {
  return act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set?.call(input, value)
    input.dispatchEvent(new Event('input', { bubbles: true }))
  })
}

const rowsOf = (m: { all: (s: string) => HTMLElement[] }) => m.all('.u-list-row:not(.u-list-head)')

const BANKS: BankRow[] = [
  { id: 'hal0:shared', name: 'shared', kind: 'shared', agent: null, consolidation: true, memories: 3, last_result: null, waiting: 0, failed: 0 },
  { id: 'hal0:agent:hal0', name: 'hal0', kind: 'private', agent: 'hal0', consolidation: false, memories: 1, last_result: null, waiting: 0, failed: 0 },
]

const base = { bank: 'hal0:shared', tags: [], agent: 'hal0', created_at: '2026-12-08T09:00:00Z' }
const ITEMS: MemoryItem[] = [
  { ...base, id: 'mem-1', text: 'The site deploys from the main branch.', tags: ['project:website', 'topic:deploy', 'visibility:shared'], kind: 'fact', durable: true, state: 'valid' },
  { ...base, id: 'mem-2', text: 'Prices come from lib/prices.ts.', tags: ['project:website', 'agent:builder'], kind: 'event', agent: 'builder', durable: false, state: 'valid' },
  { ...base, id: 'mem-3', text: 'Pricing work keeps coming back to lib/prices.ts.', tags: ['project:website'], kind: 'learned', agent: '', durable: null, sources: ['mem-1', 'mem-2'], state: 'valid' },
  { ...base, id: 'mem-4', text: 'The yearly price is three months free.', tags: ['project:website'], kind: 'fact', durable: true, state: 'invalidated' },
]

function tab(over: Partial<ComponentProps<typeof MemoriesTab>> = {}) {
  return {
    items: ITEMS.filter((m) => m.state !== 'invalidated'),
    total: ITEMS.length,
    page: ITEMS,
    banks: BANKS,
    view: 'list' as const,
    searching: false,
    searchFellBack: false,
    onView: vi.fn(),
    bank: 'hal0:shared',
    filters: EMPTY_FILTERS,
    onBank: vi.fn(),
    onFilter: vi.fn(),
    onSort: vi.fn(),
    pageNo: 1,
    onPageNo: vi.fn(),
    onOpen: vi.fn(),
    onOpenId: vi.fn(),
    onAdd: vi.fn(),
    onExport: vi.fn(),
    ...over,
  }
}

describe('memories tab', () => {
  test('kind filter offers the engine kinds, with counts, and writes the route', async () => {
    serveFetch()
    window.location.hash = ''
    const m = mount(<MemoryView route={{ area: 'memory', tab: 'memories', params: { bank: 'hal0:shared' } }} />)
    await settle()
    const labels = m.all('.mm-kinds .mm-kind-btn').map((b) => b.textContent ?? '')
    expect(labels.map((l) => l.replace(/\d+$/, ''))).toEqual(['Fact', 'Event', 'Learned'])
    expect(labels.join(' ')).not.toMatch(/Decision|Outcome|Plan/)
    await click(m.all('.mm-kinds .mm-kind-btn')[2])
    expect(window.location.hash).toContain('kind=learned')
    m.unmount()
  })

  test('learned filter shows only consolidated memories', async () => {
    serveFetch()
    const m = mount(<MemoryView route={{ area: 'memory', tab: 'memories', params: { bank: 'hal0:shared', kind: 'learned' } }} />)
    await settle()
    const rows = rowsOf(m)
    expect(rows.length).toBe(1)
    expect(rows[0].textContent).toContain('Pricing work on the website keeps coming back')
    m.unmount()
  })

  test('search asks the engine and lists what it returns', async () => {
    const fetchMock = serveFetch()
    const m = mount(<MemoryView route={{ area: 'memory', tab: 'memories', params: { bank: 'hal0:shared', q: 'yearly' } }} />)
    await settle()
    const recall = fetchMock.mock.calls.find((c) => String(c[0]).endsWith('/recall'))
    expect(recall).toBeTruthy()
    expect(JSON.parse(String((recall?.[1] as { body: string }).body)).query).toBe('yearly')
    const rows = rowsOf(m)
    expect(rows.length).toBe(2)
    expect(rows.map((r) => r.textContent).join(' ')).toContain('yearly price is two months free')
    expect(rows.map((r) => r.textContent).join(' ')).not.toContain('three months free')
    m.unmount()
  })

  test('typing in the search box waits for a pause, then writes the route', async () => {
    serveFetch()
    window.location.hash = ''
    const m = mount(<MemoryView route={{ area: 'memory', tab: 'memories', params: { bank: 'hal0:shared' } }} />)
    await settle()
    await type(m.q('.mm-search input') as HTMLInputElement, 'yearly')
    expect(window.location.hash).not.toContain('q=')
    await wait(400)
    expect(window.location.hash).toContain('q=yearly')
    m.unmount()
  })

  test('search falls back to the loaded page when the engine cannot search', async () => {
    const fetchMock = serveFetch()
    const inner = fetchMock.getMockImplementation() as (a: unknown, b?: unknown) => Promise<Response>
    fetchMock.mockImplementation(async (input: unknown, init?: { method?: string; body?: unknown }) =>
      String(input).endsWith('/recall')
        ? new Response(JSON.stringify({ error: { code: 'x', message: 'down' } }), { status: 500, headers: { 'Content-Type': 'application/json' } })
        : inner(input, init),
    )
    const m = mount(<MemoryView route={{ area: 'memory', tab: 'memories', params: { bank: 'hal0:shared', q: 'client component' } }} />)
    await settle()
    const rows = rowsOf(m)
    expect(rows.length).toBe(1)
    expect(rows[0].textContent).toContain('client component')
    expect(m.q('.mm-note').textContent).toBe(COPY.tip.searchFailed)
    m.unmount()
  })

  test('private memory of another agent is not listed for a selected agent view', async () => {
    serveFetch()
    const m = mount(<MemoryView route={{ area: 'memory', tab: 'memories', params: { bank: 'hal0:agent:hal0' } }} />)
    await settle()
    const rows = rowsOf(m)
    expect(rows.length).toBe(2)
    expect(rows[0].textContent).toContain('Morning summaries')
    expect(m.q('.u-list').textContent).not.toContain('The site deploys')
    m.unmount()
  })

  test('rows show how it was saved, the kind, the agent and the date', () => {
    const m = mount(<MemoriesTab {...tab()} />)
    const rows = rowsOf(m)
    expect(rows[0].querySelector('.mm-how')?.getAttribute('data-how')).toBe('asked')
    expect(rows[1].querySelector('.mm-how')?.getAttribute('data-how')).toBe('hook')
    expect(rows[2].querySelector('.mm-how')?.getAttribute('data-how')).toBe('consolidated')
    expect(rows[0].querySelector('.mm-kind')?.textContent).toBe('Fact')
    expect(rows[1].querySelector('.mm-kind')?.textContent).toBe('Event')
    expect(rows[2].querySelector('.mm-kind')?.textContent).toBe('Learned')
    expect(rows[0].querySelector('[data-col="when"]')?.textContent).toBe('Dec 8')
    expect(rows[1].querySelector('.u-agent')?.textContent).toBe('B')
    m.unmount()
  })

  test('plumbing tags never show on a row', () => {
    const m = mount(<MemoriesTab {...tab()} />)
    expect(m.q('.u-list').textContent).not.toContain('visibility')
    m.unmount()
  })

  test('wrong memories are muted with a strip, hidden until asked for', async () => {
    const hidden = mount(<MemoriesTab {...tab()} />)
    expect(hidden.q('.u-list').textContent).not.toContain(COPY.label.markedWrong)
    hidden.unmount()
    const m = mount(<MemoriesTab {...tab({ items: ITEMS, filters: { ...EMPTY_FILTERS, wrong: true } })} />)
    expect(rowsOf(m).length).toBe(4)
    expect(rowsOf(m)[3].querySelector('.mm-wrong')?.textContent).toBe(COPY.label.markedWrong)
    m.unmount()
  })

  test('an empty bank says so and offers to add a memory', () => {
    const onAdd = vi.fn()
    const m = mount(<MemoriesTab {...tab({ items: [], total: 0, page: [], onAdd })} />)
    expect(m.q('.u-list-empty').textContent).toContain('shared is empty')
    const add = m.all('.u-list-empty button')[0]
    add.click()
    expect(onAdd).toHaveBeenCalled()
    m.unmount()
  })

  test('long memory text is one line with the whole text in the tip', () => {
    const long = 'x'.repeat(200)
    const m = mount(<MemoriesTab {...tab({ items: [{ ...ITEMS[0], text: long }] })} />)
    const cell = m.q('.u-list-row:not(.u-list-head) [data-col="text"]')
    expect(cell.getAttribute('data-tip')).toBe(long)
    expect(cell.className).toContain('u-list-trunc')
    m.unmount()
  })

  test('no chip shows a raw kind prefix', () => {
    const m = mount(<MemoriesTab {...tab()} />)
    for (const chip of m.all('[data-col="tags"] .u-chip')) expect(chip.textContent ?? '').not.toMatch(/^[a-z]+:/)
    expect(m.all('[data-col="tags"] .u-chip').map((c) => c.textContent)).toContain('website')
    m.unmount()
  })

  test('the bank picker lists every bank with its count', async () => {
    const onBank = vi.fn()
    const m = mount(<MemoriesTab {...tab({ onBank })} />)
    await click(m.q('.mm-bankpick'))
    const items = [...document.querySelectorAll<HTMLElement>('[role=menuitem]')]
    expect(items.map((i) => i.textContent)).toEqual(expect.arrayContaining([expect.stringContaining('3'), expect.stringContaining('1')]))
    await click(items[1])
    expect(onBank).toHaveBeenCalledWith('hal0:agent:hal0')
    m.unmount()
  })
})

describe('memory drawer', () => {
  test('a learned memory lists what it was made from and opens one', async () => {
    serveFetch()
    window.location.hash = ''
    const m = mount(<MemoryView route={{ area: 'memory', tab: 'memories', id: 'mem-9', params: { bank: 'hal0:shared' } }} />)
    await settle()
    const dlg = document.querySelector('[role=dialog]') as HTMLElement
    expect(dlg.textContent).toContain(COPY.label.from)
    expect(dlg.textContent).toContain(COPY.text.fromConsolidation)
    expect(dlg.textContent).toContain('Made from 2')
    const link = [...dlg.querySelectorAll<HTMLElement>('.mm-link')][0]
    await click(link)
    expect(window.location.hash).toContain('mem-2')
    m.unmount()
  })

  test('only a learned memory has a history, and it opens on demand', async () => {
    serveFetch()
    const learned = mount(<MemoryView route={{ area: 'memory', tab: 'memories', id: 'mem-9', params: { bank: 'hal0:shared' } }} />)
    await settle()
    await click(document.querySelector('.mm-hfold') as HTMLElement)
    await settle()
    expect(document.querySelector('.mm-history')?.textContent).toContain('Pricing work keeps coming back')
    learned.unmount()
    const fact = mount(<MemoryView route={{ area: 'memory', tab: 'memories', id: 'mem-1', params: { bank: 'hal0:shared' } }} />)
    await settle()
    expect(document.querySelector('.mm-hfold')).toBeNull()
    fact.unmount()
  })

  test('the footer has Edit, Mark wrong and Delete, and no Empty the bank or Export', async () => {
    serveFetch()
    const m = mount(<MemoryView route={{ area: 'memory', tab: 'memories', id: 'mem-1', params: { bank: 'hal0:shared' } }} />)
    await settle()
    const labels = [...document.querySelectorAll('.u-ov-foot button')].map((b) => b.textContent || b.getAttribute('aria-label'))
    expect(labels).toEqual([COPY.action.edit, COPY.action.markWrong, COPY.action.delete])
    m.unmount()
  })

  test('a memory marked wrong shows a strip and can be restored', async () => {
    const fetchMock = serveFetch()
    const m = mount(<MemoryView route={{ area: 'memory', tab: 'memories', id: 'mem-10', params: { bank: 'hal0:shared' } }} />)
    await settle()
    expect(document.querySelector('.mm-wrong-strip')).toBeTruthy()
    await click(document.querySelector('.mm-wrong-strip button') as HTMLElement)
    await settle()
    const patch = fetchMock.mock.calls.find((c) => (c[1] as { method?: string } | undefined)?.method === 'PATCH')
    expect(JSON.parse(String((patch?.[1] as { body: string }).body)).state).toBe('valid')
    m.unmount()
  })

  test('there is no link to a run or an install', async () => {
    serveFetch()
    const m = mount(<MemoryView route={{ area: 'memory', tab: 'memories', id: 'mem-2', params: { bank: 'hal0:shared' } }} />)
    await settle()
    const dlg = document.querySelector('[role=dialog]') as HTMLElement
    expect(dlg.textContent).not.toMatch(/Open run|Activity/)
    m.unmount()
  })

  test('delete failure keeps the row', async () => {
    const fetchMock = serveFetch()
    const inner = fetchMock.getMockImplementation() as (a: unknown, b?: unknown) => Promise<Response>
    const isDelete = (input: unknown, init?: { method?: string }) =>
      String(init?.method ?? 'GET') === 'POST' && new URL(String(input), 'http://box.example').pathname === '/api/memory/delete'
    fetchMock.mockImplementation(async (input: unknown, init?: { method?: string; body?: unknown }) =>
      isDelete(input, init)
        ? new Response(JSON.stringify({ error: { code: 'x', message: 'delete failed' } }), { status: 500, headers: { 'Content-Type': 'application/json' } })
        : inner(input, init),
    )
    const m = mount(<MemoryView route={{ area: 'memory', tab: 'memories', id: 'mem-1', params: { bank: 'hal0:shared' } }} />)
    await settle()
    const before = rowsOf(m).length
    const del = [...document.querySelectorAll('.u-ov-foot button')].find((b) => b.getAttribute('aria-label') === COPY.action.delete) as HTMLElement
    await click(del)
    await settle()
    expect(fetchMock.mock.calls.some((c) => isDelete(c[0], c[1] as { method?: string } | undefined))).toBe(false)
    const modal = document.querySelector('.u-modal') as HTMLElement
    expect(modal.textContent).toContain('Permanent - removed from recall and the graph, with a durable audit row')
    const confirm = [...modal.querySelectorAll('button')].find((b) => b.textContent === COPY.action.deleteFact) as HTMLElement
    await click(confirm)
    await settle()
    const call = fetchMock.mock.calls.find((c) => isDelete(c[0], c[1] as { method?: string } | undefined))
    expect(call).toBeDefined()
    expect(JSON.parse(String((call?.[1] as { body: string }).body))).toEqual({ ids: ['mem-1'], dataset: 'shared' })
    expect(useToastStore.getState().items.map((t) => t.text)).toContain('Delete failed: delete failed')
    expect(rowsOf(m).length).toBe(before)
    m.unmount()
  })

  test('confirming delete sends POST /api/memory/delete and removes the row', async () => {
    const fetchMock = serveFetch()
    const m = mount(<MemoryView route={{ area: 'memory', tab: 'memories', id: 'mem-1', params: { bank: 'hal0:shared' } }} />)
    await settle()
    const before = rowsOf(m).length
    const del = [...document.querySelectorAll('.u-ov-foot button')].find((b) => b.getAttribute('aria-label') === COPY.action.delete) as HTMLElement
    await click(del)
    await settle()
    const modal = document.querySelector('.u-modal') as HTMLElement
    const confirm = [...modal.querySelectorAll('button')].find((b) => b.textContent === COPY.action.deleteFact) as HTMLElement
    await click(confirm)
    await settle()
    const call = fetchMock.mock.calls.find(
      (c) =>
        String((c[1] as { method?: string } | undefined)?.method ?? 'GET') === 'POST' &&
        new URL(String(c[0]), 'http://box.example').pathname === '/api/memory/delete',
    )
    expect(call).toBeDefined()
    expect(JSON.parse(String((call?.[1] as { body: string }).body))).toEqual({ ids: ['mem-1'], dataset: 'shared' })
    expect(fetchMock.mock.calls.some((c) => String((c[1] as { method?: string } | undefined)?.method) === 'DELETE')).toBe(false)
    expect(rowsOf(m).length).toBe(before - 1)
    m.unmount()
  })

  test('confirming delete discloses shared source document impact and removes sibling facts', async () => {
    const state = mockState()
    // Seed two facts in hal0:shared that share the same source document.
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
    // Attach a shared document_id to mem-1 and mem-2 in this mock state.
    for (const item of mockMemories(state)) {
      if (item.id === 'mem-1' || item.id === 'mem-2') item.document_id = 'doc-shared-pair'
    }

    const m = mount(<MemoryView route={{ area: 'memory', tab: 'memories', id: 'mem-1', params: { bank: 'hal0:shared' } }} />)
    await settle()
    const before = rowsOf(m).length
    const del = [...document.querySelectorAll('.u-ov-foot button')].find((b) => b.getAttribute('aria-label') === COPY.action.delete) as HTMLElement
    await click(del)
    await settle()
    const modal = document.querySelector('.u-modal') as HTMLElement
    expect(modal.textContent).toContain('Deletes the owning source document and any other facts extracted from it.')
    expect(modal.textContent).toContain('Source document doc-shared-pair and 1 other loaded fact extracted from it')
    const confirm = [...modal.querySelectorAll('button')].find((b) => b.textContent === COPY.action.deleteFact) as HTMLElement
    await click(confirm)
    await settle()
    expect(rowsOf(m).length).toBe(before - 2)
    m.unmount()
  })
})

describe('graph view', () => {
  test('draws the engine links and the lens toggles hide one kind', async () => {
    serveFetch()
    const m = mount(<MemoryView route={{ area: 'memory', tab: 'memories', params: { bank: 'hal0:shared', view: 'graph' } }} />)
    await settle()
    expect(m.all('.mm-graph-node').length).toBeGreaterThan(3)
    const temporal = m.all('.mm-graph-line[data-link="temporal"]').length
    expect(temporal).toBeGreaterThan(0)
    expect(m.all('.mm-graph-line[data-link="caused_by"]').length).toBeGreaterThan(0)
    await click(m.q('.mm-lens-btn[data-link="temporal"]'))
    expect(m.all('.mm-graph-line[data-link="temporal"]').length).toBe(0)
    m.unmount()
  })

  test('picking a node shows what it links to', async () => {
    serveFetch()
    const m = mount(<MemoryView route={{ area: 'memory', tab: 'memories', params: { bank: 'hal0:shared', view: 'graph' } }} />)
    await settle()
    await click(m.all('.mm-graph-node')[0])
    expect(m.q('.mm-graph-card').textContent).toContain('lib/prices')
    expect(m.all('.mm-graph-card .mm-link').length).toBeGreaterThan(0)
    m.unmount()
  })
})

describe('empty bank', () => {
  test('needs the typed name before it empties', async () => {
    serveFetch()
    const m = mount(<MemoryView route={{ area: 'memory', params: {} }} />)
    await settle()
    await click(m.all('[data-col="actions"] button')[0])
    const item = m.all('.u-menu-item').find((el) => el.textContent === COPY.action.emptyBank) as HTMLElement
    await click(item)
    await settle()
    const modal = document.querySelector('.u-modal') as HTMLElement
    const confirm = [...modal.querySelectorAll('button')].find((b) => b.textContent === COPY.action.emptyBank) as HTMLButtonElement
    expect(confirm.disabled).toBe(true)
    await type(modal.querySelector('input') as HTMLInputElement, 'shared')
    await settle()
    expect(confirm.disabled).toBe(false)
    m.unmount()
  })
})

describe('list tools (#4649)', () => {
  const route = (params: Record<string, string> = {}) => ({ area: 'memory', tab: 'memories', params: { bank: 'hal0:shared', ...params } }) as const
  const textsOf = (m: ReturnType<typeof mount>) => rowsOf(m).map((r) => r.textContent ?? '')

  test('the kind buttons toggle on their own: two kinds at once', async () => {
    serveFetch()
    window.location.hash = ''
    const m = mount(<MemoryView route={route()} />)
    await settle()
    await click(m.all('.mm-kinds .mm-kind-btn')[0])
    expect(window.location.hash).toContain('kind=fact')
    m.unmount()
    window.location.hash = ''
    const both = mount(<MemoryView route={route({ kind: 'fact,event' })} />)
    await settle()
    const pressed = both.all('.mm-kinds .mm-kind-btn').map((b) => b.getAttribute('aria-pressed'))
    expect(pressed).toEqual(['true', 'true', 'false'])
    expect(textsOf(both).some((t) => t.includes('Pricing work on the website keeps coming back'))).toBe(false)
    expect(textsOf(both).some((t) => t.includes('The copy matched the plan'))).toBe(true)
    expect(textsOf(both).some((t) => t.includes('The site deploys'))).toBe(true)
    await click(both.all('.mm-kinds .mm-kind-btn')[2])
    expect(window.location.hash).not.toContain('kind=')
    both.unmount()
  })

  test('the list pages ten at a time with a range, and the arrow keys walk the open memory', async () => {
    const real = serveFetch()
    const inner = real.getMockImplementation() as (i: unknown, n?: unknown) => Promise<Response>
    const rows = Array.from({ length: 25 }, (_, i) => ({ id: `p-${i}`, text: `Paged memory ${i}`, fact_type: 'world', mentioned_at: `2026-12-08T09:${String(59 - i).padStart(2, '0')}:00Z`, tags: [], context: 'hal0' }))
    vi.stubGlobal('fetch', vi.fn(async (input: unknown, init?: { method?: string; body?: unknown }) => {
      const url = new URL(String(input), 'http://box.example')
      if (decodeURIComponent(url.pathname) === '/api/memory/banks/hal0:shared/memories') {
        return new Response(JSON.stringify({ items: rows, total: rows.length, limit: 100, offset: 0 }), { status: 200, headers: { 'Content-Type': 'application/json' } })
      }
      return inner(input, init)
    }))
    window.location.hash = ''
    const m = mount(<MemoryView route={route()} />)
    await settle()
    expect(rowsOf(m)).toHaveLength(10)
    expect(m.q('.mm-pager .mm-count[aria-live]').textContent).toBe('1–10 of 25')
    expect((m.all('.mm-pager button')[0] as HTMLButtonElement).disabled).toBe(true)
    await click(m.all('.mm-pager button')[1])
    expect(window.location.hash).toContain('p=2')
    m.unmount()
    window.location.hash = ''
    const last = mount(<MemoryView route={route({ p: '3' })} />)
    await settle()
    expect(rowsOf(last)).toHaveLength(5)
    expect(last.q('.mm-pager .mm-count[aria-live]').textContent).toBe('21–25 of 25')
    expect((last.all('.mm-pager button')[1] as HTMLButtonElement).disabled).toBe(true)
    last.unmount()
    window.location.hash = ''
    const keys = mount(<MemoryView route={route({ p: '1' })} />)
    await settle()
    await act(async () => { document.body.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true, cancelable: true })) })
    expect(window.location.hash).toContain('/p-0?')
    keys.unmount()
    window.location.hash = ''
    const second = mount(<MemoryView route={{ ...route({ p: '1' }), id: 'p-0' }} />)
    await settle()
    await act(async () => { document.body.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true, cancelable: true })) })
    expect(window.location.hash).toContain('/p-1?')
    second.unmount()
  })

  test('a changed filter starts again at page one', async () => {
    serveFetch()
    window.location.hash = '#/memory/memories?bank=hal0%3Ashared&p=2'
    const m = mount(<MemoryView route={route({ p: '2' })} />)
    await settle()
    await click(m.all('.mm-kinds .mm-kind-btn')[0])
    expect(window.location.hash).not.toContain('p=')
    m.unmount()
  })

  test('Most connected puts the memories with the most links first', async () => {
    serveFetch()
    const newest = mount(<MemoryView route={route()} />)
    await settle()
    expect(textsOf(newest)[0]).toContain('Pricing work on the website')
    expect(textsOf(newest)[1]).toContain('The site deploys')
    newest.unmount()
    const linked = mount(<MemoryView route={route({ sort: 'connected' })} />)
    await settle()
    expect(textsOf(linked)[0]).toContain('Pricing work on the website')
    expect(textsOf(linked)[1]).toContain('Prices come from lib/prices.ts')
    linked.unmount()
  })

  test('the sort select is not shown while a search is on', async () => {
    serveFetch()
    const m = mount(<MemoryView route={route({ q: 'price' })} />)
    await settle()
    expect(m.all('.mm-sort')).toHaveLength(0)
    m.unmount()
  })

  test('the density strip draws thirty days, and 24h keeps the last day only', async () => {
    serveFetch()
    window.location.hash = ''
    const m = mount(<MemoryView route={route()} />)
    await settle()
    expect(m.all('.mm-bar')).toHaveLength(30)
    expect(m.q('.mm-density').textContent).toContain(COPY.text.dragToFilter)
    await click(m.all('.mm-presets button')[0])
    expect(window.location.hash).toContain('from=2026-12-08')
    expect(window.location.hash).toContain('to=2026-12-08')
    m.unmount()
    const day = mount(<MemoryView route={route({ from: '2026-12-08', to: '2026-12-08' })} />)
    await settle()
    expect(textsOf(day).some((t) => t.includes('The copy matched the plan'))).toBe(false)
    expect(textsOf(day).some((t) => t.includes('The site deploys'))).toBe(true)
    expect(day.q('.mm-density .mm-count').textContent).toContain('written')
    window.location.hash = '#/memory/memories?from=2026-12-08&to=2026-12-08'
    await click(day.q('.mm-density .u-iconbtn'))
    expect(window.location.hash).not.toContain('from=')
    day.unmount()
  })

  test('the sources list names the documents, and one can be focused and cleared', async () => {
    serveFetch()
    window.location.hash = ''
    const m = mount(<MemoryView route={route()} />)
    await settle()
    const docs = m.all('.mm-doc')
    expect(docs).toHaveLength(3)
    expect(m.q('.mm-docs').textContent).toContain('doc-builder')
    await click(m.all('.mm-doc-main').find((b) => b.textContent?.includes('doc-builder')) as HTMLElement)
    expect(window.location.hash).toContain('src=doc-builder')
    m.unmount()
    const focused = mount(<MemoryView route={route({ src: 'doc-builder' })} />)
    await settle()
    expect(rowsOf(focused)).toHaveLength(2)
    expect(focused.all('.mm-doc')).toHaveLength(1)
    expect(focused.q('.mm-explore').textContent).toContain('2 memories extracted from this source')
    focused.unmount()
  })

  test('Reprocess asks the engine and says so', async () => {
    const fetchMock = serveFetch()
    const m = mount(<MemoryView route={route()} />)
    await settle()
    await click(m.all('.mm-doc button').find((b) => b.textContent === COPY.action.reprocess) as HTMLElement)
    await settle()
    expect(fetchMock.mock.calls.some((c) => String(c[0]).includes('/reprocess') && (c[1] as { method?: string }).method === 'POST')).toBe(true)
    expect(useToastStore.getState().items.some((t) => t.text.startsWith('Reprocessing doc-'))).toBe(true)
    m.unmount()
  })

  test('the tag map opens, filters by a bubble, and has a text list', async () => {
    serveFetch()
    window.location.hash = ''
    const m = mount(<MemoryView route={route()} />)
    await settle()
    expect(m.all('.mm-bubble')).toHaveLength(0)
    await click(m.all('.mm-explore-tags > button')[0])
    await settle()
    expect(m.all('.mm-bubble').length).toBeGreaterThan(0)
    await click(m.q('.mm-taglist button'))
    expect(m.q('.mm-taglist-items').textContent).toContain('project:website')
    await click(m.all('.mm-bubble')[0])
    expect(window.location.hash).toContain('tag=')
    m.unmount()
  })
})

describe('bank bar (#4649)', () => {
  const route = { area: 'memory', tab: 'memories', params: { bank: 'hal0:shared' } } as const
  const keyOn = (el: HTMLElement, init: KeyboardEventInit) => act(async () => { el.dispatchEvent(new KeyboardEvent('keydown', { bubbles: true, cancelable: true, ...init })) })
  const typeArea = (el: HTMLTextAreaElement, value: string) => act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')?.set?.call(el, value)
    el.dispatchEvent(new Event('input', { bubbles: true }))
  })

  test('shows the composition, the facts, the links and the documents of the bank', async () => {
    serveFetch()
    const m = mount(<MemoryView route={route} />)
    await settle()
    const bar = m.q('.mm-bankbar')
    expect(bar.querySelectorAll('.mm-fig').length).toBe(4)
    expect(bar.textContent).toContain(COPY.label.composition)
    expect(bar.textContent).toContain(COPY.label.documents)
    expect(bar.querySelectorAll('.u-meter-part').length).toBe(3)
    m.unmount()
  })

  test('the description is empty at first, saves with Ctrl Enter and toasts', async () => {
    const fetchMock = serveFetch()
    const m = mount(<MemoryView route={route} />)
    await settle()
    expect(m.q('.mm-mission').textContent).toContain(COPY.text.noMission)
    await click(m.q('.mm-mission'))
    const area = m.q('.mm-mission-edit textarea') as HTMLTextAreaElement
    await typeArea(area, 'What the whole house knows')
    await keyOn(area, { key: 'Enter', ctrlKey: true })
    await settle()
    const patch = fetchMock.mock.calls.find((c) => (c[1] as { method?: string } | undefined)?.method === 'PATCH' && String(c[0]).endsWith('/config') && String((c[1] as { body?: string }).body).includes('reflect_mission'))
    expect(patch).toBeDefined()
    expect(JSON.parse(String((patch as unknown[][])[1] && ((patch as unknown[])[1] as { body: string }).body)).updates.reflect_mission).toBe('What the whole house knows')
    expect(useToastStore.getState().items.some((t) => t.text === 'Description saved')).toBe(true)
    expect(m.q('.mm-mission').textContent).toContain('What the whole house knows')
    m.unmount()
  })

  test('Esc cancels the editor and sends nothing', async () => {
    const fetchMock = serveFetch()
    const m = mount(<MemoryView route={route} />)
    await settle()
    await click(m.q('.mm-mission'))
    const area = m.q('.mm-mission-edit textarea') as HTMLTextAreaElement
    await typeArea(area, 'Draft')
    await keyOn(area, { key: 'Escape' })
    await settle()
    expect(m.all('.mm-mission-edit').length).toBe(0)
    expect(fetchMock.mock.calls.some((c) => (c[1] as { method?: string } | undefined)?.method === 'PATCH' && String((c[1] as { body?: string }).body).includes('reflect_mission'))).toBe(false)
    m.unmount()
  })

  test('a bank the engine does not list cannot be described', async () => {
    serveFetch()
    const m = mount(<MemoryView route={{ area: 'memory', tab: 'memories', params: { bank: 'hal0:agent:gone' } }} />)
    await settle()
    expect((m.q('.mm-mission') as HTMLButtonElement).disabled).toBe(true)
    m.unmount()
  })

  test('asking a question shows the answer, and a chip asks its own question', async () => {
    serveFetch()
    const m = mount(<MemoryView route={route} />)
    await settle()
    await type(m.q('.mm-ask input') as HTMLInputElement, 'what is the yearly price?')
    await click(m.all('.mm-reflect-row button').find((b) => b.textContent === COPY.action.ask) as HTMLElement)
    await settle()
    expect(m.q('.mm-answer').textContent).toContain('what is the yearly price?')
    await click(m.all('.mm-reflect-row button').find((b) => b.textContent === COPY.action.clear) as HTMLElement)
    await click(m.all('.mm-reflect-row .mm-kind-btn')[0])
    await settle()
    expect(m.q('.mm-answer').textContent).toContain(COPY.text.askWhyLag)
    m.unmount()
  })

  test('a failed question shows the reason and Retry asks the same question again', async () => {
    const real = serveFetch()
    const inner = real.getMockImplementation() as (i: unknown, n?: unknown) => Promise<Response>
    let calls = 0
    vi.stubGlobal('fetch', vi.fn(async (input: unknown, init?: { method?: string }) => {
      if (init?.method === 'POST' && String(input).endsWith('/reflect')) {
        calls += 1
        if (calls === 1) return new Response(JSON.stringify({ error: { code: 'memory.engine_down', message: 'engine is down' } }), { status: 502, headers: { 'Content-Type': 'application/json' } })
      }
      return inner(input, init)
    }))
    const m = mount(<MemoryView route={route} />)
    await settle()
    await type(m.q('.mm-ask input') as HTMLInputElement, 'why?')
    await click(m.all('.mm-reflect-row button').find((b) => b.textContent === COPY.action.ask) as HTMLElement)
    await settle()
    expect(m.q('.mm-reflect .u-banner').textContent).toContain('Memory engine unreachable')
    await click(m.all('.mm-reflect .u-banner button').find((b) => b.textContent === COPY.action.askAgain) as HTMLElement)
    await settle()
    expect(calls).toBe(2)
    expect(m.q('.mm-answer').textContent).toContain('why?')
    m.unmount()
  })
})

describe('toasts for memory actions (#4649)', () => {
  const toasts = () => useToastStore.getState().items.map((t) => t.text)
  beforeEach(() => { useToastStore.setState({ items: [] }) })

  test('adding a memory says so', async () => {
    serveFetch()
    const m = mount(<MemoryView route={{ area: 'memory', tab: 'memories', params: { bank: 'hal0:shared' } }} />)
    await settle()
    await click(m.all('.mm-filters .u-btn-primary')[0])
    await type(document.querySelector('.u-modal input') as HTMLInputElement, 'A new thing')
    await click([...document.querySelectorAll('.u-modal button')].find((b) => b.textContent === COPY.action.save) as HTMLElement)
    await settle()
    expect(toasts()).toContain('Memory added')
    m.unmount()
  })

  test('marking a memory wrong says so', async () => {
    serveFetch()
    const m = mount(<MemoryView route={{ area: 'memory', tab: 'memories', id: 'mem-1', params: { bank: 'hal0:shared' } }} />)
    await settle()
    await click(document.querySelector(`[aria-label="${COPY.action.markWrong}"]`) as HTMLElement)
    await settle()
    expect(toasts()).toContain('Marked wrong. Agents no longer recall it.')
    m.unmount()
  })

  test('a refused edit gives the reason', async () => {
    const real = serveFetch()
    const inner = real.getMockImplementation() as (i: unknown, n?: unknown) => Promise<Response>
    vi.stubGlobal('fetch', vi.fn(async (input: unknown, init?: { method?: string }) => {
      if (init?.method === 'PATCH' && String(input).includes('/memories/')) return new Response(JSON.stringify({ error: { code: 'x', message: 'engine busy' } }), { status: 503, headers: { 'Content-Type': 'application/json' } })
      return inner(input, init)
    }))
    const m = mount(<MemoryView route={{ area: 'memory', tab: 'memories', id: 'mem-1', params: { bank: 'hal0:shared' } }} />)
    await settle()
    await click(document.querySelector(`[aria-label="${COPY.action.markWrong}"]`) as HTMLElement)
    await settle()
    expect(toasts().some((t) => t.startsWith('Update failed: '))).toBe(true)
    m.unmount()
  })

  test('running consolidation says it is queued, and emptying a bank says so', async () => {
    serveFetch()
    const m = mount(<MemoryView route={{ area: 'memory', params: {} }} />)
    await settle()
    await click(m.all('[data-col="actions"] button')[0])
    await click(m.all('.u-menu-item').find((el) => el.textContent === COPY.action.runNow) as HTMLElement)
    await settle()
    expect(toasts()).toContain('Consolidation queued')
    await click(m.all('[data-col="actions"] button')[0])
    await click(m.all('.u-menu-item').find((el) => el.textContent === COPY.action.emptyBank) as HTMLElement)
    await settle()
    const modal = document.querySelector('.u-modal') as HTMLElement
    await type(modal.querySelector('input') as HTMLInputElement, 'shared')
    await click([...modal.querySelectorAll('button')].find((b) => b.textContent === COPY.action.emptyBank) as HTMLElement)
    await settle()
    expect(toasts()).toContain('Bank hal0:shared emptied')
    m.unmount()
  })
})

describe('delete bank (#4649)', () => {
  const openRow = async (m: ReturnType<typeof mount>, row: number) => {
    await click(m.all('[data-col="actions"] button')[row])
    return m.all('.u-menu-item').find((el) => el.textContent === COPY.action.deleteBank) as HTMLButtonElement
  }

  test('the shared bank cannot be deleted', async () => {
    serveFetch()
    const m = mount(<MemoryView route={{ area: 'memory', params: {} }} />)
    await settle()
    expect((await openRow(m, 0)).disabled).toBe(true)
    m.unmount()
  })

  test('a private bank needs its typed id, then it is gone and a toast says so', async () => {
    const fetchMock = serveFetch()
    const m = mount(<MemoryView route={{ area: 'memory', params: {} }} />)
    await settle()
    expect(m.all('[data-col="bank"]').some((el) => el.textContent?.includes('scout'))).toBe(true)
    const item = await openRow(m, 3)
    expect(item.disabled).toBe(false)
    await click(item)
    await settle()
    const modal = document.querySelector('.u-modal') as HTMLElement
    const confirm = [...modal.querySelectorAll('button')].find((b) => b.textContent === COPY.action.deleteBank) as HTMLButtonElement
    expect(confirm.disabled).toBe(true)
    await type(modal.querySelector('input') as HTMLInputElement, 'scout')
    await settle()
    expect(confirm.disabled).toBe(true)
    await type(modal.querySelector('input') as HTMLInputElement, 'hal0:agent:scout')
    await settle()
    expect(confirm.disabled).toBe(false)
    await click(confirm)
    await settle()
    const sent = fetchMock.mock.calls.find((c) => String((c as unknown[])[1] && ((c as unknown[])[1] as { method?: string }).method) === 'DELETE' && String(c[0]).includes('/api/memory/banks/hal0%3Aagent%3Ascout?'))
    expect(sent).toBeDefined()
    expect(String((sent as unknown[])[0])).toContain('confirm=hal0%3Aagent%3Ascout')
    expect(useToastStore.getState().items.some((t) => t.text === 'Bank hal0:agent:scout deleted')).toBe(true)
    expect(m.all('[data-col="bank"]').some((el) => el.textContent?.includes('scout'))).toBe(false)
    m.unmount()
  })

  test('a refusal shows the reason and keeps the bank', async () => {
    const real = serveFetch()
    const inner = real.getMockImplementation() as (i: unknown, n?: unknown) => Promise<Response>
    vi.stubGlobal('fetch', vi.fn(async (input: unknown, init?: { method?: string }) => {
      if (init?.method === 'DELETE' && String(input).includes('/api/memory/banks/hal0%3Aagent%3Ascout?')) {
        return new Response(JSON.stringify({ error: { code: 'memory.engine_down', message: 'engine is down' } }), { status: 502, headers: { 'Content-Type': 'application/json' } })
      }
      return inner(input, init)
    }))
    const m = mount(<MemoryView route={{ area: 'memory', params: {} }} />)
    await settle()
    await click(await openRow(m, 3))
    await settle()
    const modal = document.querySelector('.u-modal') as HTMLElement
    await type(modal.querySelector('input') as HTMLInputElement, 'hal0:agent:scout')
    await settle()
    const confirm = [...modal.querySelectorAll('button')].find((b) => b.textContent === COPY.action.deleteBank) as HTMLButtonElement
    await click(confirm)
    await settle()
    expect(useToastStore.getState().items.some((t) => t.text.startsWith('Delete failed: '))).toBe(true)
    expect(m.all('[data-col="bank"]').some((el) => el.textContent?.includes('scout'))).toBe(true)
    m.unmount()
  })
})

describe('a bank larger than one page (#4575)', () => {
  const row = (i: number) => ({ id: `big-${i}`, text: `Memory number ${i}`, fact_type: 'world', mentioned_at: '2026-12-08T09:00:00Z', tags: [], context: 'hal0' })
  const BIG = Array.from({ length: 147 }, (_, i) => row(i))

  test('test_load_more_reaches_the_rest_and_the_total_is_true', async () => {
    const real = serveFetch()
    const inner = real.getMockImplementation() as (i: unknown, n?: unknown) => Promise<Response>
    const seen: string[] = []
    vi.stubGlobal('fetch', vi.fn(async (input: unknown, init?: { method?: string; body?: unknown }) => {
      const url = new URL(String(input), 'http://box.example')
      if (url.pathname === '/api/memory/banks/hal0:shared/memories' || url.pathname === '/api/memory/banks/hal0%3Ashared/memories') {
        seen.push(url.search)
        const limit = Number(url.searchParams.get('limit') ?? 100)
        const offset = Number(url.searchParams.get('offset') ?? 0)
        return new Response(JSON.stringify({ items: BIG.slice(offset, offset + limit), total: BIG.length, limit, offset }), { status: 200, headers: { 'Content-Type': 'application/json' } })
      }
      return inner(input, init)
    }))
    const m = mount(<MemoryView route={{ area: 'memory', tab: 'memories', params: { bank: 'hal0:shared' } }} />)
    await settle()
    expect(rowsOf(m).length).toBe(10)
    expect(m.q('.mm-pager .mm-count[aria-live]')?.textContent).toBe('1–10 of 100')
    expect(m.q('.mm-count[aria-live]')?.textContent).toBe('100 of 147 shown')
    const more = m.q('.mm-more button') as HTMLElement
    expect(more.textContent).toBe('Load 47 more')
    await click(more)
    await settle()
    expect(m.q('.mm-pager .mm-count[aria-live]')?.textContent).toBe('1–10 of 147')
    expect(m.all('.mm-more')).toHaveLength(0)
    expect(seen.filter((s) => s !== '')).toEqual(['?limit=100&offset=0', '?limit=100&offset=100'])
  })
})

describe('filters reach the whole bank, not the loaded page (#4652)', () => {
  const row = (i: number, over: Record<string, unknown> = {}) => ({ id: `all-${i}`, text: `Memory number ${i}`, fact_type: 'world', mentioned_at: '2026-12-08T09:00:00Z', tags: [], context: 'hal0', ...over })
  // 150 facts, and one event from November that sits past the first page of 100.
  const BANK = [...Array.from({ length: 150 }, (_, i) => row(i)), row(150, { text: 'The November outage', fact_type: 'experience', mentioned_at: '2026-11-03T09:00:00Z' })]

  function serveBank() {
    const real = serveFetch()
    const inner = real.getMockImplementation() as (i: unknown, n?: unknown) => Promise<Response>
    const seen: { memories: string[]; units: string[] } = { memories: [], units: [] }
    const json = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } })
    vi.stubGlobal('fetch', vi.fn(async (input: unknown, init?: { method?: string; body?: unknown }) => {
      const url = new URL(String(input), 'http://box.example')
      const path = decodeURIComponent(url.pathname)
      const q = url.searchParams
      const limit = Number(q.get('limit') ?? 100)
      const offset = Number(q.get('offset') ?? 0)
      if (path === '/api/memory/banks/hal0:shared/memories') {
        seen.memories.push(url.search)
        return json({ items: BANK.slice(offset, offset + limit), total: BANK.length, limit, offset })
      }
      if (path === '/api/memory/banks/hal0:shared/units') {
        seen.units.push(url.search)
        const types = (q.get('type') ?? '').split(',').filter(Boolean)
        const from = q.get('from')
        const to = q.get('to')
        const kept = BANK.filter((r) => (types.length === 0 || types.includes(r.fact_type)) && (!from || r.mentioned_at >= from) && (!to || r.mentioned_at.slice(0, to.length) <= to))
        const next = offset + limit < kept.length ? offset + limit : null
        return json({ items: kept.slice(offset, offset + limit), total_matched: kept.length, next_offset: next, truncated: false })
      }
      return inner(input, init)
    }))
    return seen
  }
  const route = (params: Record<string, string> = {}) => ({ area: 'memory', tab: 'memories', params: { bank: 'hal0:shared', ...params } }) as const

  test('a kind and a date range find a memory beyond the first page', async () => {
    const seen = serveBank()
    window.location.hash = ''
    const m = mount(<MemoryView route={route({ kind: 'event', from: '2026-11-01', to: '2026-11-30' })} />)
    await settle()
    const rows = rowsOf(m)
    expect(rows).toHaveLength(1)
    expect(rows[0].textContent).toContain('The November outage')
    expect(seen.units).toHaveLength(1)
    const asked = new URLSearchParams(seen.units[0])
    expect(asked.get('type')).toBe('experience')
    expect(asked.get('from')).toBe('2026-11-01')
    expect(asked.get('to')).toBe('2026-11-30')
    expect(seen.memories.filter((s) => s !== '')).toEqual([])
    m.unmount()
  })

  test('the connected sort is the engine\'s and an unfiltered list does not use the ranked route', async () => {
    const seen = serveBank()
    window.location.hash = ''
    const plain = mount(<MemoryView route={route()} />)
    await settle()
    expect(seen.units).toEqual([])
    expect(seen.memories.filter((s) => s !== '')).toEqual(['?limit=100&offset=0'])
    plain.unmount()
    const linked = mount(<MemoryView route={route({ sort: 'connected' })} />)
    await settle()
    expect(new URLSearchParams(seen.units[0]).get('sort')).toBe('salience')
    expect(rowsOf(linked).length).toBeGreaterThan(0)
    linked.unmount()
  })
})
