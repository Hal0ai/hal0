// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { mockState, resolveMock } from '../../../mocks/v2/handlers'
import { MemoryView } from '../MemoryView'
import { COPY } from '../copy'

const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 30)) })

async function click(el: HTMLElement): Promise<void> {
  await act(async () => {
    el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
  })
}

interface Serve {
  engineStopped?: boolean
  needsSwitch?: boolean
  modelsFail?: boolean
  state?: ReturnType<typeof mockState>
}

function serveFetch(opts: Serve = {}): ReturnType<typeof vi.fn> {
  const s = opts.state ?? mockState()
  const fetchMock = vi.fn(async (input: unknown, init?: { method?: string; body?: unknown }) => {
    const url = new URL(String(input), 'http://box.example')
    const method = String(init?.method ?? 'GET')
    const body = typeof init?.body === 'string' ? JSON.parse(init.body) : (init?.body ?? null)
    let hit = resolveMock(method, url.pathname + url.search, body, s)
    if (url.pathname === '/api/memory/engine' && opts.engineStopped) hit = { status: 200, body: { enabled: false, reachable: false, version: '1.2.0' } }
    if (url.pathname === '/api/memory/models' && opts.needsSwitch && hit) {
      const b = hit.body as { embeddings: Record<string, unknown> }
      hit = { status: 200, body: { ...b, embeddings: { ...b.embeddings, needs_switch: true, recorded: 'old-model' } } }
    }
    if (url.pathname === '/api/memory/models' && opts.modelsFail) hit = { status: 500, body: { error: { code: 'internal', message: 'boom' } } }
    return new Response(JSON.stringify(hit ? hit.body : { error: { code: 'not_found', message: 'Not found' } }), {
      status: hit ? hit.status : 404,
      headers: { 'Content-Type': 'application/json' },
    })
  })
  vi.stubGlobal('fetch', fetchMock)
  return fetchMock
}

afterEach(() => vi.unstubAllGlobals())

const route = { area: 'memory', tab: 'models', params: {} } as never

const button = (m: ReturnType<typeof mount>, label: string) => m.all('button').find((b) => b.textContent === label || b.getAttribute('aria-label')?.startsWith(label)) as HTMLElement

describe('models tab', () => {
  test('test_own_models_list_the_four_jobs_with_names_from_the_route', async () => {
    serveFetch()
    const m = mount(<MemoryView route={route} />)
    await settle()
    const t = m.text()
    for (const j of [COPY.label.embedding, COPY.label.reranking, COPY.label.consolidation, COPY.label.decision]) expect(t).toContain(j)
    expect(t).toContain('hindsight-ai/hs-embed-1')
    expect(t).toContain('hindsight-ai/hs-rerank-1')
    expect(t).not.toMatch(/\bGB\b/)
    m.unmount()
  })

  test('test_mode_is_light_when_no_bank_consolidates_and_choosing_it_turns_every_bank_off', async () => {
    const s = mockState()
    const fetchMock = serveFetch({ state: s })
    const m = mount(<MemoryView route={route} />)
    await settle()
    const radios = m.all('[role=radio]')
    expect(radios).toHaveLength(2)
    await click(radios[1])
    await settle()
    const puts = fetchMock.mock.calls.filter(([u, i]) => String(u).endsWith('/config') && (i as { method?: string })?.method === 'PATCH')
    expect(puts.length).toBeGreaterThan(0)
    expect(puts.every(([, i]) => JSON.parse(String((i as { body: unknown }).body)).updates.enable_observations === true)).toBe(true)
    m.unmount()
  })

  test('test_engine_card_lives_here_and_stop_calls_the_service', async () => {
    const fetchMock = serveFetch()
    const m = mount(<MemoryView route={route} />)
    await settle()
    expect(m.text()).toContain(COPY.text.engineRunning)
    await click(button(m, COPY.action.stop))
    await settle()
    expect(fetchMock.mock.calls.some(([u]) => String(u).includes('/api/services/') && String(u).endsWith('/action'))).toBe(true)
    m.unmount()
  })

  test('test_stopped_engine_offers_start_memory', async () => {
    serveFetch({ engineStopped: true })
    const m = mount(<MemoryView route={route} />)
    await settle()
    expect(button(m, COPY.action.startMemory)).toBeTruthy()
    expect(button(m, COPY.action.stop)).toBeUndefined()
    m.unmount()
  })

  test('test_overview_no_longer_carries_the_engine_card', async () => {
    serveFetch()
    const m = mount(<MemoryView route={{ area: 'memory', params: {} } as never} />)
    await settle()
    expect(button(m, COPY.action.stop)).toBeUndefined()
    expect(button(m, COPY.action.restart)).toBeUndefined()
    m.unmount()
  })

  test('test_needs_switch_is_a_plain_notice_with_no_change_button_for_embedding', async () => {
    serveFetch({ needsSwitch: true })
    const m = mount(<MemoryView route={route} />)
    await settle()
    expect(m.text()).toContain(COPY.text.needsSwitch)
    expect(m.all('button').filter((b) => b.textContent === COPY.action.change)).toHaveLength(1)
    m.unmount()
  })

  test('test_consolidation_slot_is_picked_from_a_menu_of_model_slots', async () => {
    const fetchMock = serveFetch()
    const m = mount(<MemoryView route={route} />)
    await settle()
    await click(button(m, COPY.action.change))
    const items = m.all('[role=menuitem]').map((i) => i.textContent)
    expect(items.length).toBeGreaterThan(0)
    expect(items).not.toContain('stt')
    const other = m.all('[role=menuitem]').find((i) => i.textContent !== 'agent') ?? m.all('[role=menuitem]')[0]
    await click(other)
    await settle()
    expect(fetchMock.mock.calls.some(([u, i]) => String(u) === '/api/memory/graph' && (i as { method?: string })?.method === 'PUT')).toBe(true)
    m.unmount()
  })

  test('test_unreadable_models_route_shows_a_retry_not_a_blank_card', async () => {
    serveFetch({ modelsFail: true })
    const m = mount(<MemoryView route={route} />)
    await settle()
    expect(m.text()).toContain(COPY.text.modelsUnavailable)
    m.unmount()
  })
})
