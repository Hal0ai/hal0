// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { mockState, resolveMock } from '../../../mocks/v2/handlers'
import { MemoryView } from '../MemoryView'
import { COPY } from '../copy'

const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 30)) })

type Hit = { status: number; body: unknown }

/** The mock handlers answer, except the health route, which a test can replace or fail. */
function serve(health?: (base: Record<string, unknown>) => Hit | null) {
  const state = mockState()
  const calls: string[] = []
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: unknown, init?: { method?: string; body?: unknown }) => {
      const url = new URL(String(input), 'http://box.example')
      const method = String(init?.method ?? 'GET')
      const body = typeof init?.body === 'string' ? JSON.parse(init.body) : (init?.body ?? null)
      calls.push(`${method} ${url.pathname}`)
      let hit: Hit | null = resolveMock(method, url.pathname + url.search, body, state)
      if (url.pathname === '/api/memory/health' && health) hit = health((hit?.body ?? {}) as Record<string, unknown>)
      return new Response(JSON.stringify(hit ? hit.body : { error: { code: 'not_found', message: 'Not found' } }), {
        status: hit ? hit.status : 404,
        headers: { 'Content-Type': 'application/json' },
      })
    }),
  )
  return calls
}

const view = () => mount(<MemoryView route={{ area: 'memory', params: {} }} />)

afterEach(() => vi.unstubAllGlobals())

