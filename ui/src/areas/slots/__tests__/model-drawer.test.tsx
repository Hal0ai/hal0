// @vitest-environment happy-dom
import { act } from 'react'
import { describe, expect, test } from 'vitest'
import { mount } from '../../../test/mount'
import { ModelDrawer } from '../ModelDrawer'
import { factsBody, formOf, laneLabel, overridden, remaining, saveError, templateOptions } from '../modelFacts'
import { modelRows } from '../rows'

const GB = 1024 ** 3
const wire = (over: Record<string, unknown> = {}) => ({
  id: 'qwen3-8b',
  name: 'Qwen3 8B',
  size_bytes: 4 * GB,
  capabilities: ['chat'],
  type: 'llm',
  runs_on: ['gpu-rocm', 'gpu-vulkan', 'cpu'],
  provider: null,
  provider_effective: 'llama-server',
  chat_template: null,
  mtp: null,
  jinja: null,
  mmproj: null,
  draft: null,
  ...over,
})

const seed: [string[], unknown][] = [
  [['chat-templates'], [{ id: 'auto', label: 'Auto (GGUF embedded)', valid: true }, { id: 'chatml', label: 'chatml', valid: true }, { id: 'old', label: 'old', valid: false, error: 'does not render a system turn' }]],
  [['meta-enums'], ['llama-server', 'flm', 'kokoro']],
  [['models', 'files', 'qwen3-8b'], { ok: true, files: [] }],
]

function drawer(over: Record<string, unknown> = {}, saved: { id: string; body: Record<string, unknown> }[] = [], fail?: unknown) {
  const model = modelRows([wire(over)])[0]
  return mount(
    <ModelDrawer
      model={model}
      profiles={[]}
      onClose={() => undefined}
      onSave={async (id, body) => {
        saved.push({ id, body })
        if (fail) throw fail
      }}
    />,
    { queryData: seed as never },
  )
}

const drawerEl = () => document.body.querySelector('.u-drawer') as HTMLElement
const field = (label: string) => drawerEl().querySelector<HTMLElement>(`[aria-label="${label}"]`) as HTMLInputElement | HTMLSelectElement
const saveBtn = () => [...drawerEl().querySelectorAll<HTMLButtonElement>('button')].find((b) => (b.textContent ?? '').trim() === 'Save') as HTMLButtonElement
const click = (el: Element) => act(async () => { el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true })) })
const typeIn = (el: HTMLInputElement, v: string) =>
  act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set?.call(el, v)
    el.dispatchEvent(new Event('input', { bubbles: true }))
  })
const choose = (el: HTMLSelectElement, v: string) =>
  act(async () => {
    Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value')?.set?.call(el, v)
    el.dispatchEvent(new Event('change', { bubbles: true }))
  })

describe('model facts logic', () => {
  test('a save sends only what changed, auto and an emptied path are null', () => {
    const base = formOf(modelRows([wire({ mmproj: '/models/p.gguf', jinja: false })])[0].facts)
    expect(factsBody(base, base)).toEqual({})
    expect(factsBody(base, { ...base, mtp: 'off', jinja: 'auto', mmproj: ' ', chatTemplate: 'chatml', provider: 'flm' })).toEqual({ mtp: false, jinja: null, mmproj: null, chat_template: 'chatml', provider: 'flm' })
    const pinned = formOf(modelRows([wire({ chat_template: 'chatml' })])[0].facts)
    expect(factsBody(pinned, { ...pinned, chatTemplate: 'auto' })).toEqual({ chat_template: null })
  })
  test('only overridden capabilities are listed, the rest are offered', () => {
    const form = formOf(modelRows([wire({ mtp: false })])[0].facts)
    expect(overridden(form)).toEqual([{ id: 'mtp', value: false }])
    expect(remaining(form)).toEqual(['jinja'])
  })
  test('templates list auto first and mark a failing render', () => {
    const o = templateOptions([{ id: 'x', label: 'X', valid: false, error: 'bad' }, { id: 'auto' }])
    expect(o.map((t) => t.id)).toEqual(['auto', 'x'])
    expect(o[1]).toMatchObject({ broken: true, error: 'bad' })
  })
  test('lanes read as device and path', () => {
    expect(laneLabel('gpu-rocm')).toBe('GPU · ROCm')
    expect(laneLabel('npu')).toBe('NPU')
  })
  test('a refused drafter shows the first reason, a refused projector sits on its field', () => {
    expect(saveError({ code: 'model.draft_mismatch', message: 'm', details: { reasons: ['hidden size differs'] } }, 'x')).toEqual({ field: 'draft', text: 'hidden size differs' })
    expect(saveError({ code: 'model.draft_mismatch', message: 'm', details: {} }, 'x').text).toBe('does not fit this model')
    expect(saveError({ code: 'model.mmproj_not_found', message: 'gone' }, 'x')).toEqual({ field: 'projector', text: 'gone' })
    expect(saveError(new Error('boom'), 'x')).toEqual({ field: null, text: 'boom' })
  })
})

