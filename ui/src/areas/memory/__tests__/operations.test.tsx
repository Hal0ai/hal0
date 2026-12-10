// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { mockState, resolveMock } from '../../../mocks/v2/handlers'
import { mockExtractionCause, mockOperations } from '../../../mocks/v2/memory'
import { MemoryView } from '../MemoryView'
import { OPS_COPY as T } from '../ops-copy'

const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 40)) })

async function click(el: HTMLElement): Promise<void> {
  await act(async () => {
    el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
  })
}

interface Serve {
  state?: ReturnType<typeof mockState>
  engineStopped?: boolean
  healthFails?: boolean
  listFails?: boolean
}

function serveFetch(opts: Serve = {}): ReturnType<typeof vi.fn> {
  const s = opts.state ?? mockState()
  const fetchMock = vi.fn(async (input: unknown, init?: { method?: string; body?: unknown }) => {
    const url = new URL(String(input), 'http://box.example')
    const method = String(init?.method ?? 'GET')
    const body = typeof init?.body === 'string' ? JSON.parse(init.body) : (init?.body ?? null)
    let hit = resolveMock(method, url.pathname + url.search, body, s)
    if (url.pathname === '/api/memory/engine' && opts.engineStopped) hit = { status: 200, body: { enabled: false, reachable: false, version: '1.2.0' } }
    if (url.pathname === '/api/memory/health' && opts.healthFails) hit = { status: 500, body: { error: { code: 'internal', message: 'boom' } } }
    if (opts.listFails && /\/operations$/.test(url.pathname)) hit = { status: 500, body: { error: { code: 'internal', message: 'The engine is busy' } } }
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
  window.location.hash = ''
})

const route = (params: Record<string, string> = {}) => ({ area: 'memory', tab: 'operations', params }) as never
const byText = (m: ReturnType<typeof mount>, label: string) => m.all('button').find((b) => b.textContent === label) as HTMLElement
const failedRow = (id: string, bank: string, at: string) => ({
  id, bank, task_type: 'retain', status: 'failed' as const, created_at: at, updated_at: null, error_message: 'The model said no\nat line 4', retry_count: 2, next_retry_at: null, document_id: 'doc-abcdef123456', mental_model_id: null,
})
const rowOf = (m: ReturnType<typeof mount>, id: string) => m.q(`[data-op="${id}"]`).closest('.u-list-row') as HTMLElement
const calls = (f: ReturnType<typeof vi.fn>, method: string, re: RegExp) => f.mock.calls.filter((c) => String((c[1] as { method?: string } | undefined)?.method ?? 'GET') === method && re.test(String(c[0])))

describe('operations tab', () => {
  test('test_lists_every_banks_newest_operations_in_plain_words', async () => {
    serveFetch()
    const m = mount(<MemoryView route={route()} />)
    await settle()
    const t = m.text()
    expect(t).toContain('Consolidate')
    expect(t).toContain('Store a memory')
    expect(t).toContain('Refresh a mental model')
    expect(t).toContain('Store a batch')
    expect(m.all('[data-op]').length).toBe(5)
    expect(m.q('[data-testid="ops-range"]').textContent).toBe(T.text.range(1, 5, 5))
    m.unmount()
  })

  test('test_the_filter_asks_the_engine_for_its_own_status', async () => {
    const f = serveFetch()
    const m = mount(<MemoryView route={route()} />)
    await settle()
    await click(byText(m, T.filter.done))
    await settle()
    expect(calls(f, 'GET', /operations\?.*status=completed/).length).toBeGreaterThan(0)
    expect(m.all('[data-op]').map((r) => r.getAttribute('data-status'))).toEqual(['done', 'done', 'done'])
    await click(byText(m, T.filter.failed))
    await settle()
    expect(m.q('[data-testid="ops-filter-empty"]').textContent).toContain(T.text.emptyWord('failed'))
    await click(byText(m, T.action.showAll))
    await settle()
    expect(m.all('[data-op]').length).toBe(5)
    m.unmount()
  })

  test('test_one_bank_scope_reads_that_bank_only', async () => {
    const f = serveFetch()
    const m = mount(<MemoryView route={route({ bank: 'hal0:agent:builder' })} />)
    await settle()
    expect(m.all('[data-op]').length).toBe(1)
    expect(calls(f, 'GET', /banks\/hal0%3Ashared\/operations/).length).toBe(0)
    m.unmount()
  })

  test('test_an_address_naming_an_unlisted_bank_is_not_an_empty_bank', async () => {
    serveFetch()
    const m = mount(<MemoryView route={route({ bank: 'hal0:agent:ghost' })} />)
    await settle()
    expect(m.q('[data-testid="ops-unknown-bank"]').textContent).toContain(T.text.unknownBankTitle)
    expect(m.q('[data-testid="ops-unknown-bank"]').textContent).toContain('hal0:agent:ghost')
    expect(m.all('[data-op]').length).toBe(0)
    m.unmount()
  })

  test('test_a_failed_row_shows_one_error_line_and_retries_alone', async () => {
    const state = mockState()
    mockOperations(state).push(failedRow('op-f1', 'hal0:shared', '2026-12-08T12:30:00Z'))
    const f = serveFetch({ state })
    const m = mount(<MemoryView route={route()} />)
    await settle()
    const row = rowOf(m, 'op-f1')
    expect(row.querySelector('[data-testid="ops-error-text"]')?.textContent).toBe('The model said no')
    await click(Array.from(row.querySelectorAll('button')).find((b) => b.textContent === T.action.showFull) as HTMLElement)
    expect(row.querySelector('[data-testid="ops-error-text"]')?.textContent).toContain('at line 4')
    await click(Array.from(row.querySelectorAll('button')).find((b) => b.textContent === T.action.retry) as HTMLElement)
    await settle()
    expect(calls(f, 'POST', /operations\/op-f1\/retry$/).length).toBe(1)
    expect(rowOf(m, 'op-f1').textContent).toContain(T.text.rowNoteDone)
    m.unmount()
  })

  test('test_retry_is_held_back_with_its_reason_while_storing_is_failing', async () => {
    const state = mockState()
    mockOperations(state).push(failedRow('op-f1', 'hal0:shared', '2026-12-08T12:30:00Z'))
    mockExtractionCause(state, { reason_code: 'extraction_llm_unreachable', slot: 'memory', failures: 3, top_errors: [{ message: 'connection refused', count: 3 }] })
    const f = serveFetch({ state })
    const m = mount(<MemoryView route={route()} />)
    await settle()
    const cause = m.q('[data-testid="ops-cause"]').textContent ?? ''
    expect(cause).toContain(T.text.stuckTitle)
    expect(cause).toContain(T.text.stuckSlot('memory', false))
    expect(m.q('[data-testid="ops-cause-reason"]').textContent).toBe(T.text.stuckReason(3, 'connection refused', 0))
    expect(m.q('[data-testid="ops-retry-blocked"]').textContent).toBe(T.tip.retryBlocked)
    const retryAll = byText(m, T.action.retryAll) as HTMLButtonElement
    expect(retryAll.disabled).toBe(true)
    const rowRetry = Array.from(rowOf(m, 'op-f1').querySelectorAll('button')).find((b) => b.textContent === T.action.retry) as HTMLButtonElement
    expect(rowRetry.disabled).toBe(true)
    // Discard stays available.
    expect((byText(m, T.action.discard) as HTMLButtonElement).disabled).toBe(false)
    expect(calls(f, 'POST', /retry$/).length).toBe(0)
    m.unmount()
  })

  test('test_retry_all_requeues_each_failed_operation_of_the_scope', async () => {
    const state = mockState()
    mockOperations(state).push(failedRow('op-f1', 'hal0:shared', '2026-12-08T12:30:00Z'), failedRow('op-f2', 'hal0:agent:hal0', '2026-12-08T12:20:00Z'))
    const f = serveFetch({ state })
    const m = mount(<MemoryView route={route()} />)
    await settle()
    expect(m.q('[data-testid="ops-failed-count"]').textContent).toBe(T.text.failedCount(2, null))
    await click(byText(m, T.action.retryAll))
    await settle()
    expect(calls(f, 'POST', /operations\/op-f1\/retry$/).length).toBe(1)
    expect(calls(f, 'POST', /operations\/op-f2\/retry$/).length).toBe(1)
    expect(m.q('[data-testid="ops-run"]').textContent).toBe('Queued 2 failed operations again.')
    m.unmount()
  })

  test('test_discard_asks_first_and_cannot_be_undone', async () => {
    const state = mockState()
    mockOperations(state).push(failedRow('op-f1', 'hal0:shared', '2026-12-08T12:30:00Z'))
    const f = serveFetch({ state })
    const m = mount(<MemoryView route={route()} />)
    await settle()
    await click(byText(m, T.action.discard))
    await settle()
    // Nothing is removed by the first click: the confirmation names what is lost.
    expect(calls(f, 'DELETE', /operations/).length).toBe(0)
    const dialog = document.body.textContent ?? ''
    expect(dialog).toContain(T.text.confirmOne)
    expect(dialog).toContain(T.text.confirmUndo)
    const keep = Array.from(document.body.querySelectorAll('button')).find((b) => b.textContent === T.action.keepOne) as HTMLElement
    await click(keep)
    expect(calls(f, 'DELETE', /operations/).length).toBe(0)
    await click(byText(m, T.action.discard))
    await settle()
    const confirm = Array.from(document.body.querySelectorAll('button')).find((b) => b.textContent === T.text.discardLabel(1)) as HTMLElement
    await click(confirm)
    await settle()
    expect(calls(f, 'DELETE', /operations\/op-f1\/delete$/).length).toBe(1)
    expect(m.q('[data-testid="ops-run"]').textContent).toBe('Discarded 1 failed operation.')
    expect(mockOperations(state).some((o) => o.id === 'op-f1')).toBe(false)
    m.unmount()
  })

  test('test_an_operation_that_fails_after_the_confirm_opens_is_not_discarded', async () => {
    const state = mockState()
    mockOperations(state).push(failedRow('op-f1', 'hal0:shared', '2026-12-08T12:30:00Z'))
    const f = serveFetch({ state })
    const m = mount(<MemoryView route={route()} />)
    await settle()
    await click(byText(m, T.action.discard))
    await settle()
    expect(document.body.textContent).toContain(T.text.confirmOne)
    // Another write fails while the confirmation is open.
    mockOperations(state).push(failedRow('op-late', 'hal0:shared', '2026-12-08T12:40:00Z'))
    const confirm = Array.from(document.body.querySelectorAll('button')).find((b) => b.textContent === T.text.discardLabel(1)) as HTMLElement
    await click(confirm)
    await settle()
    expect(calls(f, 'DELETE', /operations\/op-f1\/delete$/).length).toBe(1)
    expect(calls(f, 'DELETE', /op-late/).length).toBe(0)
    expect(mockOperations(state).some((o) => o.id === 'op-late')).toBe(true)
    expect(m.q('[data-testid="ops-run"]').textContent).toBe('Discarded 1 failed operation.')
    m.unmount()
  })

  test('test_a_bank_that_does_not_answer_is_said_to_be_missing_from_the_list', async () => {
    const state = mockState()
    const f = serveFetch({ state })
    const real = globalThis.fetch
    vi.stubGlobal('fetch', async (input: unknown, init?: unknown) => {
      if (/banks\/hal0%3Aagent%3Ahal0\/operations\?/.test(String(input))) return new Response(JSON.stringify({ error: { code: 'x', message: 'down' } }), { status: 500 })
      return real(input as never, init as never)
    })
    const m = mount(<MemoryView route={route()} />)
    await settle()
    expect(m.q('[data-testid="ops-banks-unread"]').textContent).toBe(T.text.unread(1))
    expect(f).toBeDefined()
    m.unmount()
  })

  test('test_when_no_bank_answers_the_list_says_so', async () => {
    serveFetch({ listFails: true })
    const m = mount(<MemoryView route={route()} />)
    await settle()
    expect(m.q('[data-testid="ops-list-error"]').textContent).toContain(T.text.listFailed)
    m.unmount()
  })

  test('test_a_stopped_engine_shows_one_state_and_no_list', async () => {
    serveFetch({ engineStopped: true })
    const m = mount(<MemoryView route={route()} />)
    await settle()
    expect(m.text()).toContain(T.text.off)
    expect(m.all('[data-op]').length).toBe(0)
    m.unmount()
  })

  test('test_the_tab_is_in_the_tab_row', async () => {
    serveFetch()
    const m = mount(<MemoryView route={route()} />)
    await settle()
    expect(m.all('[role="tab"], .u-tab').some((t) => t.textContent?.startsWith('Operations'))).toBe(true)
    m.unmount()
  })
})
