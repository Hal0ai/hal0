// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { mount } from '../../../test/mount'
import { mockState, resolveMock } from '../../../mocks/v2/handlers'
import { MemoryView } from '../MemoryView'
import { COPY } from '../copy'
import { decisionServerNote, formState, remoteMissing, saveErrors } from '../own-models'

const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 30)) })

interface Serve {
  needsSwitch?: boolean
  mixed?: boolean
  decision?: Record<string, unknown>
  gate?: boolean
  putStatus?: number
  putBody?: unknown
}

function serve(opts: Serve = {}) {
  const state = mockState()
  const calls: { method: string; path: string; body: unknown }[] = []
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: unknown, init?: { method?: string; body?: unknown }) => {
      const url = new URL(String(input), 'http://box.example')
      const method = String(init?.method ?? 'GET')
      const body = typeof init?.body === 'string' ? JSON.parse(init.body) : (init?.body ?? null)
      calls.push({ method, path: url.pathname, body })
      let hit: { status: number; body: unknown } | null = resolveMock(method, url.pathname + url.search, body, state)
      if (url.pathname === '/api/memory/models' && hit) {
        const b = hit.body as { embeddings: Record<string, unknown>; decision: Record<string, unknown> }
        hit = {
          status: 200,
          body: {
            ...b,
            embeddings: { ...b.embeddings, needs_switch: opts.needsSwitch ?? false, mixed: opts.mixed ?? false, recorded: 'old-model', model: 'new-model', provider: 'local' },
            decision: { ...b.decision, ...opts.decision },
          },
        }
      }
      if (url.pathname === '/api/memory/health' && opts.gate && hit) hit = { status: 200, body: { ...(hit.body as object), writes: { paused: true, reason: 'embedder_switch', since: null } } }
      if (url.pathname === '/api/settings' && method === 'PUT' && opts.putStatus) hit = { status: opts.putStatus, body: opts.putBody }
      return new Response(JSON.stringify(hit ? hit.body : { error: { code: 'not_found', message: 'Not found' } }), {
        status: hit ? hit.status : 404,
        headers: { 'Content-Type': 'application/json' },
      })
    }),
  )
  return calls
}

afterEach(() => vi.unstubAllGlobals())

const route = { area: 'memory', tab: 'models', params: {} } as never
const row = (m: ReturnType<typeof mount>, job: string) => m.all('.u-list-row:not(.u-list-head)').find((r) => r.textContent?.includes(job)) as HTMLElement
const inDialog = (m: ReturnType<typeof mount>) => document.body.querySelector('[role="dialog"]') as HTMLElement

async function type(el: HTMLElement, value: string) {
  const input = el as HTMLInputElement | HTMLSelectElement
  await act(async () => {
    const proto = input instanceof HTMLSelectElement ? HTMLSelectElement.prototype : HTMLInputElement.prototype
    Object.getOwnPropertyDescriptor(proto, 'value')?.set?.call(input, value)
    input.dispatchEvent(new Event(input instanceof HTMLSelectElement ? 'change' : 'input', { bubbles: true }))
  })
}

async function press(el: Element) {
  await act(async () => {
    el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
  })
}

describe('re-embedding, from the Models tab', () => {
  test('a store on another model shows the dry-run command and the guards', async () => {
    serve({ needsSwitch: true })
    const m = mount(<MemoryView route={route} />)
    await settle()
    expect(m.text()).toContain(COPY.text.needsSwitch)
    expect(m.text()).not.toContain('not built yet')
    expect(m.q('.mm-hp-cmd code').textContent).toBe('hal0 memory embedder switch new-model')
    expect(m.text()).toContain('dry run by default')
    expect(m.text()).toContain('refuses when the engine is not ready')
    expect(m.text()).toContain('one run goes at a time')
    m.unmount()
  })

  test('a mixed store gets the same way out, in its own words', async () => {
    serve({ mixed: true })
    const m = mount(<MemoryView route={route} />)
    await settle()
    expect(m.text()).toContain(COPY.text.mixedStore)
    expect(m.q('.mm-hp-cmd code').textContent).toContain('hal0 memory embedder switch')
    m.unmount()
  })

  test('nothing is offered for a store that matches', async () => {
    serve()
    const m = mount(<MemoryView route={route} />)
    await settle()
    expect(m.container.querySelector('.mm-hp-cmd')).toBeNull()
    m.unmount()
  })

  test('while a run holds the write gate the tab says memory is out of service', async () => {
    serve({ gate: true, needsSwitch: true })
    const m = mount(<MemoryView route={route} />)
    await settle()
    expect(m.text()).toContain(COPY.text.reembedBusy)
    m.unmount()
  })
})

