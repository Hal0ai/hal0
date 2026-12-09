// @vitest-environment happy-dom
import { act } from 'react'
import { afterEach, describe, expect, test } from 'vitest'
import { mount } from '../../../test/mount'
import { waitForDom } from '../../../test/settle-queries'
import { IMAGE_MODELS } from '../../../mocks/v2/image'
import { modelState, type CatalogModel } from '../api'
import { ModelsTab } from '../ModelsTab'
import { stubImage, type Call } from './helpers'

const restore: (() => void)[] = []
afterEach(() => {
  while (restore.length) restore.pop()?.()
})
const row = (id: string) => IMAGE_MODELS.models.find((m) => m.id === id) as unknown as CatalogModel
const job = (state: string, error: string | null = null) => ({ job_id: 'j', model_id: 'sdxl', state, bytes_downloaded: 1, bytes_total: 2, error })
const withSdxl = (j: unknown) => ({ ...IMAGE_MODELS, models: IMAGE_MODELS.models.map((m) => (m.id === 'sdxl' ? { ...m, job: j } : m)) })

const mountModels = async (over: Record<string, unknown> = {}, fail: string[] = []) => {
  const calls: Call[] = []
  restore.push(stubImage(over, fail, calls))
  const m = mount(<ModelsTab />)
  await waitForDom(() => m.container.textContent?.includes('SDXL base') === true, 'the catalog')
  return { m, calls }
}
const press = async (m: ReturnType<typeof mount>, label: string) => {
  await act(async () => {
    ;(m.q(`[aria-label="${label}"]`) as HTMLButtonElement).click()
    await new Promise((r) => setTimeout(r, 20))
  })
}
const confirm = async () => {
  await act(async () => {
    ;(document.querySelector('[role=dialog] .u-btn-danger') as HTMLButtonElement).click()
    await new Promise((r) => setTimeout(r, 20))
  })
}

describe('image models', () => {
  test('test_model_state_covers_installing_failed_wont_fit_installed_partial_empty', () => {
    expect(modelState(row('flux-schnell'))).toBe('installed')
    expect(modelState(row('sdxl'))).toBe('empty')
    expect(modelState(row('big'))).toBe('wont_fit')
    expect(modelState({ ...row('sdxl'), state: 'partial' })).toBe('partial')
    expect(modelState({ ...row('sdxl'), job: job('running') } as CatalogModel)).toBe('installing')
    expect(modelState({ ...row('sdxl'), job: job('failed', 'x') } as CatalogModel)).toBe('failed')
  })
  test('test_catalog_lists_models_and_disables_install_when_it_does_not_fit', async () => {
    const { m } = await mountModels()
    const big = m.q('[aria-label="Install Big model"]') as HTMLButtonElement
    expect(big.disabled || big.getAttribute('aria-disabled') === 'true').toBe(true)
    m.unmount()
  })
  test('test_models_are_grouped_by_type', async () => {
    const { m } = await mountModels()
    const text = m.container.textContent ?? ''
    for (const g of ['Images', 'Image edit', 'Video']) expect(text).toContain(g)
    m.unmount()
  })
  test('test_does_not_fit_label_carries_the_reason', async () => {
    const { m } = await mountModels()
    expect(m.container.querySelector('[data-tip="Needs more GPU memory than a render can have."]')).toBeTruthy()
    m.unmount()
  })
  test('test_install_posts_to_the_install_route', async () => {
    const { m, calls } = await mountModels()
    await press(m, 'Install SDXL base')
    expect(calls).toContainEqual({ method: 'POST', path: '/api/comfyui/models/sdxl/install' })
    m.unmount()
  })
  test('test_install_error_leaves_the_list', async () => {
    const { m, calls } = await mountModels({}, ['POST /api/comfyui/models/sdxl/install'])
    await press(m, 'Install SDXL base')
    expect(calls.filter((c) => c.method === 'POST')).toHaveLength(1)
    expect(m.container.textContent).toContain('SDXL base')
    m.unmount()
  })
  test('test_cancel_install_posts_to_the_job_route', async () => {
    const { m, calls } = await mountModels({ 'GET /api/comfyui/models': withSdxl(job('running')) })
    await press(m, 'Cancel install')
    expect(calls).toContainEqual({ method: 'POST', path: '/api/comfyui/jobs/sdxl/cancel' })
    m.unmount()
  })
  test('test_cancel_install_error_does_not_crash', async () => {
    const { m, calls } = await mountModels({ 'GET /api/comfyui/models': withSdxl(job('running')) }, ['POST /api/comfyui/jobs/sdxl/cancel'])
    await press(m, 'Cancel install')
    expect(calls.filter((c) => c.method === 'POST')).toHaveLength(1)
    m.unmount()
  })
  test('test_failed_install_shows_its_error', async () => {
    const { m } = await mountModels({ 'GET /api/comfyui/models': withSdxl(job('failed', 'Disk full')) })
    expect(m.container.textContent).toContain('Disk full')
    m.unmount()
  })
  test('test_remove_asks_then_deletes', async () => {
    const { m, calls } = await mountModels()
    await press(m, 'Remove FLUX.1 schnell')
    expect(calls.some((c) => c.method === 'DELETE')).toBe(false)
    await confirm()
    expect(calls).toContainEqual({ method: 'DELETE', path: '/api/comfyui/models/flux-schnell' })
    m.unmount()
  })
  test('test_remove_error_does_not_crash', async () => {
    const { m, calls } = await mountModels({}, ['DELETE /api/comfyui/models/flux-schnell'])
    await press(m, 'Remove FLUX.1 schnell')
    await confirm()
    expect(calls.filter((c) => c.method === 'DELETE')).toHaveLength(1)
    m.unmount()
  })
  test('test_file_delete_uses_the_file_route', async () => {
    const { m, calls } = await mountModels()
    await waitForDom(() => m.container.textContent?.includes('x.safetensors') === true, 'the file')
    await press(m, 'Delete file x.safetensors')
    await confirm()
    expect(calls).toContainEqual({ method: 'DELETE', path: '/api/comfyui/files/loras/x.safetensors' })
    m.unmount()
  })
  test('test_empty_catalog_says_so', async () => {
    restore.push(stubImage({ 'GET /api/comfyui/models': { models: [], store: { free_gb: null, path: '/m' } } }))
    const m = mount(<ModelsTab />)
    await waitForDom(() => m.container.textContent?.includes('No image models are listed.') === true, 'the empty state')
    m.unmount()
  })
})
