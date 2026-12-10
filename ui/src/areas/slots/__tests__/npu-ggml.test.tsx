// @vitest-environment happy-dom
// The ggml-xdna slot form, lane and engine block, ported from the 1.9 npu-ggml-form and npu-ggml-lane tests.
import { act } from 'react'
import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest'
import { mount, type Mounted } from '../../../test/mount'
import { GgmlLane } from '../GgmlLane'
import { GgmlSlotForm } from '../GgmlSlotForm'
import { NpuModelsPanel } from '../NpuModelsPanel'
import { npuSlotsOf } from '../npuSlots'

interface Call { url: string; method: string; body: unknown }
let calls: Call[] = []
let m: Mounted | null = null

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })
const find = (method: string, suffix: string): Call | undefined => calls.find((c) => c.method === method && c.url.endsWith(suffix))
const tick = async () => { await act(async () => { await new Promise((r) => setTimeout(r, 5)) }) }
const byText = (text: string): HTMLElement | null => [...document.querySelectorAll<HTMLElement>('button')].find((b) => b.textContent === text) ?? null
const press = async (el: Element | null) => {
  if (!el) throw new Error('missing element')
  await act(async () => { el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true })) })
}
const change = async (el: HTMLElement, value: string) => {
  await act(async () => {
    const proto = el instanceof HTMLSelectElement ? HTMLSelectElement.prototype : HTMLInputElement.prototype
    Object.getOwnPropertyDescriptor(proto, 'value')?.set?.call(el, value)
    el.dispatchEvent(new Event(el instanceof HTMLSelectElement ? 'change' : 'input', { bubbles: true }))
  })
}

const rawSlots = [
  { name: 'agent', type: 'llm', device: 'gpu', status: 'idle' },
  { name: 'npu-gguf', type: 'llm', binary: 'xdna', device: 'npu', status: 'idle', port: 8310, model_id: 'qwen3-4b', profile: 'xdna', pmode: 'turbo', xdna_path: 'per-op', xdna_reason: "architecture 'gemma4' is not 'qwen35'", metrics: { toks: 12.4 } },
]
const fit = { 'qwen3-4b': { xdna_path: 'fused', reason: 'ok' }, 'gemma4-e4b': { xdna_path: 'per-op', reason: "architecture 'gemma4' is not 'qwen35'" }, huge: { xdna_path: 'per-op', reason: 'x', npu_ok: false, npu_note: 'too big' } }
const knobs = { pmodes: ['balanced', 'turbo'], env: [{ name: 'GGML_XDNA_HEAD', default: '1', doc: 'head mode', fixed: false }, { name: 'GGML_XDNA_PGEMM_GLU_A', default: '0', doc: 'pinned', fixed: true }], host_xrt: { doc: '/opt/xilinx/xrt' } }
const profiles = [{ name: 'xdna', runner: 'xdna', runtime_family: 'llama-server', ctx_size: 8192 }, { name: 'flm', runner: 'flm', runtime_family: 'flm' }, { name: 'chat', runner: 'llama', runtime_family: 'llama-server' }]
const models = { models: [{ id: 'qwen3-4b', type: 'llm' }, { id: 'gemma4-e4b', type: 'llm' }, { id: 'huge', type: 'llm' }] }
const seed = (cfg?: unknown): [string[], unknown][] => [
  [['slots'], rawSlots],
  [['models'], models],
  [['xdna-fit'], fit],
  [['xdna-knobs'], knobs],
  [['profiles'], profiles],
  ...(cfg ? ([[['slots', 'config', 'npu-gguf'], cfg]] as [string[], unknown][]) : []),
]
const cfg = { model: { default: 'qwen3-4b' }, profile: 'xdna', tune: { ctx_size: 16384 }, autoload: false, xdna: { pmode: 'turbo', env: { GGML_XDNA_HEAD: '2' }, host_xrt: null } }
const slot = npuSlotsOf(rawSlots).find((s) => s.name === 'npu-gguf')!

