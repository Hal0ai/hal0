// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test } from 'vitest'
import { mount } from '../../../test/mount'
import { waitForDom } from '../../../test/settle-queries'
import { IMAGE_MODELS, IMAGE_STATUS } from '../../../mocks/v2/image'
import { GenerateTab } from '../GenerateTab'
import { stubImage, type Call } from './helpers'

const restore: (() => void)[] = []
afterEach(() => {
  while (restore.length) restore.pop()?.()
})

const mountGenerate = async (over: Record<string, unknown> = {}, fail: string[] = []) => {
  const calls: Call[] = []
  restore.push(stubImage(over, fail, calls))
  const m = mount(<GenerateTab />)
  await waitForDom(() => m.container.querySelector('[aria-label="Prompt"]') !== null, 'the form')
  return { m, calls }
}
const mountEmpty = async (over: Record<string, unknown>) => {
  restore.push(stubImage(over))
  const m = mount(<GenerateTab />)
  await waitForDom(() => m.container.querySelector('.u-empty') !== null, 'the empty state')
  return { m }
}
const type = async (m: ReturnType<typeof mount>, text: string) => {
  const input = m.q('input[aria-label="Prompt"]') as HTMLInputElement
  await act(async () => {
    const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set
    set?.call(input, text)
    input.dispatchEvent(new Event('input', { bubbles: true }))
  })
}
const generate = async (m: ReturnType<typeof mount>) => {
  await act(async () => {
    ;(Array.from(m.all('button')).find((b) => b.textContent === 'Generate') as HTMLButtonElement).click()
    await new Promise((r) => setTimeout(r, 30))
  })
}
const button = (m: ReturnType<typeof mount>) => Array.from(m.all('button')).find((b) => b.textContent === 'Generate') as HTMLButtonElement

describe('image generate', () => {
  test('test_generate_is_disabled_until_there_is_a_prompt', async () => {
    const { m } = await mountGenerate()
    expect(button(m).disabled).toBe(true)
    await type(m, 'a cat')
    expect(button(m).disabled).toBe(false)
    m.unmount()
  })
  test('test_generate_posts_the_prompt_and_shows_the_image', async () => {
    const { m, calls } = await mountGenerate()
    await type(m, 'a cat')
    await generate(m)
    expect(calls).toContainEqual({ method: 'POST', path: '/v1/images/generations' })
    expect((m.q('img.im-result') as HTMLImageElement).getAttribute('src')).toBe('/api/images/cache/a.png')
    m.unmount()
  })
  test('test_generate_error_shows_no_image', async () => {
    const { m, calls } = await mountGenerate({}, ['POST /v1/images/generations'])
    await type(m, 'a cat')
    await generate(m)
    expect(calls.filter((c) => c.method === 'POST')).toHaveLength(1)
    expect(m.container.querySelector('img.im-result')).toBeNull()
    m.unmount()
  })
  test('test_does_not_fit_blocks_generate_and_says_why', async () => {
    const bad = { fit: { verdict: 'wont_fit', reason: 'Needs more GPU memory.', render_free_gb: 1, ram_free_gb: 1 }, size: '1024x1024' }
    const { m } = await mountGenerate({ 'GET /api/comfyui/models/flux-schnell/fit': bad })
    await type(m, 'a cat')
    await waitForDom(() => m.container.textContent?.includes('Needs more GPU memory.') === true, 'the reason')
    expect(button(m).disabled).toBe(true)
    m.unmount()
  })
  test('test_a_fit_reason_shows_when_it_fits_too', async () => {
    const ok = { fit: { verdict: 'fits', reason: 'Needs 12 GB of the 84 GB GPU memory.', render_free_gb: 60, ram_free_gb: 40 }, size: '1024x1024' }
    const { m } = await mountGenerate({ 'GET /api/comfyui/models/flux-schnell/fit': ok })
    await waitForDom(() => m.container.textContent?.includes('Needs 12 GB of the 84 GB GPU memory.') === true, 'the reason')
    m.unmount()
  })
  test('test_handover_strip_shows_during_a_render', async () => {
    const live = { ...IMAGE_STATUS, mode: 'generation', engine: 'generating', queue: { running: 1, pending: 0 }, arbiter: { ...IMAGE_STATUS.arbiter, saved_llm_slots: ['fast'] } }
    const { m } = await mountGenerate({ 'GET /api/comfyui/status': live })
    await waitForDom(() => m.container.textContent?.includes('Paused slots: fast') === true, 'the strip')
    m.unmount()
  })
  test('test_only_text_to_image_models_are_offered', async () => {
    const { m } = await mountGenerate()
    const opts = Array.from(m.all('select[aria-label="Model"] option')).map((o) => o.textContent)
    expect(opts).toEqual(['FLUX.1 schnell'])
    m.unmount()
  })
  test('test_empty_when_no_model_is_installed', async () => {
    restore.push(stubImage({ 'GET /api/comfyui/models': { ...IMAGE_MODELS, models: IMAGE_MODELS.models.map((m) => ({ ...m, state: 'none' })) } }))
    const m = mount(<GenerateTab />)
    await waitForDom(() => m.container.textContent?.includes('Install a model') === true, 'the empty state')
    expect(Array.from(m.all('button')).some((b) => b.textContent === 'Go to Models')).toBe(true)
    m.unmount()
  })

  test('test_no_engine_shows_the_reason_and_a_disabled_generate', async () => {
    const reason = 'no ROCm lane on this host (ComfyUI needs /dev/kfd and a render node)'
    const m = (await mountEmpty({ 'GET /api/comfyui/models': { ...IMAGE_MODELS, engine: { available: false, reason } } })).m
    expect(m.container.textContent).toContain(reason)
    expect(button(m).disabled).toBe(true)
  })
})