describe('model drawer facts', () => {
  test('it names the lanes the model runs on', () => {
    const m = drawer()
    expect(drawerEl().querySelector('[data-testid=runs-on]')?.textContent).toContain('GPU · ROCm')
    expect(drawerEl().querySelector('[data-testid=runs-on]')?.textContent).toContain('CPU')
    m.unmount()
  })
  test('nothing changed leaves Save off', () => {
    const m = drawer()
    expect(saveBtn().disabled).toBe(true)
    m.unmount()
  })
  test('engine and chat template are picked and saved as facts', async () => {
    const saved: { id: string; body: Record<string, unknown> }[] = []
    const m = drawer({}, saved)
    expect([...(field('Engine') as HTMLSelectElement).options].map((o) => o.value)).toEqual(['', 'llama-server', 'flm', 'kokoro'])
    await choose(field('Engine') as HTMLSelectElement, 'flm')
    await choose(field('Chat template') as HTMLSelectElement, 'chatml')
    await click(saveBtn())
    expect(saved).toEqual([{ id: 'qwen3-8b', body: { provider: 'flm', chat_template: 'chatml' } }])
    m.unmount()
  })
  test('a template that fails its test render says why', async () => {
    const m = drawer()
    await choose(field('Chat template') as HTMLSelectElement, 'old')
    expect(drawerEl().textContent).toContain('does not render a system turn')
    m.unmount()
  })
  test('an override is added from the menu, shown as a chip, and removed', async () => {
    const saved: { id: string; body: Record<string, unknown> }[] = []
    const m = drawer({}, saved)
    expect(drawerEl().querySelector('[data-testid=cap-mtp]')).toBeNull()
    await click(drawerEl().querySelector('button[aria-label="Add override"], .u-menu button') as Element)
    const item = [...document.body.querySelectorAll<HTMLElement>('[role=menuitem]')].find((i) => i.textContent?.includes('MTP heads: Off'))
    expect(item).toBeTruthy()
    await click(item as HTMLElement)
    expect(drawerEl().querySelector('[data-testid=cap-mtp]')?.textContent).toContain('MTP heads Off')
    expect(drawerEl().textContent).toContain('MTP heads marked absent')
    await click(saveBtn())
    expect(saved[0].body).toEqual({ mtp: false })
    m.unmount()
  })
  test('an existing override shows and can be cleared', async () => {
    const saved: { id: string; body: Record<string, unknown> }[] = []
    const m = drawer({ jinja: false }, saved)
    expect(drawerEl().textContent).toContain('Jinja marked unsupported')
    await click(drawerEl().querySelector('[aria-label="Remove override: Jinja"]') as Element)
    await click(saveBtn())
    expect(saved[0].body).toEqual({ jinja: null })
    m.unmount()
  })
  test('the projector path is edited and a refusal lands on the field', async () => {
    const saved: { id: string; body: Record<string, unknown> }[] = []
    const m = drawer({}, saved, { code: 'model.mmproj_outside_store', message: 'The projector must sit inside a model folder.' })
    await typeIn(field('Projector path') as HTMLInputElement, '/etc/mmproj.gguf')
    await click(saveBtn())
    expect(saved[0].body).toEqual({ mmproj: '/etc/mmproj.gguf' })
    expect(drawerEl().querySelector('[role=alert]')?.textContent).toContain('inside a model folder')
    m.unmount()
  })
  test('pair a draft model by path, with the drafter reason when it does not fit', async () => {
    const saved: { id: string; body: Record<string, unknown> }[] = []
    const m = drawer({}, saved, { code: 'model.draft_mismatch', message: 'm', details: { reasons: ['hidden size differs'] } })
    await typeIn(field('Draft model path') as HTMLInputElement, '/models/d.gguf')
    await click(saveBtn())
    expect(saved[0].body).toEqual({ draft: '/models/d.gguf' })
    expect(drawerEl().textContent).toContain('hidden size differs')
    m.unmount()
  })
  test('unpair keeps the file and clears the pairing', async () => {
    const saved: { id: string; body: Record<string, unknown> }[] = []
    const m = drawer({ draft: '/models/d.gguf' }, saved)
    expect((field('Draft model path') as HTMLInputElement).value).toBe('/models/d.gguf')
    const unpair = [...drawerEl().querySelectorAll<HTMLButtonElement>('button')].find((b) => (b.textContent ?? '').trim() === 'Unpair') as HTMLButtonElement
    await click(unpair)
    expect(saved).toEqual([{ id: 'qwen3-8b', body: { draft: null } }])
    m.unmount()
  })
  test('the suggestion and the facts save in one write', async () => {
    const saved: { id: string; body: Record<string, unknown> }[] = []
    const model = modelRows([wire()])[0]
    const m = mount(
      <ModelDrawer model={model} profiles={[{ name: 'fast', backend: 'x', ctx: null, flags: '' } as never]} onClose={() => undefined} onSave={async (id, body) => void saved.push({ id, body })} />,
      { queryData: seed as never },
    )
    await choose(field('Suggested') as HTMLSelectElement, 'fast')
    await choose(field('Chat template') as HTMLSelectElement, 'chatml')
    await click(saveBtn())
    expect(saved[0].body).toEqual({ suggested_profile: 'fast', chat_template: 'chatml' })
    m.unmount()
  })
})