beforeEach(() => {
  calls = []
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    const c: Call = { url: String(url), method: String(init?.method ?? 'GET'), body: typeof init?.body === 'string' ? JSON.parse(init.body) : undefined }
    calls.push(c)
    // The reads a save refetches answer with what the form was seeded with.
    if (c.method === 'GET') {
      if (c.url.endsWith('/api/slots')) return json(rawSlots)
      if (c.url.endsWith('/api/models')) return json(models)
      if (c.url.endsWith('/xdna/fit')) return json({ models: fit })
      if (c.url.endsWith('/xdna/knobs')) return json(knobs)
      if (c.url.endsWith('/api/profiles')) return json(profiles)
      if (c.url.endsWith('/config')) return json(cfg)
    }
    return json({})
  }))
})
afterEach(() => {
  m?.unmount()
  m = null
  vi.unstubAllGlobals()
})

describe('GgmlSlotForm create', () => {
  test('names the slot, shows the Hermes hint, and Create and start posts the body then loads it', async () => {
    const done = vi.fn()
    m = mount(<GgmlSlotForm mode="create" initialModel="qwen3-4b" onDone={done} />, { queryData: seed() })
    expect((m.container.querySelector('input.u-input') as HTMLInputElement).value).toBe('npu-gguf-2')
    expect(m.text()).toContain('Hermes needs at least 64K')
    await press(byText('65,536'))
    await press(byText('turbo'))
    await press(byText('Create and start'))
    await tick()
    expect(find('POST', '/api/slots')?.body).toEqual({
      name: 'npu-gguf-2', type: 'llm', runtime: 'container', binary: 'xdna', device: 'npu', model: 'qwen3-4b', profile: 'xdna', autoload: false,
      xdna: { pmode: 'turbo', env: {}, host_xrt: null }, tune: { ctx_size: 65536 },
    })
    expect(find('POST', '/api/slots/npu-gguf-2/load')).toBeDefined()
    expect(done).toHaveBeenCalled()
  })

  test('a name any slot uses blocks Create, and a missing model says so', async () => {
    m = mount(<GgmlSlotForm mode="create" onDone={vi.fn()} />, { queryData: seed() })
    expect(m.text()).toContain('Pick a model.')
    await change(m.container.querySelector('input.u-input') as HTMLElement, 'agent')
    expect(m.text()).toContain('name already in use')
    expect((byText('Create') as HTMLButtonElement).disabled).toBe(true)
    expect((byText('Create and start') as HTMLButtonElement).disabled).toBe(true)
  })

  test('the model list hides what the NPU cannot run until Show all', async () => {
    m = mount(<GgmlSlotForm mode="create" onDone={vi.fn()} />, { queryData: seed() })
    const labels = (): string[] => [...m!.container.querySelectorAll('option')].map((o) => o.textContent ?? '')
    expect(labels().some((l) => l.startsWith('huge'))).toBe(false)
    await press(byText('Show all (1)'))
    expect(labels().find((l) => l.startsWith('huge'))).toContain('too big')
  })

  test('the pinned knob is shown and never editable', () => {
    m = mount(<GgmlSlotForm mode="create" onDone={vi.fn()} />, { queryData: seed() })
    expect(m.container.querySelector('[data-testid="ggml-fixed-GGML_XDNA_PGEMM_GLU_A"]')?.textContent).toContain('pinned by hal0')
    expect(m.container.querySelector('[data-testid="ggml-env-GGML_XDNA_PGEMM_GLU_A"]')).toBeNull()
    expect(m.container.querySelector('[data-testid="ggml-env-GGML_XDNA_HEAD"]')).not.toBeNull()
  })
})

