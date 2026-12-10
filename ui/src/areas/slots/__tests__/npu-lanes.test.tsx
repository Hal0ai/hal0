// @vitest-environment happy-dom
// The FLM lane controls and the NPU conflict confirm, ported from the 1.9 npu-flm-lane and
// npu-conflict-start tests onto the 2.0 shell.
import { act } from 'react'
import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest'
import { mount, type Mounted } from '../../../test/mount'
import { FlmLane } from '../FlmLane'
import { npuSlotsOf } from '../npuSlots'
import { useNpuStart } from '../useNpuStart'

interface Call { url: string; method: string; body: unknown }
let calls: Call[] = []
let m: Mounted | null = null
let respond: (c: Call) => Response | null = () => null
// What the reads a refetch makes answer with: the seeded values.
const served: { slots: unknown; cfg: unknown } = { slots: [], cfg: {} }

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })
const find = (method: string, suffix: string): Call | undefined => calls.find((c) => c.method === method && c.url.endsWith(suffix))
const tick = async () => { await act(async () => { await new Promise((r) => setTimeout(r, 5)) }) }
const dialog = (): HTMLElement | null => document.querySelector('[role="dialog"]')
const press = async (el: Element | null) => {
  if (!el) throw new Error('missing element')
  await act(async () => { el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true })) })
}
const sw = (label: string): HTMLElement => m?.q(`[role="switch"][aria-label="${label}"]`) as HTMLElement
const button = (label: string): HTMLElement | null => [...document.querySelectorAll<HTMLElement>('button')].find((b) => b.textContent === label || b.getAttribute('aria-label') === label) ?? null

const flmSlots = (status: string) => [
  { name: 'flm', type: 'llm', device: 'npu', status, port: 8301, model_id: 'gemma4-it:e4b', npu: { chat: true } },
  { name: 'flm-stt', type: 'transcription', device: 'npu', status },
]
const catalog = { probe_ok: true, models: [{ model: 'gemma4-it:e4b', installed: true, capabilities: ['chat'], size_bytes: 4e9 }, { model: 'whisper-v3:turbo', installed: true, capabilities: ['stt'] }] }
const seed = (status: string, cfg: unknown = { npu: { chat: true }, model: { default: 'gemma4-it:e4b' }, profile: 'flm' }): [string[], unknown][] => [
  [['slots'], flmSlots(status)],
  [['slots', 'config', 'flm'], cfg],
  [['flm-catalogue'], catalog],
]
const lane = (status: string, cfg?: unknown) => {
  served.slots = flmSlots(status)
  served.cfg = cfg ?? { npu: { chat: true }, model: { default: 'gemma4-it:e4b' }, profile: 'flm' }
  m = mount(<FlmLane slots={npuSlotsOf(flmSlots(status))} onOpenSlot={vi.fn()} />, { queryData: seed(status, cfg) })
}

beforeEach(() => {
  calls = []
  respond = () => null
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    const c: Call = { url: String(url), method: String(init?.method ?? 'GET'), body: typeof init?.body === 'string' ? JSON.parse(init.body) : undefined }
    calls.push(c)
    const own = respond(c)
    if (own) return own
    if (c.method === 'GET' && c.url.endsWith('/api/slots')) return json(served.slots)
    if (c.method === 'GET' && c.url.endsWith('/config')) return json(served.cfg)
    if (c.method === 'GET' && c.url.endsWith('/flm/models')) return json(catalog)
    return json({})
  }))
})
afterEach(() => {
  m?.unmount()
  m = null
  vi.unstubAllGlobals()
})