describe('the reranker and decision model settings', () => {
  test('the reranker form sends only what changed, as a partial of the settings', async () => {
    const calls = serve()
    const m = mount(<MemoryView route={route} />)
    await settle()
    await press(row(m, COPY.label.reranking).querySelector('button') as HTMLElement)
    const dialog = inDialog(m)
    const save = Array.from(dialog.querySelectorAll('button')).find((b) => b.textContent === COPY.action.saveModel) as HTMLButtonElement
    expect(save.disabled).toBe(true)
    await type(dialog.querySelector('input[aria-label="' + COPY.label.candidates + '"]') as HTMLElement, '40')
    expect(save.disabled).toBe(false)
    await press(save)
    await settle()
    const put = calls.find((c) => c.method === 'PUT' && c.path === '/api/settings')
    expect(put?.body).toEqual({ memory: { models: { reranker_max_candidates: 40 } } })
    expect(inDialog(m)).toBeNull()
    m.unmount()
  })

  test('a remote provider needs its endpoint before it can be saved', async () => {
    serve()
    const m = mount(<MemoryView route={route} />)
    await settle()
    await press(row(m, COPY.label.reranking).querySelector('button') as HTMLElement)
    const dialog = inDialog(m)
    await type(dialog.querySelector('select') as HTMLElement, 'tei')
    const save = Array.from(dialog.querySelectorAll('button')).find((b) => b.textContent === COPY.action.saveModel) as HTMLButtonElement
    expect(save.disabled).toBe(true)
    expect(dialog.textContent).toContain('The endpoint is required for this provider.')
    await type(dialog.querySelector('input[aria-label="' + COPY.label.endpoint + '"]') as HTMLElement, 'http://rerank.example/')
    expect(save.disabled).toBe(false)
    m.unmount()
  })

  test('a refused save names the field and keeps the form open', async () => {
    serve({ putStatus: 422, putBody: { error: { code: 'config.invalid', message: 'bad config', details: { 'memory.models.reranker_max_candidates': 'At most 300.' } } } })
    const m = mount(<MemoryView route={route} />)
    await settle()
    await press(row(m, COPY.label.reranking).querySelector('button') as HTMLElement)
    const dialog = inDialog(m)
    await type(dialog.querySelector('input[aria-label="' + COPY.label.candidates + '"]') as HTMLElement, '900')
    await press(Array.from(dialog.querySelectorAll('button')).find((b) => b.textContent === COPY.action.saveModel) as HTMLElement)
    await settle()
    expect(inDialog(m)).not.toBeNull()
    expect(inDialog(m).textContent).toContain('At most 300.')
    m.unmount()
  })

  test('the decision model can be turned on from the page', async () => {
    const calls = serve()
    const m = mount(<MemoryView route={route} />)
    await settle()
    const open = row(m, COPY.label.decision).querySelector('button') as HTMLElement
    expect(open.textContent).toBe(COPY.action.setUp)
    expect(m.text()).not.toContain('cannot be turned on here yet')
    await press(open)
    const dialog = inDialog(m)
    await type(dialog.querySelector('select') as HTMLElement, 'off')
    await type(dialog.querySelector('select') as HTMLElement, 'hindsight-cloud')
    expect(dialog.textContent).toContain(COPY.tip.decisionCloud)
    await press(Array.from(dialog.querySelectorAll('button')).find((b) => b.textContent === COPY.action.saveModel) as HTMLElement)
    await settle()
    expect(calls.find((c) => c.method === 'PUT' && c.path === '/api/settings')?.body).toEqual({ memory: { decision: { provider: 'hindsight-cloud' } } })
    m.unmount()
  })

  test('a local decision server that is not installed says how to install it', async () => {
    serve({ decision: { enabled: true, provider: 'local', reachable: false, installed: false, unit_active: null } })
    const m = mount(<MemoryView route={route} />)
    await settle()
    await press(row(m, COPY.label.decision).querySelector('button') as HTMLElement)
    const dialog = inDialog(m)
    expect(dialog.textContent).toContain('The decision server is not installed.')
    expect(dialog.querySelector('code')?.textContent).toBe('sudo hal0 memory decision install')
    m.unmount()
  })
})

describe('own-models pure helpers', () => {
  test('formState keeps unchanged and invalid values out of the patch', () => {
    const keys = [
      { key: 'memory.models.reranker_max_candidates', kind: 'integer' as const },
      { key: 'memory.models.reranker_model', kind: 'string' as const },
    ]
    const live = { memory: { models: { reranker_max_candidates: 60, reranker_model: 'x' } } }
    expect(formState(keys, { 'memory.models.reranker_max_candidates': '60', 'memory.models.reranker_model': 'x' }, live).dirty).toEqual([])
    expect(formState(keys, { 'memory.models.reranker_max_candidates': 'abc' }, live).invalid).toEqual({ 'memory.models.reranker_max_candidates': 'Whole numbers only.' })
    expect(formState(keys, { 'memory.models.reranker_max_candidates': '' }, live).patch).toEqual({ memory: { models: { reranker_max_candidates: null } } })
  })

  test('remoteMissing asks for the model id only on litellm', () => {
    expect(Object.keys(remoteMissing('tei', {}, {}))).toHaveLength(1)
    expect(Object.keys(remoteMissing('litellm', {}, {}))).toHaveLength(2)
    expect(remoteMissing('local', {}, {})).toEqual({})
  })

  test('saveErrors maps a config.invalid detail onto its field', () => {
    const e = { code: 'config.invalid', message: 'bad', details: { 'memory.decision.provider': 'nope', 'slots.x': 'other' } }
    expect(saveErrors(e, ['memory.decision.provider'])).toEqual({ fields: { 'memory.decision.provider': 'nope' }, other: ['slots.x: other'], message: 'bad' })
  })

  test('the decision note speaks of the saved local provider only', () => {
    expect(decisionServerNote({ provider: 'off', reachable: false, installed: false, unitActive: null })).toBeNull()
    expect(decisionServerNote({ provider: 'local', reachable: true, installed: true, unitActive: true })?.tone).toBe('ok')
    expect(decisionServerNote({ provider: 'local', reachable: false, installed: true, unitActive: false })?.text).toContain('installed but not running')
  })
})