describe('GgmlSlotForm edit', () => {
  test('sends only what changed, and Save and restart restarts the slot', async () => {
    m = mount(<GgmlSlotForm mode="edit" slot={slot} onDone={vi.fn()} />, { queryData: seed(cfg) })
    expect((byText('Save') as HTMLButtonElement).disabled).toBe(true)
    await press(byText('32,768'))
    await press(byText('Save and restart'))
    await tick()
    expect(find('PUT', '/api/slots/npu-gguf/config')?.body).toEqual({ tune: { ctx_size: 32768 } })
    expect(find('POST', '/api/slots/npu-gguf/restart')).toBeDefined()
  })

  test('delete asks twice', async () => {
    m = mount(<GgmlSlotForm mode="edit" slot={slot} onDone={vi.fn()} />, { queryData: seed(cfg) })
    await press(byText('Delete'))
    expect(calls.some((c) => c.method === 'DELETE')).toBe(false)
    await press(byText('Delete slot'))
    await tick()
    expect(find('DELETE', '/api/slots/npu-gguf')).toBeDefined()
  })

  test('the engine variant saves {xdna} only and restarts a running slot', async () => {
    m = mount(<GgmlSlotForm mode="edit" variant="engine" slot={slot} />, { queryData: seed(cfg) })
    expect(m.container.querySelector('[data-testid="ggml-name"]')).toBeNull()
    await press(byText('balanced'))
    await press(byText('Save engine settings'))
    await tick()
    expect(find('PUT', '/api/slots/npu-gguf/config')?.body).toEqual({ xdna: { pmode: 'balanced', env: { GGML_XDNA_HEAD: '2' }, host_xrt: null } })
    expect(find('POST', '/api/slots/npu-gguf/restart')).toBeDefined()
  })
})

describe('GgmlLane', () => {
  const lane = (occ: unknown, extra: Partial<Parameters<typeof GgmlLane>[0]> = {}) => {
    const onNew = vi.fn()
    const onEdit = vi.fn()
    m = mount(<GgmlLane slots={npuSlotsOf(rawSlots)} occ={occ as never} hw={{ npu_pmode: 'default' } as never} onNew={onNew} onEdit={onEdit} {...extra} />, { queryData: seed() })
    return { onNew, onEdit }
  }

  test('a card shows its fit, the per-op sentence, the power mode it wants and its speed', () => {
    lane({ present: true, slots: [] })
    const card = m!.container.querySelector('[data-testid="ggml-card-npu-gguf"]')!
    expect(card.textContent).toContain('npu-gguf')
    expect(card.textContent).toContain(':8310')
    expect(m!.container.querySelector('[data-testid="ggml-npu-gguf-perop"]')?.textContent).toBe("Per-op path: architecture gemma4, not qwen35. Correct, slower decode.")
    expect(m!.container.querySelector('[data-testid="ggml-pmode-npu-gguf"]')?.textContent).toBe('wants turbo')
    expect(m!.container.querySelector('[data-testid="ggml-mx-npu-gguf"]')?.textContent).toBe('12 tok/s')
  })

  test('Add opens the create drawer, and a missing image disables it and offers the pull', async () => {
    const { onNew } = lane({ present: true, slots: [], npu_engines: { xdna: { pulled: true } } })
    await press(byText('Add ggml-xdna slot'))
    expect(onNew).toHaveBeenCalled()
    m?.unmount()
    lane({ present: true, slots: [], npu_engines: { xdna: { pulled: false } } })
    expect((byText('Add ggml-xdna slot') as HTMLButtonElement).disabled).toBe(true)
    await press(byText('Pull'))
    await tick()
    expect(find('POST', '/api/runner-images/xdna/pull')).toBeDefined()
  })

  test('with no xdna slot it says what a ggml-xdna slot is', () => {
    m = mount(<GgmlLane slots={[]} onNew={vi.fn()} onEdit={vi.fn()} />, { queryData: seed() })
    expect(m.text()).toContain('No ggml-xdna slot yet.')
  })
})

describe('NpuModelsPanel New slot', () => {
  test('a row opens the create drawer with its model, and is disabled while the image is missing', async () => {
    const onNewSlot = vi.fn()
    m = mount(<NpuModelsPanel xdnaSlots={new Set()} onOpenSlot={vi.fn()} onNewSlot={onNewSlot} />, { queryData: seed() })
    const first = m.container.querySelector('[data-testid="gguf-row-qwen3-4b"]')!
    await press([...first.querySelectorAll('button')].find((b) => b.textContent === 'New slot') ?? null)
    expect(onNewSlot).toHaveBeenCalledWith('qwen3-4b')
    m.unmount()
    m = mount(<NpuModelsPanel xdnaSlots={new Set()} onOpenSlot={vi.fn()} onNewSlot={onNewSlot} imageMissing />, { queryData: seed() })
    expect(([...m.container.querySelectorAll('button')].find((b) => b.textContent === 'New slot') as HTMLButtonElement).disabled).toBe(true)
  })
})