describe('FlmLane', () => {
  test('with no FLM slot it offers to create one, named around the taken names', async () => {
    m = mount(<FlmLane slots={[]} onOpenSlot={vi.fn()} />, { queryData: [[['slots'], [{ name: 'flm' }]]] })
    expect(m.text()).toContain('No FLM slot yet.')
    await m.click('button')
    expect(find('POST', '/api/slots')?.body).toEqual({ name: 'flm-npu', type: 'llm', runtime: 'container', device: 'npu', profile: 'flm' })
  })

  test('a stopped lane saves a role and starts FLM without asking', async () => {
    lane('offline')
    await press(sw('Speech to text'))
    await tick()
    expect(dialog()).toBeNull()
    expect(find('PUT', '/api/slots/flm/config')?.body).toEqual({ npu: { chat: true, asr: true, embed: false }, model: { default: 'gemma4-it:e4b' } })
    expect(find('POST', '/api/slots/flm/load')).toBeDefined()
  })

  test('a running lane names what pauses, then restarts onto the change', async () => {
    lane('idle', { npu: { chat: true, asr: true }, model: { default: 'gemma4-it:e4b' } })
    await press(sw('Embeddings'))
    expect(dialog()?.textContent).toContain('FLM restarts to add this role.')
    expect(dialog()?.textContent).toContain('chat and speech-to-text stop answering')
    expect(calls.filter((c) => c.method === 'PUT')).toHaveLength(0)
    await press(button('Start embeddings and restart FLM'))
    await tick()
    expect(find('PUT', '/api/slots/flm/config')?.body).toMatchObject({ npu: { chat: true, asr: true, embed: true } })
    expect(find('POST', '/api/slots/flm/restart')).toBeDefined()
  })

  test('switching off the only running role stops FLM', async () => {
    lane('serving')
    await press(sw('Chat'))
    expect(dialog()?.textContent).toContain('the NPU is released')
    await press(button('Stop FLM'))
    await tick()
    expect(find('PUT', '/api/slots/flm/config')?.body).toMatchObject({ npu: { chat: false } })
    expect(find('POST', '/api/slots/flm/unload')).toBeDefined()
  })

  test('speech to text and embeddings stay locked until a chat model is saved', () => {
    lane('offline', { npu: { chat: true }, model: {} })
    m = mount(<FlmLane slots={npuSlotsOf([{ name: 'flm', type: 'llm', device: 'npu', status: 'offline' }])} onOpenSlot={vi.fn()} />, { queryData: [[['slots'], []], [['slots', 'config', 'flm'], { npu: { chat: true } }], [['flm-catalogue'], catalog]] })
    expect(sw('Pick a chat model first.').hasAttribute('disabled')).toBe(true)
  })
})

describe('useNpuStart', () => {
  function Probe({ onResult }: { onResult(r: string, settled: boolean): void }) {
    const s = useNpuStart()
    return (
      <>
        <button type="button" data-testid="go" onClick={() => void s.run('npu-gguf', 'load', { onSettled: () => onResult('settled', true) }).then((r) => onResult(r, false))}>go</button>
        {s.dialog}
      </>
    )
  }
  const conflict = { error: { code: 'slot.npu_conflict', message: 'held', details: { slot: 'npu-gguf', holders: ['flm'], holder_engine: 'flm', unloads: ['flm', 'flm-stt'], pinned: false, pending: false } } }

  test('a refused start asks, and the confirmed retry carries the unload flag once', async () => {
    let first = true
    respond = (c) => {
      if (c.method === 'POST' && c.url.endsWith('/load') && first) { first = false; return json(conflict, 409) }
      return null
    }
    const seen: string[] = []
    m = mount(<Probe onResult={(r) => seen.push(r)} />)
    await m.click('[data-testid="go"]')
    await tick()
    expect(seen).toContain('prompted')
    expect(dialog()?.textContent).toContain('Unload flm to start npu-gguf?')
    expect(dialog()?.textContent).toContain('Starting it will unload flm, flm-stt.')
    expect(dialog()?.textContent).toContain('Nothing is unloaded unless you confirm.')
    await press(button('Unload and start'))
    await tick()
    const loads = calls.filter((c) => c.method === 'POST' && c.url.endsWith('/slots/npu-gguf/load'))
    expect(loads.map((c) => c.body)).toEqual([undefined, { unload_npu_holder: true }])
    expect(seen).toContain('settled')
  })

  test('cancel leaves everything loaded and settles', async () => {
    respond = (c) => (c.url.endsWith('/load') ? json(conflict, 409) : null)
    const seen: string[] = []
    m = mount(<Probe onResult={(r) => seen.push(r)} />)
    await m.click('[data-testid="go"]')
    await tick()
    await press(button('Cancel'))
    expect(calls.filter((c) => c.url.endsWith('/load'))).toHaveLength(1)
    expect(seen).toContain('settled')
    expect(dialog()).toBeNull()
  })

  test('another error goes back to the caller', async () => {
    respond = (c) => (c.url.endsWith('/load') ? json({ error: { code: 'slot.not_found', message: 'gone' } }, 404) : null)
    let failed = ''
    function Fail() {
      const s = useNpuStart()
      return <button type="button" data-testid="go" onClick={() => void s.run('x', 'load').catch((e: Error) => { failed = e.message })}>go</button>
    }
    m = mount(<Fail />)
    await m.click('[data-testid="go"]')
    await tick()
    expect(failed).toBe('gone')
  })
})