describe('the health card on the overview', () => {
  test('a healthy box says nothing needs attention and when it was checked', async () => {
    serve()
    const m = view()
    await settle()
    expect(m.q('[data-testid="mm-health-lead"]').textContent).toBe('Nothing needs attention')
    expect(m.q('[data-testid="mm-health-checked"]').textContent).toMatch(/^checked /)
    expect(m.q('[data-testid="mm-health-path"]').getAttribute('aria-label')).toBe(COPY.label.healthChecked)
    expect(m.all('[data-testid="mm-health-path"] li')).toHaveLength(4)
    expect(m.container.querySelector('[data-testid="mm-notices"]')).toBeNull()
    m.unmount()
  })

  test('an open step is the one to do now, with its command to copy', async () => {
    serve((base) => ({
      status: 200,
      body: {
        ...base,
        verdict: 'attention',
        embedder: { recorded: { provider: 'local', model: 'a' }, configured: { provider: 'local', model: 'b' }, mixed: false, needs_switch: true, conflict: null, informational: false },
        steps: [
          { id: 'engine', state: 'clear', waits_on: null, reason_code: null, figures: {} },
          { id: 'extraction', state: 'clear', waits_on: null, reason_code: null, figures: {} },
          { id: 'queue', state: 'clear', waits_on: null, reason_code: null, figures: {} },
          { id: 'embedder', state: 'current', waits_on: null, reason_code: 'embedder_needs_switch', figures: {} },
          { id: 'knowledge', state: 'waiting', waits_on: 'embedder', reason_code: 'knowledge_stale', figures: { pages_stale: 0, models_stale: 2 } },
        ],
      },
    }))
    const m = view()
    await settle()
    expect(m.q('[data-testid="mm-health-lead"]').textContent).toBe('2 things need you')
    const current = m.q('li[aria-current="step"]')
    expect(current.textContent).toContain('Re-embed the store on the embedder settings ask for')
    expect(current.textContent).toContain('Step 3 of 4 · do this now')
    expect(current.querySelector('code')?.textContent).toBe('hal0 memory embedder switch b')
    expect(current.textContent).toContain('dry run by default')
    expect(m.q('li[data-step="knowledge"]').textContent).toContain('Waiting on step 3: the embedder.')
    m.unmount()
  })

  test('the quiet embedder line shows for the upgraded box and raises no alarm', async () => {
    serve((base) => ({
      status: 200,
      body: { ...base, embedder: { recorded: { provider: 'local', model: 'a' }, configured: { provider: 'local', model: 'b' }, mixed: false, needs_switch: true, conflict: null, informational: true } },
    }))
    const m = view()
    await settle()
    expect(m.q('[data-testid="mm-health-embedder"]').textContent).toContain('This store was built with a')
    expect(m.q('[data-testid="mm-health-lead"]').textContent).toBe('Nothing needs attention')
    m.unmount()
  })

  test('a partial answer is said beside the verdict', async () => {
    serve((base) => ({ status: 200, body: { ...base, partial: ['queue'] } }))
    const m = view()
    await settle()
    expect(m.q('[data-testid="mm-health-lead"]').textContent).toBe('Nothing needs attention in what was read')
    expect(m.q('[data-testid="mm-health-qualifier"]').textContent).toBe('Some banks did not answer in time; figures are what was read.')
    m.unmount()
  })

  test('when hal0 does not answer, the card says so and a retry reads again', async () => {
    let fail = true
    const calls = serve((base) => (fail ? { status: 500, body: { error: { code: 'x', message: 'boom' } } } : { status: 200, body: base }))
    const m = view()
    await settle()
    const failed = m.q('[data-testid="mm-health-failed"]')
    expect(failed.textContent).toContain(String(COPY.text.healthFailed))
    expect(failed.textContent).toContain(COPY.tip.healthFailed)
    fail = false
    const before = calls.filter((c) => c === 'GET /api/memory/health').length
    await m.click('[data-testid="mm-health-failed"] button')
    await settle()
    expect(calls.filter((c) => c === 'GET /api/memory/health').length).toBe(before + 1)
    expect(m.q('[data-testid="mm-health-lead"]').textContent).toBe('Nothing needs attention')
    m.unmount()
  })

  test('an engine that does not answer shows no figure and the doctor command', async () => {
    serve((base) => ({
      status: 200,
      body: { ...base, verdict: 'unreachable', engine: { reachable: false, version: null }, extraction: null, embedder: null, queue: null, knowledge: null, banks: null, steps: [{ id: 'engine', state: 'current', waits_on: null, reason_code: 'engine_unreachable', figures: { reachable: false } }] },
    }))
    const m = view()
    await settle()
    const card = m.q('[data-testid="mm-health-unreachable"]')
    expect(card.textContent).toContain(String(COPY.text.healthDown))
    expect(card.querySelector('code')?.textContent).toBe('hal0 doctor')
    m.unmount()
  })

  test('memory turned off is its own state', async () => {
    serve(() => ({ status: 200, body: { enabled: false, reason: 'memory_disabled', checked_at: '2026-12-10T09:00:00Z', verdict: null, partial: [], steps: [] } }))
    const m = view()
    await settle()
    expect(m.q('[data-testid="mm-health-off"]').textContent).toContain(String(COPY.text.healthOff))
    m.unmount()
  })
})

describe('the page notice while writes are paused', () => {
  test('shows above the tabs with its reason, and goes when the gate lifts', async () => {
    let paused = true
    serve((base) => ({ status: 200, body: { ...base, writes: paused ? { paused: true, reason: 'embedder_switch', since: '2026-12-10T08:00:00+00:00' } : null } }))
    const m = view()
    await settle()
    const notice = m.q('[data-testid="mm-notices"]')
    expect(notice.textContent).toContain(String(COPY.text.writesPaused))
    expect(notice.querySelector('[data-tip]')?.getAttribute('data-tip')).toContain('being moved to another embedding model')
    expect(notice.querySelector('[data-tip]')?.getAttribute('data-tip')).not.toContain('T08:00')
    // Above the tabs: the notice comes before the page header in the document.
    expect(m.q('.mm-page').firstElementChild?.getAttribute('data-testid')).toBe('mm-notices')
    paused = false
    await m.click('[data-testid="mm-health"] button')
    await settle()
    expect(m.container.querySelector('[data-testid="mm-notices"]')).toBeNull()
    m.unmount()
  })
})
